"""The crew: shared memory, audit log, policy, skills, MCP servers, channels, scheduler - and the bots.
The Chief of Staff receives every message and coordinates the specialists via `delegate`."""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from . import llm as llms
from .bot import Bot
from .mcp import MCPClient
from .memory import Memory
from .policy import AuditLog, Policy, deny_all
from .scheduler import Scheduler
from .skills import SkillLibrary
from .tools import builtin_tools, mcp_tools, select

DEFAULT_TOOLS = {
    "chief": ["delegate", "memory_*", "recall_conversations", "use_skill", "schedule_task", "send_message", "list_files", "read_file"],
}


class Approvals:
    """Pending human approvals for channels that can't prompt inline (HTTP, Telegram)."""

    def __init__(self, timeout: float = 600):
        self.timeout = timeout
        self.pending: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.notify: list[Callable[[dict], None]] = []

    def request(self, bot: str, tool: str, args: dict, reason: str) -> bool:
        rid = uuid.uuid4().hex[:8]
        ev = threading.Event()
        item = {"id": rid, "bot": bot, "tool": tool, "args": args, "reason": reason, "event": ev, "approved": False}
        with self.lock:
            self.pending[rid] = item
        for n in self.notify:
            try:
                n({k: v for k, v in item.items() if k != "event"})
            except Exception:  # noqa: BLE001
                pass
        ev.wait(self.timeout)
        with self.lock:
            self.pending.pop(rid, None)
        return item["approved"]

    def resolve(self, rid: str, approved: bool) -> bool:
        with self.lock:
            item = self.pending.get(rid)
        if not item:
            return False
        item["approved"] = approved
        item["event"].set()
        return True

    def list(self) -> list[dict]:
        with self.lock:
            return [{k: v for k, v in i.items() if k != "event"} for i in self.pending.values()]


class Crew:
    def __init__(self, config: dict[str, Any], base_dir: str | Path = ".", llm_factory: Callable[[dict], llms.LLM] | None = None):
        self.config, self.base = config, Path(base_dir)
        data = self.base / config.get("data_dir", ".crew")
        self.workspace = (self.base / config.get("workspace", "workspace")).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.memory = Memory(data / "memory.db")
        self.audit = AuditLog(data / "audit.jsonl")
        pol = config.get("policy") or {}
        self.policy = Policy(pol.get("rules"), pol.get("default", "deny"))
        self.sandbox_url = config.get("sandbox_url")
        self.sandbox_token = os.getenv(config.get("sandbox_token_env", "")) if config.get("sandbox_token_env") else None
        self.max_delegation_depth = int(config.get("max_delegation_depth", 2))
        self.approvals = Approvals(float(config.get("approval_timeout_secs", 600)))
        self.approver: Callable[[str, str, dict, str], bool] = deny_all
        self.channels: dict[str, Callable[[str], None]] = {}
        self.scheduler = Scheduler(self._run_job)

        self.mcp: dict[str, MCPClient] = {}
        for name, spec in (config.get("mcp") or {}).items():
            try:
                self.mcp[name] = MCPClient(name, spec["command"], spec.get("args"), spec.get("env"))
            except Exception as e:  # noqa: BLE001 - a missing MCP server shouldn't stop the crew
                self.audit.record(event="mcp_error", server=name, error=str(e))

        all_tools = {**builtin_tools(self), **mcp_tools(self)}
        factory = llm_factory or llms.build
        default_model = config.get("model") or {"provider": "router", "model": "auto"}
        shared_skills = [self.base / d for d in config.get("skills_dirs", ["skills"])]
        bots_cfg = config.get("bots") or {"chief": {"role": "Chief of Staff"}}
        self.chief_name = config.get("chief", "chief" if "chief" in bots_cfg else next(iter(bots_cfg)))
        self.bots: dict[str, Bot] = {}
        for name, b in bots_cfg.items():
            soul = ""
            if b.get("soul"):
                sp = self.base / b["soul"]
                soul = sp.read_text() if sp.exists() else str(b["soul"])
            own = data / "skills" / name
            patterns = b.get("tools") or DEFAULT_TOOLS.get(name, ["memory_*", "use_skill"])
            if name != self.chief_name:
                patterns = [p for p in patterns if p != "delegate"]  # only the chief delegates: no loops
            self.bots[name] = Bot(
                self, name, b.get("role", name), factory(b.get("model") or default_model), select(all_tools, patterns),
                SkillLibrary([own, *shared_skills], writable=own), soul=soul,
                max_steps=int(b.get("max_steps", config.get("max_steps", 12))),
                self_improve=bool(b.get("self_improve", config.get("self_improve", True))),
            )
        for j in config.get("schedule") or []:
            self.scheduler.add(j["name"], j["every"], j["task"], j.get("bot"), j.get("deliver"))

    @classmethod
    def from_file(cls, path: str | Path, **kw) -> Crew:
        p = Path(path)
        return cls(yaml.safe_load(os.path.expandvars(p.read_text())), base_dir=p.parent, **kw)

    @property
    def chief(self) -> Bot:
        return self.bots[self.chief_name]

    def approve(self, bot: str, tool: str, args: dict, reason: str) -> bool:
        ok = self.approver(bot, tool, args, reason)
        self.audit.record(event="approval", bot=bot, tool=tool, approved=ok)
        return ok

    def send(self, channel: str, text: str) -> str:
        fn = self.channels.get(channel)
        if not fn:
            return f"ERROR: channel {channel!r} not connected (available: {', '.join(self.channels) or 'none'})"
        fn(text)
        return f"sent to {channel}"

    def handle(self, text: str, session: str | None = None, bot: str | None = None) -> str:
        return self.bots[bot or self.chief_name].run(text, session=session)

    def _run_job(self, job: dict) -> None:
        self.audit.record(event="job", name=job["name"])
        out = self.handle(f"[scheduled task '{job['name']}'] {job['task']}", session=f"job-{job['name']}", bot=job.get("bot"))
        if job.get("deliver"):
            self.send(job["deliver"], out)

    def close(self) -> None:
        self.scheduler.stop()
        for c in self.mcp.values():
            c.close()
