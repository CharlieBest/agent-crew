"""crew - command line.

  crew init                 write an example crew.yaml
  crew chat                 talk to the Chief of Staff in the terminal (inline approvals)
  crew run "task" [--bot]   one-shot task
  crew serve                HTTP API + Telegram + scheduler
  crew audit verify|tail    check the hash-chained audit log
  crew skills               list skills each bot can use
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
    a_.add_argument("action", choices=["verify", "tail"])
    a_.add_argument("-n", type=int, default=20)
    sub.add_parser("skills")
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
            tg = ch.get("telegram")
            if tg:
                import threading

                from .channels.telegram import Telegram
                bot = Telegram(crew, os.environ[tg.get("token_env", "TELEGRAM_BOT_TOKEN")], tg.get("allowed_chat_ids", []))
                threading.Thread(target=bot.run_forever, daemon=True).start()
                print("telegram: polling")
            crew.scheduler.start()
            http = ch.get("http") or {}
            host, port = (http.get("listen") or "127.0.0.1:8095").rsplit(":", 1)
            token = os.getenv(http["token_env"]) if http.get("token_env") else None
            print(f"http: http://{host}:{port}  jobs: {[j['name'] for j in crew.scheduler.jobs]}")
            uvicorn.run(build_app(crew, token), host=host, port=int(port), log_level="warning")
        elif a.cmd == "audit":
            if a.action == "verify":
                ok, detail = crew.audit.verify()
                print(("✅ " if ok else "❌ ") + detail)
                return 0 if ok else 1
            for e in crew.audit.tail(a.n):
                print(json.dumps(e))
        elif a.cmd == "skills":
            for name, b in crew.bots.items():
                print(f"{name}:\n" + "\n".join("  " + line for line in b.skills.index().splitlines()))
    finally:
        crew.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
