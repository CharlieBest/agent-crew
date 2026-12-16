"""Persistent memory: facts and conversation history in SQLite with FTS5 full-text search.

Each bot has its own scope; "shared" is visible to every bot.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

STOPWORDS = set("the a an and or of to in on at for is are was were be it this that who what when where how why do does did "
                "with from by as me my we our you your i".split())


class Memory:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.lock = threading.Lock()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY, scope TEXT, text TEXT, source TEXT, ts REAL);
            CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(text, content='facts', content_rowid='id');
            CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
              INSERT INTO facts_fts(rowid, text) VALUES (new.id, new.text); END;
            CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
              INSERT INTO facts_fts(facts_fts, rowid, text) VALUES('delete', old.id, old.text); END;
            CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY, session TEXT, bot TEXT, role TEXT, text TEXT, ts REAL);
            CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(text, content='turns', content_rowid='id');
            CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
              INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text); END;
        """)

    @staticmethod
    def _q(query: str) -> str:
        words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1 and w not in STOPWORDS]
        return " OR ".join(f'"{w}"' for w in words) or '""'

    def remember(self, scope: str, text: str, source: str = "") -> int:
        text = text.strip()
        with self.lock:
            dup = self.db.execute("SELECT id FROM facts WHERE scope=? AND lower(text)=lower(?)", (scope, text)).fetchone()
            if dup:
                return dup[0]
            cur = self.db.execute("INSERT INTO facts(scope,text,source,ts) VALUES (?,?,?,?)", (scope, text, source, time.time()))
            self.db.commit()
            return cur.lastrowid

    def forget(self, fact_id: int) -> bool:
        with self.lock:
            n = self.db.execute("DELETE FROM facts WHERE id=?", (fact_id,)).rowcount
            self.db.commit()
            return n > 0

    def search(self, query: str, scopes: list[str], limit: int = 5) -> list[dict]:
        marks = ",".join("?" * len(scopes))
        with self.lock:
            rows = self.db.execute(
                f"SELECT f.id, f.scope, f.text, f.source FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid "
                f"WHERE facts_fts MATCH ? AND f.scope IN ({marks}) ORDER BY bm25(facts_fts) LIMIT ?",
                (self._q(query), *scopes, limit)).fetchall()
        return [{"id": r[0], "scope": r[1], "text": r[2], "source": r[3]} for r in rows]

    def all(self, scopes: list[str], limit: int = 50) -> list[dict]:
        marks = ",".join("?" * len(scopes))
        with self.lock:
            rows = self.db.execute(f"SELECT id, scope, text FROM facts WHERE scope IN ({marks}) ORDER BY ts DESC LIMIT ?", (*scopes, limit)).fetchall()
        return [{"id": r[0], "scope": r[1], "text": r[2]} for r in rows]

    def log_turn(self, session: str, bot: str, role: str, text: str) -> None:
        if not text:
            return
        with self.lock:
            self.db.execute("INSERT INTO turns(session,bot,role,text,ts) VALUES (?,?,?,?,?)", (session, bot, role, text[:20_000], time.time()))
            self.db.commit()

    def recall(self, query: str, bot: str | None = None, limit: int = 5) -> list[dict]:
        """Search past conversations (cross-session recall)."""
        extra, params = ("AND t.bot = ?", (bot,)) if bot else ("", ())
        with self.lock:
            rows = self.db.execute(
                f"SELECT t.session, t.bot, t.role, t.text, t.ts FROM turns_fts JOIN turns t ON t.id = turns_fts.rowid "
                f"WHERE turns_fts MATCH ? {extra} ORDER BY bm25(turns_fts) LIMIT ?", (self._q(query), *params, limit)).fetchall()
        return [{"session": r[0], "bot": r[1], "role": r[2], "text": r[3][:500], "ts": r[4]} for r in rows]
