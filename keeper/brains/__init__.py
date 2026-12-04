"""Pick a brain by name. The harness never imports an SDK unless that brain is chosen."""
from __future__ import annotations

from ..config import Config


def make_brain(cfg: Config):
    if cfg.brain == "scripted":
        from .scripted import ScriptedBrain
        return ScriptedBrain()
    if cfg.brain == "claude":
        from .claude_sdk import ClaudeBrain
        return ClaudeBrain(model=cfg.model, approval_wait=cfg.approval_wait_seconds)
    if cfg.brain == "command":
        from .command import CommandBrain
        return CommandBrain(cfg.command or None, model=cfg.model, home=str(cfg.home), timeout=cfg.turn_timeout_seconds)
    raise SystemExit(f"unknown brain {cfg.brain!r}: use scripted, claude or command")
