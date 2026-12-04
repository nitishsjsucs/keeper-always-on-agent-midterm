"""A recorded demo of the whole harness, run against the REAL daemon process (not an in-process test).

    python3 demo/run_demo.py            # scripted brain: no API key, about 90 seconds
    python3 demo/run_demo.py --brain claude

It starts `python -m keeper run` on a fresh state folder, talks to it through the dashboard API, the
CLI and the drop folder, kills it with SIGKILL while work is pending, restarts it, and writes:
    docs/demo/transcript.md       every step, every reply, and the event log
    docs/screenshots/*.png        the dashboard at key moments (needs Google Chrome; skipped otherwise)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME = ROOT / "demo" / "state"
WS = ROOT / "demo" / "workspace"
PORT = 8771
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
OUT = ROOT / "docs" / "demo"
SHOTS = ROOT / "docs" / "screenshots"
log: list[str] = []


def env() -> dict:
    e = dict(os.environ, KEEPER_HOME=str(HOME), PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
    e["KEEPER_CONFIG"] = str(ROOT / "demo" / "keeper.demo.json")
    return e


def keeper(*args: str) -> str:
    r = subprocess.run([sys.executable, "-m", "keeper", *args], cwd=ROOT, env=env(), capture_output=True, text=True, timeout=60)
    return (r.stdout + r.stderr).strip()


def api(path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def start(brain: str) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, "-m", "keeper", "--brain", brain, "run"], cwd=ROOT, env=env(),
                         stdout=open(HOME / "daemon.out", "a"), stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            api("/api/state")
            return p
        except Exception:
            time.sleep(0.1)
    raise SystemExit("daemon did not come up; see demo/state/daemon.out")


def step(title: str, note: str = "") -> None:
    log.append(f"\n## {title}\n" + (f"\n{note}\n" if note else ""))
    print(f"--- {title}", flush=True)


def wait_reply(after_id: int, timeout: float = 30) -> list[dict]:
    end = time.time() + timeout
    while time.time() < end:
        rows = [o for o in api("/api/state")["outbox"] if o["id"] > after_id]
        if rows:
            time.sleep(0.6)
            return sorted([o for o in api("/api/state")["outbox"] if o["id"] > after_id], key=lambda o: o["id"])
        time.sleep(0.2)
    return []


def last_out() -> int:
    rows = api("/api/state")["outbox"]
    return max([o["id"] for o in rows], default=0)


def chat(text: str, timeout: float = 30) -> list[dict]:
    mark = last_out()
    r = api("/api/send", {"text": text})
    log.append(f"\n**owner (web):** `{text}`  \n_ingest: {json.dumps(r)}_\n")
    replies = wait_reply(mark, timeout)
    for o in replies:
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text']}\n```\n")
    return replies


def shot(name: str, width: int = 1600, height: int = 1000) -> None:
    if not Path(CHROME).exists():
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--window-size={width},{height}",
                    f"--screenshot={SHOTS / name}", "--virtual-time-budget=4000", f"http://127.0.0.1:{PORT}/"],
                   capture_output=True, timeout=60)
    log.append(f"\n![{name}](../screenshots/{name})\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--brain", default="scripted")
    args = ap.parse_args()
    shutil.rmtree(HOME, ignore_errors=True)
    shutil.rmtree(WS, ignore_errors=True)
    HOME.mkdir(parents=True)
    WS.mkdir(parents=True)
    (WS / "todo.md").write_text("# Todo\n- finish the midterm video\n- buy coffee beans\n")
    OUT.mkdir(parents=True, exist_ok=True)
    log.append(f"# Keeper demo transcript\n\nBrain: `{args.brain}`. Recorded by `demo/run_demo.py` against the real "
               f"daemon process (`python -m keeper run`), talking to it over the dashboard API on port {PORT}.\n")

    step("1. Start the daemon", "`python -m keeper run` - worker + ticker + dashboard in one process.")
    d = start(args.brain)
    log.append(f"\n```text\n{keeper('status')}\n```\n")

    step("2. Chat: the inbox -> brain -> outbox loop")
    chat("hello")

    step("3. Memory: remember a fact, then recall it")
    chat("remember that my midterm demo is on Thursday")
    chat("what do you remember about midterm")
    log.append(f"\n`state/memory/index.md` after that turn:\n\n```markdown\n{(HOME / 'memory' / 'index.md').read_text()}```\n")

    step("4. Timers: the agent schedules its own future work")
    chat("remind me in 25s to stretch")
    log.append(f"\n```text\n{keeper('timers')}\n```\n")

    step("5. Permissions: allowed, denied and ask")
    chat("run: ls")
    chat("read ../config/keeper.json")
    chat("run: rm -rf ~/Documents")
    chat("run: curl -sI https://example.com")
    shot("01-approval-waiting.png")

    step("6. The owner approves on the dashboard; the parked work resumes")
    approval = next(a for a in api("/api/state")["approvals"] if a["status"] in ("pending", "parked"))
    mark = last_out()
    api(f"/api/approvals/{approval['id']}", {"approve": True})
    log.append(f"\n_dashboard: POST /api/approvals/{approval['id']} {{approve: true}}_\n")
    for o in wait_reply(mark, 40):
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text'][:700]}\n```\n")

    step("7. Messaging someone else needs approval - denied from the CLI")
    chat("tell telegram:999 the deploy is done")
    pending = [a for a in api("/api/state")["approvals"] if a["status"] in ("pending", "parked")]
    mark = last_out()
    log.append(f"\n```text\n$ python -m keeper deny {pending[0]['id']}\n{keeper('deny', str(pending[0]['id']))}\n```\n")
    for o in wait_reply(mark, 20):
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text']}\n```\n")

    step("8. Another input channel: a file dropped in the drop folder")
    mark = last_out()
    (HOME / "drop" / "note.txt").write_text("what do you remember about thursday")
    for o in wait_reply(mark, 20):
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text']}\n```\n")

    step("9. The timer fires while we wait")
    mark = last_out()
    for o in wait_reply(mark, 40):
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text']}\n```\n")
    shot("02-after-timer.png")

    step("10. Crash: SIGKILL the daemon, keep talking to it, restart",
         "While the daemon is dead, the CLI still writes to the inbox (it is just a SQLite file) and a timer comes due.")
    chat("remind me in 4s to check the oven")
    mark = last_out()
    d.send_signal(signal.SIGKILL)
    d.wait()
    log.append("\n```text\n$ kill -9 <daemon pid>\n```\n")
    log.append(f"\n```text\n$ python -m keeper send \"remember that the build server is called pine\"\n"
               f"{keeper('send', 'remember that the build server is called pine')}\n"
               f"$ python -m keeper send \"what do you remember about build\"\n{keeper('send', 'what do you remember about build')}\n"
               f"$ python -m keeper status\n{keeper('status')}\n```\n")
    time.sleep(12)
    log.append("\n_12 seconds later the oven timer is overdue and nothing is running. Restarting:_\n")
    d = start(args.brain)
    replies = wait_reply(mark, 30)
    time.sleep(2)
    replies = sorted([o for o in api("/api/state")["outbox"] if o["id"] > mark], key=lambda o: o["id"])
    for o in replies:
        log.append(f"\n**keeper -> {o['channel']}:{o['recipient']} (outbox #{o['id']}):**\n\n```text\n{o['text']}\n```\n")
    shot("03-after-restart.png")

    step("11. The audit log", "`python -m keeper events -n 60` - every decision the harness made, in order.")
    log.append(f"\n```text\n{keeper('events', '-n', '60')}\n```\n")
    log.append(f"\n```text\n$ python -m keeper status\n{keeper('status')}\n```\n")
    d.send_signal(signal.SIGTERM)
    d.wait(timeout=20)
    (OUT / f"transcript{'' if args.brain == 'scripted' else '-' + args.brain}.md").write_text("".join(log))
    print(f"wrote {OUT / 'transcript.md'}")


if __name__ == "__main__":
    main()
