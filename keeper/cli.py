"""`python -m keeper <command>`: run the daemon, or poke at its state from another terminal.

    run        start the always-on daemon (worker + ticker + dashboard)
    send TEXT  put a message in the inbox as the owner (console channel)
    status     one-line health check            events [-f]   the audit log (-f follows it)
    inbox | outbox | timers | approvals          tables
    approve N | deny N                            answer a permission request
    memory [FILE]                                 show the memory files
    web        dashboard only (no worker)         mcp --thread T  stdio MCP server for CLI agents
    doctor     check that the chosen brain can run
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

from .config import Config
from .when import describe


def _keeper(args, brain=None):
    from .daemon import Keeper
    cfg = Config.load(args.config, brain=args.brain)
    return Keeper(cfg, brain=brain, echo=True)


def _table(rows: list[dict], cols: list[str]) -> None:
    if not rows:
        print("(empty)")
        return
    for r in rows:
        cells = []
        for c in cols:
            v = r.get(c)
            if c in ("created", "next_run", "sent", "ts", "decided") and v:
                v = describe(v)[5:]
            cells.append(str(v if v is not None else "")[:70])
        print("  ".join(cells))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="keeper", description="a minimal always-on agent harness")
    ap.add_argument("--config", help="path to keeper.json (default: config/keeper.json)")
    ap.add_argument("--home", help="state folder (default: ./state, or $KEEPER_HOME)")
    ap.add_argument("--brain", choices=["scripted", "claude", "command"], help="override the configured brain")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--no-web", action="store_true")
    s = sub.add_parser("send")
    s.add_argument("text", nargs="+")
    s.add_argument("--as", dest="who", default="console:owner", help="source:sender (default console:owner)")
    for name in ("status", "inbox", "outbox", "timers", "approvals", "web", "doctor"):
        sub.add_parser(name)
    e = sub.add_parser("events")
    e.add_argument("-f", "--follow", action="store_true")
    e.add_argument("-n", type=int, default=25)
    for name in ("approve", "deny"):
        sub.add_parser(name).add_argument("id", type=int)
    m = sub.add_parser("memory")
    m.add_argument("file", nargs="?")
    mc = sub.add_parser("mcp")
    mc.add_argument("--thread", default=os.environ.get("KEEPER_THREAD", "console:owner"))
    args = ap.parse_args(argv)
    if args.home:
        os.environ["KEEPER_HOME"] = os.path.abspath(args.home)

    if args.cmd == "run":
        from .brains import make_brain
        cfg = Config.load(args.config, brain=args.brain)
        from .daemon import Keeper
        k = Keeper(cfg, brain=make_brain(cfg))
        if not args.no_web:
            from .web import serve
            serve(k)
            print(f"dashboard: http://{cfg.web_host}:{cfg.web_port}/", flush=True)
        print(f"keeper running: brain={k.brain.name} home={cfg.home} (Ctrl-C stops after the current turn)", flush=True)
        asyncio.run(k.run_forever())
        return

    if args.cmd == "mcp":
        from .mcp_stdio import serve
        serve(_keeper(args), args.thread)
        return

    k = _keeper(args)
    if args.cmd == "send":
        source, sender = args.who.split(":", 1)
        print(json.dumps(k.ingest(source, sender, " ".join(args.text)), default=str))
    elif args.cmd == "status":
        print(k.status_line())
    elif args.cmd == "inbox":
        _table(list(reversed(k.inbox.recent())), ["id", "created", "status", "attempts", "thread", "text"])
    elif args.cmd == "outbox":
        _table(list(reversed(k.outbox.recent())), ["id", "created", "status", "channel", "recipient", "text"])
    elif args.cmd == "timers":
        rows = [dict(t, spec="-" if t["kind"] == "at" else t["spec"]) for t in k.timers.active()]
        _table(rows, ["id", "kind", "spec", "next_run", "runs", "prompt"])
    elif args.cmd == "approvals":
        _table(list(reversed(k.permissions.recent())), ["id", "status", "tool", "input", "reason"])
    elif args.cmd in ("approve", "deny"):
        a = k.permissions.decide(args.id, args.cmd == "approve", by="cli")
        print(f"approval #{args.id} {a['status']}" if a else f"no open approval #{args.id}")
    elif args.cmd == "memory":
        files = k.memory.files()
        for name, body in files.items():
            if not args.file or args.file in name:
                print(f"===== {name}\n{body}")
    elif args.cmd == "events":
        last = 0
        rows = k.store.all("SELECT * FROM (SELECT * FROM events ORDER BY id DESC LIMIT ?) ORDER BY id", (args.n,))
        while True:
            for ev in rows:
                print(f"{describe(ev['ts'])[11:]}  {ev['kind']:<16} {ev['summary']}", flush=True)
                last = ev["id"]
            if not args.follow:
                break
            time.sleep(0.5)
            rows = k.store.all("SELECT * FROM events WHERE id>? ORDER BY id", (last,))
    elif args.cmd == "web":
        from .web import serve
        serve(k)
        print(f"dashboard (read/write, no worker): http://{k.cfg.web_host}:{k.cfg.web_port}/")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    elif args.cmd == "doctor":
        cfg = k.cfg
        print(f"python {sys.version.split()[0]}  home={cfg.home}  workspace={cfg.workspace}  brain={cfg.brain}")
        from .brains.claude_sdk import available
        why = available()
        print("claude brain:", "ready" if why is None else f"not ready - {why}")
        print("telegram:", "configured" if cfg.telegram_token else "off (set TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_ID)")
        print("policy rules:", len(k.permissions.policy.rules))
