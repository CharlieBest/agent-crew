"""HTTP channel: chat, approvals and audit over a small JSON API (bind to localhost or put behind auth)."""

from __future__ import annotations

import hmac
import queue
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel


class MessageIn(BaseModel):
    text: str
    session: str | None = None
    bot: str | None = None


class Decision(BaseModel):
    approved: bool


def build_app(crew, token: str | None = None) -> FastAPI:
    app = FastAPI(title="agent-crew")
    outbox: queue.Queue[str] = queue.Queue(maxsize=1000)
    crew.channels["http"] = lambda text: outbox.put_nowait(text) if not outbox.full() else None

    def auth(authorization: str | None = Header(default=None)) -> None:
        if token and not hmac.compare_digest((authorization or "").removeprefix("Bearer "), token):
            raise HTTPException(401, "invalid token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "bots": list(crew.bots), "mcp": list(crew.mcp), "jobs": [j["name"] for j in crew.scheduler.jobs]}

    @app.post("/message", dependencies=[Depends(auth)])
    def message(m: MessageIn) -> dict[str, Any]:
        if m.bot and m.bot not in crew.bots:
            raise HTTPException(404, f"no bot {m.bot}")
        return {"reply": crew.handle(m.text, session=m.session, bot=m.bot)}

    @app.get("/approvals", dependencies=[Depends(auth)])
    def approvals() -> list[dict]:
        return crew.approvals.list()

    @app.post("/approvals/{rid}", dependencies=[Depends(auth)])
    def decide(rid: str, d: Decision) -> dict[str, Any]:
        if not crew.approvals.resolve(rid, d.approved):
            raise HTTPException(404, "no such pending approval")
        return {"ok": True}

    @app.get("/outbox", dependencies=[Depends(auth)])
    def drain() -> list[str]:
        out = []
        while not outbox.empty():
            out.append(outbox.get_nowait())
        return out

    @app.get("/audit", dependencies=[Depends(auth)])
    def audit(n: int = 50) -> dict[str, Any]:
        ok, detail = crew.audit.verify()
        return {"chain_ok": ok, "detail": detail, "entries": crew.audit.tail(min(n, 500))}

    @app.get("/memory", dependencies=[Depends(auth)])
    def memory(q: str = "", bot: str = "shared") -> list[dict]:
        scopes = [bot, "shared"]
        return crew.memory.search(q, scopes) if q else crew.memory.all(scopes)

    return app
