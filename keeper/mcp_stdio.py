"""A minimal MCP server over stdio (JSON-RPC 2.0, one message per line), standard library only.

Any MCP-speaking coding agent - Claude Code, Gemini CLI, Codex, Antigravity - can attach it and get
the harness tools. It works on the same keeper.db and memory folder as the daemon, so a CLI agent's
set_timer lands in the same timers table. The extra `approve` tool is Claude Code's
--permission-prompt-tool contract: it runs the harness policy for the agent's own built-in tools.
"""
from __future__ import annotations

import asyncio
import json
import sys

from .tools import SPECS, TurnTools

PROTOCOL = "2025-06-18"
APPROVE = {"name": "approve", "description": "Permission gate for the agent's built-in tools (used by the harness).",
           "inputSchema": {"type": "object", "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                                                             "tool_use_id": {"type": "string"}},
                           "required": ["tool_name", "input"]}}


def tool_list() -> list[dict]:
    return [{"name": s.name, "description": s.description, "inputSchema": s.schema} for s in SPECS] + [APPROVE]


async def call(tools: TurnTools, name: str, args: dict) -> dict:
    if name == "approve":
        d = await tools.authorize(args["tool_name"], args.get("input", {}))
        verdict = {"behavior": "allow", "updatedInput": args.get("input", {})} if d.allowed \
            else {"behavior": "deny", "message": d.reason}
        return {"content": [{"type": "text", "text": json.dumps(verdict)}]}
    r = await tools.call(name, args)
    return {"content": [{"type": "text", "text": r.text}], "isError": r.is_error}


async def handle(tools: TurnTools, msg: dict) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:                       # a notification (e.g. notifications/initialized): no reply
        return None
    if method == "initialize":
        version = msg.get("params", {}).get("protocolVersion", PROTOCOL)
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "keeper", "version": "1.0"}}
    elif method == "tools/list":
        result = {"tools": tool_list()}
    elif method == "tools/call":
        p = msg.get("params", {})
        result = await call(tools, p.get("name", ""), p.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def serve(keeper, thread: str, stdin=sys.stdin, stdout=sys.stdout) -> None:
    tools = TurnTools(keeper, thread)

    async def main():
        for line in stdin:
            if not line.strip():
                continue
            reply = await handle(tools, json.loads(line))
            if reply is not None:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()

    asyncio.run(main())
