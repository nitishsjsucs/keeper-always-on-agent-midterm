"""The inbox: one durable queue that every input goes through.

A chat message, a timer firing, an approval result and a webhook all become the same thing: a row
here. The daemon handles rows one at a time, so the agent never runs two turns at once and
never loses a message when it is restarted.

Row life:  queued -> processing -> done
                         |-> queued again (retry, with backoff)  -> failed (after max attempts)
"""
from __future__ import annotations

import json
from typing import Any

from .store import Store

MAX_ATTEMPTS = 3


class Inbox:
    def __init__(self, store: Store):
        self.s = store

    def put(self, source: str, sender: str, text: str, thread: str | None = None, *,
            meta: dict | None = None, priority: int = 0, dedupe: str | None = None) -> int | None:
        """Add a message. Returns its id, or None if `dedupe` says we've seen it already."""
        thread = thread or f"{source}:{sender}"
        cur = self.s.run(
            "INSERT OR IGNORE INTO inbox(created, source, sender, thread, text, meta, priority, dedupe) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (self.s.now(), source, sender, thread, text, json.dumps(meta or {}), priority, dedupe))
        if cur.rowcount == 0:
            return None
        self.s.event("inbox", f"#{cur.lastrowid} from {source}:{sender}: {text[:80]}", id=cur.lastrowid)
        return cur.lastrowid

    def claim(self) -> list[dict[str, Any]]:
        """Take the next message, plus any other queued messages in the same thread (one turn answers them all)."""
        now = self.s.now()
        with self.s.transaction() as s:
            first = s.db.execute(
                "SELECT * FROM inbox WHERE status='queued' AND not_before<=? "
                "ORDER BY priority DESC, id LIMIT 1", (now,)).fetchone()
            if not first:
                return []
            rows = s.db.execute(
                "SELECT * FROM inbox WHERE status='queued' AND not_before<=? AND thread=? ORDER BY id",
                (now, first["thread"])).fetchall()
            ids = [r["id"] for r in rows]
            s.db.execute(f"UPDATE inbox SET status='processing', claimed=?, attempts=attempts+1 "
                         f"WHERE id IN ({','.join('?' * len(ids))})", (now, *ids))
        return [dict(r) | {"status": "processing", "attempts": r["attempts"] + 1} for r in rows]

    def complete(self, ids: list[int]) -> None:
        self.s.run(f"UPDATE inbox SET status='done', finished=?, error=NULL WHERE id IN ({','.join('?' * len(ids))})",
                   (self.s.now(), *ids))

    def fail(self, items: list[dict], error: str) -> None:
        """Put the batch back with exponential backoff, or give up after MAX_ATTEMPTS."""
        for it in items:
            if it["attempts"] >= MAX_ATTEMPTS:
                self.s.run("UPDATE inbox SET status='failed', finished=?, error=? WHERE id=?",
                           (self.s.now(), error[:500], it["id"]))
                self.s.event("inbox.failed", f"#{it['id']} gave up after {it['attempts']} attempts: {error[:120]}")
            else:
                delay = 5 * 2 ** (it["attempts"] - 1)
                self.s.run("UPDATE inbox SET status='queued', not_before=?, error=? WHERE id=?",
                           (self.s.now() + delay, error[:500], it["id"]))
                self.s.event("inbox.retry", f"#{it['id']} retry in {delay}s: {error[:120]}")

    def recover(self) -> int:
        """At startup: anything left 'processing' was interrupted by a crash. Queue it again."""
        cur = self.s.run("UPDATE inbox SET status='queued', not_before=0 WHERE status='processing'")
        if cur.rowcount:
            self.s.event("recover", f"re-queued {cur.rowcount} interrupted inbox message(s)")
        return cur.rowcount

    def reject(self, source: str, sender: str, text: str, reason: str) -> None:
        """Messages from people who aren't allowed to talk to the agent are kept for the record, never run."""
        self.s.run("INSERT INTO inbox(created, source, sender, thread, text, status, error) VALUES (?,?,?,?,?,?,?)",
                   (self.s.now(), source, sender, f"{source}:{sender}", text, "rejected", reason))
        self.s.event("inbox.rejected", f"{source}:{sender} ({reason}): {text[:60]}")

    def recent(self, limit: int = 30) -> list[dict]:
        return self.s.all("SELECT * FROM inbox ORDER BY id DESC LIMIT ?", (limit,))

    def counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.s.all("SELECT status, COUNT(*) n FROM inbox GROUP BY status")}
