"""Timers: the agent's alarm clock. A timer never runs anything itself; when it is due it drops a
message into the inbox, and the agent handles it like any other message.

That one rule keeps the design small: timers inherit queueing, retries, permissions and the
outbox for free. Missed firings (the machine was asleep) collapse into one catch-up message.
"""
from __future__ import annotations

from .inbox import Inbox
from .store import Store
from .when import describe, next_run, parse_when

MAX_ACTIVE = 25
LATE_AFTER = 5.0      # seconds; normal ticks are ~1s, so more than this means we were down


class Timers:
    def __init__(self, store: Store, inbox: Inbox):
        self.s, self.inbox = store, inbox

    def add(self, when: str, prompt: str, thread: str, created_by: str = "agent") -> dict:
        active = self.s.one("SELECT COUNT(*) n FROM timers WHERE active=1")["n"]
        if active >= MAX_ACTIVE:
            raise ValueError(f"already {active} active timers (limit {MAX_ACTIVE}); cancel one first")
        now = self.s.now()
        spec = parse_when(when, now)
        first = float(spec.spec) if spec.kind == "at" else next_run(spec.kind, spec.spec, now)
        cur = self.s.run(
            "INSERT INTO timers(created, kind, spec, prompt, thread, next_run, created_by) VALUES (?,?,?,?,?,?,?)",
            (now, spec.kind, spec.spec, prompt, thread, first, created_by))
        self.s.event("timer.set", f"#{cur.lastrowid} {spec.kind} {when!r} -> first {describe(first)}: {prompt[:60]}")
        return self.get(cur.lastrowid)

    def get(self, tid: int) -> dict | None:
        return self.s.one("SELECT * FROM timers WHERE id=?", (tid,))

    def cancel(self, tid: int) -> bool:
        cur = self.s.run("UPDATE timers SET active=0 WHERE id=? AND active=1", (tid,))
        if cur.rowcount:
            self.s.event("timer.cancel", f"#{tid} cancelled")
        return bool(cur.rowcount)

    def active(self) -> list[dict]:
        return self.s.all("SELECT * FROM timers WHERE active=1 ORDER BY next_run")

    def fire_due(self) -> list[int]:
        """Called every tick. Fire + enqueue + reschedule happen in one transaction: never twice, never lost."""
        now = self.s.now()
        fired = []
        with self.s.transaction() as s:
            due = s.db.execute("SELECT * FROM timers WHERE active=1 AND next_run<=? ORDER BY next_run", (now,)).fetchall()
            for t in due:
                missed = 0
                nxt = next_run(t["kind"], t["spec"], t["next_run"])
                while nxt is not None and nxt <= now:          # slept through several firings
                    missed += 1
                    nxt = next_run(t["kind"], t["spec"], nxt)
                late = now - t["next_run"]
                note = f" (caught up: {missed} earlier firing(s) were missed while offline)" if missed else \
                    (f" (fired {late:.0f}s late: the agent was offline)" if late > LATE_AFTER else "")
                s.db.execute(
                    "INSERT OR IGNORE INTO inbox(created, source, sender, thread, text, meta, priority, dedupe) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (now, "timer", f"timer#{t['id']}", t["thread"], f"[timer #{t['id']}] {t['prompt']}{note}",
                     '{"timer": %d}' % t["id"], 0, f"timer:{t['id']}:{t['next_run']}"))
                s.db.execute("UPDATE timers SET last_run=?, runs=runs+1, next_run=?, active=? WHERE id=?",
                             (now, nxt, 0 if nxt is None else 1, t["id"]))
                fired.append(t["id"])
        for tid in fired:
            t = self.get(tid)
            self.s.event("timer.fire", f"#{tid} fired -> inbox; next {describe(t['next_run']) if t['active'] else 'done'}")
        return fired

    def ensure(self, name: str, when: str, prompt: str, thread: str) -> None:
        """Seed a built-in timer once (e.g. the nightly memory tidy-up), keyed by name."""
        key = f"timer.seeded.{name}"
        if self.s.get(key):
            return
        t = self.add(when, prompt, thread, created_by="harness")
        self.s.put(key, str(t["id"]))
