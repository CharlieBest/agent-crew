"""crew-computer: the computer that one bot owns. It runs inside its own container or Pod.

* A real Chromium browser (Playwright) with a persistent profile, so the bot's sign-ins survive restarts.
* A home folder for its own files, and a shell, in containers only.
* An HTTP API that only the crew can call (bearer token, and NetworkPolicy in Kubernetes).

The safety rules live here, next to the browser, so they still apply if the crew process is compromised:
* SSRF guard on every request the page makes (not just navigations). It blocks private, loopback and metadata IPs.
* Bots can never type into password, card or one-time-code fields. A human takes over for those.
* There is no shell unless COMPUTER_ALLOW_SHELL=1. The container image sets it, but local dev mode never does.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import ipaddress
import os
import queue
import re
import socket
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel

SENSITIVE_NAME = re.compile(r"pass(word|code)?|pwd|cvv|cvc|card.?num|cc.?num|otp|one.?time|2fa|mfa|totp|security.?code|pin\b", re.I)

SNAPSHOT_JS = """
() => {
  document.querySelectorAll('[data-crew-ref]').forEach(e => e.removeAttribute('data-crew-ref'));
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [role=link], [role=checkbox], [role=tab], [role=menuitem], [contenteditable=true]';
  const out = []; let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width < 1 || r.height < 1 || st.visibility === 'hidden' || st.display === 'none') continue;
    const ref = 'e' + (++n); el.setAttribute('data-crew-ref', ref);
    const label = (el.getAttribute('aria-label') || el.innerText || (el.type !== 'password' ? el.value : '') ||
                   el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('title') || '').trim().replace(/\\s+/g, ' ').slice(0, 90);
    out.push({ ref, tag: el.tagName.toLowerCase(), type: el.getAttribute('type') || '', label, href: el.getAttribute('href') || '' });
    if (n >= 300) break;
  }
  const text = document.body ? document.body.innerText.replace(/\\n{3,}/g, '\\n\\n').slice(0, 12000) : '';
  return { title: document.title, url: location.href, text, elements: out };
}
"""


class Url(BaseModel):
    url: str

class Ref(BaseModel):
    ref: str

class TypeIn(BaseModel):
    ref: str
    text: str
    submit: bool = False

class Key(BaseModel):
    key: str

class XY(BaseModel):
    x: float
    y: float

class Text(BaseModel):
    text: str

class Scroll(BaseModel):
    dy: float

class Shell(BaseModel):
    command: str
    timeout: float = 60

class FileIn(BaseModel):
    path: str
    content: str = ""


class Blocked(PermissionError):
    pass


class HostGuard:
    """Resolves hostnames once and caches the verdict. Pages load dozens of resources, and each one is checked."""

    def __init__(self, allow_private: bool):
        self.allow_private, self.cache, self.lock = allow_private, {}, threading.Lock()

    def ok(self, url: str) -> bool:
        u = urlparse(url)
        if u.scheme in ("data", "blob", "about"):
            return True
        if u.scheme not in ("http", "https", "ws", "wss") or not u.hostname:
            return False
        if self.allow_private:
            return True
        host = u.hostname
        with self.lock:
            if host in self.cache:
                return self.cache[host]
        try:
            ips = {i[4][0].split("%")[0] for i in socket.getaddrinfo(host, None)}
            verdict = all(not (a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast or a.is_unspecified)
                          for a in map(ipaddress.ip_address, ips))
        except (socket.gaierror, ValueError):
            verdict = False
        with self.lock:
            self.cache[host] = verdict
        return verdict


class Browser:
    """Playwright's sync API has to be driven from a single thread. Every call is queued onto one worker."""

    def __init__(self, profile: Path, allow_private: bool = False, executable: str | None = None, headless: bool = True):
        self.profile, self.executable, self.headless = profile, executable, headless
        self.guard = HostGuard(allow_private)
        self.jobs: queue.Queue = queue.Queue()
        self.page = self.ctx = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._loop, daemon=True, name="browser")
        self.thread.start()

    def _loop(self) -> None:
        try:
            self._run()
        except BaseException as e:  # noqa: BLE001 - surface startup failures to callers instead of hanging
            self.error = e
            while True:  # fail every queued and future call
                fn, fut = self.jobs.get()
                if fn is None:
                    return
                fut.set_exception(RuntimeError(f"browser failed to start: {type(e).__name__}: {e}"))

    def _run(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            self.profile.mkdir(parents=True, exist_ok=True)
            kw: dict[str, Any] = {"headless": self.headless, "viewport": {"width": 1280, "height": 800}, "accept_downloads": False,
                                  "args": ["--disable-dev-shm-usage", "--no-first-run"]}
            if self.executable:
                kw["executable_path"] = self.executable
            if os.geteuid() == 0:
                kw["args"].append("--no-sandbox")  # Chromium's own sandbox needs a non-root user (the container image runs as one)
            self.ctx = p.chromium.launch_persistent_context(str(self.profile), **kw)
            self.ctx.route("**/*", lambda route: route.continue_() if self.guard.ok(route.request.url) else route.abort("blockedbyclient"))
            self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
            self.ctx.on("page", self._on_page)
            while True:
                fn, fut = self.jobs.get()
                if fn is None:
                    break
                try:
                    fut.set_result(fn())
                except BaseException as e:  # noqa: BLE001 - errors go back to the caller
                    fut.set_exception(e)
            self.ctx.close()

    def _on_page(self, page) -> None:
        self.page = page  # follow pop-ups and new tabs

    def call(self, fn: Callable[[], Any], timeout: float = 60) -> Any:
        fut: Future = Future()
        self.jobs.put((fn, fut))
        return fut.result(timeout)

    def close(self) -> None:
        self.jobs.put((None, None))

    # --- actions (all run on the worker thread) ---
    def navigate(self, url: str) -> dict:
        if not self.guard.ok(url):
            raise Blocked(f"{url} is blocked (not http(s), or resolves to a private/internal address)")
        return self.call(lambda: (self.page.goto(url, wait_until="domcontentloaded", timeout=30_000), self._snap())[1])

    def _snap(self) -> dict:
        self.page.wait_for_timeout(300)
        return self.page.evaluate(SNAPSHOT_JS)

    def snapshot(self) -> dict:
        return self.call(self._snap)

    def _el(self, ref: str):
        if not re.fullmatch(r"e\d{1,4}", ref):
            raise ValueError("ref must look like e12 - take a snapshot first")
        loc = self.page.locator(f'[data-crew-ref="{ref}"]')
        if loc.count() == 0:
            raise ValueError(f"no element {ref} on the page any more - take a new snapshot")
        return loc.first

    def click(self, ref: str) -> dict:
        def go():
            self._el(ref).click(timeout=10_000)
            self.page.wait_for_load_state("domcontentloaded", timeout=15_000)
            return self._snap()
        return self.call(go)

    def type(self, ref: str, text: str, submit: bool = False) -> dict:
        def go():
            el = self._el(ref)
            attrs = el.evaluate("e => [e.type || '', e.name || '', e.id || '', e.autocomplete || '', e.getAttribute('aria-label') || '', "
                                "e.getAttribute('placeholder') || '']")
            if attrs[0].lower() == "password" or attrs[3].startswith(("cc-", "one-time-code", "current-password", "new-password")) \
                    or any(SENSITIVE_NAME.search(a) for a in attrs[1:]):
                raise Blocked("this looks like a password, card or one-time-code field - a human must fill it (take over this computer in the crew UI)")
            el.fill(text, timeout=10_000)
            if submit:
                el.press("Enter")
                self.page.wait_for_load_state("domcontentloaded", timeout=15_000)
            return self._snap()
        return self.call(go)

    def press(self, key: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9+]{1,24}", key):
            raise ValueError("key like Enter, Tab, Escape, ArrowDown, Control+a")
        return self.call(lambda: (self.page.keyboard.press(key), self._snap())[1])

    def back(self) -> dict:
        return self.call(lambda: (self.page.go_back(wait_until="domcontentloaded"), self._snap())[1])

    def screenshot(self, quality: int = 60) -> bytes:
        return self.call(lambda: self.page.screenshot(type="jpeg", quality=quality))

    # human takeover: raw input with no field guard, because it's the human typing
    def human_click(self, x: float, y: float) -> None:
        self.call(lambda: self.page.mouse.click(x, y))

    def human_type(self, text: str) -> None:
        self.call(lambda: self.page.keyboard.type(text, delay=10))

    def human_key(self, key: str) -> None:
        self.call(lambda: self.page.keyboard.press(key))

    def human_scroll(self, dy: float) -> None:
        self.call(lambda: self.page.mouse.wheel(0, dy))


def build_app(home: Path, token: str | None, allow_shell: bool, allow_private: bool, chrome: str | None = None):
    from fastapi import Depends, FastAPI, Header, HTTPException
    from fastapi.responses import Response

    work = (home / "work").resolve()
    work.mkdir(parents=True, exist_ok=True)
    browser = Browser(home / "browser-profile", allow_private=allow_private, executable=chrome)
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        browser.close()

    app = FastAPI(title="crew-computer", lifespan=lifespan)
    app.state.browser = browser

    def auth(authorization: str | None = Header(default=None)) -> None:
        if token and not hmac.compare_digest((authorization or "").removeprefix("Bearer "), token):
            raise HTTPException(401, "invalid token")

    def safe(rel: str) -> Path:
        p = (work / rel).resolve()
        if work not in (p, *p.parents):
            raise HTTPException(403, "path escapes the home folder")
        return p

    def wrap(fn):
        try:
            return fn()
        except Blocked as e:
            raise HTTPException(403, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001 - Playwright timeouts etc.
            first = (str(e).strip().splitlines() or [repr(e)])[0][:300]
            raise HTTPException(502, f"{type(e).__name__}: {first}") from e

    A = [Depends(auth)]

    @app.get("/health")
    def health():
        return {"ok": True, "shell": allow_shell, "private_network": allow_private}

    @app.post("/browser/navigate", dependencies=A)
    def navigate(b: Url):
        return wrap(lambda: browser.navigate(b.url))

    @app.get("/browser/snapshot", dependencies=A)
    def snapshot():
        return wrap(browser.snapshot)

    @app.post("/browser/click", dependencies=A)
    def click(b: Ref):
        return wrap(lambda: browser.click(b.ref))

    @app.post("/browser/type", dependencies=A)
    def type_(b: TypeIn):
        return wrap(lambda: browser.type(b.ref, b.text, b.submit))

    @app.post("/browser/press", dependencies=A)
    def press(b: Key):
        return wrap(lambda: browser.press(b.key))

    @app.post("/browser/back", dependencies=A)
    def back():
        return wrap(browser.back)

    @app.get("/browser/screenshot", dependencies=A)
    def screenshot(quality: int = 60):
        return Response(wrap(lambda: browser.screenshot(max(20, min(quality, 95)))), media_type="image/jpeg", headers={"cache-control": "no-store"})

    @app.post("/human/click", dependencies=A)
    def h_click(b: XY):
        return wrap(lambda: browser.human_click(b.x, b.y)) or {"ok": True}

    @app.post("/human/type", dependencies=A)
    def h_type(b: Text):
        return wrap(lambda: browser.human_type(b.text)) or {"ok": True}

    @app.post("/human/key", dependencies=A)
    def h_key(b: Key):
        return wrap(lambda: browser.human_key(b.key)) or {"ok": True}

    @app.post("/human/scroll", dependencies=A)
    def h_scroll(b: Scroll):
        return wrap(lambda: browser.human_scroll(b.dy)) or {"ok": True}

    @app.post("/shell", dependencies=A)
    def shell(b: Shell):
        if not allow_shell:
            raise HTTPException(403, "shell is disabled on this computer (only container computers have one)")
        try:
            r = subprocess.run(["bash", "-lc", b.command], cwd=work, capture_output=True, text=True, timeout=min(b.timeout, 600),
                               env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"})
            return {"exit_code": r.returncode, "stdout": r.stdout[-20_000:], "stderr": r.stderr[-8_000:]}
        except subprocess.TimeoutExpired as e:
            return {"exit_code": None, "timed_out": True, "stdout": (e.stdout or b"")[-20_000:] if isinstance(e.stdout, str) else "", "stderr": ""}

    @app.post("/files/read", dependencies=A)
    def read(b: FileIn):
        p = safe(b.path)
        if not p.is_file():
            raise HTTPException(404, "no such file")
        return {"path": b.path, "content": p.read_text(errors="replace")[:50_000]}

    @app.post("/files/write", dependencies=A)
    def write(b: FileIn):
        p = safe(b.path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(b.content)
        return {"path": b.path, "bytes": len(b.content.encode())}

    @app.get("/files", dependencies=A)
    def files():
        return sorted(str(f.relative_to(work)) for f in work.rglob("*") if f.is_file())[:500]

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    ap = argparse.ArgumentParser(prog="crew-computer")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8200)
    ap.add_argument("--home", default=os.getenv("COMPUTER_HOME", str(Path.home())))
    a = ap.parse_args(argv)
    token = os.getenv("COMPUTER_TOKEN")
    if not token:
        raise SystemExit("COMPUTER_TOKEN is required - the crew uses it to drive this computer")
    app = build_app(Path(a.home), token, os.getenv("COMPUTER_ALLOW_SHELL") == "1", os.getenv("COMPUTER_ALLOW_PRIVATE") == "1",
                    os.getenv("CHROME_PATH") or None)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
