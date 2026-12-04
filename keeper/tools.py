"""The harness tools: how the agent reaches its own inbox, timers, memory and outbox.

They are described once here, in plain JSON Schema, with no SDK types. Each brain adapter turns
them into whatever its SDK wants (in-process MCP tools for the Claude Agent SDK, a stdio MCP server
for CLI agents, direct calls for the scripted brain). Every call - and every built-in SDK tool call
via `authorize` - passes the permission check first.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from .permissions import Decision, canonical, tool_input_summary
from .when import describe

if TYPE_CHECKING:
    from .daemon import Keeper


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict
    handler: Callable[["TurnTools", dict], str]


@dataclass
class ToolResult:
    text: str
    is_error: bool = False


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


S = {"type": "string"}


def _send(t: "TurnTools", a: dict) -> str:
    channel, recipient = t.keeper.resolve(a.get("to", "owner"))
    oid = t.keeper.outbox.enqueue(channel, recipient, a["text"], thread=t.thread)
    return f"queued as outbox #{oid} to {channel}:{recipient}"


def _set_timer(t: "TurnTools", a: dict) -> str:
    timer = t.keeper.timers.add(a["when"], a["prompt"], thread=t.thread)
    return f"timer #{timer['id']} ({timer['kind']}) first fires {describe(timer['next_run'])}"


def _list_timers(t: "TurnTools", a: dict) -> str:
    rows = t.keeper.timers.active()
    return "\n".join(f"#{r['id']} {r['kind']} {r['spec']} next {describe(r['next_run'])}: {r['prompt']}" for r in rows) or "no active timers"


def _cancel(t: "TurnTools", a: dict) -> str:
    return "cancelled" if t.keeper.timers.cancel(int(a["id"])) else f"no active timer #{a['id']}"


SPECS = [
    ToolSpec("send_message", "Send a message now. `to` is 'owner' (default) or 'channel:recipient'. "
             "Your final answer is delivered automatically; use this for extra or proactive messages.",
             _obj({"text": S, "to": S}, ["text"]), _send),
    ToolSpec("set_timer", "Schedule a future prompt to yourself. `when`: 'in 20m', 'at 2026-12-05 09:00', "
             "'every 2h', 'daily 08:30' or 'cron 0 9 * * 1-5'. When it fires you receive `prompt` as a message.",
             _obj({"when": S, "prompt": S}, ["when", "prompt"]), _set_timer),
    ToolSpec("list_timers", "List active timers.", _obj({}, []), _list_timers),
    ToolSpec("cancel_timer", "Cancel a timer by id.", _obj({"id": {"type": "integer"}}, ["id"]), _cancel),
    ToolSpec("remember", "Save a durable fact under a topic (e.g. topic 'owner', fact 'prefers short replies').",
             _obj({"topic": S, "fact": S}, ["topic", "fact"]), lambda t, a: t.keeper.memory.remember(a["topic"], a["fact"])),
    ToolSpec("recall", "Search memory notes and the recent journal. Empty query lists topics.",
             _obj({"query": S}, ["query"]), lambda t, a: t.keeper.memory.recall(a["query"])),
    ToolSpec("forget", "Delete lines containing `contains` from a topic note.",
             _obj({"topic": S, "contains": S}, ["topic", "contains"]), lambda t, a: t.keeper.memory.forget(a["topic"], a["contains"])),
]
BY_NAME = {s.name: s for s in SPECS}


@dataclass
class TurnTools:
    """The tools, bound to one turn (so every call knows which conversation it belongs to)."""
    keeper: "Keeper"
    thread: str
    calls: list[str] = field(default_factory=list)
    specs: list[ToolSpec] = field(default_factory=lambda: SPECS)

    async def authorize(self, tool: str, data: dict) -> Decision:
        """The one permission gate. Used for harness tools and for the SDK's own built-in tools."""
        perms = self.keeper.permissions
        d = perms.check(tool, data, self.thread)
        self.calls.append(f"{tool_input_summary(tool, data)} -> {d.behavior}")
        if d.behavior != "ask":
            return d
        status = await perms.wait(d.approval_id, self.keeper.cfg.approval_wait_seconds)
        self.calls[-1] += f" -> {status}"
        if status == "approved":
            return Decision("allow", f"approved by the owner (#{d.approval_id})", d.rule, d.approval_id)
        if status == "denied":
            return Decision("deny", f"the owner denied approval #{d.approval_id}", d.rule, d.approval_id)
        return Decision("deny", (
            f"This needs the owner's approval (#{d.approval_id}: {d.reason}). The request has been sent to them. "
            f"Do not retry now. If they approve, you will get a message and can do it then. "
            f"Tell the user it is waiting for approval #{d.approval_id}."), d.rule, d.approval_id)

    async def call(self, name: str, args: dict[str, Any]) -> ToolResult:
        name = canonical(name)
        spec = BY_NAME.get(name)
        if spec is None:
            return ToolResult(f"unknown tool {name}", True)
        d = await self.authorize(name, args)
        if not d.allowed:
            return ToolResult(f"refused: {d.reason}", True)
        try:
            return ToolResult(spec.handler(self, args))
        except Exception as e:  # tool errors go back to the agent as text, never crash the turn
            return ToolResult(f"error: {e}", True)


def schema_json() -> str:
    return json.dumps([{"name": s.name, "description": s.description, "input_schema": s.schema} for s in SPECS], indent=2)
