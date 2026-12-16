"""Event bus: everything a crew does is published here. The web UI, AG-UI stream, hooks and trajectory
recorder all subscribe to it, so none of them need to know about each other."""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

Event = dict[str, Any]


class EventBus:
    def __init__(self, keep: int = 500):
        self.recent: deque[Event] = deque(maxlen=keep)
        self.subscribers: list[Callable[[Event], None]] = []
        self.queues: list[queue.Queue] = []
        self.lock = threading.Lock()
        self.seq = 0

    def emit(self, type: str, **data: Any) -> Event:
        with self.lock:
            self.seq += 1
            ev = {"seq": self.seq, "ts": time.time(), "type": type, **data}
            self.recent.append(ev)
            subs, qs = list(self.subscribers), list(self.queues)
        for fn in subs:
            try:
                fn(ev)
            except Exception:  # noqa: BLE001 - a broken subscriber must never break the crew
                pass
        for q in qs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass
        return ev

    def subscribe(self, fn: Callable[[Event], None]) -> None:
        with self.lock:
            self.subscribers.append(fn)

    def stream(self, maxsize: int = 1000) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=maxsize)
        with self.lock:
            self.queues.append(q)
        return q

    def unstream(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.queues:
                self.queues.remove(q)

    def since(self, seq: int = 0, session: str | None = None) -> list[Event]:
        with self.lock:
            evs = list(self.recent)
        return [e for e in evs if e["seq"] > seq and (session is None or e.get("session") == session)]
