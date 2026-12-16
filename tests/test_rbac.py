import threading
import time

import pytest
from fastapi.testclient import TestClient

from crew.auth import Access, Principal
from crew.channels.http import build_app
from crew.llm import Reply, ScriptedLLM, call

BOTS = {"chief": {"tools": ["delegate", "send_message"]}, "netops": {"tools": []},
        "hr": {"tools": [], "visibility": "private", "owner": "dana"}}
RULES = [{"bot": "*", "tool": "delegate", "decision": "allow"}, {"bot": "*", "tool": "send_message", "decision": "ask"}]


@pytest.fixture
def setup(make_crew):
    crew = make_crew(BOTS, RULES, {"chief": [Reply("hi")], "netops": [Reply("fw ok")], "hr": [Reply("private hr")]},
                     auth={"four_eyes": True})
    toks = {
        "boss": crew.users.add("boss", "admin"),
        "sam": crew.users.add("sam", "operator", ["chief", "netops"]),
        "olly": crew.users.add("olly", "operator", ["*"]),
        "vic": crew.users.add("vic", "viewer", ["*"], can_approve=False),
        "noappr": crew.users.add("noappr", "operator", ["*"], can_approve=False),
        "dana": crew.users.add("dana", "operator", ["*"]),
    }
    crew.approver = crew.approvals.request
    c = TestClient(build_app(crew))
    return crew, c, {k: {"Authorization": f"Bearer {v}"} for k, v in toks.items()}


def test_access_rules():
    a = Access(BOTS)
    assert a.can_use(Principal("x", "operator", ["net*"]), "netops") and not a.can_use(Principal("x", "operator", ["net*"]), "chief")
    assert not a.can_use(Principal("olly", "operator", ["*"]), "hr") and a.can_use(Principal("dana", "operator", ["*"]), "hr")
    assert a.can_use(Principal("boss", "admin", []), "hr") and not a.can_use(Principal("boss", "admin"), "ghost")


def test_tokens_roles_and_bot_visibility(setup):
    crew, c, h = setup
    assert c.get("/bots").status_code == 401
    assert c.get("/bots", headers={"Authorization": "Bearer crew_wrong"}).status_code == 401
    assert [b["name"] for b in c.get("/bots", headers=h["sam"]).json()] == ["chief", "netops"]
    assert "hr" not in [b["name"] for b in c.get("/bots", headers=h["olly"]).json()]  # private bot
    assert "hr" in [b["name"] for b in c.get("/bots", headers=h["dana"]).json()]
    assert c.post("/message", json={"text": "x"}, headers=h["vic"]).status_code == 403  # viewers can't chat
    assert c.post("/message", json={"text": "x", "bot": "hr"}, headers=h["olly"]).status_code == 403
    assert c.post("/message", json={"text": "x", "bot": "hr"}, headers=h["dana"]).json()["reply"] == "private hr"
    assert c.get("/audit", headers=h["sam"]).status_code == 403 and c.get("/audit", headers=h["boss"]).json()["chain_ok"]
    assert c.get("/me", headers=h["sam"]).json()["role"] == "operator"


def test_sessions_cant_be_hijacked(setup):
    crew, c, h = setup
    sid = c.post("/message", json={"text": "hi"}, headers=h["sam"]).json()["session"]
    assert c.post("/message", json={"text": "hi", "session": sid}, headers=h["olly"]).status_code == 403
    assert c.post("/message", json={"text": "hi again", "session": sid}, headers=h["sam"]).status_code == 200
    assert c.post("/message", json={"text": "admin can", "session": sid}, headers=h["boss"]).status_code == 200


def run_until_approval(crew, client, headers):
    crew.bots["chief"].llm = ScriptedLLM([Reply("", [call("send_message", channel="console", text="hi client")]), Reply("done")])
    crew.channels["console"] = lambda t: None
    out = {}
    th = threading.Thread(target=lambda: out.update(r=client.post("/message", json={"text": "email the client"}, headers=headers)))
    th.start()
    for _ in range(300):
        if crew.approvals.list():
            return th, out, crew.approvals.list()[0]
        time.sleep(0.01)
    raise AssertionError("no approval requested")


def test_four_eyes_and_approval_permissions(setup):
    crew, c, h = setup
    th, out, item = run_until_approval(crew, c, h["sam"])
    assert item["requested_by"] == "sam"
    rid = item["id"]
    sees = {u: [a["id"] for a in c.get("/approvals", headers=h[u]).json()] for u in ("sam", "olly", "vic", "noappr")}
    assert sees["olly"] == [rid] and sees["sam"] == [rid] and sees["vic"] == [] and sees["noappr"] == []
    assert not c.get("/approvals", headers=h["sam"]).json()[0]["can_decide"]  # can't approve own request
    assert c.post(f"/approvals/{rid}", json={"approved": True}, headers=h["sam"]).json()["detail"].startswith("four-eyes")
    assert c.post(f"/approvals/{rid}", json={"approved": True}, headers=h["noappr"]).status_code == 403
    assert c.post(f"/approvals/{rid}", json={"approved": True}, headers=h["vic"]).status_code == 403
    assert c.post(f"/approvals/{rid}", json={"approved": True}, headers=h["olly"]).json() == {"ok": True}
    th.join(5)
    assert out["r"].json()["reply"] == "done"
    dec = [e for e in crew.audit.tail(30) if e.get("event") == "approval_decision"][-1]
    assert dec["decided_by"] == "olly" and dec["requested_by"] == "sam" and dec["approved"] is True


def test_requester_may_deny_own_request(setup):
    crew, c, h = setup
    th, out, item = run_until_approval(crew, c, h["sam"])
    assert c.post(f"/approvals/{item['id']}", json={"approved": False}, headers=h["sam"]).json() == {"ok": True}
    th.join(5)


def test_events_are_private_to_session_owner(setup):
    from crew.channels.http import can_see
    crew, c, h = setup
    sid = c.post("/message", json={"text": "secret plan"}, headers=h["sam"]).json()["session"]
    evs = [e for e in crew.events.since(0) if e.get("session") == sid]
    assert evs
    sam, olly, boss = crew.users.by_name("sam"), crew.users.by_name("olly"), crew.users.by_name("boss")
    assert all(can_see(crew, sam, e) for e in evs) and all(can_see(crew, boss, e) for e in evs)
    assert not any(can_see(crew, olly, e) for e in evs)
    appr = {"type": "approval_requested", "bot": "chief", "session": sid}
    assert can_see(crew, olly, appr) and not can_see(crew, crew.users.by_name("noappr"), appr)


def test_user_admin_api(setup):
    crew, c, h = setup
    assert c.post("/users", json={"name": "newbie", "role": "viewer"}, headers=h["sam"]).status_code == 403
    tok = c.post("/users", json={"name": "newbie", "role": "viewer"}, headers=h["boss"]).json()["token"]
    nh = {"Authorization": f"Bearer {tok}"}
    assert c.get("/me", headers=nh).json()["name"] == "newbie"
    assert c.patch("/users/newbie", json={"disabled": True}, headers=h["boss"]).json()["ok"]
    assert c.get("/me", headers=nh).status_code == 401
    assert "token_hash" not in str(c.get("/users", headers=h["boss"]).json())
    assert c.delete("/users/newbie", headers=h["boss"]).json()["ok"]
    assert any(e.get("event") == "user_added" and e.get("by") == "boss" for e in crew.audit.tail(40))


def test_trusted_header_sso(make_crew):
    crew = make_crew(BOTS, RULES, {"chief": [Reply("hi")]}, auth={"trusted_header": "X-Forwarded-User", "trusted_proxies": ["127.0.0.0/8"]})
    crew.users.add("sam", "operator", ["chief"])
    c = TestClient(build_app(crew), client=("127.0.0.1", 5000))
    assert c.get("/me", headers={"X-Forwarded-User": "sam"}).json()["name"] == "sam"
    assert c.get("/me", headers={"X-Forwarded-User": "mallory"}).status_code == 403
    far = TestClient(build_app(crew), client=("203.0.113.9", 5000))
    assert far.get("/me", headers={"X-Forwarded-User": "sam"}).status_code == 401  # header ignored from untrusted IPs
    with pytest.raises(ValueError):
        build_app(make_crew(BOTS, [], {}, auth={"trusted_header": "X-User"}))


def test_dev_mode_only_when_nothing_configured(make_crew):
    crew = make_crew(BOTS, [], {"chief": [Reply("hi")]})
    c = TestClient(build_app(crew))
    assert c.get("/me").json()["name"] == "local"
    crew.users.add("first", "admin")
    assert c.get("/me").status_code == 401  # as soon as a user exists, dev mode is off


def test_computer_takeover_permissions(make_crew):
    crew = make_crew({"chief": {}, "concierge": {"computer": True}}, [], {}, computers={"backend": "static", "urls": {"concierge": "http://x"}})
    crew.users.add("a", "operator")
    crew.users.add("b", "operator")
    ta, tb = (crew.users.rotate(n) for n in ("a", "b"))
    ha, hb = {"Authorization": f"Bearer {ta}"}, {"Authorization": f"Bearer {tb}"}

    class Fake:
        url = "http://x"
        def __init__(self): self.calls = []
        def post(self, path, body=None):
            self.calls.append((path, body))
            return {}
        def screenshot(self, q=60): return b"\xff\xd8fake"
    fake = Fake()
    crew.computers.clients["concierge"] = fake
    c = TestClient(build_app(crew))
    assert c.get("/computers", headers=ha).json()[0]["bot"] == "concierge"
    assert c.post("/computers/concierge/click", json={"x": 1, "y": 2}, headers=ha).status_code == 409  # take control first
    assert c.post("/computers/concierge/control", json={"take": True}, headers=ha).json()["controlled_by"] == "a"
    assert c.post("/computers/concierge/control", json={"take": True}, headers=hb).status_code == 409
    assert c.post("/computers/concierge/click", json={"x": 1, "y": 2}, headers=hb).status_code == 409
    assert c.post("/computers/concierge/type", json={"text": "my-secret-pw"}, headers=ha).json()["ok"]
    assert c.get("/computers/concierge/screen", headers=ha).content.startswith(b"\xff\xd8")
    assert fake.calls == [("/human/type", {"text": "my-secret-pw"})]
    assert "my-secret-pw" not in (crew.data_dir / "audit.jsonl").read_text()  # typed text is never logged
    assert c.post("/computers/concierge/control", json={"take": False}, headers=hb).status_code == 403
    assert c.post("/computers/concierge/control", json={"take": False}, headers=ha).json()["controlled_by"] is None
    assert c.post("/computers/chief/control", json={"take": True}, headers=ha).status_code == 404
