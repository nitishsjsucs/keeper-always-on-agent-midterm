"""The dashboard and its small JSON API (standard library http.server).

It is both a window (every piece of the harness, live) and a channel: the chat box is the "web"
channel, and the Approve / Deny buttons resolve approvals directly. It binds to 127.0.0.1 by default;
binding anywhere else requires KEEPER_WEB_TOKEN, sent as a Bearer header or ?token= once (then a cookie).
"""
from __future__ import annotations

import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATIC = Path(__file__).parent / "static"


def snapshot(k) -> dict:
    s = k.store
    hb = float(s.get("heartbeat", "0"))
    web_thread = "web:owner"
    convo = s.all("SELECT 'in' dir, source, id, created ts, text FROM inbox WHERE thread=? AND status!='rejected' "
                  "UNION ALL SELECT 'out', 'keeper', id, created, text FROM outbox WHERE thread=? ORDER BY ts DESC LIMIT 40",
                  (web_thread, web_thread))
    return {
        "now": time.time(), "heartbeat": hb, "started": float(s.get("started", "0")),
        "brain": k.cfg.brain, "channels": list(k.outbox.channels), "counts": k.inbox.counts(),
        "inbox": k.inbox.recent(25), "timers": k.timers.active(), "approvals": k.permissions.recent(15),
        "outbox": k.outbox.recent(25), "events": s.all("SELECT * FROM events ORDER BY id DESC LIMIT 80"),
        "threads": s.all("SELECT * FROM threads ORDER BY updated DESC LIMIT 10"),
        "memory": k.memory.files(), "conversation": list(reversed(convo)),
        "policy": [{"tool": r["tool"], "decision": r["decision"], "reason": r.get("reason", "")}
                   for r in k.permissions.policy.rules],
    }


def make_handler(keeper):
    token = keeper.cfg.web_token

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the daemon's terminal for the agent's own output
            pass

        def _authed(self) -> bool:
            if not token:
                return True
            q = parse_qs(urlparse(self.path).query).get("token", [""])[0]
            auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
            cookie = next((c.split("=", 1)[1] for c in self.headers.get("Cookie", "").split("; ") if c.startswith("keeper=")), "")
            return any(hmac.compare_digest(x, token) for x in (q, auth, cookie) if x)

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data, code=200):
            self._send(code, json.dumps(data, default=str).encode(), "application/json")

        def do_GET(self):
            if not self._authed():
                return self._json({"error": "token required"}, 401)
            path = urlparse(self.path).path
            if path == "/":
                extra = {"Set-Cookie": f"keeper={token}; HttpOnly; SameSite=Strict"} if token else None
                return self._send(200, (STATIC / "dashboard.html").read_bytes(), "text/html; charset=utf-8", extra)
            if path in ("/dashboard.js", "/dashboard.css"):
                ctype = "text/javascript" if path.endswith(".js") else "text/css"
                return self._send(200, (STATIC / path[1:]).read_bytes(), ctype)
            if path == "/api/state":
                return self._json(snapshot(keeper))
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._authed():
                return self._json({"error": "token required"}, 401)
            n = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            parts = urlparse(self.path).path.strip("/").split("/")
            if parts == ["api", "send"] and body.get("text", "").strip():
                return self._json(keeper.ingest("web", "owner", body["text"].strip()))
            if len(parts) == 3 and parts[:2] == ["api", "approvals"]:
                a = keeper.permissions.decide(int(parts[2]), bool(body.get("approve")), by="web:owner")
                return self._json({"ok": bool(a), "approval": a})
            if len(parts) == 4 and parts[:2] == ["api", "timers"] and parts[3] == "cancel":
                return self._json({"ok": keeper.timers.cancel(int(parts[2]))})
            self._json({"error": "bad request"}, 400)

    return Handler


def serve(keeper, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    host = host or keeper.cfg.web_host
    port = port or keeper.cfg.web_port
    if host not in ("127.0.0.1", "localhost", "::1") and not keeper.cfg.web_token:
        raise SystemExit("refusing to serve the dashboard beyond localhost without KEEPER_WEB_TOKEN")
    httpd = ThreadingHTTPServer((host, port), make_handler(keeper))
    threading.Thread(target=httpd.serve_forever, name="web", daemon=True).start()
    return httpd
