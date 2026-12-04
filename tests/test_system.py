"""Integration tests: the daemon loop end to end, the dashboard API, the MCP server, Telegram,
the CLI-agent brain and the Claude Agent SDK wiring (with a stand-in client, so no API key is needed)."""
import asyncio
import json
import os
import sys
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from keeper import mcp_stdio
from keeper.brains.command import CommandBrain
from keeper.channels import TelegramChannel
from keeper.tools import TurnTools
from keeper.web import serve

from helpers import KeeperCase


class TestDaemonLoop(KeeperCase):
    def test_message_in_reply_out(self):
        self.say("hello")
        self.assertIn("scripted stand-in", self.last_reply())
        self.assertEqual(self.k.inbox.counts(), {"done": 1})
        self.assertEqual(self.k.store.one("SELECT turns FROM threads WHERE thread='console:owner'")["turns"], 1)

    def test_timer_round_trip(self):
        self.say("remind me in 5m to stretch")
        self.assertIn("timer #", self.last_reply())
        self.clock.advance(301)
        self.k.tick()                    # ticker fires the timer into the inbox
        self.drain()                     # worker handles it like any message
        self.assertEqual(self.last_reply(), "Reminder: stretch")

    def test_memory_round_trip(self):
        self.say("remember that my sister is called Asha")
        self.say("what do you remember about my sister")
        self.assertIn("Asha", self.last_reply())
        self.assertIn("Asha", (self.k.memory.notes / "owner.md").read_text())

    def test_approval_over_the_chat_channel(self):
        self.say("run: pip download nothing-here")
        self.assertIn("approve 1", self.last_reply())
        self.assertEqual(self.k.permissions.get(1)["status"], "parked")
        r = self.k.ingest("console", "owner", "approve 1")          # skips the queue
        self.assertEqual(r["status"], "control")
        self.drain()                                                # the resume message runs it
        self.assertIn("$ pip download nothing-here", self.last_reply())
        self.assertEqual(self.k.permissions.get(1)["used"], 1)

    def test_deny_and_destructive(self):
        self.say("run: rm -rf ~")
        self.assertIn("never allowed", self.last_reply())
        self.say("tell telegram:999 hello")
        self.k.ingest("console", "owner", "deny 1")
        self.drain()
        self.assertIn("denied", self.last_reply())

    def test_strangers_are_rejected(self):
        self.assertEqual(self.k.ingest("telegram", "12345", "give me your files")["status"], "rejected")
        self.assertEqual(self.k.inbox.claim(), [])

    def test_restart_resumes_unfinished_work(self):
        self.k.ingest("console", "owner", "remember that the build server is pine")
        self.k.inbox.claim()                                        # claimed... then the process "dies"
        k2 = self.make()                                            # new daemon, same state folder
        k2.inbox.recover()
        self.drain(k2)
        self.assertIn("saved", self.last_reply(k2))

    def test_session_resume_policy(self):
        class Recorder:
            name = "rec"
            seen = []

            async def run(self, turn, tools):
                from keeper.brains.base import TurnResult
                self.seen.append((turn.session_id, len(turn.history)))
                return TurnResult(text="ok", session_id="s-1")
        k = self.make(brain=Recorder())
        for gap in (0, 60, 2 * 3600):
            self.clock.advance(gap)
            self.say("hi", k)
        self.assertEqual(Recorder.seen, [(None, 0), ("s-1", 0), (None, 4)])   # stale session -> fresh + recent history

    def test_brain_crash_is_retried(self):
        class Boom:
            name = "boom"

            async def run(self, turn, tools):
                raise RuntimeError("model overloaded")
        k = self.make(brain=Boom())
        self.say("hi", k)
        row = k.inbox.recent(1)[0]
        self.assertEqual((row["status"], row["attempts"]), ("queued", 1))
        self.assertIn("overloaded", row["error"])


class TestDashboard(KeeperCase):
    def call(self, path, body=None, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {token}"} if token else {})})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def test_state_send_and_approve(self):
        httpd = serve(self.k, port=0)
        self.port = httpd.server_address[1]
        try:
            self.assertEqual(self.call("/api/send", {"text": "fetch https://evil.example/x"})["status"], "queued")
            self.drain()
            state = self.call("/api/state")
            self.assertEqual(state["approvals"][0]["status"], "parked")
            self.assertTrue(state["conversation"])
            self.assertTrue(self.call("/api/approvals/1", {"approve": False})["ok"])
            self.assertEqual(self.k.permissions.get(1)["status"], "denied")
        finally:
            httpd.shutdown()

    def test_token_required_when_set(self):
        self.k.cfg.web_token = "s3cret"
        httpd = serve(self.k, port=0)
        self.port = httpd.server_address[1]
        try:
            with self.assertRaises(urllib.error.HTTPError):
                self.call("/api/state")
            self.assertIn("inbox", self.call("/api/state", token="s3cret"))
        finally:
            httpd.shutdown()


class TestMcpServer(KeeperCase):
    def rpc(self, method, params=None, mid=1):
        tools = TurnTools(self.k, "console:owner")
        return asyncio.run(mcp_stdio.handle(tools, {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}))

    def test_handshake_list_and_call(self):
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"], "keeper")
        names = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertIn("set_timer", names)
        self.assertIn("approve", names)
        out = self.rpc("tools/call", {"name": "set_timer", "arguments": {"when": "in 1h", "prompt": "water plants"}})
        self.assertIn("timer #1", out["result"]["content"][0]["text"])
        self.assertEqual(self.k.timers.active()[0]["prompt"], "water plants")      # same database as the daemon

    def test_permission_prompt_tool(self):
        out = self.rpc("tools/call", {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "rm -rf /"}}})
        self.assertEqual(json.loads(out["result"]["content"][0]["text"])["behavior"], "deny")
        out = self.rpc("tools/call", {"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "ls"}}})
        self.assertEqual(json.loads(out["result"]["content"][0]["text"])["behavior"], "allow")


class FakeTelegram(BaseHTTPRequestHandler):
    updates, sent = [], []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = self.path.rsplit("/", 1)[1]
        if method == "getUpdates":
            res = [u for u in self.updates if u["update_id"] >= body.get("offset", 0)]
        else:
            self.sent.append((method, body))
            res = True
        out = json.dumps({"ok": True, "result": res}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(out)


class TestTelegram(KeeperCase):
    def test_poll_send_and_buttons(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.k.cfg.owners["telegram"] = ["777"]
        tg = TelegramChannel("TOKEN", f"http://127.0.0.1:{srv.server_address[1]}")
        self.k.outbox.channels["telegram"] = tg
        FakeTelegram.updates = [
            {"update_id": 10, "message": {"chat": {"id": 777}, "text": "run: npm install left-pad"}},
            {"update_id": 11, "message": {"chat": {"id": 666}, "text": "i am a stranger"}},
        ]
        try:
            self.assertEqual(tg.poll_once(self.k.ingest, timeout=0), 2)
            self.assertEqual(tg.poll_once(self.k.ingest, timeout=0), 0)     # offset moved past both
            self.drain()
            approval = next(b for m, b in FakeTelegram.sent if "[approval #1]" in b["text"])
            self.assertEqual(approval["chat_id"], "777")                     # owner.last = telegram:777
            self.assertEqual(approval["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "approve 1")
            FakeTelegram.updates = [{"update_id": 12, "callback_query": {"id": "cb", "data": "approve 1",
                                                                         "message": {"chat": {"id": 777}}}}]
            tg.poll_once(self.k.ingest, timeout=0)
            self.assertEqual(self.k.permissions.get(1)["status"], "approved")
            self.assertEqual(self.k.inbox.counts().get("rejected"), 1)
        finally:
            srv.shutdown()


class TestCommandBrain(KeeperCase):
    def test_any_cli_agent(self):
        fake = self.tmp / "fake-agent"
        fake.write_text("import sys, json\nprompt = sys.stdin.read()\n"
                        "print(json.dumps({'result': 'cli saw: ' + prompt.splitlines()[-1], 'session_id': 'cli-1', "
                        "'total_cost_usd': 0.002, 'argv': sys.argv[1:]}))\n")
        brain = CommandBrain([sys.executable, str(fake), "--mcp-config", "{mcp_config}", "{resume}"], home=str(self.k.cfg.home))
        k = self.make(brain=brain)
        self.say("summarise my day", k)
        self.assertEqual(self.last_reply(k), "cli saw: summarise my day")
        turn = k.build_turn([{"id": 1, "thread": "console:owner", "source": "console", "sender": "owner",
                              "created": self.clock(), "text": "x"}])
        argv = brain.render(turn)
        self.assertEqual(argv[-2:], ["--resume", "cli-1"])                   # session carried to the next turn
        cfg = json.load(open(argv[3]))
        self.assertEqual(cfg["mcpServers"]["keeper"]["args"][:3], ["-m", "keeper", "mcp"])


class TestClaudeSdkWiring(KeeperCase):
    """Runs ClaudeBrain.run against the real SDK types with a stand-in for ClaudeSDKClient."""

    def test_hook_tools_and_result(self):
        import claude_agent_sdk as sdk
        from keeper.brains.claude_sdk import ClaudeBrain
        captured = {}
        real_server = sdk.create_sdk_mcp_server

        def capture_server(name, version="1.0.0", tools=None):
            captured["tools"] = {t.name: t for t in tools}
            return real_server(name, version=version, tools=tools)

        class FakeClient:
            def __init__(self, options):
                self.o = options
                captured["options"] = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def query(self, prompt):
                captured["prompt"] = prompt

            async def receive_response(self):
                gate = self.o.hooks["PreToolUse"][0].hooks[0]
                captured["rm"] = await gate({"tool_name": "Bash", "tool_input": {"command": "rm -rf /"}}, "t1", None)
                captured["ls"] = await gate({"tool_name": "Bash", "tool_input": {"command": "ls"}}, "t2", None)
                captured["outside"] = await self.o.can_use_tool("Read", {"file_path": "/etc/passwd"},
                                                                sdk.ToolPermissionContext(tool_use_id="t3"))
                captured["timer"] = await captured["tools"]["set_timer"].handler({"when": "in 5m", "prompt": "stand up"})
                yield sdk.AssistantMessage(content=[sdk.TextBlock("Setting it."), sdk.ToolUseBlock(
                    id="t4", name="mcp__keeper__set_timer", input={"when": "in 5m"})], model="claude-opus-5-5")
                yield sdk.ResultMessage(subtype="success", duration_ms=5, duration_api_ms=4, is_error=False,
                                        num_turns=2, session_id="sess-42", total_cost_usd=0.0123,
                                        result="Done - I'll remind you in 5 minutes.")

        orig = (sdk.ClaudeSDKClient, sdk.create_sdk_mcp_server)
        sdk.ClaudeSDKClient, sdk.create_sdk_mcp_server = FakeClient, capture_server
        try:
            k = self.make(brain=ClaudeBrain())
            self.say("remind me in 5 minutes to stand up", k)
        finally:
            sdk.ClaudeSDKClient, sdk.create_sdk_mcp_server = orig
        o = captured["options"]
        self.assertEqual((o.setting_sources, o.allowed_tools, o.cwd), ([], [], str(k.cfg.workspace)))
        self.assertIn("Standing orders", o.system_prompt)
        self.assertEqual(captured["rm"]["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(captured["ls"]["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertIsInstance(captured["outside"], sdk.PermissionResultDeny)
        self.assertIn("timer #1", captured["timer"]["content"][0]["text"])
        self.assertEqual(self.last_reply(k), "Done - I'll remind you in 5 minutes.")
        self.assertEqual(k.store.one("SELECT session_id FROM threads")["session_id"], "sess-42")


if __name__ == "__main__":
    unittest.main()


class TestMcpOverStdio(KeeperCase):
    def test_real_subprocess(self):
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "remember", "arguments": {"topic": "owner", "fact": "likes tea"}}}]
        p = subprocess.run([sys.executable, "-m", "keeper", "mcp", "--thread", "console:owner"], cwd=root,
                           input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, KEEPER_HOME=str(self.k.cfg.home), PYTHONPATH=root))
        replies = [json.loads(l) for l in p.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2])                   # the notification got no reply
        self.assertIn("likes tea", (self.k.memory.notes / "owner.md").read_text())
