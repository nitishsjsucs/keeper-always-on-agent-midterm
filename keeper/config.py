"""Configuration: one JSON file (config/keeper.json) plus a few environment variables for secrets.

Secrets (bot tokens, API keys) never live in the config file; they come from the environment.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    home: Path                                   # state: keeper.db, memory/, logs, outbox files
    workspace: Path                              # the agent's sandbox folder for file and shell tools
    persona: Path
    permissions: Path
    brain: str = "scripted"                      # scripted | claude | command
    model: str | None = "claude-opus-5-5"
    command: list[str] = field(default_factory=list)
    owners: dict[str, list[str]] = field(default_factory=lambda: {"console": ["owner"], "web": ["owner"], "file": ["owner"]})
    owner_default: tuple[str, str] = ("console", "owner")
    channels: list[str] = field(default_factory=lambda: ["console", "web", "file"])
    webhook_url: str | None = None
    telegram_token: str | None = None
    telegram_api: str = "https://api.telegram.org"
    tick_seconds: float = 1.0
    approval_wait_seconds: float = 60.0
    session_idle_minutes: float = 60.0
    history_turns: int = 3
    turn_timeout_seconds: float = 1800.0
    tidy_when: str | None = "daily 03:00"
    web_host: str = "127.0.0.1"
    web_port: int = 8770
    web_token: str | None = None

    @property
    def db(self) -> Path:
        return self.home / "keeper.db"

    @classmethod
    def load(cls, path: str | Path | None = None, **overrides) -> "Config":
        path = Path(path or os.environ.get("KEEPER_CONFIG", ROOT / "config" / "keeper.json"))
        data = json.loads(path.read_text()) if path.exists() else {}
        base = path.parent.parent if path.exists() else ROOT

        def p(key: str, default: str) -> Path:
            v = Path(os.path.expanduser(str(data.get(key, default))))
            return v if v.is_absolute() else (base / v).resolve()

        home = Path(os.environ["KEEPER_HOME"]).resolve() if os.environ.get("KEEPER_HOME") else p("home", "state")
        cfg = cls(home=home, workspace=p("workspace", "workspace"), persona=p("persona", "config/persona.md"),
                  permissions=p("permissions", "config/permissions.json"))
        for k, v in data.items():
            if k in ("home", "workspace", "persona", "permissions"):
                continue
            if hasattr(cfg, k):
                setattr(cfg, k, tuple(v) if k == "owner_default" else v)
        cfg.telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", cfg.telegram_token)
        cfg.web_token = os.environ.get("KEEPER_WEB_TOKEN", cfg.web_token)
        if os.environ.get("TELEGRAM_OWNER_ID"):
            cfg.owners.setdefault("telegram", []).append(os.environ["TELEGRAM_OWNER_ID"])
        for k, v in overrides.items():
            if v is not None:
                setattr(cfg, k, v)
        cfg.home.mkdir(parents=True, exist_ok=True)
        cfg.workspace.mkdir(parents=True, exist_ok=True)
        return cfg
