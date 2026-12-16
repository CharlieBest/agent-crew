"""Users, roles and per-bot permissions.

Roles: viewer < operator < admin. Each user can be limited to some bots (glob patterns), and can be allowed or
not allowed to approve actions. Bots are `public` (anyone whose patterns match them) or `private` (only their
`owner` and admins). With `four_eyes`, a person can't approve an action that their own request caused.

Tokens are random and shown once. Only their SHA-256 is stored. For SSO, put the crew behind oauth2-proxy (or
similar) and set auth.trusted_header. Requests are only trusted from auth.trusted_proxies, and the user must
exist here.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

ROLES = {"viewer": 0, "operator": 1, "admin": 2}


@dataclass
class Principal:
    name: str
    role: str = "viewer"
    bots: list[str] = field(default_factory=lambda: ["*"])
    can_approve: bool = False

    def at_least(self, role: str) -> bool:
        return ROLES[self.role] >= ROLES[role]

    @property
    def admin(self) -> bool:
        return self.role == "admin"

    def public(self) -> dict:
        return {"name": self.name, "role": self.role, "bots": self.bots, "can_approve": self.can_approve}


class Access:
    """The permission rules in one place, so the HTTP API, Slack and the UI can't drift apart."""

    def __init__(self, bots_cfg: dict[str, dict], four_eyes: bool = False):
        self.bots_cfg, self.four_eyes = bots_cfg, four_eyes

    def can_use(self, p: Principal, bot: str) -> bool:
        if bot not in self.bots_cfg:
            return False
        if p.admin:
            return True
        b = self.bots_cfg[bot] or {}
        if b.get("visibility", "public") == "private" and b.get("owner") != p.name:
            return False
        return any(fnmatch.fnmatchcase(bot, pat) for pat in p.bots)

    def can_approve(self, p: Principal, item: dict) -> tuple[bool, str]:
        if not (p.admin or (p.can_approve and p.at_least("operator"))):
            return False, f"{p.name} isn't allowed to approve actions"
        if not self.can_use(p, item["bot"]):
            return False, f"{p.name} has no access to {item['bot']}"
        return True, ""

    def four_eyes_block(self, p: Principal, item: dict, approved: bool) -> str | None:
        if self.four_eyes and approved and item.get("requested_by") == p.name:
            return "four-eyes rule: someone other than the requester has to approve this"
        return None


class UserStore:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, role TEXT, bots TEXT, can_approve INT, token_hash TEXT, created REAL, disabled INT DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions(session TEXT PRIMARY KEY, owner TEXT, bot TEXT, ts REAL);
        """)

    @staticmethod
    def _h(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def add(self, name: str, role: str = "operator", bots: list[str] | None = None, can_approve: bool = True) -> str:
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        if not name.replace("-", "").replace("_", "").replace(".", "").replace("@", "").isalnum():
            raise ValueError("user names: letters, digits, - _ . @")
        token = "crew_" + secrets.token_urlsafe(32)
        with self.lock:
            if self.db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                raise ValueError(f"user {name} already exists")
            self.db.execute("INSERT INTO users VALUES (?,?,?,?,?,?,0)", (name, role, json.dumps(bots or ["*"]), int(can_approve), self._h(token), time.time()))
            self.db.commit()
        return token

    def rotate(self, name: str) -> str:
        token = "crew_" + secrets.token_urlsafe(32)
        with self.lock:
            if not self.db.execute("UPDATE users SET token_hash=? WHERE name=?", (self._h(token), name)).rowcount:
                raise ValueError(f"no user {name}")
            self.db.commit()
        return token

    def update(self, name: str, role: str | None = None, bots: list[str] | None = None, can_approve: bool | None = None,
               disabled: bool | None = None) -> None:
        if role and role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        sets = {k: v for k, v in {"role": role, "bots": json.dumps(bots) if bots is not None else None,
                                   "can_approve": None if can_approve is None else int(can_approve),
                                   "disabled": None if disabled is None else int(disabled)}.items() if v is not None}
        if not sets:
            return
        with self.lock:
            if not self.db.execute(f"UPDATE users SET {', '.join(k + '=?' for k in sets)} WHERE name=?", (*sets.values(), name)).rowcount:
                raise ValueError(f"no user {name}")
            self.db.commit()

    def remove(self, name: str) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM users WHERE name=?", (name,)).rowcount
            self.db.commit()
        return n > 0

    def _p(self, row) -> Principal:
        return Principal(row[0], row[1], json.loads(row[2]), bool(row[3]))

    def by_token(self, token: str) -> Principal | None:
        with self.lock:
            row = self.db.execute("SELECT name, role, bots, can_approve FROM users WHERE token_hash=? AND disabled=0", (self._h(token),)).fetchone()
        return self._p(row) if row else None

    def by_name(self, name: str) -> Principal | None:
        with self.lock:
            row = self.db.execute("SELECT name, role, bots, can_approve FROM users WHERE name=? AND disabled=0", (name,)).fetchone()
        return self._p(row) if row else None

    def list(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT name, role, bots, can_approve, created, disabled FROM users ORDER BY name").fetchall()
        return [{"name": r[0], "role": r[1], "bots": json.loads(r[2]), "can_approve": bool(r[3]), "created": r[4], "disabled": bool(r[5])} for r in rows]

    def count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    # session ownership: who started a conversation (used for event visibility, hijack protection and four-eyes)
    def claim(self, session: str, owner: str, bot: str) -> bool:
        """True if `owner` may use `session` (it's new, or already theirs)."""
        with self.lock:
            row = self.db.execute("SELECT owner FROM sessions WHERE session=?", (session,)).fetchone()
            if row:
                return row[0] == owner
            self.db.execute("INSERT INTO sessions VALUES (?,?,?,?)", (session, owner, bot, time.time()))
            self.db.commit()
            return True

    def owner(self, session: str | None) -> str | None:
        if not session:
            return None
        with self.lock:
            row = self.db.execute("SELECT owner FROM sessions WHERE session=?", (session,)).fetchone()
        return row[0] if row else None


def in_networks(ip: str, cidrs: list[str]) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in ipaddress.ip_network(c, strict=False) for c in cidrs)
