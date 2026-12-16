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
