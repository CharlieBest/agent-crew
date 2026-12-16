"""Skills: folders with a SKILL.md (YAML frontmatter `name` + `description`, then instructions).

Same format as Claude Code / Agent Skills, so skills move between this crew, Claude Code plugins and other
agents. Bots see only names + descriptions until they call use_skill (progressive disclosure), and can write
new skills after solving something hard (self-improvement) - subject to the policy gateway.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    body: str
    author: str = ""


def parse(text: str, path: Path) -> Skill:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.S)
    if not m:
        raise ValueError(f"{path}: missing YAML frontmatter")
    meta = yaml.safe_load(m.group(1)) or {}
    if not meta.get("name") or not meta.get("description"):
        raise ValueError(f"{path}: frontmatter needs name and description")
    return Skill(str(meta["name"]), str(meta["description"]).strip(), path, m.group(2).strip(), str(meta.get("author", "")))


class SkillLibrary:
    def __init__(self, dirs: list[str | Path], writable: str | Path | None = None):
        self.dirs = [Path(d) for d in dirs]
        self.writable = Path(writable) if writable else (self.dirs[0] if self.dirs else None)
        self.skills: dict[str, Skill] = {}
        self.reload()

    def reload(self) -> None:
        self.skills = {}
        for d in self.dirs:
            if not d.exists():
                continue
            for f in sorted(d.glob("*/SKILL.md")):
                try:
                    s = parse(f.read_text(), f)
                    self.skills.setdefault(s.name, s)
                except ValueError:
                    continue

    def index(self) -> str:
        if not self.skills:
            return "(no skills yet)"
        return "\n".join(f"- {s.name}: {s.description}" for s in self.skills.values())

    def get(self, name: str) -> Skill | None:
        return self.skills.get(name)

    def write(self, name: str, description: str, instructions: str, author: str) -> Skill:
        if not NAME_RE.match(name):
            raise ValueError("skill name must be lowercase letters, digits and hyphens")
        if not self.writable:
            raise ValueError("no writable skills directory configured")
        if len(instructions) > 20_000:
            raise ValueError("skill too long (max 20k chars)")
        d = self.writable / name
        d.mkdir(parents=True, exist_ok=True)
        desc = description.replace("\n", " ").strip()
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\nauthor: {author}\n---\n\n{instructions.strip()}\n")
        self.reload()
        return self.skills[name]


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2}


def similarity(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


class Curator:
    """Keeps bot-written skills healthy: usage tracking, near-duplicate detection, archiving stale ones.
    Human-written skills (skills_dirs) are never touched - only .crew/skills/<bot>/."""

    def __init__(self, db_path: Path, bot_skills_root: Path, archive: Path):
        import sqlite3
        import threading

        self.root, self.archive = bot_skills_root, archive
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS skill_usage(skill TEXT, bot TEXT, ts REAL)")

    def record(self, skill: str, bot: str) -> None:
        import time

        with self.lock:
            self.db.execute("INSERT INTO skill_usage VALUES (?,?,?)", (skill, bot, time.time()))
            self.db.commit()

    def stats(self) -> dict[str, dict]:
        with self.lock:
            rows = self.db.execute("SELECT skill, COUNT(*), MAX(ts) FROM skill_usage GROUP BY skill").fetchall()
        return {r[0]: {"uses": r[1], "last_used": r[2]} for r in rows}

    def duplicate_of(self, lib: SkillLibrary, name: str, description: str, threshold: float = 0.6) -> str | None:
        for s in lib.skills.values():
            if s.name != name and similarity(s.description, description) >= threshold:
                return s.name
        return None

    def bot_skills(self) -> list[tuple[str, str, Path]]:
        out = []
        for f in sorted(self.root.glob("*/*/SKILL.md")):
            out.append((f.parent.parent.name, f.parent.name, f.parent))
        return out

    def stale(self, days: float, now: float | None = None) -> list[tuple[str, str, Path]]:
        import time

        now = now or time.time()
        st = self.stats()
        out = []
        for bot, name, d in self.bot_skills():
            last = (st.get(name) or {}).get("last_used") or (d / "SKILL.md").stat().st_mtime
            if now - last > days * 86400:
                out.append((bot, name, d))
        return out

    def archive_stale(self, days: float, now: float | None = None, dry_run: bool = False) -> list[str]:
        import shutil

        moved = []
        for bot, name, d in self.stale(days, now):
            moved.append(f"{bot}/{name}")
            if not dry_run:
                dest = self.archive / bot / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.move(str(d), dest)
        return moved
