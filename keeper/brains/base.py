"""The seam between the harness and a coding SDK.

The harness owns everything that must outlive a single run: queue, clock, memory, policy, delivery.
A brain owns one turn: given a prompt, a system prompt and the harness tools, think, use tools,
and return the final text. To put a different SDK (Antigravity, OpenAI Agents, Codex, Gemini CLI)
inside the harness, write one class with this `run` method. Nothing else changes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..tools import TurnTools


@dataclass
class Turn:
    thread: str                 # which conversation this is ("telegram:123", "web:owner", ...)
    prompt: str                 # the inbox message(s), with a header line each
    system: str                 # persona + standing orders + memory index + harness rules
    workspace: Path             # the only folder the agent's file and shell tools may touch
    session_id: str | None = None          # resume the SDK's own session if it has one
    history: list[dict] = field(default_factory=list)   # recent exchanges, for brains without sessions
    items: list[dict] = field(default_factory=list)     # the raw inbox rows


@dataclass
class TurnResult:
    text: str                   # the final answer; the harness routes it to the outbox
    session_id: str | None = None
    tool_calls: list[str] = field(default_factory=list)
    cost_usd: float | None = None


class Brain(Protocol):
    name: str

    async def run(self, turn: Turn, tools: TurnTools) -> TurnResult: ...
