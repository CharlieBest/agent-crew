"""Telegram channel (long polling, no webhook needed). Only chats in allowed_chat_ids are served.
Approvals arrive as messages with Approve / Deny buttons."""

from __future__ import annotations

import json
import threading
import time

import httpx


class Telegram:
    def __init__(self, crew, token: str, allowed_chat_ids: list[int]):
        if not allowed_chat_ids:
            raise ValueError("telegram: allowed_chat_ids is required - never run an agent that answers anyone")
        self.crew, self.api, self.allowed = crew, f"https://api.telegram.org/bot{token}", set(int(c) for c in allowed_chat_ids)
        self.offset = 0
        self.default_chat = next(iter(self.allowed))
        crew.channels["telegram"] = lambda text: self.send(self.default_chat, text)
        crew.approvals.notify.append(self._ask_approval)

    def _call(self, method: str, **params):
        r = httpx.post(f"{self.api}/{method}", json=params, timeout=40)
        r.raise_for_status()
        return r.json().get("result")

    def send(self, chat_id: int, text: str, buttons: list[list[dict]] | None = None) -> None:
        for i in range(0, max(len(text), 1), 4000):  # Telegram's message limit is 4096
            params = {"chat_id": chat_id, "text": text[i:i + 4000]}
            if buttons and i + 4000 >= len(text):
                params["reply_markup"] = {"inline_keyboard": buttons}
            self._call("sendMessage", **params)

    def _ask_approval(self, item: dict) -> None:
        args = json.dumps(item["args"])[:600]
        self.send(self.default_chat, f"⚠ {item['bot']} wants to run {item['tool']}\n{args}\n({item['reason']})",
                  [[{"text": "✅ Approve", "callback_data": f"ok:{item['id']}"}, {"text": "❌ Deny", "callback_data": f"no:{item['id']}"}]])

    def _handle(self, upd: dict) -> None:
        if cb := upd.get("callback_query"):
            chat = cb["message"]["chat"]["id"]
            if chat in self.allowed:
                verdict, rid = cb["data"].split(":", 1)
                done = self.crew.approvals.resolve(rid, verdict == "ok", by=f"telegram:{cb.get('from', {}).get('id', chat)}")
                self._call("answerCallbackQuery", callback_query_id=cb["id"], text=("approved" if verdict == "ok" else "denied") if done else "expired")
            return
        msg = upd.get("message") or {}
        chat, text = msg.get("chat", {}).get("id"), msg.get("text")
        if chat not in self.allowed or not text:
            return
        self.crew.users.claim(f"tg-{chat}", f"telegram:{msg.get('from', {}).get('id', chat)}", self.crew.chief_name)

        def work():
            try:
                self.send(chat, self.crew.handle(text, session=f"tg-{chat}"))
            except Exception as e:  # noqa: BLE001
                self.send(chat, f"Error: {e}")
        threading.Thread(target=work, daemon=True).start()  # don't block polling (approvals need it)

    def run_forever(self) -> None:
        while True:
            try:
                for upd in self._call("getUpdates", offset=self.offset, timeout=30) or []:
                    self.offset = upd["update_id"] + 1
                    self._handle(upd)
            except Exception:  # noqa: BLE001 - network blips: back off and retry
                time.sleep(5)
