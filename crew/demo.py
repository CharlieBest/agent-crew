"""Offline demo: scripted models show the whole loop with no API key -
Chief delegates -> NetOps uses the FortiGate MCP server (if installed) -> writes a skill -> Comms drafts a report."""

from __future__ import annotations

import shutil
from pathlib import Path

from .llm import Reply, ScriptedLLM, call


def last_tool_output(messages: list[dict]) -> str:
    return next((m["content"] for m in reversed(messages) if m["role"] == "tool"), "")


def scripted(has_fortigate: bool) -> dict[str, ScriptedLLM]:
    netops_steps = [
        Reply("", [call("memory_search", query="fortigate audit preferences")]),
        Reply("", [call("mcp__fortigate__audit_policies", device="demo")]) if has_fortigate
        else Reply("", [call("read_file", path="notes/firewall.txt")]),
        Reply("", [call("memory_save", text="Manchester FW (demo) has an any-any rule (policy 8) and RDP open to the internet (policy 7) - flagged Dec 2026", shared=True)]),
        Reply("", [call("write_file", path="reports/fw-audit-findings.md", content="placeholder")]),
        lambda msgs, tools: Reply("Audit done. CRITICAL: policy 8 'any any' allows all traffic. HIGH: policy 7 exposes RDP to the internet; "
                                  "wan2 allows HTTPS/SSH admin. Findings saved to reports/fw-audit-findings.md."),
        Reply("", [call("create_skill", name="fortigate-quarterly-audit",
                        description="Run and write up a quarterly FortiGate security audit for a client site",
                        instructions="1. memory_search for the client's known exceptions.\n2. audit_policies on each device.\n"
                                     "3. Group findings by risk; internet-exposed first.\n4. Save notable findings to shared memory.\n"
                                     "5. Write reports/<client>-fw-audit.md and hand to comms for the client version.")]),
    ]
    return {
        "chief": ScriptedLLM([
            Reply("", [call("delegate", to="netops", task="Audit the demo FortiGate and summarise the risks, most serious first.")]),
            lambda msgs, tools: Reply("", [call("delegate", to="comms", task="Write a short client-friendly summary of these firewall findings "
                                                "for the Copper Lantern GM and email-ready:\n" + last_tool_output(msgs)[:1500])]),
            Reply("", [call("send_message", channel="console", text="Firewall audit finished - client summary drafted for approval.")]),
            lambda msgs, tools: Reply("Done. NetOps found 1 critical and 2 high issues on the demo firewall; Comms drafted the client summary "
                                      "(reports/client-summary.md). The 'send to client' step needs your approval."),
        ], "chief"),
        "netops": ScriptedLLM(netops_steps, "netops"),
        "comms": ScriptedLLM([
            Reply("", [call("write_file", path="reports/client-summary.md",
                            content="Hi Sam,\n\nOur review of the Manchester firewall found two settings that make the network easier to attack "
                                    "than it should be. We'd like to fix both this week during a quiet period...\n")]),
            Reply("Drafted reports/client-summary.md - plain English, two fixes, asks for a change window."),
        ], "comms"),
    }


DEMO_CONFIG = {
    "workspace": "workspace",
    "data_dir": ".crew",
    "self_improve": True,
    "bots": {
        "chief": {"role": "Chief of Staff: plans, delegates to specialists, combines results, asks the human when needed",
                  "tools": ["delegate", "memory_*", "send_message", "use_skill"]},
        "netops": {"role": "Network engineer for the FortiGate estate (read-only)",
                   "tools": ["mcp__fortigate__*", "memory_*", "use_skill", "create_skill", "write_file", "read_file"]},
        "comms": {"role": "Writes client-facing emails and reports", "tools": ["write_file", "read_file", "use_skill", "memory_*"]},
    },
    "policy": {"default": "deny", "rules": [
        {"bot": "*", "tool": "memory_*", "decision": "allow"},
        {"bot": "*", "tool": "use_skill", "decision": "allow"},
        {"bot": "*", "tool": "read_file", "decision": "allow"},
        {"bot": "chief", "tool": "delegate", "decision": "allow"},
        {"bot": "netops", "tool": "mcp__fortigate__*", "decision": "allow"},
        {"bot": "*", "tool": "write_file", "when": {"path": "reports/*"}, "decision": "allow"},
        {"bot": "*", "tool": "create_skill", "decision": "ask", "reason": "new skills change future behaviour"},
        {"bot": "*", "tool": "send_message", "decision": "ask"},
    ]},
}


def run_demo(base: Path, approve: bool = True) -> str:
    from .crew import Crew

    base.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEMO_CONFIG)
    has_fg = shutil.which("fortigate-mcp") is not None
    if has_fg:
        cfg["mcp"] = {"fortigate": {"command": "fortigate-mcp", "args": []}}
    else:
        (base / "workspace/notes").mkdir(parents=True, exist_ok=True)
        (base / "workspace/notes/firewall.txt").write_text("policy 8 any-any accept; policy 7 RDP from wan1; wan2 admin https ssh\n")
    llms = scripted("mcp" in cfg)
    crew = Crew(cfg, base_dir=base, llm_factory=lambda spec: None)  # replaced below
    for name, bot in crew.bots.items():
        bot.llm = llms[name]
    crew.approver = lambda bot, tool, args, reason: approve
    printed: list[str] = []
    crew.channels["console"] = printed.append
    out = crew.handle("Audit the Manchester firewall and get a client-friendly summary ready.")
    crew.close()
    return out
