"""AG-UI endpoint: stream a crew run as AG-UI protocol events (Server-Sent Events).

AG-UI (github.com/ag-ui-protocol/ag-ui) is the open agent<->UI protocol used by CopilotKit and OpenBot, so any
AG-UI front-end can drive this crew: text streams as TEXT_MESSAGE_*, every tool call (including the policy outcome)
as TOOL_CALL_*, each delegated specialist as a STEP_STARTED/STEP_FINISHED pair, and approval requests as CUSTOM
events that the UI can answer via POST /approvals/{id}."""

from __future__ import annotations

import json
import queue
import threading
import uuid
from collections.abc import Iterator
from typing import Any


def sse(ev: dict[str, Any]) -> str:
    return f"data: {json.dumps(ev, default=str)}\n\n"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # [{type: text, text}] style
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def translate(ev: dict[str, Any]) -> list[dict[str, Any]]:
    t, depth = ev["type"], ev.get("depth", 0)
    if t == "run_started" and depth > 0:
        return [{"type": "STEP_STARTED", "stepName": ev["bot"]}]
    if t == "run_finished" and depth > 0:
        return [{"type": "STEP_FINISHED", "stepName": ev["bot"]}]
    if t == "llm_reply" and depth == 0 and ev.get("text"):
        mid = uuid.uuid4().hex
        return [{"type": "TEXT_MESSAGE_START", "messageId": mid, "role": "assistant"},
                {"type": "TEXT_MESSAGE_CONTENT", "messageId": mid, "delta": ev["text"]},
                {"type": "TEXT_MESSAGE_END", "messageId": mid}]
    if t == "tool_started":
        cid = ev.get("call_id") or uuid.uuid4().hex[:8]
        return [{"type": "TOOL_CALL_START", "toolCallId": cid, "toolCallName": ev["tool"]},
                {"type": "TOOL_CALL_ARGS", "toolCallId": cid, "delta": json.dumps(ev.get("args") or {}, default=str)},
                {"type": "TOOL_CALL_END", "toolCallId": cid}]
    if t == "tool_finished":
        return [{"type": "TOOL_CALL_RESULT", "messageId": uuid.uuid4().hex, "toolCallId": ev.get("call_id") or "",
                 "content": ev.get("result", ""), "role": "tool"}]
    if t in ("approval_requested", "approval_resolved"):
        return [{"type": "CUSTOM", "name": t, "value": {k: v for k, v in ev.items() if k not in ("seq", "ts", "type")}}]
    return []


def run_stream(crew, body: dict[str, Any]) -> Iterator[str]:
    thread_id = body.get("threadId") or uuid.uuid4().hex[:12]
    run_id = body.get("runId") or uuid.uuid4().hex[:12]
    msgs = [m for m in body.get("messages") or [] if m.get("role") in ("user", "assistant")]
    if not msgs or msgs[-1]["role"] != "user":
        yield sse({"type": "RUN_ERROR", "message": "the last message must be from the user"})
        return
    history = [{"role": m["role"], "content": _text(m.get("content"))} for m in msgs[:-1]][-20:]
    task = _text(msgs[-1].get("content"))

    q = crew.events.stream()
    out: dict[str, Any] = {}

    def work():
        try:
            out["result"] = crew.chief.run(task, session=thread_id, history=history)
        except Exception as e:  # noqa: BLE001
            out["error"] = f"{type(e).__name__}: {e}"

    yield sse({"type": "RUN_STARTED", "threadId": thread_id, "runId": run_id})
    th = threading.Thread(target=work, daemon=True)
    th.start()
    try:
        while th.is_alive() or not q.empty():
            try:
                ev = q.get(timeout=0.25)
            except queue.Empty:
                continue
            if ev.get("session") != thread_id:
                continue
            for a in translate(ev):
                yield sse(a)
    finally:
        crew.events.unstream(q)
    if "error" in out:
        yield sse({"type": "RUN_ERROR", "message": out["error"]})
    else:
        yield sse({"type": "RUN_FINISHED", "threadId": thread_id, "runId": run_id, "result": out.get("result")})
