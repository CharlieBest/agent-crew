"""A bot: persona + tools + skills + memory, running a tool-calling loop through the policy gateway.

Every step is published on the crew's event bus (run_started, llm_reply, tool_started, tool_finished,
run_finished), which drives the web UI, the AG-UI stream, hooks and trajectory recording."""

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
        self.busy = False
        self._lock = threading.RLock()  # one task at a time per bot (scheduler + chat can overlap)

    def system_prompt(self, task: str) -> str:
        mem = self.crew.memory.search(task, [self.name, "shared"], limit=5)
        team = ""
        if "delegate" in self.tools or "delegate_parallel" in self.tools:
            team = "\n## Your team\n" + "\n".join(f"- {b.name}: {b.role}" for b in self.crew.bots.values() if b.name != self.name)
            if "delegate_parallel" in self.tools:
                team += "\nUse delegate_parallel when sub-tasks don't depend on each other - they run at the same time."
        return "\n".join(filter(None, [
            f"You are {self.name}, part of an AI team. Role: {self.role}",
            self.soul,
            "## How you work\n- Use tools for facts and actions; never invent results.\n"
            "- Every tool call passes a policy gateway. If a call is denied or not approved, don't retry it another way - "
            "explain what you'd need and continue with what you can do.\n"
            "- Save durable facts with memory_save. Check your skills before starting complex work.\n"
            "- Be concise. Report what you did, what you found, and anything that needs a human.",
            self.crew.context_text,
            team,
            f"## Your skills (use_skill to load one)\n{self.skills.index()}",
            ("## Relevant memories\n" + "\n".join(f"- {m['text']}" for m in mem)) if mem else "",
        ]))

    def _emit(self, type: str, **data: Any) -> None:
        self.crew.events.emit(type, bot=self.name, session=self.session, depth=self.depth, **data)

    def _exec(self, name: str, args: dict[str, Any], call_id: str = "") -> str:
        tool = self.tools.get(name)
        self._emit("tool_started", tool=name, args=args, call_id=call_id)
        if not tool:
            return self._done(name, call_id, f"ERROR: unknown tool {name!r}", "error")
        d = self.crew.policy.decide(self.name, name, args)
        approved_by = None
        if d.decision == ASK:
            ok = self.crew.approve(self.name, name, args, d.reason or d.rule)
            approved_by = "human" if ok else None
            if not ok:
                self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision="ask", outcome="rejected", rule=d.rule)
                return self._done(name, call_id, "NOT APPROVED: a human declined this action. Don't retry it; tell the user what you wanted to do.", "rejected")
        elif d.decision == DENY:
            self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision="deny", outcome="blocked", rule=d.rule)
            return self._done(name, call_id, f"DENIED by policy ({d.rule}){': ' + d.reason if d.reason else ''}. Don't retry; work around it or report it.", "blocked")
        for hook in self.crew.hooks["pre_tool"]:  # plugins can veto or rewrite arguments
            verdict = hook(self, name, args)
            if isinstance(verdict, str):
                self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision=d.decision, outcome="blocked_by_hook", reason=verdict)
                return self._done(name, call_id, f"BLOCKED by hook: {verdict}", "blocked")
            if isinstance(verdict, dict):
                args = verdict
        t0 = time.time()
        try:
            result, err = render(tool.fn(self, **args)), None
        except TypeError as e:
            result, err = f"ERROR: bad arguments: {e}", str(e)
        except Exception as e:  # noqa: BLE001 - tool failures go back to the model
            result, err = f"ERROR: {type(e).__name__}: {e}", str(e)
        for hook in self.crew.hooks["post_tool"]:  # e.g. redact secrets from results before the model sees them
            replaced = hook(self, name, args, result)
            if isinstance(replaced, str):
                result = replaced
        self.crew.audit.record(bot=self.name, session=self.session, tool=name, args=args, decision=d.decision if d.decision == ALLOW else "ask",
                               approved_by=approved_by, outcome="error" if err else "ok", ms=round((time.time() - t0) * 1000),
                               result_preview=result[:200], rule=d.rule)
        return self._done(name, call_id, result, "error" if err else "ok")

    def _done(self, name: str, call_id: str, result: str, outcome: str) -> str:
        self._emit("tool_finished", tool=name, call_id=call_id, outcome=outcome, result=result[:2000])
        return result

    def run(self, task: str, session: str | None = None, depth: int = 0, history: list[dict] | None = None) -> str:
        with self._lock:
            prev = (self.session, self.depth, self.used_skills)
            self.busy = True
            try:
                return self._run(task, session, depth, history)
            finally:
                self.busy = False
                if depth:  # restore caller-visible state for nested runs
                    self.session, self.depth, self.used_skills = prev

    def _run(self, task: str, session: str | None, depth: int, history: list[dict] | None) -> str:
        self.session, self.depth, self.used_skills = session or uuid.uuid4().hex[:12], depth, []
        messages = [{"role": "system", "content": self.system_prompt(task)}, *(history or []), {"role": "user", "content": task}]
        schemas = [t.schema() for t in self.tools.values()]
        self.crew.memory.log_turn(self.session, self.name, "user", task)
        self._emit("run_started", task=task)
        tool_calls, final, status = 0, "", "ok"
        for _ in range(self.max_steps):
            over = self.crew.budget.check(self.name)
            if over:
                final, status = f"I stopped: {over}. A human can raise the limit in crew.yaml (budgets).", "budget"
                break
            reply = self.llm.chat(messages, schemas)
            self.crew.budget.add(self.name, reply.usage)
            messages.append(reply.as_message())
            self._emit("llm_reply", text=reply.content, tool_calls=[{"id": t.id, "name": t.name, "args": t.arguments} for t in reply.tool_calls],
                       usage=reply.usage)
            if not reply.tool_calls:
                final = reply.content
                break
            for tc in reply.tool_calls:
                tool_calls += 1
                out = self._exec(tc.name, tc.arguments, tc.id)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})
        else:
            final, status = "I stopped after reaching my step limit. " + (messages[-1].get("content") or ""), "step_limit"
        self.crew.memory.log_turn(self.session, self.name, "assistant", final)
        self._emit("run_finished", result=final, status=status, tool_calls=tool_calls)
        self.crew.record_trajectory(self, messages, schemas, status)

        if status == "ok" and self.self_improve and tool_calls >= self.reflect_after and "create_skill" in self.tools and not self.used_skills:
            self._reflect(messages)
        return final

    def _reflect(self, messages: list[dict]) -> None:
        """Self-improvement: offer to turn what just worked into a skill (still policy-gated)."""
        tools = [self.tools["create_skill"].schema()]
        reply = self.llm.chat([*messages, {"role": "user", "content": REFLECT_PROMPT}], tools)
        self.crew.budget.add(self.name, reply.usage)
        for tc in reply.tool_calls:
            if tc.name == "create_skill":
                self._exec("create_skill", tc.arguments, tc.id)

    def info(self) -> dict[str, Any]:
        return {"name": self.name, "role": self.role, "model": getattr(self.llm, "name", "?"), "tools": sorted(self.tools),
                "skills": sorted(self.skills.skills), "busy": self.busy, "tokens_today": self.crew.budget.used(self.name),
                "budget": self.crew.budget.limits.get(self.name)}

    def __repr__(self) -> str:
        return f"Bot({self.name}, tools={list(self.tools)})"


def dumps(o: Any) -> str:
    return json.dumps(o, default=str)
