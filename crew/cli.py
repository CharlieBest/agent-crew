"""crew - command line.

  crew init                 write an example crew.yaml
  crew chat                 talk to the Chief of Staff in the terminal (inline approvals)
  crew run "task" [--bot]   one-shot task
  crew serve                web UI + HTTP/AG-UI API + Slack + Telegram + scheduler
  crew audit verify|tail|head   check the hash-chained audit log
  crew skills [stats|curate]    list skills, usage, archive stale bot-written ones
  crew undo [snapshot]      list recent file writes, or restore one
  crew usage                token usage per bot (and budgets)
  crew export out.jsonl     recorded runs as fine-tuning / eval data
  crew demo                 offline demo, no API key needed
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from .policy import cli_approver

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "crew.yaml"


def load(path: str):
    from .crew import Crew

    if not Path(path).exists():
        sys.exit(f"{path} not found - run `crew init` first")
    return Crew.from_file(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="crew", description="A self-hosted team of AI agents with a Chief of Staff")
    ap.add_argument("-c", "--config", default="crew.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sub.add_parser("chat")
    r = sub.add_parser("run")
    r.add_argument("task")
    r.add_argument("--bot")
    sub.add_parser("serve")
    a_ = sub.add_parser("audit")
    a_.add_argument("action", choices=["verify", "tail", "head"])
    a_.add_argument("-n", type=int, default=20)
    sk = sub.add_parser("skills")
    sk.add_argument("action", nargs="?", choices=["list", "stats", "curate"], default="list")
    sk.add_argument("--stale-days", type=float, default=60)
    sk.add_argument("--apply", action="store_true", help="actually archive (default is a dry run)")
    u = sub.add_parser("undo")
    u.add_argument("snapshot", nargs="?")
    sub.add_parser("usage")
    us = sub.add_parser("users", help="manage people who can use the crew")
    us.add_argument("action", choices=["list", "add", "remove", "rotate", "set"])
    us.add_argument("name", nargs="?")
    us.add_argument("--role", choices=["viewer", "operator", "admin"])
    us.add_argument("--bots", help="comma-separated bot names or globs (default: all)")
    us.add_argument("--no-approve", action="store_true", help="can't approve actions")
    us.add_argument("--disable", action="store_true")
    us.add_argument("--enable", action="store_true")
    ex = sub.add_parser("export")
    ex.add_argument("out")
    ex.add_argument("--bot")
    ex.add_argument("--all", action="store_true", help="include runs that hit errors, denials or limits")
    d = sub.add_parser("demo")
    d.add_argument("--deny", action="store_true", help="deny approval requests to see the policy gateway block them")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        if Path(a.config).exists():
            sys.exit(f"{a.config} already exists")
        shutil.copy(EXAMPLE, a.config)
        print(f"wrote {a.config} - edit the model, bots and policy, then `crew chat`")
        return 0

    if a.cmd == "demo":
        from .demo import run_demo

        base = Path(tempfile.mkdtemp(prefix="crew-demo-"))
        print(f"demo workspace: {base}\n")
        print(run_demo(base, approve=not a.deny))
        print("\n--- audit log ---")
        for line in (base / ".crew/audit.jsonl").read_text().splitlines():
            e = json.loads(line)
            if "tool" in e:
                print(f"  {e['bot']:<7} {e['tool']:<34} {e.get('decision', ''):<5} → {e.get('outcome', e.get('approved'))}")
        skills = list((base / ".crew/skills").glob("*/*/SKILL.md"))
        print(f"\nskills written by the crew: {[str(s.relative_to(base)) for s in skills] or 'none'}")
        return 0

    crew = load(a.config)
    try:
        if a.cmd == "chat":
            crew.approver = cli_approver
            crew.channels["console"] = lambda t: print(f"\n📨 {t}")
            session = None
            print(f"crew: {', '.join(crew.bots)} (chief: {crew.chief_name}). Ctrl-D to exit.")
            history: list[dict] = []
            while True:
                try:
                    msg = input("\nyou › ").strip()
                except EOFError:
                    break
                if not msg:
                    continue
                reply = crew.chief.run(msg, session=session, history=history[-10:])
                session = crew.chief.session
                history += [{"role": "user", "content": msg}, {"role": "assistant", "content": reply}]
                print(f"\n{crew.chief_name} › {reply}")
        elif a.cmd == "run":
            crew.approver = cli_approver if sys.stdin.isatty() else crew.approver
            print(crew.handle(a.task, bot=a.bot))
        elif a.cmd == "serve":
            import os

            import uvicorn

            from .channels.http import build_app

            crew.approver = crew.approvals.request
            ch = crew.config.get("channels") or {}
            slack = None
            if ch.get("slack"):
                from .channels.slack import Slack

                sc = ch["slack"]
                slack = Slack(crew, os.environ[sc.get("token_env", "SLACK_BOT_TOKEN")], os.environ[sc.get("signing_secret_env", "SLACK_SIGNING_SECRET")],
                              sc.get("allowed_channels", []), sc.get("allowed_users"), sc.get("approvals_channel"))
                print("slack: /slack/events + /slack/interactions")
            tg = ch.get("telegram")
            if tg:
                import threading

                from .channels.telegram import Telegram
                bot = Telegram(crew, os.environ[tg.get("token_env", "TELEGRAM_BOT_TOKEN")], tg.get("allowed_chat_ids", []))
                threading.Thread(target=bot.run_forever, daemon=True).start()
                print("telegram: polling")
            crew.scheduler.start()
            http = ch.get("http") or {}
            host, port = (os.getenv("CREW_LISTEN") or http.get("listen") or "127.0.0.1:8095").rsplit(":", 1)
            token = os.getenv(http["token_env"]) if http.get("token_env") else None
            if not (token or crew.users.count() or crew.auth_cfg.get("trusted_header")) and host not in ("127.0.0.1", "localhost", "::1"):
                sys.exit(f"refusing to listen on {host} with no users or token - run `crew users add <you> --role admin` or set channels.http.token_env")
            print(f"web UI: http://{host}:{port}  ·  AG-UI: POST /agui  ·  jobs: {[j['name'] for j in crew.scheduler.jobs]}")
            uvicorn.run(build_app(crew, token, slack), host=host, port=int(port), log_level="warning")
        elif a.cmd == "audit":
            if a.action == "verify":
                ok, detail = crew.audit.verify()
                print(("✅ " if ok else "❌ ") + detail)
                return 0 if ok else 1
            if a.action == "head":
                print(json.dumps(crew.audit.head()))
                return 0
            for e in crew.audit.tail(a.n):
                print(json.dumps(e))
        elif a.cmd == "skills":
            if a.action == "list":
                for name, b in crew.bots.items():
                    print(f"{name}:\n" + "\n".join("  " + line for line in b.skills.index().splitlines()))
            elif a.action == "stats":
                import datetime as dt

                for k, v in sorted(crew.curator.stats().items(), key=lambda kv: -kv[1]["uses"]):
                    print(f"  {k:<36} {v['uses']:>4} uses  last {dt.datetime.fromtimestamp(v['last_used']):%Y-%m-%d %H:%M}")
            else:
                moved = crew.curator.archive_stale(a.stale_days, dry_run=not a.apply)
                verb = "archived" if a.apply else "would archive (use --apply)"
                print(f"{verb} {len(moved)} bot-written skills unused for {a.stale_days:g}+ days: {moved}")
        elif a.cmd == "undo":
            if not a.snapshot:
                for sn in crew.snapshots.list(20):
                    print(f"  {sn['id']}  {sn['bot']:<8} {'changed' if sn['existed'] else 'created'} {sn['path']}")
            else:
                print(crew.snapshots.restore(a.snapshot))
                crew.audit.record(event="snapshot_restore", snapshot=a.snapshot, by="cli")
        elif a.cmd == "users":
            if a.action == "list":
                for u in crew.users.list():
                    flags = ("" if u["can_approve"] else " no-approve") + (" DISABLED" if u["disabled"] else "")
                    print(f"  {u['name']:<20} {u['role']:<9} bots={','.join(u['bots'])}{flags}")
                return 0
            if not a.name:
                sys.exit("give a user name")
            bots = [b.strip() for b in a.bots.split(",")] if a.bots else None
            if a.action == "add":
                tok = crew.users.add(a.name, a.role or "operator", bots, not a.no_approve)
                crew.audit.record(event="user_added", user=a.name, role=a.role or "operator", by="cli")
                print(f"added {a.name}. Token (shown once - store it in your password manager):\n{tok}")
            elif a.action == "rotate":
                print(crew.users.rotate(a.name))
                crew.audit.record(event="user_token_rotated", user=a.name, by="cli")
            elif a.action == "remove":
                print("removed" if crew.users.remove(a.name) else "no such user")
                crew.audit.record(event="user_removed", user=a.name, by="cli")
            else:
                crew.users.update(a.name, a.role, bots, False if a.no_approve else None, True if a.disable else (False if a.enable else None))
                crew.audit.record(event="user_updated", user=a.name, by="cli")
                print("updated")
        elif a.cmd == "usage":
            for r in crew.budget.report():
                lim = f" / {r['limit']:,}" if r["limit"] else ""
                print(f"  {r['day']}  {r['bot']:<10} {r['prompt_tokens'] + r['completion_tokens']:>10,}{lim} tokens  {r['calls']} calls")
        elif a.cmd == "export":
            from .export import export_trajectories

            n = export_trajectories(crew.trajectories_path, Path(a.out), bot=a.bot, only_ok=not a.all)
            print(f"wrote {n} conversations to {a.out}")
    finally:
        crew.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
