"""Policy gateway: every tool call is decided BEFORE it runs (allow / ask / deny) and recorded AFTER,
in a hash-chained audit log so tampering is detectable.

Rules are evaluated top-down; first match wins; no match = default (deny unless configured).

  rules:
    - { bot: "*", tool: "memory_*", decision: allow }
    - { bot: netops, tool: "mcp__fortigate__*", decision: allow }
    - { bot: "*", tool: write_file, when: { path: "reports/**" }, decision: allow }
    - { bot: "*", tool: send_message, decision: ask }
    - { bot: "*", tool: "*", decision: deny }
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ALLOW, ASK, DENY = "allow", "ask", "deny"


@dataclass
class Rule:
    bot: str = "*"
    tool: str = "*"
    decision: str = DENY
    when: dict[str, str] = field(default_factory=dict)  # arg -> glob, or "re:<regex>"
    reason: str = ""

    def matches(self, bot: str, tool: str, args: dict[str, Any]) -> bool:
        if not fnmatch.fnmatchcase(bot, self.bot) or not fnmatch.fnmatchcase(tool, self.tool):
            return False
        for k, pattern in self.when.items():
            v = str(args.get(k, ""))
            if pattern.startswith("re:"):
                if not re.search(pattern[3:], v):
                    return False
            elif not fnmatch.fnmatchcase(v, pattern):
                return False
        return True


@dataclass
class Decision:
    decision: str
    rule: str
    reason: str = ""


class Policy:
    def __init__(self, rules: list[dict] | None = None, default: str = DENY):
        self.rules = [Rule(**r) for r in (rules or [])]
        self.default = default
        for r in self.rules:
            if r.decision not in (ALLOW, ASK, DENY):
                raise ValueError(f"bad decision {r.decision!r} in rule {r}")

    def decide(self, bot: str, tool: str, args: dict[str, Any]) -> Decision:
        for i, r in enumerate(self.rules):
            if r.matches(bot, tool, args):
                return Decision(r.decision, f"rule {i}: bot={r.bot} tool={r.tool}{' when=' + json.dumps(r.when) if r.when else ''}", r.reason)
        return Decision(self.default, "default")


class AuditLog:
    """Append-only JSONL. Each entry includes the hash of the previous entry (a hash chain).

    With a key (audit_key_env), links are HMAC-SHA256, so someone who can edit the file still can't rebuild a valid
    chain without the key. Ship `head()` somewhere else now and then (Slack, a ticket) to also catch truncation."""

    def __init__(self, path: str | Path, key: bytes | None = None):
        self.key = key
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last = self._tail_hash()

    def _tail_hash(self) -> str:
        if not self.path.exists():
            return "0" * 64
        last = "0" * 64
        with self.path.open() as f:
            for line in f:
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def _hash(self, prev: str, body: dict) -> str:
        data = (prev + json.dumps(body, sort_keys=True, default=str)).encode()
        return hmac.new(self.key, data, hashlib.sha256).hexdigest() if self.key else hashlib.sha256(data).hexdigest()

    def head(self) -> dict:
        n = sum(1 for line in self.path.open() if line.strip()) if self.path.exists() else 0
        return {"entries": n, "head": self._last, "keyed": bool(self.key)}

    def record(self, **event: Any) -> dict:
        with self._lock:
            body = {"ts": round(time.time(), 3), **event}
            entry = {**body, "prev": self._last, "hash": self._hash(self._last, body)}
            with self.path.open("a") as f:
                f.write(json.dumps(entry, default=str) + "\n")
            self._last = entry["hash"]
            return entry

    def verify(self) -> tuple[bool, str]:
        prev = "0" * 64
        if not self.path.exists():
            return True, "empty log"
        with self.path.open() as f:
            for n, line in enumerate(f, 1):
                e = json.loads(line)
                body = {k: v for k, v in e.items() if k not in ("prev", "hash")}
                if e["prev"] != prev or self._hash(prev, body) != e["hash"]:
                    return False, f"chain broken at line {n}"
                prev = e["hash"]
        return True, f"{n if prev != '0' * 64 else 0} entries verified"

    def tail(self, n: int = 20) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines()[-n:]]


Approver = Callable[[str, str, dict[str, Any], str], bool]


def deny_all(bot: str, tool: str, args: dict, reason: str) -> bool:
    return False


def cli_approver(bot: str, tool: str, args: dict, reason: str) -> bool:
    print(f"\n⚠  {bot} wants to run {tool}({json.dumps(args)[:300]})  [{reason}]")
    return input("   approve? [y/N] ").strip().lower() in ("y", "yes")
