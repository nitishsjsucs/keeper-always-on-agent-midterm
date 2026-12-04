"""The daemon: the loop that makes the agent "always on".

    ticker (every second, its own thread):  fire due timers -> inbox,  deliver due outbox rows,
                                            poll the drop folder,     write a heartbeat
    worker (one turn at a time):            claim inbox -> build the turn -> brain.run -> outbox

They are split so that while the agent is busy (or waiting for an approval) timers still fire
and messages still go out. Inputs from any process (CLI, dashboard, Telegram) enter through
`ingest`, which checks who is talking and handles owner control commands right away.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import re
import signal
import threading
import time
from datetime import datetime
from pathlib import Path

from .channels import ConsoleChannel, FileChannel, TelegramChannel, WebChannel, WebhookChannel
from .config import Config
from .inbox import Inbox
from .memory import Memory
from .outbox import Outbox
from .permissions import Permissions, Policy, owner_of, tool_input_summary
from .store import Store
from .timers import Timers
from .tools import TurnTools
from .when import describe

CONTROL = re.compile(r"^/?(approve|deny)\s+#?(\d+)\s*$", re.I)
TIDY_PROMPT = ("Nightly tidy: read the memory index and notes, merge duplicates, drop stale facts, and keep each "
               "file under its size limit. Reply NO_REPLY unless something needs the owner's attention.")
HARNESS_RULES = """\
## How you run
You are an always-on personal agent running as a background service for one owner. You are not running
between messages: everything reaches you through an inbox, one message (or a small batch) per turn.
- Now: {now}. This conversation: {thread}. Your workspace (the only folder you may touch): {workspace}
- Inbox messages may be chat, timer firings ("[timer #N] ...") or approval results ("[approval #N] ...").
- Your final answer is delivered to this conversation automatically. Keep it short. Reply exactly NO_REPLY to send nothing.
- For anything that should happen later, use set_timer. Use send_message for extra or proactive messages.
- Save durable facts about the owner with remember; check the memory index below before asking them again.
- Some tool calls need the owner's approval. If one is refused pending approval, tell the user and stop;
  never look for a way around a rule.

## Standing orders and memory index
{memory}"""


class Keeper:
    def __init__(self, cfg: Config, brain=None, clock=time.time, echo: bool = True):
        self.cfg, self.brain, self.clock = cfg, brain, clock
        self.store = Store(cfg.db, clock)
        self.inbox = Inbox(self.store)
        self.outbox = Outbox(self.store, self._channels(echo))
        self.timers = Timers(self.store, self.inbox)
        self.memory = Memory(cfg.home / "memory", clock)
        self.permissions = Permissions(self.store, Policy.load(cfg.permissions, cfg.workspace), self._ask_owner)
        self.permissions.on_resume = self._resume_after_approval
        self.stopping = threading.Event()

    # ----- wiring ---------------------------------------------------------------------------
    def _channels(self, echo: bool) -> dict:
        ch = {}
        for name in self.cfg.channels:
            if name == "console":
                ch[name] = ConsoleChannel(self.cfg.home / "console.log", echo)
            elif name == "web":
                ch[name] = WebChannel()
            elif name == "file":
                ch[name] = FileChannel(self.cfg.home / "outbox-files", self.cfg.home / "drop")
            elif name == "webhook" and self.cfg.webhook_url:
                ch[name] = WebhookChannel(self.cfg.webhook_url)
        if self.cfg.telegram_token:
            ch["telegram"] = TelegramChannel(self.cfg.telegram_token, self.cfg.telegram_api)
        return ch

    def resolve(self, to: str) -> tuple[str, str]:
        """'owner' -> wherever the owner last spoke to us (else the default); 'telegram:42' -> as written."""
        if to == "owner":
            last = self.store.get("owner.last")
            if last and last.split(":", 1)[0] in self.outbox.channels:
                return tuple(last.split(":", 1))  # type: ignore[return-value]
            return self.cfg.owner_default
        if ":" not in to:
            raise ValueError("use 'owner' or 'channel:recipient'")
        return tuple(to.split(":", 1))  # type: ignore[return-value]

    def route(self, thread: str) -> tuple[str, str] | None:
        """Where a turn's final answer goes: back to the channel the conversation lives on."""
        source, _, sender = thread.partition(":")
        if source in self.outbox.channels:
            return source, sender
        return None                      # system threads (e.g. the nightly tidy) reply nowhere

    # ----- the front door -------------------------------------------------------------------
    def ingest(self, source: str, sender: str, text: str, dedupe: str | None = None) -> dict:
        if not owner_of(self.cfg.owners, source, sender):
            self.inbox.reject(source, sender, text, "not an owner")
            return {"status": "rejected"}
        self.store.put("owner.last", f"{source}:{sender}")
        m = CONTROL.match(text.strip())
        if m:                                       # control messages skip the queue: an approval must
            approve, aid = m.group(1).lower() == "approve", int(m.group(2))   # land even while a turn is busy
            a = self.permissions.decide(aid, approve, by=f"{source}:{sender}")
            ack = f"approval #{aid} {'approved' if approve else 'denied'}" if a else f"no open approval #{aid}"
            self.outbox.enqueue(source, sender, ack, thread=f"{source}:{sender}")
            return {"status": "control", "approval": a}
        if text.strip() == "/status":
            self.outbox.enqueue(source, sender, self.status_line(), thread=f"{source}:{sender}")
            return {"status": "control"}
        if text.strip() == "/new":
            self.store.run("UPDATE threads SET session_id=NULL WHERE thread=?", (f"{source}:{sender}",))
            self.outbox.enqueue(source, sender, "Started a fresh session.", thread=f"{source}:{sender}")
            return {"status": "control"}
        mid = self.inbox.put(source, sender, text, dedupe=dedupe)
        return {"status": "queued" if mid else "duplicate", "id": mid}

    def _ask_owner(self, a: dict) -> None:
        channel, recipient = self.resolve("owner")
        data = json.loads(a["input"])
        self.outbox.enqueue(channel, recipient,
                            f"[approval #{a['id']}] The agent wants to use {tool_input_summary(a['tool'], data)}. "
                            f"Why it needs asking: {a['reason']}. Reply 'approve {a['id']}' or 'deny {a['id']}'.",
                            thread=a["thread"])

    def _resume_after_approval(self, a: dict) -> None:
        verdict = ("approved it for one use: do it now" if a["status"] == "approved"
                   else "denied it: do not do it, and tell the requester")
        self.inbox.put("system", "approvals",
                       f"[approval #{a['id']}] The owner {verdict}. Request: {a['tool']} {a['input']}",
                       thread=a["thread"], priority=1,
                       meta={"approval": a["id"], "status": a["status"], "tool": a["tool"], "input": json.loads(a["input"])})

    # ----- one turn -------------------------------------------------------------------------
    def build_turn(self, items: list[dict]):
        from .brains.base import Turn
        thread = items[0]["thread"]
        row = self.store.one("SELECT * FROM threads WHERE thread=?", (thread,))
        fresh = row and row["session_id"] and row["brain"] == self.brain.name and \
            self.clock() - (row["updated"] or 0) < self.cfg.session_idle_minutes * 60
        session = row["session_id"] if fresh else None
        history = [] if session else self.store.all(
            "SELECT role, text FROM (SELECT * FROM messages WHERE thread=? ORDER BY id DESC LIMIT ?) ORDER BY id",
            (thread, self.cfg.history_turns * 2))
        lines = [f"[inbox #{it['id']} from {it['source']}:{it['sender']} at {describe(it['created'])}]\n{it['text']}"
                 for it in items]
        prompt = "\n\n".join(lines)
        if len(items) > 1:
            prompt = f"{len(items)} messages arrived together; answer them in one reply.\n\n" + prompt
        if history:
            past = "\n".join(f"{h['role']}: {h['text'][:400]}" for h in history)
            prompt = f"Recent conversation in this thread, for context:\n{past}\n\n---\n{prompt}"
        persona = self.cfg.persona.read_text() if self.cfg.persona.exists() else ""
        system = persona.strip() + "\n\n" + HARNESS_RULES.format(
            now=datetime.fromtimestamp(self.clock()).strftime("%A %Y-%m-%d %H:%M"), thread=thread,
            workspace=self.cfg.workspace, memory=self.memory.context())
        return Turn(thread=thread, prompt=prompt, system=system, workspace=self.cfg.workspace,
                    session_id=session, history=history, items=items)

    async def handle(self, items: list[dict]) -> None:
        thread = items[0]["thread"]
        ids = [it["id"] for it in items]
        turn = self.build_turn(items)
        tools = TurnTools(self, thread)
        started = time.monotonic()
        self.store.event("turn.start", f"{thread}: inbox {ids} -> {self.brain.name}"
                         + (" (resuming session)" if turn.session_id else ""))
        try:
            result = await asyncio.wait_for(self.brain.run(turn, tools), self.cfg.turn_timeout_seconds)
        except Exception as e:
            self.inbox.fail(items, f"{type(e).__name__}: {e}")
            self.store.event("turn.error", f"{thread}: {type(e).__name__}: {e}")
            return
        now = self.clock()
        text = (result.text or "").strip()
        self.store.run("INSERT INTO messages(thread, role, text, created) VALUES (?,?,?,?)", (thread, "user", turn.prompt, now))
        self.store.run("INSERT INTO messages(thread, role, text, created) VALUES (?,?,?,?)", (thread, "agent", text, now))
        self.store.run("INSERT INTO threads(thread, session_id, brain, updated, turns) VALUES (?,?,?,?,1) "
                       "ON CONFLICT(thread) DO UPDATE SET session_id=excluded.session_id, brain=excluded.brain, "
                       "updated=excluded.updated, turns=turns+1", (thread, result.session_id, self.brain.name, now))
        target = self.route(thread)
        if text and text != "NO_REPLY" and target:
            self.outbox.enqueue(target[0], target[1], text, thread=thread, inbox_id=ids[-1])
        self.inbox.complete(ids)
        self.memory.journal(f"{thread} | in: {items[-1]['text'][:70]!r} | out: {text[:70]!r} | tools: {len(tools.calls)}")
        cost = f", ${result.cost_usd:.4f}" if result.cost_usd else ""
        self.store.event("turn.done", f"{thread}: {len(tools.calls)} tool call(s), {time.monotonic() - started:.1f}s{cost}",
                         calls=tools.calls)
        big = self.memory.oversized()
        if big:
            self.store.event("memory.oversized", f"over the size limit: {', '.join(big)}")

    async def step(self) -> bool:
        items = self.inbox.claim()
        if not items:
            return False
        await self.handle(items)
        return True

    # ----- background work ------------------------------------------------------------------
    def tick(self) -> None:
        self.timers.fire_due()
        fc = self.outbox.channels.get("file")
        if fc:
            fc.poll(self.ingest)
        self.outbox.deliver_due()
        self.store.put("heartbeat", str(self.clock()))

    def _ticker(self) -> None:
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception as e:  # the ticker must never die; log and carry on
                self.store.event("tick.error", f"{type(e).__name__}: {e}")
            self.stopping.wait(self.cfg.tick_seconds)

    def status_line(self) -> str:
        c = self.inbox.counts()
        hb = float(self.store.get("heartbeat", "0"))
        return (f"brain={getattr(self.brain, 'name', None) or self.cfg.brain} queued={c.get('queued', 0)} processing={c.get('processing', 0)} "
                f"timers={len(self.timers.active())} approvals_open={len(self.permissions.open())} "
                f"last_heartbeat={describe(hb) if hb else 'never'}")

    async def run_forever(self, idle: float = 0.25) -> None:
        lock = open(self.cfg.home / "keeper.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another keeper daemon is already running on this state folder")
        self.inbox.recover()
        self.store.run("UPDATE approvals SET status='parked' WHERE status='pending'")   # their waiters died with the old process
        if self.cfg.tidy_when:
            self.timers.ensure("tidy", self.cfg.tidy_when, TIDY_PROMPT, thread="system:tidy")
        self.store.put("started", str(self.clock()))
        self.store.event("daemon.start", f"brain={self.brain.name} channels={','.join(self.outbox.channels)}")
        tg = self.outbox.channels.get("telegram")
        if tg:
            tg.listen(self.ingest)
        threading.Thread(target=self._ticker, name="ticker", daemon=True).start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stopping.set)
            except (NotImplementedError, RuntimeError):
                pass
        while not self.stopping.is_set():
            if not await self.step():
                await asyncio.sleep(idle)
        self.store.event("daemon.stop", "stopped cleanly (no turn was cut off)")
        lock.close()
