"""Safety nets: workspace snapshots (undo any write), token budgets, and SSRF-safe URL checks."""

from __future__ import annotations

import ipaddress
import json
import shutil
import socket
import sqlite3
import threading
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlparse


class Snapshots:
    """Before a bot overwrites or creates a file, keep the previous state so a human can undo it."""

    def __init__(self, root: Path, workspace: Path, keep: int = 500):
        self.root, self.workspace, self.keep = root, workspace.resolve(), keep
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, path: Path, bot: str, reason: str = "write") -> str:
        ns = time.time_ns()  # sortable: newest last
        sid = time.strftime("%Y%m%d-%H%M%S", time.localtime(ns / 1e9)) + f"-{ns % 10**9:09d}-{uuid.uuid4().hex[:4]}"
        d = self.root / sid
        d.mkdir()
        rel = str(path.resolve().relative_to(self.workspace))
        existed = path.is_file()
        if existed:
            shutil.copy2(path, d / "file")
        (d / "meta.json").write_text(json.dumps({"id": sid, "path": rel, "existed": existed, "bot": bot, "reason": reason, "ts": time.time()}))
        self._prune()
        return sid

    def list(self, limit: int = 50) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir(), reverse=True)[:limit]:
            try:
                out.append(json.loads((d / "meta.json").read_text()))
            except (OSError, ValueError):
                continue
        return out

    def restore(self, sid: str) -> str:
        if "/" in sid or ".." in sid:
            raise ValueError("bad snapshot id")
        d = self.root / sid
        meta = json.loads((d / "meta.json").read_text())
        target = (self.workspace / meta["path"]).resolve()
        if self.workspace not in target.parents:
            raise PermissionError("snapshot points outside workspace")
        if meta["existed"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(d / "file", target)
            return f"restored {meta['path']} to its state before {meta['bot']}'s {meta['reason']}"
        target.unlink(missing_ok=True)
        return f"removed {meta['path']} ({meta['bot']} created it)"

    def _prune(self) -> None:
        dirs = sorted(self.root.iterdir())
        for d in dirs[: max(0, len(dirs) - self.keep)]:
            shutil.rmtree(d, ignore_errors=True)


class Budget:
    """Daily token budgets per bot (and for the whole crew), stored in SQLite so restarts don't reset them."""

    def __init__(self, path: Path, limits: dict[str, int], crew_limit: int | None = None):
        self.limits, self.crew_limit = limits, crew_limit
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS usage(day TEXT, bot TEXT, prompt INT, completion INT, calls INT, PRIMARY KEY(day, bot))")

    def add(self, bot: str, usage: dict, day: str | None = None) -> None:
        d = day or date.today().isoformat()
        p, c = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        with self.lock:
            self.db.execute("INSERT INTO usage VALUES (?,?,?,?,1) ON CONFLICT(day,bot) DO UPDATE SET prompt=prompt+?, completion=completion+?, calls=calls+1",
                            (d, bot, p, c, p, c))
            self.db.commit()

    def used(self, bot: str | None = None, day: str | None = None) -> int:
        d = day or date.today().isoformat()
        q, args = ("SELECT COALESCE(SUM(prompt+completion),0) FROM usage WHERE day=?", [d])
        if bot:
            q, args = q + " AND bot=?", [d, bot]
        with self.lock:
            return int(self.db.execute(q, args).fetchone()[0])

    def check(self, bot: str) -> str | None:
        """Returns a reason string if the bot may not make another model call today."""
        lim = self.limits.get(bot)
        if lim and self.used(bot) >= lim:
            return f"{bot} has used its daily budget of {lim:,} tokens"
        if self.crew_limit and self.used() >= self.crew_limit:
            return f"the crew has used its daily budget of {self.crew_limit:,} tokens"
        return None

    def report(self, days: int = 7) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT day, bot, prompt, completion, calls FROM usage ORDER BY day DESC, bot LIMIT ?", (days * 50,)).fetchall()
        return [{"day": r[0], "bot": r[1], "prompt_tokens": r[2], "completion_tokens": r[3], "calls": r[4], "limit": self.limits.get(r[1])}
                for r in rows]


def check_public_url(url: str, allow_private: bool = False) -> None:
    """Block SSRF: bots must not reach the host's metadata service, localhost or the office LAN via http tools."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise PermissionError("only http(s) URLs with a host are allowed")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror as e:
        raise PermissionError(f"can't resolve {u.hostname}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise PermissionError(f"{u.hostname} resolves to a private/internal address ({ip}); blocked")
