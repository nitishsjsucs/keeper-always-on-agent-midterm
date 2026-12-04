import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from keeper.brains.scripted import ScriptedBrain
from keeper.config import Config
from keeper.daemon import Keeper


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0):   # 2027-01-15, a Friday
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class KeeperCase(unittest.TestCase):
    """Each test gets its own state folder and workspace, a fake clock and the scripted brain."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keeper-test-"))
        os.environ["KEEPER_HOME"] = str(self.tmp / "state")
        self.clock = FakeClock()
        self.k = self.make()

    def make(self, brain=None, **over):
        over.setdefault("approval_wait_seconds", 0.2)
        cfg = Config.load(workspace=self.tmp / "ws", **over)
        cfg.workspace.mkdir(parents=True, exist_ok=True)
        return Keeper(cfg, brain=brain or ScriptedBrain(), clock=self.clock, echo=False)

    def tearDown(self):
        self.k.store.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("KEEPER_HOME", None)

    def drain(self, k=None):
        k = k or self.k

        async def go():
            while await k.step():
                pass
        asyncio.run(go())
        k.tick()

    def say(self, text, k=None):
        k = k or self.k
        r = k.ingest("console", "owner", text)
        self.drain(k)
        return r

    def last_reply(self, k=None):
        rows = (k or self.k).outbox.recent(1)
        return rows[0]["text"] if rows else None
