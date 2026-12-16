"""Export recorded runs (record_trajectories: true) as OpenAI-style fine-tuning JSONL: {"messages": [...], "tools": [...]}.

Good runs only by default: no errors, no denials/rejections, finished normally. Useful for distilling a cheap
model from a strong one, or turning real traffic into eval cases for llm-eval-harness."""

from __future__ import annotations

import json
from pathlib import Path

BAD = ("ERROR:", "DENIED by policy", "NOT APPROVED", "BLOCKED by hook")


def is_clean(row: dict) -> bool:
    if row.get("status") != "ok":
        return False
    return not any(m.get("role") == "tool" and str(m.get("content", "")).startswith(BAD) for m in row["messages"])


def export_trajectories(src: Path, out: Path, bot: str | None = None, only_ok: bool = True) -> int:
    if not src.exists():
        raise FileNotFoundError(f"{src} not found - set record_trajectories: true in crew.yaml and run some tasks")
    n = 0
    with src.open() as f, out.open("w") as w:
        for line in f:
            row = json.loads(line)
            if bot and row["bot"] != bot:
                continue
            if only_ok and not is_clean(row):
                continue
            w.write(json.dumps({"messages": row["messages"], "tools": row["tools"],
                                "metadata": {"bot": row["bot"], "model": row["model"], "session": row["session"]}}) + "\n")
            n += 1
    return n
