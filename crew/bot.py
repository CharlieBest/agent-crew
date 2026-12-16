"""A bot: persona + tools + skills + memory, running a tool-calling loop through the policy gateway."""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any

from .llm import LLM
from .policy import ALLOW, ASK, DENY
from .skills import SkillLibrary
from .tools import Tool, render

if TYPE_CHECKING:
    from .crew import Crew

REFLECT_PROMPT = (
    "Task finished. If this involved a reusable procedure (several steps, gotchas, or something you'd want to do the same way "
    "next time) and no existing skill covers it, call create_skill with a concise, general version. Otherwise reply 'no skill'."
)


class Bot:
    def __init__(self, crew: Crew, name: str, role: str, llm: LLM, tools: dict[str, Tool], skills: SkillLibrary,
                 soul: str = "", max_steps: int = 12, self_improve: bool = True, reflect_after: int = 4):
        self.crew, self.name, self.role, self.llm, self.tools, self.skills = crew, name, role, llm, tools, skills
        self.soul, self.max_steps, self.self_improve, self.reflect_after = soul, max_steps, self_improve, reflect_after
        self.session, self.depth, self.used_skills = "", 0, []
        self._lock = threading.RLock()  # one task at a time per bot (scheduler + chat can overlap)

    def system_prompt(self, task: str) -> str:
        mem = self.crew.memory.search(task, [self.name, "shared"], limit=5)
        team = ""
        if "delegate" in self.tools:
            team = "\n## Your team\n" + "\n".join(f"- {b.name}: {b.role}" for b in self.crew.bots.values() if b.name != self.name)
        return "\n".join(filter(None, [
            f"You are {self.name}, part of an AI team. Role: {self.role}",
            self.soul,
            "## How you work\n- Use tools for facts and actions; never invent results.\n"
            "- Every tool call passes a policy gateway. If a call is denied or not approved, don't retry it another way - "
            "explain what you'd need and continue with what you can do.\n"
            "- Save durable facts with memory_save. Check your skills before starting complex work.\n"
            "- Be concise. Report what you did, what you found, and anything that needs a human.",
            team,
            f"## Your skills (use_skill to load one)\n{self.skills.index()}",
            ("## Relevant memories\n" + "\n".join(f"- {m['text']}" for m in mem)) if mem else "",
        ]))

    def _exec(self, name: str, args: dict[str, Any]) -> str:
        tool = self.tools.get(name)
        if not tool:
            return f"ERROR: unknown tool {name!r}"
        d = self.crew.policy.decide(self.name, name, args)
        approved_by = None
        if d.decision == ASK:
            ok = self.crew.approve(self.name, name, args, d.reason or d.rule)
            approved_by = "human" if ok else None
            if not ok:
                self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision="ask", outcome="rejected", rule=d.rule)
                return "NOT APPROVED: a human declined this action. Don't retry it; tell the user what you wanted to do."
        elif d.decision == DENY:
            self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision="deny", outcome="blocked", rule=d.rule)
            return f"DENIED by policy ({d.rule}){': ' + d.reason if d.reason else ''}. Don't retry; work around it or report it."
        t0 = time.time()
        try:
            result, err = render(tool.fn(self, **args)), None
        except TypeError as e:
            result, err = f"ERROR: bad arguments: {e}", str(e)
        except Exception as e:  # noqa: BLE001 - tool failures go back to the model
            result, err = f"ERROR: {type(e).__name__}: {e}", str(e)
        self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision=d.decision if d.decision == ALLOW else "ask",
                               approved_by=approved_by, outcome="error" if err else "ok", ms=round((time.time() - t0) * 1000),
                               result_preview=result[:200], rule=d.rule)
        return result

    def run(self, task: str, session: str | None = None, depth: int = 0, history: list[dict] | None = None) -> str:
        with self._lock:
            return self._run(task, session, depth, history)

    def _run(self, task: str, session: str | None, depth: int, history: list[dict] | None) -> str:
        self.session, self.depth, self.used_skills = session or uuid.uuid4().hex[:12], depth, []
        messages = [{"role": "system", "content": self.system_prompt(task)}, *(history or []), {"role": "user", "content": task}]
        schemas = [t.schema() for t in self.tools.values()]
        self.crew.memory.log_turn(self.session, self.name, "user", task)
        tool_calls = 0
        final = ""
        for _ in range(self.max_steps):
            reply = self.llm.chat(messages, schemas)
            messages.append(reply.as_message())
            if not reply.tool_calls:
                final = reply.content
                break
            for tc in reply.tool_calls:
                tool_calls += 1
                out = self._exec(tc.name, tc.arguments)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})
        else:
            final = "I stopped after reaching my step limit. " + (messages[-1].get("content") or "")
        self.crew.memory.log_turn(self.session, self.name, "assistant", final)

        if self.self_improve and tool_calls >= self.reflect_after and "create_skill" in self.tools and not self.used_skills:
            self._reflect(messages)
        return final

    def _reflect(self, messages: list[dict]) -> None:
        """Self-improvement: offer to turn what just worked into a skill (still policy-gated)."""
        tools = [self.tools["create_skill"].schema()]
        reply = self.llm.chat([*messages, {"role": "user", "content": REFLECT_PROMPT}], tools)
        for tc in reply.tool_calls:
            if tc.name == "create_skill":
                self._exec("create_skill", tc.arguments)

    def __repr__(self) -> str:
        return f"Bot({self.name}, tools={list(self.tools)})"


def dumps(o: Any) -> str:
    return json.dumps(o, default=str)
