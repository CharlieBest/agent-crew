# agent-crew

**A self-hosted team of AI agents.** A *Chief of Staff* takes your request, delegates to specialist bots (NetOps, Analyst, Comms…), and combines their results. Inspired by [Hermes Agent](https://github.com/NousResearch/hermes-agent) (memory, self-written skills, scheduled jobs, chat channels) and [OpenBot](https://github.com/CopilotKit/OpenBot) (AI coworkers whose actions are policy-gated and audited). Built so that it's safe to point at a real MSP estate.

```
 you ── Telegram / HTTP / terminal ──▶  Chief of Staff ──delegate──▶ NetOps   ── MCP ──▶ fortigate-mcp
                                            │                    ├─▶ Analyst  ── run_code ──▶ agent-sandbox
          scheduler (weekdays 07:45) ──────▶│                    └─▶ Comms    ── write_file ──▶ workspace/reports
                                            ▼
                 every tool call ──▶ policy (allow / ask / deny) ──▶ human approval ──▶ hash-chained audit log
```

## What it does

| | |
|---|---|
| **Crew of bots** | Each bot has a role, a "soul" (style and rules), its own model, and its own tool allow-list. Only the chief can `delegate`, with a depth limit, so there are no loops. |
| **Policy gateway** | Every tool call is checked against ordered rules: bot glob, tool glob, and argument conditions (`path: reports/*`, `channel: re:^telegram$`). The result is `allow`, `ask` (a human approves in the terminal, over HTTP or with Telegram buttons; no answer means denied) or `deny`. The default is **deny**. |
| **Tamper-evident audit** | Every decision and result goes to a SHA-256 hash-chained JSONL log. `crew audit verify` detects edited or deleted lines. |
| **Memory** | SQLite FTS5 facts, private per bot or `shared` with the team, plus full-text recall of past conversations. Relevant facts are injected into each prompt. |
| **Self-improving skills** | After a multi-step task, a bot can write a `SKILL.md` procedure for next time (Claude-style skills format). Skill creation is a policy action, so you can require approval. |
| **MCP tools** | Any stdio MCP server becomes tools (`mcp__<server>__<tool>`). For example, [fortigate-mcp](https://github.com/CharlieBest/fortigate-mcp) for read-only firewall audits. |
| **Safe code execution** | `run_code` only runs inside [agent-sandbox](https://github.com/CharlieBest/agent-sandbox) (namespaces, Landlock, seccomp). It refuses if no sandbox is configured, and it never runs on the host. |
| **Scheduling** | `30m`, `daily 08:00`, `weekdays 07:45`, `mon,thu 17:00`. Output is delivered to a channel, and bots can schedule jobs (policy-gated). |
| **Channels** | Terminal REPL, an HTTP API (bearer token, approvals, outbox, audit, memory), and Telegram (long polling, chat allow-list required). |
| **Any model** | Anthropic native, or anything OpenAI-compatible: OpenAI, DeepSeek, Groq, Mistral, Together, OpenRouter, Ollama, or [llm-router](https://github.com/CharlieBest/llm-router) for cost-based routing. Each bot can use a different model. |

## Try it (no API key)

```bash
pip install -e .
crew demo          # scripted models: chief → netops (FortiGate MCP if installed) → comms, skill written, approvals
crew demo --deny   # same, with every approval rejected - watch the gateway block them
```

```
--- audit log ---
  netops  memory_search                      allow → ok
  netops  mcp__fortigate__audit_policies     allow → ok
  netops  memory_save                        allow → ok
  netops  write_file                         allow → ok
  netops  create_skill                       ask   → ok
  chief   delegate                           allow → ok
  comms   write_file                         allow → ok
  chief   delegate                           allow → ok
  chief   send_message                       ask   → ok
skills written by the crew: ['.crew/skills/netops/fortigate-quarterly-audit/SKILL.md']
```

## Run your own

```bash
crew init                           # writes crew.yaml (MSP ops example: chief, netops, analyst, comms)
export ANTHROPIC_API_KEY=...        # or DEEPSEEK_API_KEY / OPENAI_API_KEY / an Ollama model
crew chat                           # terminal; approvals prompt inline
crew run "Summarise yesterday's firewall alerts for Tattu" --bot netops
crew serve                          # HTTP on 127.0.0.1:8095 + Telegram + scheduler
crew audit verify
```

A policy, from [`examples/crew.yaml`](examples/crew.yaml):

```yaml
policy:
  default: deny
  rules:
    - {bot: netops, tool: "mcp__fortigate__*", decision: allow}       # read-only firewall tools
    - {bot: analyst, tool: run_code, decision: allow}                 # sandboxed
    - {bot: "*", tool: write_file, when: {path: "reports/*"}, decision: allow}
    - {bot: "*", tool: write_file, decision: ask, reason: writing outside reports/}
    - {bot: "*", tool: create_skill, decision: ask, reason: new skills change future behaviour}
```

HTTP API: `POST /message {text, session?, bot?}`, `GET /approvals`, `POST /approvals/{id} {approved}`, `GET /outbox`, `GET /audit`, `GET /memory?q=`, `GET /health`.

## Design notes

- **Deny by default, approve by exception.** Bots are told when something was denied or rejected and told not to retry it, and that is also recorded.
- **Context isolation.** A delegated bot only sees the task text the chief writes for it, so the chief has to brief it properly. That's a good habit, and it limits prompt-injection spread.
- **Workspace jail.** File tools resolve paths and refuse anything outside `workspace/`.
- **Skills are data.** Bot-written skills live in `.crew/skills/<bot>/` apart from human-written `skills/`, so they're easy to review, diff or delete.
- Pairs with the rest of the portfolio: [llm-redteam](https://github.com/CharlieBest/llm-redteam) can attack a crew over the HTTP channel, [llm-eval-harness](https://github.com/CharlieBest/llm-eval-harness) can score it, and [llm-observability](https://github.com/CharlieBest/llm-observability) can trace it through llm-router.

## Tests

`pytest -q` runs 34 tests: delegation and depth limits, policy ordering, globs and argument rules, deny/reject paths that never execute, audit-chain tamper detection, memory scoping and FTS, skill self-creation and reuse, path traversal, scheduler parsing and delivery, the approval queue and timeout, the MCP client against a fake server (and the real fortigate-mcp if it's installed), HTTP auth, and the offline demo.

MIT licensed.
