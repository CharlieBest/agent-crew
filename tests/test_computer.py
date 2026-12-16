"""Per-agent computers, driven for real: a real Chromium, a real local web server, the crew's local backend."""

import http.server
import os
import shutil
import threading
from pathlib import Path

import pytest

from crew.computer.client import Computers, summarise
from crew.computer.server import HostGuard
from crew.llm import Reply, ScriptedLLM, call

CHROME = os.getenv("CHROME_PATH") or shutil.which("google-chrome") or shutil.which("chromium")


def have_browser() -> bool:
    if CHROME:
        return True
    try:  # CI: `playwright install chromium`
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


needs_browser = pytest.mark.skipif(not have_browser(), reason="no Chromium available")

PAGES = {
    "/index.html": """<html><head><title>Copper Lantern Bookings</title></head><body>
      <h1>Bookings</h1><a href="/rooms.html">Rooms</a>
      <form action="/rooms.html"><input name="q" placeholder="Search rooms"><button>Go</button></form>
      <input type="password" name="pw" aria-label="Password"><input name="card_number" placeholder="Card">
      <input name="otp_code" placeholder="Code"></body></html>""",
    "/rooms.html": "<html><head><title>Rooms</title></head><body><p>Room 12 is available on Friday.</p></body></html>",
}


@pytest.fixture(scope="module")
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = PAGES.get(self.path.split("?")[0], "<p>not found</p>").encode()
            self.send_response(200 if self.path.split("?")[0] in PAGES else 404)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_host_guard():
    g = HostGuard(allow_private=False)
    for bad in ["http://127.0.0.1/", "http://169.254.169.254/latest", "http://10.1.2.3/", "file:///etc/passwd", "chrome://settings"]:
        assert not g.ok(bad), bad
    assert g.ok("data:text/html,hi") and g.ok("about:blank")
    assert HostGuard(allow_private=True).ok("http://10.1.2.3/")


def test_docker_command_is_hardened(tmp_path):
    class C:
        data_dir = tmp_path
    cmd = Computers(C(), {"backend": "docker", "memory": "1g"}).docker_cmd("netops", "tok", 41234)
    joined = " ".join(cmd)
    for flag in ["--cap-drop ALL", "--security-opt no-new-privileges", "--read-only", "-p 127.0.0.1:41234:8200",
                 "--memory 1g", "--pids-limit 512", "-v crew-computer-netops:/home/agent"]:
        assert flag in joined
    with pytest.raises(ValueError):
        Computers(C(), {"backend": "vm"})


def test_summarise():
    s = summarise({"url": "u", "title": "t", "text": "hello", "elements": [{"ref": "e1", "tag": "a", "type": "", "label": "Rooms", "href": "/r"}]})
    assert "[e1] a Rooms → /r" in s and "hello" in s


@needs_browser
def test_bot_uses_its_own_browser(make_crew, site):
    crew = make_crew(
        {"chief": {"tools": ["delegate"]}, "concierge": {"tools": [], "computer": True}, "comms": {"tools": ["browser_*"]}},
        [{"bot": "*", "tool": "*", "decision": "allow"}], {},
        computers={"backend": "local", "allow_private": True, "chrome": CHROME},
    )
    try:
        assert "browser_navigate" in crew.bots["concierge"].tools and "computer_shell" in crew.bots["concierge"].tools
        assert "browser_navigate" not in crew.bots["comms"].tools  # no computer, no browser tools
        bot = crew.bots["concierge"]

        def snap_ref(label):
            def step(msgs, tools):
                page = next(m["content"] for m in reversed(msgs) if m["role"] == "tool")
                ref = next(line.split("]")[0][1:] for line in page.splitlines() if line.startswith("[e") and label in line)
                return ref
            return step

        refs = {}
        bot.llm = ScriptedLLM([
            Reply("", [call("browser_navigate", url=site + "/index.html")]),
            lambda m, t: (refs.update(q=snap_ref("Search rooms")(m, t), pw=snap_ref("Password")(m, t),
                                      card=snap_ref("Card")(m, t), otp=snap_ref("Code")(m, t))
                          or Reply("", [call("browser_type", ref=refs["pw"], text="hunter2")])),
            lambda m, t: Reply("", [call("browser_type", ref=refs["card"], text="4111111111111111")]),
            lambda m, t: Reply("", [call("browser_type", ref=refs["otp"], text="123456")]),
            lambda m, t: Reply("", [call("browser_type", ref=refs["q"], text="friday", submit=True)]),
            Reply("", [call("computer_shell", command="id")]),
            Reply("Room 12 is free on Friday."),
        ], "concierge")
        out = bot.run("Is a room free on Friday?")
        assert out == "Room 12 is free on Friday."
        tool_out = [m["content"] for m in bot.llm.calls[-1] if m["role"] == "tool"]
        assert "Copper Lantern Bookings" in tool_out[0] and "[e" in tool_out[0]
        for refused in tool_out[1:4]:  # password, card and OTP fields: never typed by a bot
            assert "a human must fill it" in refused
        assert "Room 12 is available" in tool_out[4] and "rooms.html?q=friday" in tool_out[4]
        assert "shell is disabled" in tool_out[5]  # local dev computers have no shell
        assert crew.computers.get("concierge").screenshot()[:2] == b"\xff\xd8"  # JPEG for the live view

        # human takeover pauses the bot
        crew.computers.control["concierge"] = "charlie"
        bot.llm = ScriptedLLM([Reply("", [call("browser_snapshot")]), Reply("waiting")])
        bot.run("check again")
        assert "PAUSED: charlie" in [m["content"] for m in bot.llm.calls[-1] if m["role"] == "tool"][0]
        # profile persists on disk (sign-ins survive restarts)
        assert (crew.data_dir / "computers/concierge/browser-profile").exists()
    finally:
        crew.close()


@needs_browser
def test_computer_server_blocks_private_navigation_and_auth(tmp_path, site):
    from fastapi.testclient import TestClient

    from crew.computer.server import build_app
    app = build_app(tmp_path, "tok", allow_shell=True, allow_private=False, chrome=CHROME)
    try:
        c = TestClient(app)
        h = {"Authorization": "Bearer tok"}
        assert c.post("/browser/navigate", json={"url": site + "/index.html"}).status_code == 401
        r = c.post("/browser/navigate", json={"url": site + "/index.html"}, headers=h)
        assert r.status_code == 403 and "private/internal" in r.json()["detail"]
        assert c.post("/browser/navigate", json={"url": "file:///etc/passwd"}, headers=h).status_code == 403
        assert c.post("/files/write", json={"path": "../../escape", "content": "x"}, headers=h).status_code == 403
        assert c.post("/files/write", json={"path": "notes/a.txt", "content": "hi"}, headers=h).json()["bytes"] == 2
        assert c.get("/files", headers=h).json() == ["notes/a.txt"]
        r = c.post("/shell", json={"command": "cat notes/a.txt; echo $HOME"}, headers=h).json()
        assert r["exit_code"] == 0 and r["stdout"].startswith("hi")
        assert c.post("/shell", json={"command": "sleep 5", "timeout": 0.5}, headers=h).json()["timed_out"]
    finally:
        app.state.browser.close()
