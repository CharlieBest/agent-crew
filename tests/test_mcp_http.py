import shutil
import sys
import textwrap

import pytest
from fastapi.testclient import TestClient

from crew.channels.http import build_app
from crew.llm import Reply, call
from crew.mcp import MCPClient

FAKE_SERVER = textwrap.dedent('''
    import json, sys
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m: continue
        if m["method"] == "initialize": r = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}
        elif m["method"] == "tools/list": r = {"tools": [{"name": "echo", "description": "Echo", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
        elif m["method"] == "tools/call": r = {"content": [{"type": "text", "text": "echo: " + m["params"]["arguments"]["text"]}]}
        else: r = None
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
''')


@pytest.fixture
def fake_server(tmp_path):
    p = tmp_path / "fake_mcp.py"
    p.write_text(FAKE_SERVER)
    return [sys.executable, str(p)]


def test_mcp_client(fake_server):
    c = MCPClient("fake", fake_server[0], fake_server[1:])
    assert [t["name"] for t in c.tools] == ["echo"]
    assert c.call("echo", {"text": "hi"}) == "echo: hi"
    c.close()


def test_bot_uses_mcp_tool_through_policy(make_crew, fake_server):
    crew = make_crew({"chief": {"tools": ["mcp__fake__*"]}}, [{"bot": "*", "tool": "mcp__fake__*", "decision": "allow"}], {},
                     mcp={"fake": {"command": fake_server[0], "args": fake_server[1:]}})
    from crew.llm import ScriptedLLM
    crew.bots["chief"].llm = ScriptedLLM([Reply("", [call("mcp__fake__echo", text="ping")]), Reply("ok")])
    crew.handle("go")
    assert "echo: ping" in [m["content"] for m in crew.bots["chief"].llm.calls[-1] if m["role"] == "tool"]
    crew.close()


@pytest.mark.skipif(not shutil.which("fortigate-mcp"), reason="fortigate-mcp not installed")
def test_real_fortigate_mcp():
    c = MCPClient("fortigate", "fortigate-mcp", [])
    names = {t["name"] for t in c.tools}
    assert {"audit_policies", "why_blocked"} <= names or "audit_policies" in names
    assert "any" in c.call("audit_policies", {"device": "demo"}).lower()
    c.close()


def test_missing_mcp_server_is_logged_not_fatal(make_crew):
    crew = make_crew({"chief": {"tools": []}}, [], {}, mcp={"nope": {"command": "/does/not/exist"}})
    assert crew.mcp == {}
    assert any(e.get("event") == "mcp_error" for e in crew.audit.tail(5))


def test_http_channel_auth_message_audit(make_crew):
    crew = make_crew({"chief": {"tools": []}}, [], {"chief": [Reply("hello from chief")]})
    client = TestClient(build_app(crew, token="t0k"))
    assert client.get("/health").json()["status"] == "ok" and client.get("/bots").status_code == 401  # health leaks nothing
    assert client.post("/message", json={"text": "hi"}).status_code == 401
    h = {"Authorization": "Bearer t0k"}
    assert client.post("/message", json={"text": "hi"}, headers=h).json()["reply"] == "hello from chief"
    assert client.post("/message", json={"text": "hi", "bot": "ghost"}, headers=h).status_code == 404
    assert client.get("/audit", headers=h).json()["chain_ok"] is True
    crew.send("http", "pushed")
    assert client.get("/outbox", headers=h).json() == ["pushed"]
    assert client.post("/approvals/nope", json={"approved": True}, headers=h).status_code == 404


def test_demo_runs_offline(tmp_path):
    from crew.demo import run_demo
    out = run_demo(tmp_path, approve=True)
    assert "critical" in out.lower()
    assert list((tmp_path / ".crew/skills").glob("*/*/SKILL.md"))
    assert (tmp_path / "workspace/reports/client-summary.md").exists()
