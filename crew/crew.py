"""The crew: shared memory, audit log, policy, skills, MCP servers, channels, scheduler - and the bots.
The Chief of Staff receives every message and coordinates the specialists via `delegate`."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from . import llm as llms
from .auth import Access, UserStore
from .bot import Bot
from .computer.client import Computers, computer_tools
from .events import EventBus
from .mcp import MCPClient
from .memory import Memory
from .policy import AuditLog, Policy, deny_all
from .safety import Budget, Snapshots
from .scheduler import Scheduler
from .skills import Curator, SkillLibrary
from .tools import builtin_tools, mcp_tools, select
from .web import WebSearch

DEFAULT_TOOLS = {
    "chief": ["delegate", "delegate_parallel", "memory_*", "recall_conversations", "use_skill", "schedule_task", "send_message", "list_files", "read_file"],
}


class Approvals:
    """Pending human approvals for channels that can't prompt inline (HTTP, Telegram)."""

    def __init__(self, timeout: float = 600):
        self.timeout = timeout
        self.pending: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.notify: list[Callable[[dict], None]] = []
        self.context: Callable[[str], dict] = lambda bot: {}  # filled by Crew: session + who asked
        self.on_decision: Callable[[dict], None] = lambda item: None

    def request(self, bot: str, tool: str, args: dict, reason: str) -> bool:
        rid = uuid.uuid4().hex[:8]
        ev = threading.Event()
        item = {"id": rid, "bot": bot, "tool": tool, "args": args, "reason": reason, "event": ev, "approved": False,
                "ts": time.time(), **self.context(bot)}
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

    def get(self, rid: str) -> dict | None:
        with self.lock:
            return self.pending.get(rid)

    def resolve(self, rid: str, approved: bool, by: str = "unknown") -> bool:
        with self.lock:
            item = self.pending.get(rid)
            if not item or item["event"].is_set():
                return False
            item["approved"], item["decided_by"] = approved, by
        self.on_decision(item)
        item["event"].set()
        return True

    def list(self) -> list[dict]:
        with self.lock:
            return [{k: v for k, v in i.items() if k != "event"} for i in self.pending.values()]


class Crew:
    def __init__(self, config: dict[str, Any], base_dir: str | Path = ".", llm_factory: Callable[[dict], llms.LLM] | None = None):
        self.config, self.base = config, Path(base_dir)
        # env overrides let a container image put state on its volume without editing crew.yaml
        data = self.base / (os.getenv("CREW_DATA_DIR") or config.get("data_dir", ".crew"))
        self.workspace = (self.base / (os.getenv("CREW_WORKSPACE") or config.get("workspace", "workspace"))).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        data.mkdir(parents=True, exist_ok=True)
        self.data_dir = data
        self.memory = Memory(data / "memory.db")
        self.events = EventBus()
        budgets = config.get("budgets") or {}
        self.budget = Budget(data / "usage.db", {k: int(v) for k, v in (budgets.get("bots") or {}).items()},
                             int(budgets["crew_daily_tokens"]) if budgets.get("crew_daily_tokens") else None)
        self.snapshots = Snapshots(data / "snapshots", self.workspace, int(config.get("keep_snapshots", 500)))
        self.curator = Curator(data / "memory.db", data / "skills", data / "skills-archive")
        self.web_search = WebSearch(config.get("web_search"))
        self.allow_private_urls = bool(config.get("allow_private_urls", False))
        self.max_parallel = int(config.get("max_parallel", 4))
        self.record_trajectories = bool(config.get("record_trajectories", False))
        self.trajectories_path = data / "trajectories.jsonl"
        self._traj_lock = threading.Lock()
        self.context_text = self._load_context(config.get("context_files") or [])
        self.hooks: dict[str, list[Callable]] = {"pre_tool": [], "post_tool": []}
        akey = os.getenv(config["audit_key_env"]) if config.get("audit_key_env") else None
        self.audit = AuditLog(data / "audit.jsonl", akey.encode() if akey else None)
        pol = config.get("policy") or {}
        self.policy = Policy(pol.get("rules"), pol.get("default", "deny"))
        self.sandbox_url = config.get("sandbox_url")
        self.sandbox_token = os.getenv(config.get("sandbox_token_env", "")) if config.get("sandbox_token_env") else None
        self.max_delegation_depth = int(config.get("max_delegation_depth", 2))
        self.approvals = Approvals(float(config.get("approval_timeout_secs", 600)))
        self.approvals.notify.append(lambda item: self.events.emit("approval_requested", **item))
        self.approvals.context = self._approval_context
        self.approvals.on_decision = lambda it: self.audit.record(event="approval_decision", approval=it["id"], bot=it["bot"], tool=it["tool"],
                                                                  approved=it["approved"], decided_by=it["decided_by"], requested_by=it.get("requested_by"))
        self.users = UserStore(data / "users.db")
        auth_cfg = config.get("auth") or {}
        self.auth_cfg = auth_cfg
        self.approver: Callable[[str, str, dict, str], bool] = deny_all
        self.channels: dict[str, Callable[[str], None]] = {}
        self.scheduler = Scheduler(self._run_job)

        self.mcp: dict[str, MCPClient] = {}
        for name, spec in (config.get("mcp") or {}).items():
            try:
                self.mcp[name] = MCPClient(name, spec["command"], spec.get("args"), spec.get("env"))
            except Exception as e:  # noqa: BLE001 - a missing MCP server shouldn't stop the crew
                self.audit.record(event="mcp_error", server=name, error=str(e))

        bots_cfg = config.get("bots") or {"chief": {"role": "Chief of Staff"}}
        self.computer_bots = {n for n, b in bots_cfg.items() if b.get("computer")}
        self.computers = Computers(self, config.get("computers"))
        self.all_tools = all_tools = {**builtin_tools(self), **mcp_tools(self), **computer_tools(self)}
        self.tool_patterns: dict[str, list[str]] = {}
        factory = llm_factory or llms.build
        default_model = config.get("model") or {"provider": "router", "model": "auto"}
        shared_skills = [self.base / d for d in config.get("skills_dirs", ["skills"])]
        self.access = Access(bots_cfg, bool(auth_cfg.get("four_eyes", False)))
        self.chief_name = config.get("chief", "chief" if "chief" in bots_cfg else next(iter(bots_cfg)))
        self.bots: dict[str, Bot] = {}
        for name, b in bots_cfg.items():
            soul = ""
            if b.get("soul"):
                sp = self.base / b["soul"]
                soul = sp.read_text() if sp.exists() else str(b["soul"])
            own = data / "skills" / name
            patterns = b.get("tools") or DEFAULT_TOOLS.get(name, ["memory_*", "use_skill"])
            if name in self.computer_bots:
                patterns = [*patterns, "browser_*", "computer_*"]
            else:
                patterns = [p for p in patterns if not p.startswith(("browser_", "computer_"))]
            if name != self.chief_name:  # only the chief delegates: no loops
                patterns = [p for p in patterns if not p.startswith("delegate")]
            self.tool_patterns[name] = patterns
            self.bots[name] = Bot(
                self, name, b.get("role", name), factory(b.get("model") or default_model), select(all_tools, patterns),
                SkillLibrary([own, *shared_skills], writable=own), soul=soul,
                max_steps=int(b.get("max_steps", config.get("max_steps", 12))),
                self_improve=bool(b.get("self_improve", config.get("self_improve", True))),
            )
        for j in config.get("schedule") or []:
            self.scheduler.add(j["name"], j["every"], j["task"], j.get("bot"), j.get("deliver"))
        for plugin in config.get("plugins") or []:
            load_plugin(self, self.base / plugin)

    def _load_context(self, files: list[str]) -> str:
        """USER.md / AGENTS.md style context shared with every bot (like Hermes' USER.md or Claude's CLAUDE.md)."""
        parts = []
        for f in files:
            p = self.base / f
            if p.is_file():
                parts.append(f"## Context: {p.name}\n{p.read_text()[:4000].strip()}")
        return "\n\n".join(parts)

    def on(self, point: str, fn: Callable | None = None):
        """Register a hook. pre_tool(bot, tool, args) -> None | str (block reason) | dict (new args);
        post_tool(bot, tool, args, result) -> None | str (replacement result). Usable as a decorator."""
        if point not in self.hooks:
            raise ValueError(f"unknown hook point {point!r} (pre_tool, post_tool; use crew.events.subscribe for events)")
        if fn is None:
            return lambda f: self.on(point, f) or f
        self.hooks[point].append(fn)
        return fn

    def _approval_context(self, bot: str) -> dict:
        session = self.bots[bot].session if bot in self.bots else None
        return {"session": session, "requested_by": self.users.owner(session)}

    def add_tool(self, tool) -> None:
        """For plugins: register a tool; bots get it if their `tools` patterns match its name. Policy still applies."""
        import fnmatch

        self.all_tools[tool.name] = tool
        for name, bot in self.bots.items():
            if any(fnmatch.fnmatchcase(tool.name, p) for p in self.tool_patterns[name]):
                bot.tools[tool.name] = tool

    def record_trajectory(self, bot: Bot, messages: list[dict], tools: list[dict], status: str) -> None:
        if not self.record_trajectories:
            return
        row = {"ts": time.time(), "bot": bot.name, "session": bot.session, "depth": bot.depth, "status": status,
               "model": getattr(bot.llm, "name", "?"), "messages": messages, "tools": tools}
        with self._traj_lock, self.trajectories_path.open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")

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
        self.events.emit("approval_resolved", bot=bot, tool=tool, approved=ok, session=self.bots[bot].session if bot in self.bots else None)
        return ok

    def send(self, channel: str, text: str) -> str:
        fn = self.channels.get(channel)
        if not fn:
            return f"ERROR: channel {channel!r} not connected (available: {', '.join(self.channels) or 'none'})"
        fn(text)
        self.events.emit("message_sent", channel=channel, text=text[:2000])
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
        self.computers.close()
        for c in self.mcp.values():
            c.close()


def load_plugin(crew: Crew, path: Path) -> None:
    """A plugin is a .py file with register(crew). It can add hooks, subscribe to events, add channels or tools.
    Plugins are your own code running in-process - only load files you wrote or reviewed."""
    spec = importlib.util.spec_from_file_location(f"crew_plugin_{path.stem}", path)
    if not spec or not spec.loader:
        raise ValueError(f"can't load plugin {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not hasattr(mod, "register"):
        raise ValueError(f"plugin {path} has no register(crew) function")
    mod.register(crew)
    crew.audit.record(event="plugin_loaded", plugin=str(path.name))
