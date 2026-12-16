# agent-crew

**A self-hosted team of AI agents.** A *Chief of Staff* takes your request, delegates to specialist bots (NetOps, Analyst, Comms…), and combines their results. Inspired by [Hermes Agent](https://github.com/NousResearch/hermes-agent) (memory, self-written skills, scheduled jobs, chat channels) and [OpenBot](https://github.com/CopilotKit/OpenBot) (AI coworkers whose actions are policy-gated and audited). Built so that it's safe to point at a real MSP estate.

```
 you ── Telegram / HTTP / terminal ──▶  Chief of Staff ──delegate──▶ NetOps   ── MCP ──▶ fortigate-mcp
                                            │                    ├─▶ Analyst  ── run_code ──▶ agent-sandbox
          scheduler (weekdays 07:45) ──────▶│                    └─▶ Comms    ── write_file ──▶ workspace/reports
                                            ▼
                 every tool call ──▶ policy (allow / ask / deny) ──▶ human approval ──▶ hash-chained audit log
```

![agent-crew web UI: the chief delegates to netops, every tool call streams live, and a create_skill action waits in the approvals inbox](docs/ui.png)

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
| **Parallel delegation** | `delegate_parallel` sends independent sub-tasks to several specialists at once and collects the results. |
| **Web UI** | `crew serve` opens a live console showing each tool call and delegation as it happens. It has an approvals inbox with Approve/Deny buttons, and tabs for memory (search/forget), skills (usage), jobs, undo and the audit chain. |
| **AG-UI endpoint** | `POST /agui` streams runs as [AG-UI](https://github.com/ag-ui-protocol/ag-ui) events (text, tool calls, steps per specialist, approvals as CUSTOM events), so CopilotKit/OpenBot-style front-ends can drive the crew. |
| **Slack** | Events API + interactive Approve/Deny buttons. Every request is verified with the signing secret (with replay protection), retries are de-duplicated, there's a channel/user allow-list, and each Slack thread is one conversation. |
| **Undo any write** | Every `write_file` is snapshotted first. `crew undo` or the UI restores the old version, or removes a file the bot created. |
| **Token budgets** | Daily limits per bot and for the whole crew, stored in SQLite (they survive restarts). A bot stops cleanly when it's over its limit. |
| **Web search + safe fetch** | Brave, Tavily or SearXNG. `http_get` returns readable text and blocks private, loopback and metadata IPs, including on every redirect hop (SSRF). |
| **Skill curator** | Tracks skill usage, refuses near-duplicate skills ("improve the existing one instead"), and `crew skills curate` archives bot-written skills that have gone stale. Human-written skills are never touched. |
| **Hooks & plugins** | `pre_tool` can veto or rewrite arguments and `post_tool` can redact results. A plugin is a `.py` file with `register(crew)` that can add tools, hooks, event subscribers or channels. |
| **Context files** | `USER.md` / `AGENTS.md` are shared with every bot. |
| **Training-data export** | `record_trajectories: true` → `crew export out.jsonl` writes clean runs only, in OpenAI fine-tuning format (for distillation or eval cases). |
| **Keyed audit** | Set `audit_key_env` to make links HMAC-SHA256, so editing the file *and* recomputing the hashes is still detected. `crew audit head` gives an anchor you can store elsewhere. |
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
crew serve                          # web UI on http://127.0.0.1:8095 + AG-UI + Slack + Telegram + scheduler
crew undo                           # list recent bot writes;  crew undo <id> restores one
crew skills curate --stale-days 60  # dry run; --apply to archive
crew usage                          # tokens per bot per day
crew export runs.jsonl              # clean runs → fine-tuning / eval data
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

HTTP API (bearer token): `POST /message`, `GET /events` (SSE), `POST /agui` (AG-UI SSE), `GET /bots`, `GET|POST /approvals`, `GET /memory?q=`, `DELETE /memory/{id}`, `GET /skills`, `GET /schedule`, `GET /usage`, `GET /snapshots`, `POST /snapshots/{id}/restore`, `GET /audit`, `GET /outbox`. Slack: `POST /slack/events`, `POST /slack/interactions` (signature-verified).

A plugin, e.g. `plugins/halo.py`:

```python
from crew.tools import Tool, obj

def register(crew):
    crew.add_tool(Tool("halo_ticket", "Look up a HaloPSA ticket", obj({"id": {"type": "integer"}}, ["id"]),
                       lambda bot, id: halo_api(f"/tickets/{id}")))       # still goes through the policy gateway

    @crew.on("post_tool")
    def redact(bot, tool, args, result):
        return result.replace(os.environ["HALO_SECRET"], "[REDACTED]")
```

## vs Hermes Agent and OpenBot

| | agent-crew | Hermes Agent | OpenBot |
|---|---|---|---|
| Multi-agent team with a coordinator | ✅ chief + specialists, parallel | ✅ child agents | ✅ coworkers |
| Policy before each action + audit after | ✅ allow/ask/deny, arg rules, keyed hash chain | ⚠️ approvals, snapshots | ✅ core feature |
| Self-written skills + curator | ✅ | ✅ (plus a Skills Hub) | ➖ |
| Memory | ✅ SQLite FTS | ✅ plus external providers | ✅ per-project context |
| Each agent gets its own browser/computer | ❌ (code runs in agent-sandbox) | ✅ browser, computer use | ✅ core feature |
| Channels | Web UI, Slack, Telegram, HTTP, CLI | many (Telegram, Discord, Slack, WhatsApp, SMS…) | web, desktop, mobile, Slack |
| Voice / images / vision | ❌ | ✅ | ➖ |
| Multi-user, RBAC, Kubernetes | ❌ single team | ➖ | ✅ |
| Small enough to read in an afternoon | ✅ ~2k lines | ❌ | ❌ |

## Design notes

- **Deny by default, approve by exception.** Bots are told when something was denied or rejected and told not to retry it, and that is also recorded.
- **Context isolation.** A delegated bot only sees the task text the chief writes for it, so the chief has to brief it properly. That's a good habit, and it limits prompt-injection spread.
- **Workspace jail.** File tools resolve paths and refuse anything outside `workspace/`.
- **Skills are data.** Bot-written skills live in `.crew/skills/<bot>/` apart from human-written `skills/`, so they're easy to review, diff or delete.
- Pairs with the rest of the portfolio: [llm-redteam](https://github.com/CharlieBest/llm-redteam) can attack a crew over the HTTP channel, [llm-eval-harness](https://github.com/CharlieBest/llm-eval-harness) can score it, and [llm-observability](https://github.com/CharlieBest/llm-observability) can trace it through llm-router.

## Tests

`pytest -q` runs 60 tests: parallel delegation timing, event traces, budgets that survive a restart, undo, hooks and plugins, the curator, SSRF (including redirects to metadata IPs), Brave search parsing, keyed-audit tamper detection, trajectory export, the AG-UI event order, Slack signatures, replay, dedupe and approval buttons, the web API, plus delegation and depth limits, policy ordering, globs and argument rules, deny/reject paths that never execute, audit-chain tamper detection, memory scoping and FTS, skill self-creation and reuse, path traversal, scheduler parsing and delivery, the approval queue and timeout, the MCP client against a fake server (and the real fortigate-mcp if it's installed), HTTP auth, and the offline demo.

MIT licensed.
