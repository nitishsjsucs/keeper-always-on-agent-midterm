"""The outbox: the only way anything leaves the agent.

The agent never talks to Telegram, a webhook or the terminal directly. It (or the harness on its
behalf) writes a row here; a delivery loop hands rows to channel adapters and retries with
backoff when a channel is down. So a reply survives a network outage or a restart, and every
word the agent sent is on record.

Row life:  queued -> sent
              |-> queued again with backoff -> dead (after MAX_ATTEMPTS)
"""
from __future__ import annotations

from typing import Protocol

from .store import Store

MAX_ATTEMPTS = 6


class Channel(Protocol):
    name: str

    def send(self, recipient: str, text: str) -> None: ...


class Outbox:
    def __init__(self, store: Store, channels: dict[str, Channel] | None = None):
        self.s = store
        self.channels: dict[str, Channel] = channels or {}

    def enqueue(self, channel: str, recipient: str, text: str, thread: str | None = None,
                inbox_id: int | None = None) -> int:
        cur = self.s.run("INSERT INTO outbox(created, channel, recipient, text, thread, inbox_id) VALUES (?,?,?,?,?,?)",
                         (self.s.now(), channel, recipient, text, thread, inbox_id))
        self.s.event("outbox", f"#{cur.lastrowid} -> {channel}:{recipient}: {text[:80]}", id=cur.lastrowid)
        return cur.lastrowid

    def deliver_due(self) -> int:
        now = self.s.now()
        rows = self.s.all("SELECT * FROM outbox WHERE status='queued' AND next_attempt<=? ORDER BY id", (now,))
        sent = 0
        for r in rows:
            ch = self.channels.get(r["channel"])
            try:
                if ch is None:
                    raise RuntimeError(f"no channel named {r['channel']!r} is configured")
                ch.send(r["recipient"], r["text"])
            except Exception as e:  # any channel failure becomes a retry, never a crash of the daemon
                attempts = r["attempts"] + 1
                if attempts >= MAX_ATTEMPTS:
                    self.s.run("UPDATE outbox SET status='dead', attempts=?, error=? WHERE id=?", (attempts, str(e)[:300], r["id"]))
                    self.s.event("outbox.dead", f"#{r['id']} gave up after {attempts} attempts: {e}")
                else:
                    delay = min(600, 5 * 2 ** (attempts - 1))
                    self.s.run("UPDATE outbox SET attempts=?, next_attempt=?, error=? WHERE id=?",
                               (attempts, now + delay, str(e)[:300], r["id"]))
                    self.s.event("outbox.retry", f"#{r['id']} {r['channel']} failed ({e}); retry in {delay}s")
                continue
            self.s.run("UPDATE outbox SET status='sent', sent=?, attempts=attempts+1, error=NULL WHERE id=?", (now, r["id"]))
            sent += 1
        return sent

    def recent(self, limit: int = 30) -> list[dict]:
        return self.s.all("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
