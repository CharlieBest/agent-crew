"""Tools bots can call. Each bot sees only the tools its config lists (glob patterns), and every call
still goes through the policy gateway."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from . import web

if TYPE_CHECKING:
    from .bot import Bot


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., Any]

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}


def obj(props: dict[str, Any], required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


S = {"type": "string"}


def safe_path(workspace: Path, rel: str) -> Path:
    p = (workspace / rel).resolve()
    if workspace.resolve() not in (p, *p.parents):
        raise PermissionError(f"path escapes workspace: {rel}")
    return p


def builtin_tools(crew) -> dict[str, Tool]:
    ws: Path = crew.workspace

    def memory_save(bot: Bot, text: str, shared: bool = False) -> str:
        fid = crew.memory.remember("shared" if shared else bot.name, text, source=bot.name)
        return f"saved fact #{fid}"

    def memory_search(bot: Bot, query: str) -> Any:
        return crew.memory.search(query, [bot.name, "shared"]) or "no matching memories"

    def recall_conversations(bot: Bot, query: str) -> Any:
        return crew.memory.recall(query) or "nothing relevant in past conversations"

    def use_skill(bot: Bot, name: str) -> str:
        s = bot.skills.get(name)
        if not s:
            return f"no skill named {name!r}. Available:\n{bot.skills.index()}"
        bot.used_skills.append(name)
        crew.curator.record(name, bot.name)
        return f"# Skill: {s.name}\n{s.body}"

    def create_skill(bot: Bot, name: str, description: str, instructions: str) -> str:
        dup = crew.curator.duplicate_of(bot.skills, name, description)
        if dup:
            return f"NOT SAVED: this looks like the existing skill {dup!r}. Load it with use_skill and improve it under the same name instead."
        s = bot.skills.write(name, description, instructions, author=bot.name)
        return f"skill {s.name!r} saved to {s.path}"

    def read_file(bot: Bot, path: str) -> str:
        p = safe_path(ws, path)
        return p.read_text()[:50_000] if p.is_file() else f"not a file: {path}"

    def write_file(bot: Bot, path: str, content: str) -> str:
        p = safe_path(ws, path)
        sid = crew.snapshots.save(p, bot.name, "write")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {len(content)} chars to {path} (undo: snapshot {sid})"

    def list_files(bot: Bot, path: str = ".") -> Any:
        p = safe_path(ws, path)
        return sorted(str(f.relative_to(ws)) for f in p.rglob("*") if f.is_file())[:200] if p.exists() else []

    def run_code(bot: Bot, language: str, code: str) -> Any:
        if not crew.sandbox_url:
            return "ERROR: no sandbox configured (set sandbox_url to an agent-sandbox server). Code is never run on the host."
        r = httpx.post(crew.sandbox_url.rstrip("/") + "/run", json={"language": language, "code": code}, timeout=60,
                       headers={"authorization": f"Bearer {crew.sandbox_token}"} if crew.sandbox_token else {})
        r.raise_for_status()
        d = r.json()
        return {k: d.get(k) for k in ("exit_code", "stdout", "stderr", "timed_out", "killed_reason", "files")}

    def http_get(bot: Bot, url: str) -> str:
        return web.fetch(url, allow_private=crew.allow_private_urls)

    def web_search(bot: Bot, query: str) -> Any:
        if not crew.web_search.enabled:
            return "ERROR: web search isn't configured (crew.yaml web_search: provider brave | tavily | searxng)"
        return crew.web_search.search(query) or "no results"

    def send_message(bot: Bot, channel: str, text: str) -> str:
        return crew.send(channel, f"[{bot.name}] {text}")

    def schedule_task(bot: Bot, name: str, every: str, task: str, deliver: str = "") -> str:
        job = crew.scheduler.add(name=name, every=every, task=task, bot=bot.name if bot.name != crew.chief_name else None, deliver=deliver or None)
        return f"scheduled {job['name']}: next run {job['next_run']}"

    def delegate(bot: Bot, to: str, task: str) -> str:
        if to == bot.name:
            return "ERROR: can't delegate to yourself"
        target = crew.bots.get(to)
        if not target:
            return f"ERROR: no bot {to!r}. Team: {', '.join(n for n in crew.bots if n != bot.name)}"
        if bot.depth >= crew.max_delegation_depth:
            return "ERROR: delegation depth limit reached; do it yourself or report back"
        result = target.run(task, session=bot.session, depth=bot.depth + 1)
        return f"{to} replied:\n{result}"

    def delegate_parallel(bot: Bot, tasks: list[dict]) -> str:
        if not tasks or len(tasks) > crew.max_parallel:
            return f"ERROR: give 1-{crew.max_parallel} tasks"
        if bot.depth >= crew.max_delegation_depth:
            return "ERROR: delegation depth limit reached; do it yourself or report back"
        for t in tasks:
            if t.get("to") not in crew.bots or t.get("to") == bot.name:
                return f"ERROR: bad teammate {t.get('to')!r}. Team: {', '.join(n for n in crew.bots if n != bot.name)}"
        session, depth = bot.session, bot.depth + 1
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = [pool.submit(crew.bots[t["to"]].run, t["task"], session, depth) for t in tasks]
            results = []
            for t, f in zip(tasks, futures, strict=True):
                try:
                    results.append(f"## {t['to']}\n{f.result()}")
                except Exception as e:  # noqa: BLE001
                    results.append(f"## {t['to']}\nERROR: {e}")
        return "\n\n".join(results)

    tools = [
        Tool("memory_save", "Save a durable fact for later (preferences, decisions, how things are set up). shared=true makes it visible to the whole team.",
             obj({"text": S, "shared": {"type": "boolean"}}, ["text"]), memory_save),
        Tool("memory_search", "Search saved facts.", obj({"query": S}, ["query"]), memory_search),
        Tool("recall_conversations", "Full-text search over past conversations with any bot.", obj({"query": S}, ["query"]), recall_conversations),
        Tool("use_skill", "Load the full instructions of a skill from your skills list.", obj({"name": S}, ["name"]), use_skill),
        Tool("create_skill", "Write a reusable skill (procedure) after solving something non-trivial, so you or teammates can repeat it. "
             "name: lowercase-hyphenated. instructions: markdown steps, gotchas and checks.",
             obj({"name": S, "description": S, "instructions": S}, ["name", "description", "instructions"]), create_skill),
        Tool("read_file", "Read a file in the crew workspace.", obj({"path": S}, ["path"]), read_file),
        Tool("write_file", "Write a file in the crew workspace.", obj({"path": S, "content": S}, ["path", "content"]), write_file),
        Tool("list_files", "List files in the crew workspace.", obj({"path": S}, []), list_files),
        Tool("run_code", "Run Python, Node or bash in an isolated sandbox (no network, strict limits). Returns stdout/stderr and created files.",
             obj({"language": {"type": "string", "enum": ["python", "node", "bash"]}, "code": S}, ["language", "code"]), run_code),
        Tool("http_get", "Fetch a web page or API (GET) as readable text. Internal/private addresses are blocked.", obj({"url": S}, ["url"]), http_get),
        Tool("web_search", "Search the web. Returns titles, URLs and snippets; use http_get to read a result.", obj({"query": S}, ["query"]), web_search),
        Tool("send_message", "Send a message to a channel (e.g. telegram, http).", obj({"channel": S, "text": S}, ["channel", "text"]), send_message),
        Tool("schedule_task", "Schedule a recurring task. every: '30m', '2h', 'daily 08:00', 'weekdays 08:30', 'mon 09:00'.",
             obj({"name": S, "every": S, "task": S, "deliver": S}, ["name", "every", "task"]), schedule_task),
        Tool("delegate", "Hand a task to a teammate and get their result back. Give them everything they need - they can't see this conversation.",
             obj({"to": S, "task": S}, ["to", "task"]), delegate),
        Tool("delegate_parallel", "Hand several independent tasks to teammates at once; they run in parallel and you get all results back.",
             obj({"tasks": {"type": "array", "items": obj({"to": S, "task": S}, ["to", "task"])}}, ["tasks"]), delegate_parallel),
    ]
    return {t.name: t for t in tools}


def mcp_tools(crew) -> dict[str, Tool]:
    out = {}
    for server, client in crew.mcp.items():
        for t in client.tools:
            name = f"mcp__{server}__{t['name']}"
            out[name] = Tool(name, f"[{server}] {t.get('description', '')}", t.get("inputSchema") or obj({}, []),
                             (lambda c, tn: lambda bot, **a: c.call(tn, a))(client, t["name"]))
    return out


def select(all_tools: dict[str, Tool], patterns: list[str]) -> dict[str, Tool]:
    return {n: t for n, t in all_tools.items() if any(fnmatch.fnmatchcase(n, p) for p in patterns)}


def render(result: Any, limit: int = 8000) -> str:
    s = result if isinstance(result, str) else json.dumps(result, indent=1, default=str)
    return s if len(s) <= limit else s[:limit] + f"\n…[truncated {len(s) - limit} chars]"
