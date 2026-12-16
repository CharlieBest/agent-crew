"""The crew's side of per-agent computers: a client, three ways to provision them, and the bot tools.

Backends:
* kubernetes / static - computers run as their own StatefulSets (Helm chart), reached at a URL template
* docker              - the crew starts one hardened container per bot (`docker run`), localhost-only port
* local               - a subprocess on this machine, for development only: no isolation and no shell
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import httpx

from ..tools import S, Tool, obj

IMAGE = "ghcr.io/charliebest/agent-crew-computer:0.3.0"


class ComputerError(RuntimeError):
    pass


class ComputerClient:
    def __init__(self, url: str, token: str, timeout: float = 90):
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        r = httpx.request(method, self.url + path, headers={"authorization": f"Bearer {self.token}"}, timeout=self.timeout, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except ValueError:
                detail = r.text[:300]
            raise ComputerError(f"{r.status_code}: {detail}")
        return r

    def get(self, path: str, **kw) -> Any:
        return self._req("GET", path, **kw).json()

    def post(self, path: str, body: dict | None = None) -> Any:
        return self._req("POST", path, json=body or {}).json()

    def screenshot(self, quality: int = 60) -> bytes:
        return self._req("GET", "/browser/screenshot", params={"quality": quality}).content

    def wait_ready(self, seconds: float = 60) -> None:
        end = time.time() + seconds
        while time.time() < end:
            try:
                if httpx.get(self.url + "/health", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.4)
        raise ComputerError(f"computer at {self.url} didn't come up in {seconds:.0f}s")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Computers:
    """One computer per bot that has `computer: true`. Started lazily, on the bot's first browser or shell call."""

    def __init__(self, crew, cfg: dict[str, Any] | None):
        cfg = cfg or {}
        self.crew, self.cfg = crew, cfg
        self.backend = os.getenv("CREW_COMPUTERS_BACKEND") or cfg.get("backend", "local")
        self.state_file = crew.data_dir / "computers.json"
        self.clients: dict[str, ComputerClient] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        self.lock = threading.Lock()
        self.control: dict[str, str] = {}  # bot -> user who has taken over its computer
        if self.backend not in ("local", "docker", "kubernetes", "static"):
            raise ValueError(f"computers.backend must be local, docker, kubernetes or static (got {self.backend!r})")

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict) -> None:
        self.state_file.write_text(json.dumps(st, indent=1))
        os.chmod(self.state_file, 0o600)  # holds tokens

    def get(self, bot: str) -> ComputerClient:
        with self.lock:
            if bot not in self.clients:
                self.clients[bot] = getattr(self, f"_start_{'static' if self.backend == 'kubernetes' else self.backend}")(bot)
                self.crew.audit.record(event="computer_ready", bot=bot, backend=self.backend, url=self.clients[bot].url)
            return self.clients[bot]

    # --- kubernetes / static: computers are deployed by Helm, one StatefulSet per bot
    def _start_static(self, bot: str) -> ComputerClient:
        template = self.cfg.get("url_template") or os.getenv("CREW_COMPUTER_URL_TEMPLATE") or "http://agent-crew-computer-{bot}:8200"
        url = (self.cfg.get("urls") or {}).get(bot) or template.format(bot=bot)
        tok_env = (self.cfg.get("token_envs") or {}).get(bot) or self.cfg.get("token_env_template", "COMPUTER_TOKEN_{BOT}").format(
            bot=bot, BOT=bot.upper().replace("-", "_"))
        token = os.getenv(tok_env)
        if not token:
            raise ComputerError(f"no token for {bot}'s computer (env {tok_env})")
        return ComputerClient(url, token)

    # --- docker: one hardened container per bot, its own named volume, port bound to localhost only
    def docker_cmd(self, bot: str, token: str, port: int) -> list[str]:
        c = self.cfg
        cmd = ["docker", "run", "-d", "--name", f"crew-computer-{bot}", "--restart", "unless-stopped",
               "-p", f"127.0.0.1:{port}:8200", "-v", f"crew-computer-{bot}:/home/agent",
               "-e", f"COMPUTER_TOKEN={token}", "-e", "COMPUTER_ALLOW_SHELL=1",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only", "--tmpfs", "/tmp:size=512m",
               "--shm-size", "1g", "--memory", str(c.get("memory", "2g")), "--cpus", str(c.get("cpus", "1.5")),
               "--pids-limit", str(c.get("pids", 512)), "--label", "agent-crew.bot=" + bot]
        if c.get("network"):
            cmd += ["--network", c["network"]]
        return [*cmd, c.get("image", IMAGE)]

    def _start_docker(self, bot: str) -> ComputerClient:
        if not shutil.which("docker"):
            raise ComputerError("docker backend selected but the docker CLI isn't installed")
        st = self._state()
        rec = st.get(bot)
        name = f"crew-computer-{bot}"
        running = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name], capture_output=True, text=True)
        if rec and running.stdout.strip() == "true":
            client = ComputerClient(f"http://127.0.0.1:{rec['port']}", rec["token"])
        else:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            token, port = secrets.token_urlsafe(32), _free_port()
            r = subprocess.run(self.docker_cmd(bot, token, port), capture_output=True, text=True)
            if r.returncode:
                raise ComputerError(f"docker run failed: {r.stderr.strip()[:400]}")
            st[bot] = {"port": port, "token": token, "container": name}
            self._save(st)
            client = ComputerClient(f"http://127.0.0.1:{port}", token)
        client.wait_ready(120)
        return client

    # --- local: development only
    def _start_local(self, bot: str) -> ComputerClient:
        home = (self.crew.data_dir / "computers" / bot).resolve()
        home.mkdir(parents=True, exist_ok=True)
        token, port = secrets.token_urlsafe(32), _free_port()
        env = {**os.environ, "COMPUTER_TOKEN": token, "COMPUTER_ALLOW_SHELL": "0",
               "COMPUTER_ALLOW_PRIVATE": "1" if self.cfg.get("allow_private") else "0"}
        if self.cfg.get("chrome"):
            env["CHROME_PATH"] = self.cfg["chrome"]
        self.procs[bot] = subprocess.Popen([sys.executable, "-m", "crew.computer.server", "--port", str(port), "--home", str(home)],
                                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client = ComputerClient(f"http://127.0.0.1:{port}", token)
        client.wait_ready(60)
        return client

    def close(self) -> None:
        for p in self.procs.values():
            p.terminate()
        for p in self.procs.values():
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def summarise(snap: dict, max_text: int = 6000) -> str:
    """A page snapshot as text the model can act on: where it is, what it says, what it can click or type into."""
    els = "\n".join(f"[{e['ref']}] {e['tag']}{'(' + e['type'] + ')' if e['type'] else ''} {e['label']}"
                    f"{' → ' + e['href'][:80] if e.get('href') else ''}" for e in snap.get("elements", [])[:150])
    return f"URL: {snap.get('url')}\nTitle: {snap.get('title')}\n\n## Page text\n{snap.get('text', '')[:max_text]}\n\n## Interactive elements\n{els}"


def computer_tools(crew) -> dict[str, Tool]:
    def client(bot) -> ComputerClient:
        if bot.name not in crew.computer_bots:
            raise ComputerError(f"{bot.name} has no computer (set computer: true for this bot in crew.yaml)")
        holder = crew.computers.control.get(bot.name)
        if holder:
            raise ComputerError(f"PAUSED: {holder} has taken control of your computer. Don't retry now - report what you were doing.")
        return crew.computers.get(bot.name)

    def page(fn):
        def run(bot, **a):
            return summarise(fn(client(bot), **a))
        return run

    tools = [
        Tool("browser_navigate", "Open a URL in YOUR browser (it keeps its own sign-ins). Returns the page text and numbered elements.",
             obj({"url": S}, ["url"]), page(lambda c, url: c.post("/browser/navigate", {"url": url}))),
        Tool("browser_snapshot", "Re-read the current page in your browser.", obj({}, []), page(lambda c: c.get("/browser/snapshot"))),
        Tool("browser_click", "Click an element by its ref from the last snapshot (e.g. e12).", obj({"ref": S}, ["ref"]),
             page(lambda c, ref: c.post("/browser/click", {"ref": ref}))),
        Tool("browser_type", "Type into a field by ref. submit=true presses Enter. Password, card and code fields are refused - ask a human to take over.",
             obj({"ref": S, "text": S, "submit": {"type": "boolean"}}, ["ref", "text"]),
             page(lambda c, ref, text, submit=False: c.post("/browser/type", {"ref": ref, "text": text, "submit": submit}))),
        Tool("browser_press", "Press a key in the browser (Enter, Tab, Escape, ArrowDown...).", obj({"key": S}, ["key"]),
             page(lambda c, key: c.post("/browser/press", {"key": key}))),
        Tool("browser_back", "Go back a page.", obj({}, []), page(lambda c: c.post("/browser/back"))),
        Tool("computer_shell", "Run a shell command on YOUR computer (an isolated container with its own home folder).",
             obj({"command": S, "timeout": {"type": "number"}}, ["command"]),
             lambda bot, command, timeout=60: client(bot).post("/shell", {"command": command, "timeout": timeout})),
        Tool("computer_read_file", "Read a file from your computer's home folder.", obj({"path": S}, ["path"]),
             lambda bot, path: client(bot).post("/files/read", {"path": path})["content"]),
        Tool("computer_write_file", "Write a file in your computer's home folder.", obj({"path": S, "content": S}, ["path", "content"]),
             lambda bot, path, content: client(bot).post("/files/write", {"path": path, "content": content})),
        Tool("computer_list_files", "List files in your computer's home folder.", obj({}, []), lambda bot: client(bot).get("/files")),
    ]
    return {t.name: t for t in tools}
