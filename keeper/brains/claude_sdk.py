"""Brain #1: the Claude Agent SDK (Claude Code as a library).

How the harness wraps it:
  * the harness tools become an in-process MCP server ("keeper"), so Claude calls them like any tool
  * a PreToolUse hook sends EVERY tool call - Bash, Write, WebFetch and ours - through the harness
    policy; can_use_tool is a backstop for anything that still reaches a permission prompt
  * setting_sources=[] means no user or project settings.json can widen what the agent may do
  * resume=<session id> continues the conversation when the thread was active recently
"""
from __future__ import annotations

import json
import os

from ..tools import TurnTools
from .base import Turn, TurnResult

BUILTIN_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash", "WebFetch", "WebSearch"]


class ClaudeBrain:
    name = "claude-agent-sdk"

    def __init__(self, model: str | None = "claude-opus-5-5", max_turns: int = 30,
                 builtin_tools: list[str] | None = None, approval_wait: float = 60):
        self.model, self.max_turns = model, max_turns
        self.builtin = BUILTIN_TOOLS if builtin_tools is None else builtin_tools
        self.approval_wait = approval_wait

    async def run(self, turn: Turn, tools: TurnTools) -> TurnResult:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                                      PermissionResultAllow, PermissionResultDeny, ResultMessage, TextBlock,
                                      ToolUseBlock, create_sdk_mcp_server, tool)

        def wrap(spec):
            @tool(spec.name, spec.description, spec.schema)
            async def handler(args):
                r = await tools.call(spec.name, args)
                return {"content": [{"type": "text", "text": r.text}], "is_error": r.is_error}
            return handler

        server = create_sdk_mcp_server("keeper", tools=[wrap(s) for s in tools.specs])
        cleared: set[str] = set()     # tool_use ids the hook already allowed

        async def gate(input_data, tool_use_id, context):
            name, data = input_data["tool_name"], input_data["tool_input"]
            if name.startswith("mcp__keeper__"):          # our tools check permissions inside tools.call
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
            d = await tools.authorize(name, data)
            if d.allowed:
                cleared.add(tool_use_id)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "permissionDecision": "allow" if d.allowed else "deny",
                                           "permissionDecisionReason": d.reason}}

        async def can_use_tool(name, data, ctx):
            if name.startswith("mcp__keeper__") or ctx.tool_use_id in cleared:
                return PermissionResultAllow()
            d = await tools.authorize(name, data)
            return PermissionResultAllow() if d.allowed else PermissionResultDeny(message=d.reason)

        options = ClaudeAgentOptions(
            system_prompt=turn.system,
            model=self.model,
            cwd=str(turn.workspace),
            tools=self.builtin,
            mcp_servers={"keeper": server},
            allowed_tools=[],                       # nothing is pre-approved; the hook decides
            # on_failure="block": if the gate itself crashes, the tool call is blocked, not waved through
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate], timeout=self.approval_wait + 30,
                                              on_failure="block")]},
            can_use_tool=can_use_tool,
            permission_mode="default",
            setting_sources=[],
            resume=turn.session_id,
            max_turns=self.max_turns,
            env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "KEEPER_THREAD": turn.thread},
        )
        texts, result = [], None
        async with ClaudeSDKClient(options=options) as client:
            await client.query(turn.prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            texts.append(block.text)
                        elif isinstance(block, ToolUseBlock):
                            tools.calls.append(f"(model) {block.name} {json.dumps(block.input)[:80]}")
                elif isinstance(msg, ResultMessage):
                    result = msg
        if result is None:
            raise RuntimeError("the SDK ended without a result")
        if result.is_error:
            raise RuntimeError(f"agent run failed: {result.subtype} {result.errors or ''}")
        return TurnResult(text=result.result or "\n".join(texts), session_id=result.session_id,
                          tool_calls=list(tools.calls), cost_usd=result.total_cost_usd)


def available() -> str | None:
    """Return None if the SDK can run here, else a reason (used by `keeper doctor`)."""
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError:
        return "pip install claude-agent-sdk (needs Python 3.10+)"
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    import json
    import subprocess
    from pathlib import Path
    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    try:                                   # a `claude` login on this machine also works
        out = subprocess.run([str(cli), "auth", "status"], capture_output=True, text=True, timeout=20).stdout
        if json.loads(out).get("loggedIn"):
            return None
    except Exception:
        pass
    return "not logged in: run `claude` once and log in, or set CLAUDE_CODE_OAUTH_TOKEN / ANTHROPIC_API_KEY"
