import json
from datetime import datetime

import pytest

from crew.llm import Reply, ScriptedLLM, call
from crew.memory import Memory
from crew.policy import AuditLog, Policy
from crew.scheduler import Scheduler, next_run
from crew.skills import SkillLibrary
from crew.tools import safe_path

ALLOW_ALL = [{"bot": "*", "tool": "*", "decision": "allow"}]


def tool_outputs(llm: ScriptedLLM) -> list[str]:
    return [m["content"] for m in llm.calls[-1] if m["role"] == "tool"]


def test_chief_delegates_and_gets_result(make_crew):
    crew = make_crew(
        {"chief": {"tools": ["delegate"]}, "netops": {"tools": ["memory_*"]}}, ALLOW_ALL,
        {"chief": [Reply("", [call("delegate", to="netops", task="check fw")]), Reply("all good")],
         "netops": [Reply("policy 8 is any-any")]},
    )
    assert crew.handle("audit") == "all good"
    assert "netops replied:\npolicy 8 is any-any" in tool_outputs(crew.bots["chief"].llm)
    assert crew.bots["netops"].llm.calls[0][-1]["content"] == "check fw"


def test_only_chief_can_delegate_and_depth_limit(make_crew):
    crew = make_crew(
        {"chief": {"tools": ["delegate"]}, "netops": {"tools": ["delegate", "memory_*"]}}, ALLOW_ALL, {}, max_delegation_depth=0,
    )
    assert "delegate" not in crew.bots["netops"].tools  # stripped: no delegation loops
    crew.bots["chief"].llm = ScriptedLLM([Reply("", [call("delegate", to="netops", task="x")]), Reply("done")])
    crew.handle("go")
    assert "depth limit" in tool_outputs(crew.bots["chief"].llm)[0]


def test_policy_order_globs_and_args():
    p = Policy([
        {"bot": "*", "tool": "write_file", "when": {"path": "reports/*"}, "decision": "allow"},
        {"bot": "*", "tool": "write_file", "decision": "ask"},
        {"bot": "netops", "tool": "mcp__fortigate__*", "decision": "allow"},
        {"bot": "*", "tool": "send_message", "when": {"channel": "re:^tele"}, "decision": "allow"},
    ])
    assert p.decide("comms", "write_file", {"path": "reports/a.md"}).decision == "allow"
    assert p.decide("comms", "write_file", {"path": "etc/x"}).decision == "ask"
    assert p.decide("netops", "mcp__fortigate__audit_policies", {}).decision == "allow"
    assert p.decide("comms", "mcp__fortigate__audit_policies", {}).decision == "deny"
    assert p.decide("chief", "send_message", {"channel": "telegram"}).decision == "allow"
    assert p.decide("chief", "send_message", {"channel": "email"}).decision == "deny"
    with pytest.raises(ValueError):
        Policy([{"tool": "*", "decision": "maybe"}])


def test_denied_and_rejected_tools_never_run(make_crew, tmp_path):
    rules = [{"bot": "*", "tool": "write_file", "decision": "ask"}]
    crew = make_crew({"chief": {"tools": ["write_file", "read_file"]}}, rules,
                     {"chief": [Reply("", [call("write_file", path="a.txt", content="x"), call("read_file", path="a.txt")]), Reply("ok")]})
    crew.approver = lambda *a: False
    crew.handle("go")
    outs = tool_outputs(crew.bots["chief"].llm)
    assert outs[0].startswith("NOT APPROVED") and outs[1].startswith("DENIED")
    assert not (tmp_path / "ws/a.txt").exists()
    outcomes = [e.get("outcome") for e in crew.audit.tail(10) if "tool" in e and "outcome" in e]
    assert outcomes == ["rejected", "blocked"]


def test_approved_ask_runs(make_crew, tmp_path):
    crew = make_crew({"chief": {"tools": ["write_file"]}}, [{"bot": "*", "tool": "write_file", "decision": "ask"}],
                     {"chief": [Reply("", [call("write_file", path="r/a.txt", content="hi")]), Reply("ok")]})
    crew.approver = lambda *a: True
    crew.handle("go")
    assert (tmp_path / "ws/r/a.txt").read_text() == "hi"


def test_audit_chain_detects_tampering(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    for i in range(5):
        log.record(bot="b", tool="t", i=i)
    assert log.verify()[0]
    AuditLog(tmp_path / "audit.jsonl").record(bot="b", tool="t", i=5)  # reopen continues the chain
    assert log.verify()[0]
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    e = json.loads(lines[2])
    e["tool"] = "innocent"
    lines[2] = json.dumps(e)
    (tmp_path / "audit.jsonl").write_text("\n".join(lines) + "\n")
    ok, detail = log.verify()
    assert not ok and "3" in detail
    (tmp_path / "audit.jsonl").write_text("\n".join(lines[:2] + lines[3:]) + "\n")  # deleting a line also breaks it
    assert not log.verify()[0]


def test_memory_scopes_and_fts(tmp_path):
    m = Memory(tmp_path / "m.db")
    m.remember("netops", "Tattu Manchester uses SD-WAN with two ISPs")
    m.remember("shared", "Copper Lantern GM is Sam, prefers email")
    m.remember("comms", "secret comms-only note about Tattu")
    hits = m.search("tattu", ["netops", "shared"])
    assert [h["text"] for h in hits] == ["Tattu Manchester uses SD-WAN with two ISPs"]
    assert m.search("who is the GM?", ["netops", "shared"])[0]["text"].startswith("Copper")
    assert m.search('"; DROP TABLE facts; --', ["shared"]) == []  # query sanitised
    m.log_turn("s1", "chief", "user", "remember the vlan 40 issue")
    assert m.recall("vlan")[0]["session"] == "s1"


def test_memory_visible_across_bots_when_shared(make_crew):
    crew = make_crew({"chief": {"tools": ["memory_*"]}, "comms": {"tools": ["memory_*"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("memory_save", text="client prefers Tuesday change windows", shared=True)]), Reply("ok")]})
    crew.handle("note it")
    assert "Tuesday" in crew.bots["comms"].system_prompt("plan the change window for the client")


def test_self_improvement_writes_skill_then_reuses_it(make_crew, tmp_path):
    steps = [Reply("", [call("memory_search", query="a")]), Reply("", [call("memory_search", query="b")]),
             Reply("", [call("memory_search", query="c")]), Reply("", [call("memory_search", query="d")]), Reply("done"),
             Reply("", [call("create_skill", name="vlan-audit", description="Audit VLANs on a FortiGate", instructions="1. list\n2. check")])]
    crew = make_crew({"netops": {"tools": ["memory_*", "create_skill", "use_skill"]}}, ALLOW_ALL, {"netops": steps}, chief="netops")
    crew.handle("audit vlans")
    bot = crew.bots["netops"]
    assert bot.skills.get("vlan-audit") is not None
    assert "vlan-audit" in bot.system_prompt("anything")
    assert (tmp_path / ".crew/skills/netops/vlan-audit/SKILL.md").exists()
    bot.llm = ScriptedLLM([Reply("", [call("use_skill", name="vlan-audit")]), Reply("followed it")])
    bot.run("audit vlans again")
    assert "1. list" in tool_outputs(bot.llm)[0]


def test_skill_names_validated(tmp_path):
    lib = SkillLibrary([tmp_path], writable=tmp_path)
    for bad in ["../evil", "A B", "x/y", ""]:
        with pytest.raises(ValueError):
            lib.write(bad, "d", "i", "me")


def test_workspace_path_traversal_blocked(tmp_path):
    for bad in ["../x", "/etc/passwd", "a/../../x"]:
        with pytest.raises(PermissionError):
            safe_path(tmp_path, bad)
    assert safe_path(tmp_path, "reports/a.md") == (tmp_path / "reports/a.md").resolve()


def test_run_code_refuses_without_sandbox(make_crew):
    crew = make_crew({"chief": {"tools": ["run_code"]}}, ALLOW_ALL,
                     {"chief": [Reply("", [call("run_code", language="python", code="print(1)")]), Reply("ok")]})
    crew.handle("go")
    assert "sandbox" in tool_outputs(crew.bots["chief"].llm)[0].lower()


@pytest.mark.parametrize("spec,now,expected", [
    ("30m", "2026-12-16 10:00", "2026-12-16 10:30"),
    ("2h", "2026-12-16 23:00", "2026-12-17 01:00"),
    ("daily 08:00", "2026-12-16 07:59", "2026-12-16 08:00"),
    ("daily 08:00", "2026-12-16 08:00", "2026-12-17 08:00"),
    ("weekdays 07:45", "2026-12-18 09:00", "2026-12-21 07:45"),  # Fri -> Mon
    ("mon 09:00", "2026-12-16 09:00", "2026-12-21 09:00"),
    ("mon,thu 17:00", "2026-12-16 12:00", "2026-12-17 17:00"),
    ("weekends 10:00", "2026-12-16 12:00", "2026-12-19 10:00"),
])
def test_next_run(spec, now, expected):
    f = "%Y-%m-%d %H:%M"
    assert next_run(spec, datetime.strptime(now, f)) == datetime.strptime(expected, f)


@pytest.mark.parametrize("bad", ["0m", "daily 25:00", "someday 09:00", "often"])
def test_next_run_rejects(bad):
    with pytest.raises(ValueError):
        next_run(bad, datetime(2026, 12, 16))


def test_scheduler_runs_due_jobs_and_survives_errors():
    t = [datetime(2026, 12, 16, 7, 0)]
    ran = []
    s = Scheduler(lambda j: ran.append(j["name"]) if j["name"] != "boom" else 1 / 0, clock=lambda: t[0])
    s.add("brief", "daily 07:45", "x")
    s.add("boom", "30m", "y")
    assert s.tick() == []
    t[0] = datetime(2026, 12, 16, 7, 46)
    assert sorted(s.tick()) == ["boom", "brief"]
    assert ran == ["brief"] and "division" in s.jobs[1]["last_error"]
    assert s.jobs[0]["next_run"] == datetime(2026, 12, 17, 7, 45)


def test_scheduled_job_delivers_to_channel(make_crew):
    crew = make_crew({"chief": {"tools": []}}, [], {"chief": [Reply("☀ briefing")]},
                     schedule=[{"name": "brief", "every": "30m", "task": "brief me", "deliver": "telegram"}])
    sent = []
    crew.channels["telegram"] = sent.append
    crew._run_job(crew.scheduler.jobs[0])
    assert sent == ["☀ briefing"]
    assert "[scheduled task 'brief']" in crew.bots["chief"].llm.calls[0][-1]["content"]


def test_approvals_queue_resolve_and_timeout(make_crew):
    import threading
    crew = make_crew({"chief": {"tools": []}}, [], {}, approval_timeout_secs=5)
    result = {}
    th = threading.Thread(target=lambda: result.setdefault("ok", crew.approvals.request("chief", "send_message", {}, "why")))
    th.start()
    for _ in range(100):
        if crew.approvals.list():
            break
        threading.Event().wait(0.01)
    rid = crew.approvals.list()[0]["id"]
    assert crew.approvals.resolve(rid, True)
    th.join(2)
    assert result["ok"] is True and crew.approvals.list() == []
    crew.approvals.timeout = 0.05
    assert crew.approvals.request("chief", "x", {}, "") is False  # no answer = denied


def test_example_config_loads(tmp_path):
    import shutil
    from pathlib import Path

    from crew.crew import Crew
    ex = Path(__file__).resolve().parent.parent / "examples"
    shutil.copytree(ex, tmp_path / "ex")
    crew = Crew.from_file(tmp_path / "ex/crew.yaml", llm_factory=lambda spec: ScriptedLLM([Reply("hi")]))
    assert set(crew.bots) == {"chief", "netops", "analyst", "concierge", "comms"}
    assert "browser_navigate" in crew.bots["concierge"].tools and crew.computers.backend == "docker"
    assert "delegate" in crew.bots["chief"].tools and "run_code" in crew.bots["analyst"].tools
    assert "morning-briefing" in crew.bots["chief"].skills.index()
    assert crew.scheduler.jobs[0]["name"] == "morning-briefing"
    crew.close()
