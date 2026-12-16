# agent-crew

**A self-hosted team of AI agents.** A *Chief of Staff* takes your request, delegates to specialist bots (NetOps, Analyst, Comms…), and combines their results. Inspired by [Hermes Agent](https://github.com/NousResearch/hermes-agent) (memory, self-written skills, scheduled jobs, chat channels) and [OpenBot](https://github.com/CopilotKit/OpenBot) (AI coworkers whose actions are policy-gated and audited). Built so that it's safe to point at a real MSP estate.

```
 you ── Telegram / HTTP / terminal ──▶  Chief of Staff ──delegate──▶ NetOps   ── MCP ──▶ fortigate-mcp
                                            │                    ├─▶ Analyst  ── run_code ──▶ agent-sandbox
          scheduler (weekdays 07:45) ──────▶│                    └─▶ Comms    ── write_file ──▶ workspace/reports
                                            ▼
                 every tool call ──▶ policy (allow / ask / deny) ──▶ human approval ──▶ hash-chained audit log
```

![agent-crew: the concierge bot uses its own browser on a booking portal. It refuses to type into the password field, and an admin takes over the bot's computer from the UI](docs/ui-computer.png)

![Multi-user approvals: sam asked, so under the four-eyes rule someone else (charlie, admin) has to approve the client message](docs/ui-rbac.png)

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
| **Each agent gets its own computer** | A bot with `computer: true` gets a real Chromium browser with a **persistent profile**, so sign-ins survive restarts. It also gets its own disk and a shell. In production these run in its own hardened container (Docker) or StatefulSet (Kubernetes): non-root, read-only root, all capabilities dropped, its own volume, and only the crew can reach its API. Tools: `browser_navigate/snapshot/click/type/press/back` and `computer_shell/read_file/write_file/list_files`. |
| **Guards next to the browser** | Every request the page makes is checked against private, loopback and metadata IPs (not just navigations). Bots are **never** allowed to type into password, card or one-time-code fields. A human does that. |
| **Human takeover** | The UI's Computers tab shows a live view of each bot's browser. *Take control* pauses the bot's browser tools. You can click on the screen, type (never logged), scroll or go to a URL, e.g. to sign it in, and then *Hand back*. |
| **Many users and permissions** | Roles are viewer, operator and admin. Each person can be limited to certain bots (globs), and can be allowed or not allowed to approve. Bots can be `private` (owner + admins only). Users can't join each other's conversations, and the live event stream only shows your own sessions. **Four-eyes**: nobody can approve an action their own request caused. Tokens are shown once and stored as hashes. SSO works via `auth.trusted_header` (oauth2-proxy / Entra ID) from trusted proxy IPs only. Every human action is audited with the person's name. |
| **Kubernetes** | Helm chart: the crew Deployment plus one StatefulSet + PVC + Service + **NetworkPolicy** per computer. Only the crew may call a computer, and a computer may only reach public IPs on 80/443. It also includes per-bot tokens in a Secret that survives upgrades, restricted pod security, an optional Ingress, and `docker-compose.yml` for single-host installs. |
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

## Deploy

```bash
# Kubernetes
kubectl create secret generic crew-env --from-literal=ANTHROPIC_API_KEY=sk-...
helm install crew deploy/helm/agent-crew --set existingSecret=crew-env
kubectl exec deploy/crew-agent-crew -- crew -c /config/crew.yaml users add charlie --role admin   # token shown once

# One server
docker compose up -d && docker compose exec crew crew -c /config/crew.yaml users add charlie --role admin
```

People:

```bash
crew users add sam --role operator --bots "chief,net*"     # can chat to and approve for those bots
crew users add auditor --role viewer --no-approve
crew users set sam --disable                               # token stops working at once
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
| Each agent gets its own browser/computer | ✅ container/StatefulSet, persistent profile, takeover | ✅ browser, computer use | ✅ core feature |
| Channels | Web UI, Slack, Telegram, HTTP, CLI | many (Telegram, Discord, Slack, WhatsApp, SMS…) | web, desktop, mobile, Slack |
| Voice / images / vision | ❌ | ✅ | ➖ |
| Multi-user, RBAC, Kubernetes | ✅ roles, per-bot access, four-eyes, Helm | ➖ | ✅ |
| Desktop & mobile apps | ❌ web UI only | ✅ | ✅ |
| Small enough to read in an afternoon | ✅ ~3.5k lines | ❌ | ❌ |

## Design notes

- **Deny by default, approve by exception.** Bots are told when something was denied or rejected and told not to retry it, and that is also recorded.
- **Context isolation.** A delegated bot only sees the task text the chief writes for it, so the chief has to brief it properly. That's a good habit, and it limits prompt-injection spread.
- **Workspace jail.** File tools resolve paths and refuse anything outside `workspace/`.
- **Skills are data.** Bot-written skills live in `.crew/skills/<bot>/` apart from human-written `skills/`, so they're easy to review, diff or delete.
- Pairs with the rest of the portfolio: [llm-redteam](https://github.com/CharlieBest/llm-redteam) can attack a crew over the HTTP channel, [llm-eval-harness](https://github.com/CharlieBest/llm-eval-harness) can score it, and [llm-observability](https://github.com/CharlieBest/llm-observability) can trace it through llm-router.

## Tests

`pytest -q` runs 75 tests, and the browser ones use a **real Chromium** against a real local site. They cover: a bot browsing, searching and submitting a form; password, card and code fields refused; no shell on dev computers; screenshots; takeover pausing the bot; the profile persisting; SSRF and auth on the computer server; the RBAC matrix (roles, private bots, session hijack, four-eyes, who can approve, disabled users, SSO header only from trusted proxies, dev mode switching off); and computer takeover permissions (typed text never logged). `CREW_DOCKER_TESTS=1` adds a real hardened-container computer test (uid 10002, read-only root, cap-drop ALL, metadata IP blocked, volume persisting across crew restarts). CI also builds both images, validates the chart with kubeconform, and installs it on a kind cluster for a smoke test. Also covered: parallel delegation timing, event traces, budgets that survive a restart, undo, hooks and plugins, the curator, SSRF (including redirects to metadata IPs), Brave search parsing, keyed-audit tamper detection, trajectory export, the AG-UI event order, Slack signatures, replay, dedupe and approval buttons, the web API, plus delegation and depth limits, policy ordering, globs and argument rules, deny/reject paths that never execute, audit-chain tamper detection, memory scoping and FTS, skill self-creation and reuse, path traversal, scheduler parsing and delivery, the approval queue and timeout, the MCP client against a fake server (and the real fortigate-mcp if it's installed), HTTP auth, and the offline demo.

MIT licensed.
