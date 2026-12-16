"""Minimal MCP client over stdio (JSON-RPC 2.0, newline-delimited). Enough for tools/list + tools/call."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any

PROTOCOL = "2025-06-18"


class MCPError(Exception):
    pass


class MCPClient:
    def __init__(self, name: str, command: str, args: list[str] | None = None, env: dict[str, str] | None = None, timeout: float = 30):
        self.name, self.timeout = name, timeout
        full_env = {**os.environ, **{k: os.path.expandvars(v) for k, v in (env or {}).items()}}
        self.proc = subprocess.Popen([command, *(args or [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, bufsize=1, env=full_env)
        self._id = 0
        self._lock = threading.Lock()
        self.server_info = self._request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                                        "clientInfo": {"name": "agent-crew", "version": "0.1.0"}})
        self._notify("notifications/initialized")
        self.tools: list[dict] = self._request("tools/list", {}).get("tools", [])

    def _send(self, msg: dict) -> None:
        assert self.proc.stdin
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def _request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._id += 1
            rid = self._id
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            assert self.proc.stdout
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise MCPError(f"{self.name}: server exited")
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") != rid:
                    continue  # notification or unrelated
                if "error" in msg:
                    raise MCPError(f"{self.name}: {msg['error'].get('message')}")
                return msg.get("result") or {}

    def call(self, tool: str, arguments: dict[str, Any]) -> str:
        res = self._request("tools/call", {"name": tool, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            return f"ERROR: {text}"
        return text

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            self.proc.kill()
