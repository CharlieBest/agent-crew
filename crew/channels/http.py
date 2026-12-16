"""HTTP channel: web UI, JSON API, live event stream, AG-UI endpoint and (optionally) Slack webhooks.

Bind to localhost or put it behind your reverse proxy / SSO. Every route except /health, the UI shell and the
Slack webhooks (which are signature-verified instead) needs the bearer token."""

from __future__ import annotations

import hmac
import json
import queue
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from .agui import run_stream

UI = Path(__file__).with_name("ui.html")


class MessageIn(BaseModel):
    text: str
    session: str | None = None
    bot: str | None = None


class Decision(BaseModel):
    approved: bool


def build_app(crew, token: str | None = None, slack=None) -> FastAPI:
    app = FastAPI(title="agent-crew", version="0.2.0")
    outbox: queue.Queue[str] = queue.Queue(maxsize=1000)
    crew.channels["http"] = lambda text: outbox.put_nowait(text) if not outbox.full() else None

    def auth(authorization: str | None = Header(default=None)) -> None:
        if token and not hmac.compare_digest((authorization or "").removeprefix("Bearer "), token):
            raise HTTPException(401, "invalid token")

    A = [Depends(auth)]

    @app.get("/", response_class=HTMLResponse)
    def ui() -> str:
        return UI.read_text()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "bots": list(crew.bots), "mcp": list(crew.mcp), "jobs": [j["name"] for j in crew.scheduler.jobs],
                "auth": bool(token)}

    @app.get("/bots", dependencies=A)
    def bots() -> list[dict]:
        return [{**b.info(), "chief": n == crew.chief_name} for n, b in crew.bots.items()]

    @app.post("/message", dependencies=A)
    def message(m: MessageIn) -> dict[str, Any]:
        if m.bot and m.bot not in crew.bots:
            raise HTTPException(404, f"no bot {m.bot}")
        bot = crew.bots[m.bot or crew.chief_name]
        reply = bot.run(m.text, session=m.session)
        return {"reply": reply, "session": bot.session}

    @app.get("/events", dependencies=A)
    def events(since: int = 0) -> StreamingResponse:
        """Live event stream (SSE). Replays recent events after `since`, then follows."""
        def gen():
            q = crew.events.stream()
            try:
                for ev in crew.events.since(since):
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                while True:
                    try:
                        ev = q.get(timeout=15)
                        yield f"data: {json.dumps(ev, default=str)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                crew.events.unstream(q)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    @app.post("/agui", dependencies=A)
    async def agui(req: Request) -> StreamingResponse:
        body = await req.json()
        return StreamingResponse(run_stream(crew, body), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    @app.get("/approvals", dependencies=A)
    def approvals() -> list[dict]:
        return crew.approvals.list()

    @app.post("/approvals/{rid}", dependencies=A)
    def decide(rid: str, d: Decision) -> dict[str, Any]:
        if not crew.approvals.resolve(rid, d.approved):
            raise HTTPException(404, "no such pending approval")
        return {"ok": True}

    @app.get("/outbox", dependencies=A)
    def drain() -> list[str]:
        out = []
        while not outbox.empty():
            out.append(outbox.get_nowait())
        return out

    @app.get("/audit", dependencies=A)
    def audit(n: int = 50) -> dict[str, Any]:
        ok, detail = crew.audit.verify()
        return {"chain_ok": ok, "detail": detail, "entries": crew.audit.tail(min(n, 500))}

    @app.get("/memory", dependencies=A)
    def memory(q: str = "", bot: str = "shared") -> list[dict]:
        scopes = [bot, "shared"]
        return crew.memory.search(q, scopes, limit=50) if q else crew.memory.all(scopes)

    @app.delete("/memory/{fact_id}", dependencies=A)
    def forget(fact_id: int) -> dict[str, Any]:
        if not crew.memory.forget(fact_id):
            raise HTTPException(404, "no such fact")
        crew.audit.record(event="memory_forget", fact=fact_id, by="human")
        return {"ok": True}

    @app.get("/skills", dependencies=A)
    def skills() -> list[dict]:
        st, out, seen = crew.curator.stats(), [], set()
        for b in crew.bots.values():
            for s in b.skills.skills.values():
                if (s.name, str(s.path)) in seen:
                    continue
                seen.add((s.name, str(s.path)))
                out.append({"name": s.name, "description": s.description, "author": s.author or "human",
                            "bot_written": crew.data_dir.resolve() in s.path.resolve().parents, **st.get(s.name, {"uses": 0, "last_used": None})})
        return out

    @app.get("/schedule", dependencies=A)
    def schedule() -> list[dict]:
        return [{**j, "next_run": str(j["next_run"])} for j in crew.scheduler.jobs]

    @app.get("/usage", dependencies=A)
    def usage(days: int = 7) -> dict[str, Any]:
        return {"today": {n: crew.budget.used(n) for n in crew.bots}, "crew_today": crew.budget.used(),
                "crew_limit": crew.budget.crew_limit, "history": crew.budget.report(days)}

    @app.get("/snapshots", dependencies=A)
    def snapshots() -> list[dict]:
        return crew.snapshots.list()

    @app.post("/snapshots/{sid}/restore", dependencies=A)
    def restore(sid: str) -> dict[str, Any]:
        try:
            msg = crew.snapshots.restore(sid)
        except (FileNotFoundError, ValueError, PermissionError) as e:
            raise HTTPException(404, str(e)) from e
        crew.audit.record(event="snapshot_restore", snapshot=sid, by="human")
        return {"ok": True, "message": msg}

    if slack is not None:
        @app.post("/slack/events")
        async def slack_events(req: Request):
            body = await req.body()
            if not slack.verify({k.lower(): v for k, v in req.headers.items()}, body):
                raise HTTPException(401, "bad slack signature")
            return JSONResponse(slack.handle_event(json.loads(body)))

        @app.post("/slack/interactions")
        async def slack_interactions(req: Request):
            body = await req.body()
            if not slack.verify({k.lower(): v for k, v in req.headers.items()}, body):
                raise HTTPException(401, "bad slack signature")
            payload = json.loads(parse_qs(body.decode()).get("payload", ["{}"])[0])
            return JSONResponse(slack.handle_interaction(payload))

    return app
