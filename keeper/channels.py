"""Channel adapters: the edges of the system. Each one knows how to deliver text somewhere, and some
also know how to listen. None of them touch the agent: inbound text goes to `Gate.ingest`, outbound
text comes from the outbox. Adding Slack or email means adding one small class here.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable

APPROVAL = re.compile(r"^\[approval #(\d+)\]")


class ConsoleChannel:
    """Prints to the daemon's terminal and appends to state/console.log (so `keeper tail` can follow it)."""
    name = "console"

    def __init__(self, log_path: str | Path, echo: bool = True):
        self.log, self.echo = Path(log_path), echo

    def send(self, recipient: str, text: str) -> None:
        line = f"{datetime.now():%H:%M:%S} keeper -> {recipient}: {text}"
        if self.echo:
            print(line, flush=True)
        with self.log.open("a") as f:
            f.write(line + "\n")


class WebChannel:
    """The dashboard reads replies straight from the outbox table, so 'delivery' is just marking it sent."""
    name = "web"

    def send(self, recipient: str, text: str) -> None:
        return None


class FileChannel:
    """Writes each message as a file, and listens on a drop folder: any .txt/.md dropped in becomes a message."""
    name = "file"

    def __init__(self, out_dir: str | Path, drop_dir: str | Path):
        self.out, self.drop = Path(out_dir), Path(drop_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.drop / "processed").mkdir(parents=True, exist_ok=True)

    def send(self, recipient: str, text: str) -> None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        (self.out / f"{stamp}-{recipient}.md").write_text(text + "\n")

    def poll(self, ingest: Callable[..., object]) -> int:
        n = 0
        for p in sorted(self.drop.glob("*")):
            if p.suffix in (".txt", ".md") and p.is_file():
                ingest("file", "owner", p.read_text().strip(), dedupe=f"file:{p.name}:{p.stat().st_mtime}")
                p.rename(self.drop / "processed" / p.name)
                n += 1
        return n


class WebhookChannel:
    """POSTs JSON to a URL you choose (ntfy.sh, a Slack/Discord incoming webhook, your own server)."""
    name = "webhook"

    def __init__(self, url: str, timeout: float = 10):
        self.url, self.timeout = url, timeout

    def send(self, recipient: str, text: str) -> None:
        body = json.dumps({"recipient": recipient, "text": text}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=self.timeout).read()


class TelegramChannel:
    """Talk to the agent from your phone. Uses the Bot HTTP API with plain urllib (no extra packages).

    Only chat ids listed as owners can talk to it; anyone else is rejected at the door. Approval
    requests get Approve / Deny buttons that resolve the approval directly (they skip the queue).
    """
    name = "telegram"

    def __init__(self, token: str, base_url: str = "https://api.telegram.org"):
        self.api = f"{base_url}/bot{token}"
        self.offset = 0
        self._stop = threading.Event()

    def _call(self, method: str, payload: dict, timeout: float = 15) -> dict:
        req = urllib.request.Request(f"{self.api}/{method}", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method}: {data.get('description')}")
        return data

    def send(self, recipient: str, text: str) -> None:
        m = APPROVAL.match(text)
        for i in range(0, len(text), 4000):                   # Telegram's message limit is 4096
            payload = {"chat_id": recipient, "text": text[i:i + 4000]}
            if m and i == 0:
                n = m.group(1)
                payload["reply_markup"] = {"inline_keyboard": [[
                    {"text": "Approve", "callback_data": f"approve {n}"},
                    {"text": "Deny", "callback_data": f"deny {n}"}]]}
            self._call("sendMessage", payload)

    def poll_once(self, ingest: Callable[..., object], timeout: int = 25) -> int:
        data = self._call("getUpdates", {"offset": self.offset, "timeout": timeout}, timeout=timeout + 10)
        n = 0
        for upd in data.get("result", []):
            self.offset = max(self.offset, upd["update_id"] + 1)
            if "callback_query" in upd:                       # a button press: "approve 7" / "deny 7"
                cq = upd["callback_query"]
                ingest("telegram", str(cq["message"]["chat"]["id"]), cq["data"], dedupe=f"tg:{upd['update_id']}")
                self._call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Noted"})
            elif "message" in upd and "text" in upd["message"]:
                msg = upd["message"]
                ingest("telegram", str(msg["chat"]["id"]), msg["text"], dedupe=f"tg:{upd['update_id']}")
            n += 1
        return n

    def listen(self, ingest: Callable[..., object]) -> threading.Thread:
        def loop():
            while not self._stop.is_set():
                try:
                    self.poll_once(ingest)
                except Exception as e:  # network blips: wait and try again, forever
                    print(f"telegram poll error: {e}", flush=True)
                    self._stop.wait(5)
        t = threading.Thread(target=loop, name="telegram", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()


def wait_until(pred: Callable[[], bool], seconds: float = 5, step: float = 0.05) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()
