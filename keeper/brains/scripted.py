"""Brain #0: a scripted stand-in with fixed rules and no model.

It exists so the whole harness - inbox, timers, memory, permissions, outbox, restarts - can be run,
tested and recorded with no API key, and so tests are deterministic. It calls exactly the same
tools through exactly the same permission gate as the real SDK brain, including the SDK-style
built-ins (Bash, Read, Write, WebFetch), which it executes itself inside the workspace.
It understands only the phrases below; anything else gets a polite "I can't do that".
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.request
from pathlib import Path

from ..tools import TurnTools
from .base import Turn, TurnResult

HELP = ("I'm the scripted stand-in brain. Try: 'remind me in 2m to stretch', 'every 1h check the build', "
        "'remember that <fact>', 'what do you remember about <x>', 'run: ls -la', 'run: curl -sI https://example.com', "
        "'write notes.txt: hello', 'read notes.txt', 'fetch https://example.com', 'tell telegram:42 hi', "
        "'list timers', 'cancel timer 3'.")


class ScriptedBrain:
    name = "scripted"

    async def run(self, turn: Turn, tools: TurnTools) -> TurnResult:
        replies = []
        for item in turn.items:
            replies.append(await self.handle(item, turn, tools))
        return TurnResult(text="\n\n".join(r for r in replies if r), tool_calls=list(tools.calls))

    async def handle(self, item: dict, turn: Turn, tools: TurnTools) -> str:
        text = item["text"].strip()
        low = text.lower()
        meta = json.loads(item.get("meta") or "{}")

        if text.startswith("[approval #"):                 # the owner answered a parked approval
            if meta.get("status") != "approved":
                return f"OK, I won't do it: approval #{meta.get('approval')} was denied."
            return await self.builtin(meta["tool"], meta["input"], turn, tools, approved=True)

        if text.startswith("[timer #"):
            body = re.sub(r"^\[timer #\d+\]\s*", "", text)
            if "tidy" in body.lower():
                listing = (await tools.call("recall", {"query": ""})).text
                return f"Nightly tidy: memory has these topics:\n{listing}"
            return f"Reminder: {body}"

        m = re.match(r"remind me ((?:in|at|every|daily|cron) .+?) to (.+)$", text, re.I) or \
            re.match(r"((?:every|daily|cron) .+?) (check .+|ping .+)$", text, re.I)
        if m:
            when, what = m.group(1), m.group(2)
            r = await tools.call("set_timer", {"when": when, "prompt": what})
            return f"Done - {r.text}." if not r.is_error else f"I couldn't set that timer: {r.text}"

        m = re.match(r"remember (?:that )?(.+)$", text, re.I)
        if m:
            fact = m.group(1).rstrip(".")
            topic = "owner" if re.search(r"\b(i|my|me)\b", fact, re.I) else "facts"
            r = await tools.call("remember", {"topic": topic, "fact": fact})
            return f"Noted ({r.text})."

        m = re.match(r"(?:what do you (?:remember|know) about|recall) (.+?)\??$", text, re.I)
        if m:
            r = await tools.call("recall", {"query": m.group(1)})
            return f"From memory:\n{r.text}"

        m = re.match(r"forget (.+?) about (.+)$", text, re.I)
        if m:
            r = await tools.call("forget", {"topic": m.group(2), "contains": m.group(1)})
            return r.text

        if low == "list timers":
            return (await tools.call("list_timers", {})).text
        m = re.match(r"cancel timer #?(\d+)", low)
        if m:
            return (await tools.call("cancel_timer", {"id": int(m.group(1))})).text

        m = re.match(r"tell (\S+) (.+)$", text, re.I)
        if m:
            r = await tools.call("send_message", {"to": m.group(1), "text": m.group(2)})
            return f"Sent ({r.text})." if not r.is_error else f"Not sent: {r.text}"

        m = re.match(r"(?:run:|\$)\s*(.+)$", text, re.I)
        if m:
            return await self.builtin("Bash", {"command": m.group(1)}, turn, tools)
        m = re.match(r"write (\S+): (.*)$", text, re.I | re.S)
        if m:
            return await self.builtin("Write", {"file_path": m.group(1), "content": m.group(2)}, turn, tools)
        m = re.match(r"read (\S+)$", text, re.I)
        if m:
            return await self.builtin("Read", {"file_path": m.group(1)}, turn, tools)
        m = re.match(r"fetch (https?://\S+)$", text, re.I)
        if m:
            return await self.builtin("WebFetch", {"url": m.group(1), "prompt": "summarize"}, turn, tools)

        if low in ("help", "hi", "hello"):
            return HELP
        return f"I can't do that one: {text[:80]!r}. {HELP}"

    async def builtin(self, tool: str, data: dict, turn: Turn, tools: TurnTools, approved: bool = False) -> str:
        """Run an SDK-style built-in tool - but only if the harness policy allows it."""
        d = await tools.authorize(tool, data)
        if not d.allowed:
            if d.approval_id and "owner denied" not in d.reason:
                return (f"That needs your approval first (#{d.approval_id}). I've sent you the request; "
                        f"reply 'approve {d.approval_id}' and I'll do it.")
            return f"Not allowed: {d.reason}."
        ws = turn.workspace
        if tool == "Bash":
            p = subprocess.run(data["command"], shell=True, cwd=ws, capture_output=True, text=True, timeout=30)
            out = (p.stdout + p.stderr).strip()
            return f"$ {data['command']}  (exit {p.returncode})\n{out[:1500]}"
        if tool == "Write":
            path = (ws / data["file_path"]).resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data["content"])
            return f"Wrote {len(data['content'])} characters to {Path(data['file_path'])}."
        if tool == "Read":
            return (ws / data["file_path"]).read_text()[:1500]
        if tool == "WebFetch":
            try:
                with urllib.request.urlopen(data["url"], timeout=10) as r:
                    body = r.read(600).decode(errors="replace")
                return f"Fetched {data['url']} ({r.status}):\n{body[:400]}"
            except Exception as e:
                return f"Fetch of {data['url']} failed: {e}"
        return f"(no scripted implementation for {tool})"
