"""Slack channel (Events API + interactivity). Each Slack thread is one conversation; approvals are buttons.

Setup: create a Slack app, add bot scopes chat:write, app_mentions:read, im:history; subscribe to app_mention and
message.im; point Event Subscriptions at https://<host>/slack/events and Interactivity at /slack/interactions.
Every request is verified with the signing secret, and only allow-listed channels/users are served."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import httpx


class Slack:
    def __init__(self, crew, bot_token: str, signing_secret: str, allowed_channels: list[str], allowed_users: list[str] | None = None,
                 approvals_channel: str | None = None, post: Callable[[str, dict], dict] | None = None, background: bool = True,
                 respond: Callable[[str, dict], Any] | None = None):
        if not allowed_channels:
            raise ValueError("slack: allowed_channels is required - never run an agent that answers anyone")
        self.crew, self.token, self.secret = crew, bot_token, signing_secret.encode()
        self.channels, self.users = set(allowed_channels), set(allowed_users or [])
        self.approvals_channel = approvals_channel or allowed_channels[0]
        self.post = post or self._api
        self.background = background
        self.respond = respond or (lambda url, body: httpx.post(url, json=body, timeout=10))
        self.seen: OrderedDict[str, None] = OrderedDict()  # Slack retries events; dedupe by event_id
        self.threads: dict[str, list[dict]] = {}
        crew.channels["slack"] = lambda text: self.post("chat.postMessage", {"channel": self.approvals_channel, "text": text})
        crew.approvals.notify.append(self._ask_approval)

    def _api(self, method: str, body: dict) -> dict:
        r = httpx.post(f"https://slack.com/api/{method}", json=body, headers={"authorization": f"Bearer {self.token}"}, timeout=20)
        return r.json()

    def verify(self, headers: dict[str, str], body: bytes, now: float | None = None) -> bool:
        ts, sig = headers.get("x-slack-request-timestamp", ""), headers.get("x-slack-signature", "")
        if not ts.isdigit() or abs((now or time.time()) - int(ts)) > 300:  # replay protection
            return False
        expected = "v0=" + hmac.new(self.secret, f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)

    def handle_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("type") == "url_verification":
            return {"challenge": payload.get("challenge")}
        eid = payload.get("event_id", "")
        if eid in self.seen:
            return {"ok": True, "duplicate": True}
        self.seen[eid] = None
        while len(self.seen) > 1000:
            self.seen.popitem(last=False)
        ev = payload.get("event") or {}
        if ev.get("type") not in ("app_mention", "message") or ev.get("bot_id") or ev.get("subtype"):
            return {"ok": True, "ignored": True}
        if ev.get("channel") not in self.channels or (self.users and ev.get("user") not in self.users):
            return {"ok": True, "ignored": True}
        text = re.sub(r"<@[A-Z0-9]+>\s*", "", ev.get("text") or "").strip()
        if not text:
            return {"ok": True, "ignored": True}
        thread = ev.get("thread_ts") or ev["ts"]
        who = f"slack:{ev.get('user')}"
        if not self.crew.users.claim(f"slack-{ev['channel']}-{thread}", who, self.crew.chief_name):
            pass  # thread started by someone else: still answer (Slack threads are shared), ownership stays with the starter
        (threading.Thread(target=self._answer, args=(ev["channel"], thread, text), daemon=True).start()
         if self.background else self._answer(ev["channel"], thread, text))
        return {"ok": True}

    def _answer(self, channel: str, thread: str, text: str) -> None:
        key = f"{channel}-{thread}"
        history = self.threads.setdefault(key, [])
        try:
            reply = self.crew.chief.run(text, session=f"slack-{key}", history=history[-10:])
        except Exception as e:  # noqa: BLE001
            reply = f"Error: {e}"
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
        self.post("chat.postMessage", {"channel": channel, "thread_ts": thread, "text": reply})

    def _ask_approval(self, item: dict) -> None:
        args = json.dumps(item["args"], default=str)[:1500]
        self.post("chat.postMessage", {
            "channel": self.approvals_channel, "text": f"Approval needed: {item['bot']} → {item['tool']}",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*{item['bot']}* wants to run `{item['tool']}`\n```{args}```\n_{item['reason']}_"}},
                {"type": "actions", "elements": [
                    {"type": "button", "style": "primary", "text": {"type": "plain_text", "text": "Approve"}, "action_id": "approve", "value": item["id"]},
                    {"type": "button", "style": "danger", "text": {"type": "plain_text", "text": "Deny"}, "action_id": "deny", "value": item["id"]},
                ]},
            ]})

    def handle_interaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        user = (payload.get("user") or {}).get("id")
        if self.users and user not in self.users:
            return {"text": "You're not allowed to approve crew actions."}
        for a in payload.get("actions") or []:
            if a.get("action_id") in ("approve", "deny"):
                approve, item = a["action_id"] == "approve", self.crew.approvals.get(a.get("value", ""))
                if item and approve and self.crew.access.four_eyes and item.get("requested_by") == f"slack:{user}":
                    return {"text": "Four-eyes rule: someone other than the person who asked has to approve this."}
                ok = self.crew.approvals.resolve(a.get("value", ""), approve, by=f"slack:{user}")
                verdict = ("✅ approved" if a["action_id"] == "approve" else "❌ denied") if ok else "⌛ expired"
                self.crew.audit.record(event="slack_approval", user=user, approval=a.get("value"), verdict=verdict)
                msg = {"replace_original": True, "text": f"{verdict} by <@{user}>"}
                if payload.get("response_url", "").startswith("https://hooks.slack.com/"):
                    self.respond(payload["response_url"], msg)  # updates the button message in place
                return msg
        return {"ok": True}
