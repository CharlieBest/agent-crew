import hashlib
import hmac
import json
import socket
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from crew import web
from crew.channels.http import build_app
from crew.channels.slack import Slack
from crew.crew import Crew
from crew.export import export_trajectories
from crew.llm import Reply, ScriptedLLM, call
from crew.policy import AuditLog
from crew.safety import check_public_url

ALLOW_ALL = [{"bot": "*", "tool": "*", "decision": "allow"}]


def outs(llm):
    return [m["content"] for m in llm.calls[-1] if m["role"] == "tool"]


class SlowLLM(ScriptedLLM):
    def chat(self, messages, tools):
        time.sleep(0.3)
        return super().chat(messages, tools)


# --- events & parallel delegation -------------------------------------------------------------

def test_events_trace_a_delegation(make_crew):
    crew = make_crew({"chief": {"tools": ["delegate"]}, "netops": {"tools": []}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("delegate", to="netops", task="x")]), Reply("done")], "netops": [Reply("fine")]})
    crew.handle("go", session="s1")
    seq = [(e["type"], e["bot"], e["depth"]) for e in crew.events.since(0, session="s1") if e["type"] != "llm_reply"]
    assert seq == [("run_started", "chief", 0), ("tool_started", "chief", 0), ("run_started", "netops", 1),
                   ("run_finished", "netops", 1), ("tool_finished", "chief", 0), ("run_finished", "chief", 0)]


def test_delegate_parallel_runs_concurrently(make_crew):
    crew = make_crew({"chief": {"tools": ["delegate_parallel"]}, "netops": {"tools": []}, "analyst": {"tools": []}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("delegate_parallel", tasks=[{"to": "netops", "task": "a"}, {"to": "analyst", "task": "b"}])]),
                                Reply("both done")]})
    crew.bots["netops"].llm = SlowLLM([Reply("fw ok")])
    crew.bots["analyst"].llm = SlowLLM([Reply("numbers ok")])
    t0 = time.time()
    assert crew.handle("go") == "both done"
    assert time.time() - t0 < 0.55  # two 0.3s bots in parallel, not 0.6s in series
    out = outs(crew.bots["chief"].llm)[0]
    assert "## netops\nfw ok" in out and "## analyst\nnumbers ok" in out


def test_delegate_parallel_validates(make_crew):
    crew = make_crew({"chief": {"tools": ["delegate_parallel"]}, "netops": {"tools": ["delegate_parallel"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("delegate_parallel", tasks=[{"to": "ghost", "task": "a"}])]), Reply("ok")]})
    assert "delegate_parallel" not in crew.bots["netops"].tools
    crew.handle("go")
    assert "bad teammate" in outs(crew.bots["chief"].llm)[0]


# --- budgets ----------------------------------------------------------------------------------

def test_token_budget_stops_bot_and_persists(make_crew, tmp_path):
    big = {"prompt_tokens": 60, "completion_tokens": 20}
    steps = [Reply("", [call("memory_search", query="a")], usage=big), Reply("", [call("memory_search", query="b")], usage=big), Reply("never")]
    crew = make_crew({"chief": {"tools": ["memory_*"]}}, ALLOW_ALL, {"chief": steps}, budgets={"bots": {"chief": 100}})
    out = crew.handle("go")
    assert "daily budget of 100 tokens" in out and crew.budget.used("chief") == 160
    again = Crew({"workspace": "ws", "data_dir": ".crew", "bots": {"chief": {}}, "budgets": {"bots": {"chief": 100}}}, base_dir=tmp_path,
                 llm_factory=lambda s: ScriptedLLM([Reply("hi")]))
    assert again.budget.check("chief")  # survives a restart


# --- snapshots / undo -------------------------------------------------------------------------

def test_every_write_can_be_undone(make_crew, tmp_path):
    crew = make_crew({"chief": {"tools": ["write_file"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("write_file", path="r/a.txt", content="v1")]),
                                Reply("", [call("write_file", path="r/a.txt", content="v2 - bot broke it")]), Reply("ok")]})
    crew.handle("go")
    snaps = crew.snapshots.list()
    assert [s["existed"] for s in snaps] == [True, False]
    f = tmp_path / "ws/r/a.txt"
    assert "restored" in crew.snapshots.restore(snaps[0]["id"]) and f.read_text() == "v1"
    assert "removed" in crew.snapshots.restore(snaps[1]["id"]) and not f.exists()
    with pytest.raises(ValueError):
        crew.snapshots.restore("../../etc")


# --- hooks & plugins --------------------------------------------------------------------------

def test_hooks_block_rewrite_and_redact(make_crew, tmp_path):
    crew = make_crew({"chief": {"tools": ["write_file", "read_file"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("write_file", path="x.txt", content="password=hunter2"),
                                           call("write_file", path="secret/k", content="x"), call("read_file", path="x.txt")]), Reply("ok")]})

    @crew.on("pre_tool")
    def no_secret_dir(bot, tool, args):
        if tool == "write_file" and args["path"].startswith("secret/"):
            return "writes to secret/ are not allowed"
        if tool == "write_file":
            return {**args, "content": args["content"] + "\n# written by agent-crew"}

    crew.on("post_tool", lambda bot, tool, args, result: result.replace("hunter2", "[REDACTED]"))
    crew.handle("go")
    o = outs(crew.bots["chief"].llm)
    assert o[1].startswith("BLOCKED by hook") and not (tmp_path / "ws/secret/k").exists()
    assert "[REDACTED]" in o[2] and "hunter2" not in o[2] and "# written by agent-crew" in o[2]
    with pytest.raises(ValueError):
        crew.on("before_lunch", print)


def test_plugin_file_adds_tool_and_subscribes(tmp_path):
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins/halo.py").write_text(
        "from crew.tools import Tool, obj\n"
        "seen = []\n"
        "def register(crew):\n"
        "    crew.add_tool(Tool('halo_ticket', 'Look up a HaloPSA ticket', obj({'id': {'type': 'integer'}}, ['id']),\n"
        "                       lambda bot, id: {'id': id, 'summary': 'VPN down at Tattu'}))\n"
        "    crew.events.subscribe(lambda ev: seen.append(ev['type']))\n"
        "    crew.plugin_seen = seen\n")
    cfg = {"workspace": "ws", "bots": {"chief": {"tools": ["halo_*"]}}, "plugins": ["plugins/halo.py"], "policy": {"rules": ALLOW_ALL}}
    crew = Crew(cfg, base_dir=tmp_path, llm_factory=lambda s: ScriptedLLM([Reply("", [call("halo_ticket", id=22324)]), Reply("ok")]))
    crew.handle("what's 22324?")
    assert "VPN down" in outs(crew.bots["chief"].llm)[0]
    assert "tool_finished" in crew.plugin_seen
    assert any(e.get("event") == "plugin_loaded" for e in crew.audit.tail(20))


# --- skill curator ----------------------------------------------------------------------------

def test_curator_dedupes_tracks_and_archives(make_crew, tmp_path):
    crew = make_crew({"netops": {"tools": ["create_skill", "use_skill"]}}, ALLOW_ALL, {}, chief="netops")
    bot = crew.bots["netops"]
    human = tmp_path / "skills/human-skill"
    human.mkdir(parents=True)
    (human / "SKILL.md").write_text("---\nname: human-skill\ndescription: written by a person\n---\nbody")
    bot.llm = ScriptedLLM([Reply("", [call("create_skill", name="fw-audit", description="Audit FortiGate firewall policies for a client", instructions="1")]),
                           Reply("", [call("create_skill", name="firewall-review", description="Audit the FortiGate firewall policies for a client site", instructions="1")]),
                           Reply("", [call("use_skill", name="fw-audit")]), Reply("ok")])
    bot.run("go")
    o = outs(bot.llm)
    assert "saved" in o[0] and o[1].startswith("NOT SAVED") and "fw-audit" in o[1]
    assert crew.curator.stats()["fw-audit"]["uses"] == 1
    assert crew.curator.archive_stale(30) == []  # just used
    moved = crew.curator.archive_stale(30, now=time.time() + 40 * 86400)
    assert moved == ["netops/fw-audit"] and (tmp_path / ".crew/skills-archive/netops/fw-audit/SKILL.md").exists()
    assert (human / "SKILL.md").exists()  # human-written skills are never touched


# --- web safety -------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://127.0.0.1:8099/run", "http://169.254.169.254/latest/meta-data", "http://10.0.0.1/", "http://[::1]/",
                                 "file:///etc/passwd", "ftp://example.com", "http://localhost/"])
def test_ssrf_blocked(url):
    with pytest.raises(PermissionError):
        check_public_url(url)


def test_fetch_rechecks_redirects(monkeypatch):
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, *a, **k: [(0, 0, 0, "", ("93.184.216.34", 0))] if h == "example.com" else real(h, *a, **k))
    monkeypatch.setattr(web.httpx, "get", lambda url, **k: httpx.Response(302, headers={"location": "http://169.254.169.254/"}, request=httpx.Request("GET", url)))
    with pytest.raises(PermissionError, match="169.254"):
        web.fetch("https://example.com/innocent")
    monkeypatch.setattr(web.httpx, "get", lambda url, **k: httpx.Response(
        200, headers={"content-type": "text/html"}, text="<html><script>evil()</script><h1>Hi</h1><p>Room <b>12</b></p></html>", request=httpx.Request("GET", url)))
    out = web.fetch("https://example.com/")
    assert "Hi" in out and "Room 12" in out and "evil" not in out


def test_web_search_brave(monkeypatch):
    monkeypatch.setenv("BRAVE_KEY", "k")
    seen = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.update(url=url, q=params["q"], token=headers["X-Subscription-Token"])
        return httpx.Response(200, json={"web": {"results": [{"title": "FortiOS 7.4", "url": "https://docs.fortinet.com", "description": "<b>SD-WAN</b> rules"}]}},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(web.httpx, "get", fake_get)
    ws = web.WebSearch({"provider": "brave", "api_key_env": "BRAVE_KEY"})
    assert ws.search("fortios sd-wan") == [{"title": "FortiOS 7.4", "url": "https://docs.fortinet.com", "snippet": "SD-WAN rules"}]
    assert seen["token"] == "k"
    assert not web.WebSearch(None).enabled


# --- context, trajectories, keyed audit -------------------------------------------------------

def test_context_files_reach_every_bot(make_crew, tmp_path):
    (tmp_path / "USER.md").write_text("I'm Charlie. UK spelling. Clients are hospitality venues.")
    crew = make_crew({"chief": {}, "comms": {}}, [], {}, context_files=["USER.md", "MISSING.md"])
    assert "UK spelling" in crew.bots["comms"].system_prompt("hi")


def test_trajectories_recorded_and_exported_clean_only(make_crew, tmp_path):
    crew = make_crew({"chief": {"tools": ["memory_*", "write_file"]}}, [{"bot": "*", "tool": "memory_*", "decision": "allow"}],
                     {"chief": [Reply("", [call("memory_search", query="x")]), Reply("good run")]}, record_trajectories=True)
    crew.handle("good")
    crew.bots["chief"].llm = ScriptedLLM([Reply("", [call("write_file", path="a", content="b")]), Reply("bad run")])
    crew.handle("bad")
    out = tmp_path / "ft.jsonl"
    assert export_trajectories(crew.trajectories_path, out) == 1
    row = json.loads(out.read_text())
    assert row["messages"][-1]["content"] == "good run" and row["tools"]
    assert export_trajectories(crew.trajectories_path, out, only_ok=False) == 2


def test_keyed_audit_resists_recomputed_hashes(tmp_path):
    p = tmp_path / "a.jsonl"
    log = AuditLog(p, key=b"s3cret")
    log.record(bot="b", tool="t", outcome="blocked")
    log.record(bot="b", tool="t2")
    assert log.verify()[0] and log.head()["entries"] == 2
    # attacker edits line 1 and recomputes an unkeyed sha256 chain - still detected
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    rows[0]["outcome"] = "ok"
    prev = "0" * 64
    for r in rows:
        body = {k: v for k, v in r.items() if k not in ("prev", "hash")}
        r["prev"], r["hash"] = prev, hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        prev = r["hash"]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert not AuditLog(p, key=b"s3cret").verify()[0]
    assert AuditLog(p).verify()[0]  # (why you want the key)


# --- AG-UI ------------------------------------------------------------------------------------

def agui_events(client, body):
    with client.stream("POST", "/agui", json=body, headers={"Authorization": "Bearer t"}) as r:
        return [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]


def test_agui_stream(make_crew):
    crew = make_crew({"chief": {"tools": ["delegate"]}, "netops": {"tools": []}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("delegate", to="netops", task="audit")]), Reply("All clear.")], "netops": [Reply("no findings")]})
    client = TestClient(build_app(crew, token="t"))
    evs = agui_events(client, {"threadId": "th1", "runId": "r1", "messages": [
        {"id": "1", "role": "user", "content": "earlier"}, {"id": "2", "role": "assistant", "content": "ok"},
        {"id": "3", "role": "user", "content": "audit the firewall"}]})
    types = [e["type"] for e in evs]
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
    assert types.index("TOOL_CALL_START") < types.index("STEP_STARTED") < types.index("STEP_FINISHED") < types.index("TOOL_CALL_RESULT")
    assert any(e["type"] == "TEXT_MESSAGE_CONTENT" and e["delta"] == "All clear." for e in evs)
    assert evs[-1]["result"] == "All clear." and evs[0]["threadId"] == "th1"
    first_call = crew.bots["chief"].llm.calls[0]
    assert [m["content"] for m in first_call[1:]] == ["earlier", "ok", "audit the firewall"]  # history passed through
    bad = agui_events(client, {"messages": [{"role": "assistant", "content": "hi"}]})
    assert bad[0]["type"] == "RUN_ERROR"


# --- Slack ------------------------------------------------------------------------------------

def signed(secret, body, ts=None):
    ts = str(int(ts or time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return {"x-slack-request-timestamp": ts, "x-slack-signature": sig}


@pytest.fixture
def slack_crew(make_crew):
    crew = make_crew({"chief": {"tools": ["send_message"]}}, [{"bot": "*", "tool": "send_message", "decision": "ask"}],
                     {"chief": [Reply("Copper Lantern firewall looks fine.")]})
    posts = []
    s = Slack(crew, "xoxb", "shh", ["C123"], allowed_users=["U1"], post=lambda m, b: posts.append((m, b)) or {"ok": True},
              background=False, respond=lambda url, body: posts.append(("respond", body)))
    return crew, s, posts


def test_slack_signature(slack_crew):
    _, s, _ = slack_crew
    body = b'{"type":"event_callback"}'
    assert s.verify(signed("shh", body), body)
    assert not s.verify(signed("wrong", body), body)
    assert not s.verify(signed("shh", body, ts=time.time() - 600), body)  # replayed
    assert not s.verify({}, body)


def test_slack_events_threads_and_filters(slack_crew):
    crew, s, posts = slack_crew
    assert s.handle_event({"type": "url_verification", "challenge": "abc"}) == {"challenge": "abc"}
    ev = {"type": "event_callback", "event_id": "E1", "event": {"type": "app_mention", "channel": "C123", "user": "U1", "text": "<@UBOT> check the firewall", "ts": "111.1"}}
    s.handle_event(ev)
    assert posts[-1] == ("chat.postMessage", {"channel": "C123", "thread_ts": "111.1", "text": "Copper Lantern firewall looks fine."})
    assert crew.bots["chief"].llm.calls[0][-1]["content"] == "check the firewall"
    n = len(posts)
    assert s.handle_event(ev)["duplicate"]  # Slack retry
    for e in [{"bot_id": "B1"}, {"channel": "C999"}, {"user": "U2"}, {"subtype": "message_changed"}]:
        s.handle_event({"event_id": str(e), "event": {**ev["event"], **e}})
    assert len(posts) == n


def test_slack_approval_buttons(slack_crew):
    import threading
    crew, s, posts = slack_crew
    result = {}
    th = threading.Thread(target=lambda: result.update(ok=crew.approvals.request("chief", "send_message", {"channel": "x"}, "why")))
    th.start()
    for _ in range(200):
        if crew.approvals.list():
            break
        time.sleep(0.01)
    msg = posts[-1][1]
    rid = msg["blocks"][1]["elements"][0]["value"]
    assert msg["channel"] == "C123" and "send_message" in msg["blocks"][0]["text"]["text"]
    assert "not allowed" in s.handle_interaction({"user": {"id": "U2"}, "actions": [{"action_id": "approve", "value": rid}]})["text"]
    r = s.handle_interaction({"user": {"id": "U1"}, "response_url": "https://hooks.slack.com/actions/x", "actions": [{"action_id": "approve", "value": rid}]})
    th.join(2)
    assert result["ok"] is True and "approved" in r["text"] and posts[-1][0] == "respond"


def test_slack_http_routes_verify(slack_crew):
    crew, s, _ = slack_crew
    client = TestClient(build_app(crew, token="t", slack=s))
    body = json.dumps({"type": "url_verification", "challenge": "c"}).encode()
    assert client.post("/slack/events", content=body).status_code == 401
    assert client.post("/slack/events", content=body, headers=signed("shh", body)).json() == {"challenge": "c"}


# --- web UI / API -----------------------------------------------------------------------------

def test_ui_and_api(make_crew, tmp_path):
    crew = make_crew({"chief": {"tools": ["write_file", "memory_*"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("write_file", path="r.md", content="x"), call("memory_save", text="Tattu uses VLAN 40 for CCTV", shared=True)]),
                                Reply("done")]}, budgets={"bots": {"chief": 5000}})
    c = TestClient(build_app(crew, token="t"))
    h = {"Authorization": "Bearer t"}
    assert "agent-crew" in c.get("/").text
    assert c.get("/bots").status_code == 401
    assert c.post("/message", json={"text": "go"}, headers=h).json()["reply"] == "done"
    b = c.get("/bots", headers=h).json()[0]
    assert b["chief"] and b["budget"] == 5000 and "write_file" in b["tools"]
    snap = c.get("/snapshots", headers=h).json()[0]
    assert c.post(f"/snapshots/{snap['id']}/restore", headers=h).json()["ok"] and not (tmp_path / "ws/r.md").exists()
    fact = c.get("/memory?q=cctv", headers=h).json()[0]
    assert c.delete(f"/memory/{fact['id']}", headers=h).json()["ok"] and c.get("/memory?q=cctv", headers=h).json() == []
    assert "chief" in c.get("/usage", headers=h).json()["today"]
    assert c.get("/skills", headers=h).json() == []
    assert c.get("/audit", headers=h).json()["chain_ok"]
