"""Permissions: every tool call the agent makes - its own harness tools AND the coding SDK's built-in
tools (Bash, Write, WebFetch, ...) - is checked here against one policy file before it runs.

    allow -> runs now
    deny  -> refused, with a reason the agent can read
    ask   -> an approval request goes to the owner; the call runs only after they say yes

The policy is data (config/permissions.json), first matching rule wins, so it can be read and
reviewed like a firewall. Approvals are one-time: approving `curl x` once does not approve it forever.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .store import Store

PREFIX = "mcp__keeper__"            # how the Claude Agent SDK names our in-process tools
SHELL_META = re.compile(r"[;&|`$<>\\]|\n")
PATH_KEYS = ("file_path", "path", "notebook_path")


@dataclass
class Decision:
    behavior: str                    # allow | deny | ask
    reason: str
    rule: int | None = None          # index of the matching rule, None = default
    approval_id: int | None = None

    @property
    def allowed(self) -> bool:
        return self.behavior == "allow"


def canonical(tool: str) -> str:
    return tool[len(PREFIX):] if tool.startswith(PREFIX) else tool


def input_hash(tool: str, data: dict) -> str:
    return hashlib.sha256(f"{canonical(tool)}|{json.dumps(data, sort_keys=True)}".encode()).hexdigest()[:16]


class Policy:
    def __init__(self, rules: list[dict], workspace: str | Path, default: str = "ask"):
        self.rules, self.default = rules, default
        self.workspace = Path(workspace).resolve()

    @classmethod
    def load(cls, path: str | Path, workspace: str | Path) -> "Policy":
        data = json.loads(Path(path).read_text())
        return cls(data["rules"], workspace, data.get("default", "ask"))

    def _inside(self, raw: str | None) -> bool:
        if not raw:
            return True                                    # no path = the cwd = the workspace
        p = Path(raw)
        p = (p if p.is_absolute() else self.workspace / p).resolve()
        return p == self.workspace or self.workspace in p.parents

    def _matches(self, rule: dict, tool: str, data: dict) -> bool:
        if tool not in rule["tool"].split("|") and rule["tool"] != "*":
            return False
        path = next((data[k] for k in PATH_KEYS if k in data), None)
        if "path_within" in rule and not self._inside(path):
            return False
        if "path_outside" in rule and self._inside(path):
            return False
        cmd = str(data.get("command", "")).strip()
        if "command_prefix" in rule:
            if SHELL_META.search(cmd):                     # `ls; rm -rf ~` must not ride on an `ls` allow
                return False
            try:
                words = shlex.split(cmd)
            except ValueError:
                return False
            if not any(words[:len(p.split())] == p.split() for p in rule["command_prefix"]):
                return False
        if "command_regex" in rule and not any(re.search(rx, cmd) for rx in rule["command_regex"]):
            return False
        if "recipient_in" in rule and data.get("to", "owner") not in rule["recipient_in"]:
            return False
        if "domain_in" in rule:
            host = urlparse(str(data.get("url", ""))).hostname or ""
            if not any(host == d or host.endswith("." + d) for d in rule["domain_in"]):
                return False
        return True

    def evaluate(self, tool: str, data: dict) -> Decision:
        tool = canonical(tool)
        for i, rule in enumerate(self.rules):
            if self._matches(rule, tool, data):
                return Decision(rule["decision"], rule.get("reason", f"rule {i}"), i)
        return Decision(self.default, "no rule matched; default applies", None)


class Permissions:
    """Policy + the approvals table. `notify` sends the approval request to the owner (via the outbox)."""

    def __init__(self, store: Store, policy: Policy, notify: Callable[[dict], None] | None = None):
        self.s, self.policy, self.notify = store, policy, notify
        self.on_resume: Callable[[dict], None] | None = None   # set by the daemon

    def check(self, tool: str, data: dict, thread: str) -> Decision:
        tool = canonical(tool)
        d = self.policy.evaluate(tool, data)
        if d.behavior != "ask":
            self.s.event(f"perm.{d.behavior}", f"{tool} {_brief(data)} - {d.reason}", tool=tool)
            return d
        h = input_hash(tool, data)
        with self.s.transaction() as s:
            grant = s.db.execute("SELECT id FROM approvals WHERE input_hash=? AND status='approved' AND used=0 "
                                 "ORDER BY id LIMIT 1", (h,)).fetchone()
            if grant:
                s.db.execute("UPDATE approvals SET used=1 WHERE id=?", (grant["id"],))
            pending = None if grant else s.db.execute(
                "SELECT id FROM approvals WHERE input_hash=? AND status IN ('pending','parked') LIMIT 1", (h,)).fetchone()
            if not grant and not pending:
                cur = s.db.execute("INSERT INTO approvals(created, thread, tool, input, input_hash, reason) "
                                   "VALUES (?,?,?,?,?,?)", (s.now(), thread, tool, json.dumps(data), h, d.reason))
                new_id = cur.lastrowid
        if grant:
            self.s.event("perm.allow", f"{tool} {_brief(data)} - approved by owner (#{grant['id']}, one use)")
            return Decision("allow", f"approved by the owner (approval #{grant['id']})", d.rule, grant["id"])
        if pending:
            return Decision("ask", d.reason, d.rule, pending["id"])
        self.s.event("perm.ask", f"#{new_id} {tool} {_brief(data)} - {d.reason}")
        if self.notify:
            self.notify(self.get(new_id))
        return Decision("ask", d.reason, d.rule, new_id)

    async def wait(self, approval_id: int, seconds: float, poll: float = 0.5) -> str:
        """Hold the tool call open for a while; the owner may answer quickly. Returns approved|denied|parked."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            a = self.get(approval_id)
            if a["status"] in ("approved", "denied"):
                if a["status"] == "approved":
                    self.s.run("UPDATE approvals SET used=1 WHERE id=?", (approval_id,))
                return a["status"]
            await asyncio.sleep(poll)
        with self.s.transaction() as s:   # nobody answered: park it; a later answer re-queues the work
            cur = s.db.execute("UPDATE approvals SET status='parked' WHERE id=? AND status='pending'", (approval_id,))
        if cur.rowcount:
            return "parked"
        a = self.get(approval_id)                   # the answer landed in the same instant
        if a["status"] == "approved":
            self.s.run("UPDATE approvals SET used=1 WHERE id=?", (approval_id,))
        return a["status"]

    def decide(self, approval_id: int, approve: bool, by: str) -> dict | None:
        with self.s.transaction() as s:
            row = s.db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if not row or row["status"] not in ("pending", "parked"):
                return None
            status = "approved" if approve else "denied"
            s.db.execute("UPDATE approvals SET status=?, decided=?, decided_by=? WHERE id=?",
                         (status, s.now(), by, approval_id))
        a = self.get(approval_id)
        self.s.event(f"approval.{status}", f"#{approval_id} {a['tool']} {_brief(json.loads(a['input']))} by {by}")
        if row["status"] == "parked" and self.on_resume:
            self.on_resume(a)          # the original turn has ended; start a new one to finish the job
        return a

    def get(self, approval_id: int) -> dict | None:
        return self.s.one("SELECT * FROM approvals WHERE id=?", (approval_id,))

    def open(self) -> list[dict]:
        return self.s.all("SELECT * FROM approvals WHERE status IN ('pending','parked') ORDER BY id")

    def recent(self, limit: int = 20) -> list[dict]:
        return self.s.all("SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (limit,))


def _brief(data: dict) -> str:
    for k in ("command", "file_path", "path", "url", "to", "when", "topic", "query"):
        if k in data:
            return f"{k}={str(data[k])[:60]!r}"
    return json.dumps(data)[:60]


def owner_of(owners: dict[str, list[str]], source: str, sender: str) -> bool:
    return sender in owners.get(source, [])


def tool_input_summary(tool: str, data: dict[str, Any]) -> str:
    return f"{canonical(tool)} {_brief(data)}"
