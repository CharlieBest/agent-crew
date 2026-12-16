"""HTTP channel: web UI, JSON API, live event stream, AG-UI endpoint, computer live view/takeover, Slack webhooks.

Who's calling, checked in this order:
1. auth.trusted_header (e.g. X-Forwarded-User from oauth2-proxy), only from auth.trusted_proxies, and the user must exist
2. Authorization: Bearer <user token> (`crew users add`), or the bootstrap admin token (channels.http.token_env)
3. Nothing configured at all: local dev mode. The process is bound to localhost and you are admin.

Then roles and per-bot access decide (see crew/auth.py). Every human action is audited with the user's name."""

from __future__ import annotations

import hmac
import ipaddress
import json
import queue
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from ..auth import Principal, in_networks
from .agui import run_stream

UI = Path(__file__).with_name("ui.html")


class MessageIn(BaseModel):
    text: str
    session: str | None = None
    bot: str | None = None


class Decision(BaseModel):
    approved: bool


class UserIn(BaseModel):
    name: str
    role: str = "operator"
    bots: list[str] = ["*"]
    can_approve: bool = True


class UserPatch(BaseModel):
    role: str | None = None
    bots: list[str] | None = None
    can_approve: bool | None = None
    disabled: bool | None = None


class Control(BaseModel):
    take: bool


class XY(BaseModel):
    x: float
    y: float


class Text(BaseModel):
    text: str


class Key(BaseModel):
    key: str


class Scroll(BaseModel):
    dy: float


def can_see(crew, p: Principal, ev: dict) -> bool:
    """Event visibility: admins see everything, others see their own conversations, plus approval requests they can decide."""
    if p.admin:
        return True
    if crew.users.owner(ev.get("session")) == p.name:
        return True
    return bool(ev.get("type", "").startswith("approval") and p.can_approve and ev.get("bot") and crew.access.can_use(p, ev["bot"]))


def build_app(crew, token: str | None = None, slack=None) -> FastAPI:
    app = FastAPI(title="agent-crew", version="0.3.0")
    outbox: queue.Queue[str] = queue.Queue(maxsize=1000)
    crew.channels["http"] = lambda text: outbox.put_nowait(text) if not outbox.full() else None
    acfg = crew.auth_cfg
    header, proxies = acfg.get("trusted_header"), acfg.get("trusted_proxies") or []
    if header and not proxies:
        raise ValueError("auth.trusted_header needs auth.trusted_proxies - otherwise anyone can claim to be anyone")
    for cidr in proxies:
        ipaddress.ip_network(cidr, strict=False)  # fail at startup on a typo, not on the first request

    def principal(request: Request) -> Principal:
        if header and request.client and in_networks(request.client.host, proxies) and request.headers.get(header):
            p = crew.users.by_name(request.headers[header])
            if not p:
                raise HTTPException(403, f"{request.headers[header]} isn't a crew user (crew users add ...)")
            return p
        bearer = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        if bearer:
            if token and hmac.compare_digest(bearer, token):
                return Principal("admin", "admin", ["*"], True)
            p = crew.users.by_token(bearer)
            if p:
                return p
            raise HTTPException(401, "invalid token")
        if not token and not header and crew.users.count() == 0:
            return Principal("local", "admin", ["*"], True)  # dev mode, localhost only (enforced by `crew serve`)
        raise HTTPException(401, "sign in: Authorization: Bearer <token>")

    def need(role: str):
        def dep(p: Principal = Depends(principal)) -> Principal:
            if not p.at_least(role):
                raise HTTPException(403, f"needs {role} (you are {p.role})")
            return p
        return dep

    viewer, operator, admin = need("viewer"), need("operator"), need("admin")

    def bot_or_403(p: Principal, bot: str) -> None:
        if not crew.access.can_use(p, bot):
            raise HTTPException(403 if bot in crew.bots else 404, f"no access to {bot}")

    def visible(p: Principal, ev: dict) -> bool:
        return can_see(crew, p, ev)

    # --- shell & identity
    @app.get("/", response_class=HTMLResponse)
    def ui() -> str:
        return UI.read_text()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": "0.3.0"}

    @app.get("/me")
    def me(p: Principal = Depends(principal)) -> dict:
        return {**p.public(), "four_eyes": crew.access.four_eyes}

    # --- bots & chat
    @app.get("/bots")
    def bots(p: Principal = Depends(viewer)) -> list[dict]:
        return [{**b.info(), "chief": n == crew.chief_name, "computer": n in crew.computer_bots,
                 "visibility": (crew.access.bots_cfg.get(n) or {}).get("visibility", "public")}
                for n, b in crew.bots.items() if crew.access.can_use(p, n)]

    @app.post("/message")
    def message(m: MessageIn, p: Principal = Depends(operator)) -> dict[str, Any]:
        name = m.bot or crew.chief_name
        bot_or_403(p, name)
        session = m.session or uuid.uuid4().hex[:12]
        if not crew.users.claim(session, p.name, name) and not p.admin:
            raise HTTPException(403, "that conversation belongs to someone else")
        reply = crew.bots[name].run(m.text, session=session)
        crew.audit.record(event="user_message", user=p.name, bot=name, session=session)
        return {"reply": reply, "session": session}

    @app.get("/events")
    def events(since: int = 0, p: Principal = Depends(viewer)) -> StreamingResponse:
        """Live event stream (SSE), filtered to what this user may see."""
        def gen():
            q = crew.events.stream()
            try:
                for ev in crew.events.since(since):
                    if visible(p, ev):
                        yield f"data: {json.dumps(ev, default=str)}\n\n"
                while True:
                    try:
                        ev = q.get(timeout=15)
                        if visible(p, ev):
                            yield f"data: {json.dumps(ev, default=str)}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                crew.events.unstream(q)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    @app.post("/agui")
    async def agui(req: Request, p: Principal = Depends(operator)) -> StreamingResponse:
        body = await req.json()
        bot_or_403(p, crew.chief_name)
        body["threadId"] = body.get("threadId") or uuid.uuid4().hex[:12]
        if not crew.users.claim(body["threadId"], p.name, crew.chief_name) and not p.admin:
            raise HTTPException(403, "that thread belongs to someone else")
        return StreamingResponse(run_stream(crew, body), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    # --- approvals
    @app.get("/approvals")
    def approvals(p: Principal = Depends(viewer)) -> list[dict]:
        return [{**a, "can_decide": crew.access.can_approve(p, a)[0] and not crew.access.four_eyes_block(p, a, True)}
                for a in crew.approvals.list() if p.admin or (crew.access.can_use(p, a["bot"]) and (p.can_approve or a.get("requested_by") == p.name))]

    @app.post("/approvals/{rid}")
    def decide(rid: str, d: Decision, p: Principal = Depends(operator)) -> dict[str, Any]:
        item = crew.approvals.get(rid)
        if not item:
            raise HTTPException(404, "no such pending approval")
        ok, why = crew.access.can_approve(p, item)
        if not ok:
            raise HTTPException(403, why)
        if blocked := crew.access.four_eyes_block(p, item, d.approved):
            raise HTTPException(403, blocked)
        crew.approvals.resolve(rid, d.approved, by=p.name)
        return {"ok": True}

    # --- memory, skills, jobs, usage, undo, audit
    @app.get("/memory")
    def memory(q: str = "", bot: str = "", p: Principal = Depends(viewer)) -> list[dict]:
        if bot:
            bot_or_403(p, bot)
        scopes = [bot, "shared"] if bot else ["shared", *[n for n in crew.bots if crew.access.can_use(p, n)]]
        return crew.memory.search(q, scopes, limit=50) if q else crew.memory.all(scopes)

    @app.delete("/memory/{fact_id}")
    def forget(fact_id: int, p: Principal = Depends(operator)) -> dict[str, Any]:
        row = crew.memory.db.execute("SELECT scope FROM facts WHERE id=?", (fact_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such fact")
        if row[0] != "shared":
            bot_or_403(p, row[0])
        crew.memory.forget(fact_id)
        crew.audit.record(event="memory_forget", fact=fact_id, user=p.name)
        return {"ok": True}

    @app.get("/skills")
    def skills(p: Principal = Depends(viewer)) -> list[dict]:
        st, out, seen = crew.curator.stats(), [], set()
        for n, b in crew.bots.items():
            if not crew.access.can_use(p, n):
                continue
            for s in b.skills.skills.values():
                if (s.name, str(s.path)) in seen:
                    continue
                seen.add((s.name, str(s.path)))
                out.append({"name": s.name, "description": s.description, "author": s.author or "human",
                            "bot_written": crew.data_dir.resolve() in s.path.resolve().parents, **st.get(s.name, {"uses": 0, "last_used": None})})
        return out

    @app.get("/schedule")
    def schedule(p: Principal = Depends(viewer)) -> list[dict]:
        return [{**j, "next_run": str(j["next_run"])} for j in crew.scheduler.jobs if crew.access.can_use(p, j.get("bot") or crew.chief_name)]

    @app.get("/usage")
    def usage(days: int = 7, p: Principal = Depends(viewer)) -> dict[str, Any]:
        mine = [n for n in crew.bots if crew.access.can_use(p, n)]
        return {"today": {n: crew.budget.used(n) for n in mine}, "crew_today": crew.budget.used(), "crew_limit": crew.budget.crew_limit,
                "history": [r for r in crew.budget.report(days) if r["bot"] in mine]}

    @app.get("/snapshots")
    def snapshots(p: Principal = Depends(operator)) -> list[dict]:
        return [s for s in crew.snapshots.list() if s["bot"] not in crew.bots or crew.access.can_use(p, s["bot"])]

    @app.post("/snapshots/{sid}/restore")
    def restore(sid: str, p: Principal = Depends(operator)) -> dict[str, Any]:
        snap = next((s for s in crew.snapshots.list(500) if s["id"] == sid), None)
        if not snap:
            raise HTTPException(404, "no such snapshot")
        if snap["bot"] in crew.bots:
            bot_or_403(p, snap["bot"])
        try:
            msg = crew.snapshots.restore(sid)
        except (FileNotFoundError, ValueError, PermissionError) as e:
            raise HTTPException(404, str(e)) from e
        crew.audit.record(event="snapshot_restore", snapshot=sid, user=p.name)
        return {"ok": True, "message": msg}

    @app.get("/audit")
    def audit(n: int = 50, p: Principal = Depends(admin)) -> dict[str, Any]:
        ok, detail = crew.audit.verify()
        return {"chain_ok": ok, "detail": detail, "head": crew.audit.head(), "entries": crew.audit.tail(min(n, 500))}

    @app.get("/outbox")
    def drain(p: Principal = Depends(admin)) -> list[str]:
        out = []
        while not outbox.empty():
            out.append(outbox.get_nowait())
        return out

    # --- users (admin)
    @app.get("/users")
    def users(p: Principal = Depends(admin)) -> list[dict]:
        return crew.users.list()

    @app.post("/users")
    def add_user(u: UserIn, p: Principal = Depends(admin)) -> dict:
        try:
            tok = crew.users.add(u.name, u.role, u.bots, u.can_approve)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        crew.audit.record(event="user_added", user=u.name, role=u.role, bots=u.bots, by=p.name)
        return {"name": u.name, "token": tok, "note": "shown once - store it now"}

    @app.patch("/users/{name}")
    def patch_user(name: str, u: UserPatch, p: Principal = Depends(admin)) -> dict:
        try:
            crew.users.update(name, u.role, u.bots, u.can_approve, u.disabled)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        crew.audit.record(event="user_updated", user=name, changes=u.model_dump(exclude_none=True), by=p.name)
        return {"ok": True}

    @app.delete("/users/{name}")
    def del_user(name: str, p: Principal = Depends(admin)) -> dict:
        if not crew.users.remove(name):
            raise HTTPException(404, "no such user")
        crew.audit.record(event="user_removed", user=name, by=p.name)
        return {"ok": True}

    # --- per-agent computers: live view and human takeover
    def computer_or_403(p: Principal, bot: str) -> None:
        bot_or_403(p, bot)
        if bot not in crew.computer_bots:
            raise HTTPException(404, f"{bot} has no computer")

    @app.get("/computers")
    def computers(p: Principal = Depends(viewer)) -> list[dict]:
        return [{"bot": b, "backend": crew.computers.backend, "started": b in crew.computers.clients, "controlled_by": crew.computers.control.get(b)}
                for b in sorted(crew.computer_bots) if crew.access.can_use(p, b)]

    @app.get("/computers/{bot}/screen")
    def screen(bot: str, quality: int = 55, p: Principal = Depends(operator)) -> Response:
        computer_or_403(p, bot)
        if bot not in crew.computers.clients:
            raise HTTPException(409, "computer not started yet (it starts on the bot's first browser action)")
        try:
            img = crew.computers.get(bot).screenshot(quality)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, str(e)) from e
        return Response(img, media_type="image/jpeg", headers={"cache-control": "no-store"})

    @app.post("/computers/{bot}/control")
    def control(bot: str, c: Control, p: Principal = Depends(operator)) -> dict:
        computer_or_403(p, bot)
        holder = crew.computers.control.get(bot)
        if c.take:
            if holder and holder != p.name and not p.admin:
                raise HTTPException(409, f"{holder} already has control")
            crew.computers.get(bot)  # start it if needed, so the human has something to drive
            crew.computers.control[bot] = p.name
        else:
            if holder and holder != p.name and not p.admin:
                raise HTTPException(403, f"only {holder} (or an admin) can hand back control")
            crew.computers.control.pop(bot, None)
        crew.audit.record(event="computer_control", bot=bot, user=p.name, take=c.take)
        crew.events.emit("computer_control", bot=bot, user=p.name, take=c.take)
        return {"bot": bot, "controlled_by": crew.computers.control.get(bot)}

    def human(bot: str, p: Principal, path: str, body: dict) -> dict:
        computer_or_403(p, bot)
        if crew.computers.control.get(bot) != p.name:
            raise HTTPException(409, "take control first")
        crew.computers.get(bot).post(path, body)
        if path != "/human/type":  # don't log what humans type (it may be a password)
            crew.audit.record(event="computer_input", bot=bot, user=p.name, action=path.rsplit("/", 1)[1], detail=body)
        else:
            crew.audit.record(event="computer_input", bot=bot, user=p.name, action="type", chars=len(body["text"]))
        return {"ok": True}

    @app.post("/computers/{bot}/click")
    def h_click(bot: str, b: XY, p: Principal = Depends(operator)) -> dict:
        return human(bot, p, "/human/click", b.model_dump())

    @app.post("/computers/{bot}/type")
    def h_type(bot: str, b: Text, p: Principal = Depends(operator)) -> dict:
        return human(bot, p, "/human/type", b.model_dump())

    @app.post("/computers/{bot}/key")
    def h_key(bot: str, b: Key, p: Principal = Depends(operator)) -> dict:
        return human(bot, p, "/human/key", b.model_dump())

    @app.post("/computers/{bot}/scroll")
    def h_scroll(bot: str, b: Scroll, p: Principal = Depends(operator)) -> dict:
        return human(bot, p, "/human/scroll", b.model_dump())

    @app.post("/computers/{bot}/navigate")
    def h_nav(bot: str, b: Text, p: Principal = Depends(operator)) -> dict:
        computer_or_403(p, bot)
        if crew.computers.control.get(bot) != p.name:
            raise HTTPException(409, "take control first")
        crew.computers.get(bot).post("/browser/navigate", {"url": b.text})
        crew.audit.record(event="computer_input", bot=bot, user=p.name, action="navigate", url=b.text)
        return {"ok": True}

    # --- Slack (signature-verified instead of bearer auth)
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
