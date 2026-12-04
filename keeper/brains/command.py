"""Brain #2: any command-line coding agent (Claude Code `claude -p`, Gemini CLI, Codex, ...).

The harness tools reach the CLI agent through `python -m keeper mcp`, a small stdio MCP server that
works on the same state files. For Claude Code, its built-in tools are gated by the same policy via
`--permission-prompt-tool mcp__keeper__approve`. The command line is a template in config/keeper.json:

    {system}      the system prompt text        {mcp_config}  path to an MCP config JSON file
    {workspace}   the workspace folder          {model}       the configured model
    {resume}      expands to ["--resume", id] when there is a session, else to nothing
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

from ..tools import TurnTools
from .base import Turn, TurnResult

CLAUDE_CLI = ["claude", "-p", "--output-format", "json", "--model", "{model}",
              "--append-system-prompt", "{system}", "--mcp-config", "{mcp_config}",
              "--tools", "Bash,Read,Edit,Write,Grep,Glob,WebFetch",
              "--permission-prompt-tool", "mcp__keeper__approve", "{resume}"]


class CommandBrain:
    name = "command"

    def __init__(self, argv: list[str] | None = None, model: str | None = None, home: str = "", timeout: float = 1800):
        self.argv = argv or CLAUDE_CLI
        self.model, self.home, self.timeout = model or "", home, timeout

    def _mcp_config(self, turn: Turn) -> str:
        path = os.path.join(self.home, "run", f"mcp-{turn.thread.replace(':', '_')}.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        server = {"command": sys.executable, "args": ["-m", "keeper", "mcp", "--thread", turn.thread],
                  "env": {"KEEPER_HOME": self.home, "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.dirname(__file__)))}}
        with open(path, "w") as f:
            json.dump({"mcpServers": {"keeper": server}}, f)
        return path

    def render(self, turn: Turn) -> list[str]:
        values = {"system": turn.system, "mcp_config": self._mcp_config(turn), "workspace": str(turn.workspace),
                  "model": self.model}
        out: list[str] = []
        for a in self.argv:
            if a == "{resume}":
                out += ["--resume", turn.session_id] if turn.session_id else []
            else:
                out.append(a.format(**values))
        return out

    async def run(self, turn: Turn, tools: TurnTools) -> TurnResult:
        argv = self.render(turn)
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "ANTHROPIC_API_KEY",
                                                          "CLAUDE_CODE_OAUTH_TOKEN", "GEMINI_API_KEY", "OPENAI_API_KEY")}
        env.update({"KEEPER_HOME": self.home, "KEEPER_THREAD": turn.thread})
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, cwd=turn.workspace, env=env)
        try:
            out, err = await asyncio.wait_for(proc.communicate(turn.prompt.encode()), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        if proc.returncode:
            raise RuntimeError(f"{argv[0]} exited {proc.returncode}: {err.decode()[-300:]}")
        text = out.decode().strip()
        try:                                  # Claude Code's --output-format json
            data = json.loads(text)
            return TurnResult(text=str(data.get("result", "")), session_id=data.get("session_id"),
                              tool_calls=list(tools.calls), cost_usd=data.get("total_cost_usd"))
        except (json.JSONDecodeError, AttributeError):
            return TurnResult(text=text, tool_calls=list(tools.calls))
