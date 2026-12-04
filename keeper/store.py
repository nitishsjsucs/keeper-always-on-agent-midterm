"""One SQLite file holds every durable piece of state: inbox, timers, outbox, approvals, threads, events.

Why one file: the daemon can be killed at any moment (deploy, crash, reboot). Everything it was doing is
in this file, so a restart picks up exactly where it stopped. WAL mode lets the dashboard and the
CLI read while the daemon writes.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY, created REAL, source TEXT, sender TEXT, thread TEXT, text TEXT,
    meta TEXT DEFAULT '{}', priority INTEGER DEFAULT 0, status TEXT DEFAULT 'queued',
    attempts INTEGER DEFAULT 0, not_before REAL DEFAULT 0, claimed REAL, finished REAL,
    error TEXT, dedupe TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS timers (
    id INTEGER PRIMARY KEY, created REAL, kind TEXT, spec TEXT, prompt TEXT, thread TEXT,
    next_run REAL, last_run REAL, runs INTEGER DEFAULT 0, active INTEGER DEFAULT 1, created_by TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, created REAL, channel TEXT, recipient TEXT, text TEXT, thread TEXT,
    inbox_id INTEGER, status TEXT DEFAULT 'queued', attempts INTEGER DEFAULT 0,
    next_attempt REAL DEFAULT 0, sent REAL, error TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY, created REAL, thread TEXT, tool TEXT, input TEXT, input_hash TEXT,
    reason TEXT, status TEXT DEFAULT 'pending', decided REAL, decided_by TEXT, used INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS threads (
    thread TEXT PRIMARY KEY, session_id TEXT, brain TEXT, updated REAL, turns INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, thread TEXT, role TEXT, text TEXT, created REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts REAL, kind TEXT, summary TEXT, data TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS inbox_status ON inbox(status, priority, id);
CREATE INDEX IF NOT EXISTS outbox_status ON outbox(status, next_attempt);
CREATE INDEX IF NOT EXISTS timers_due ON timers(active, next_run);
"""


class Store:
    """A thin, thread-safe wrapper over sqlite3. Every write goes through one lock."""

    def __init__(self, path: str | Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)

    def now(self) -> float:
        return self.clock()

    def run(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.db.execute(sql, args)

    def all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def transaction(self):
        """`with store.transaction():` runs the block as one atomic unit (BEGIN IMMEDIATE ... COMMIT)."""
        store = self

        class _Tx:
            def __enter__(self):
                store.lock.acquire()
                store.db.execute("BEGIN IMMEDIATE")
                return store

            def __exit__(self, exc_type, exc, tb):
                try:
                    store.db.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    store.lock.release()
                return False

        return _Tx()

    # ----- small shared helpers -------------------------------------------------------------
    def event(self, kind: str, summary: str, **data: Any) -> None:
        """The audit log: every decision the harness makes lands here (and on the dashboard)."""
        self.run("INSERT INTO events(ts, kind, summary, data) VALUES (?,?,?,?)",
                 (self.now(), kind, summary.replace("\n", " / "), json.dumps(data, default=str)))

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return row["value"] if row else default

    def put(self, key: str, value: str) -> None:
        self.run("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))
