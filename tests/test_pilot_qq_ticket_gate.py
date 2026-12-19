"""Shared-reply ticket gate tests, including the full HTTP bridge chain."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "acceptance"))
sys.path.insert(0, str(HERE.parent))

import stage3_acceptance as base

base.install_astrbot_stubs()
plugin_mod = base.load_plugin_module()

from pilot_bridge import PilotBridge, progress_bridge_response
from remote_memory import BRIDGE_PATH, RemoteMemory

PLATFORM = "pilot-qq"
ACCOUNT = "pilot-user"
TOKEN = "t" * 40


class FakeRemote:
    def __init__(self, pilot=None, *, unavailable=False):
        self.pilot = pilot
        self.unavailable = unavailable

    def identity(self, event):
        return {"platform_id": event.get_platform_id(),
                "sender_id": ACCOUNT, "session_id": event.get_session_id()}

    async def call(self, identity, action, **fields):
        if self.unavailable:
            raise RuntimeError("authorization service unavailable")
        if action == "gate_finish":
            return self.pilot.finish_gate(
                identity["platform_id"], identity["session_id"], fields.get("ticket")
            )
        return {"allow": False}


class FakeEvent:
    def __init__(self, text, *, broken_extras=False):
        self.unified_msg_origin = f"{PLATFORM}:FriendMessage:{ACCOUNT}"
        self.extras = {}
        self.broken_extras = broken_extras
        self.result = types.SimpleNamespace(chain=[types.SimpleNamespace(text=text)])
        self.sent = []
        self.req_id = "?"

    def get_platform_id(self):
        return PLATFORM

    def get_session_id(self):
        return ACCOUNT

    def get_sender_id(self):
        return ACCOUNT

    def get_message_type(self):
        return types.SimpleNamespace(value="FriendMessage")

    def get_result(self):
        return self.result

    def set_result(self, result):
        self.result = result

    def get_extra(self, key, default=None):
        if self.broken_extras:
            raise RuntimeError("extras unavailable")
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        if self.broken_extras:
            raise RuntimeError("extras unavailable")
        self.extras[key] = value

    async def send(self, message):
        self.sent.append("".join(str(getattr(c, "text", "")) for c in message.chain))


class BridgeServer:
    """Minimal HTTP bridge endpoint over the real PilotBridge/plugin handler."""

    def __init__(self, pilot):
        self.pilot = pilot
        self.after_read = None
        self.drop_ticket = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.path != BRIDGE_PATH:
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.send_error(403)
                    return
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                session = payload["session_id"]
                action = payload.get("action")
                if action == "tool" and payload.get("name") == "cyrene_read_progress":
                    event = types.SimpleNamespace(
                        extras={},
                        get_platform_id=lambda: payload["platform_id"],
                        get_session_id=lambda: session,
                        get_extra=lambda key, default=None: event.extras.get(key, default),
                        set_extra=lambda key, value: event.extras.__setitem__(key, value),
                    )
                    fake_plugin = types.SimpleNamespace(
                        remote_memory=None, pilot=owner.pilot
                    )

                    async def collect():
                        parts = []
                        async for part in plugin_mod.CyreneMemoryPlugin.cyrene_read_progress(
                            fake_plugin, event
                        ):
                            parts.append(part)
                        return "\n".join(parts)

                    result = asyncio.run(collect())
                    response = progress_bridge_response(event, result)
                    if owner.drop_ticket:
                        response.pop("share_ticket", None)
                    hook = owner.after_read
                    if hook is not None:
                        owner.after_read = None
                        hook(response)
                elif action == "gate_finish":
                    response = owner.pilot.finish_gate(
                        payload["platform_id"], session, payload.get("ticket")
                    )
                elif action == "gate":
                    response = owner.pilot.gate(payload["platform_id"], session)
                else:
                    response = {"error": "unknown action"}
                body = json.dumps(response).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def remote(self):
        with mock.patch.dict(os.environ, {"CYRENE_ASTRBOT_BRIDGE_TOKEN": TOKEN}):
            return RemoteMemory({
                "endpoint": f"http://127.0.0.1:{self.port}",
                "platform_id": PLATFORM,
                "sender_id": ACCOUNT,
            })


def run(coro):
    return asyncio.run(coro)


class PilotCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "PILOT_PROJECT_DB": str(Path(self.tmp.name) / "pilot.db"),
            "PILOT_ENABLED": "1",
            "PILOT_QQ_PLATFORM": PLATFORM,
            "PILOT_QQ_ACCOUNT": ACCOUNT,
            "PILOT_QQ_SESSION_ID": ACCOUNT,
            "PILOT_QQ_GATE": "1",
            "CYRENE_ASTRBOT_BRIDGE_TOKEN": TOKEN,
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.pilot = PilotBridge()
        self.project = self.pilot.create("chat-session", "英语试点")["project_id"]
        self.pilot.bind("chat-session", self.project)
        self.pilot.bind(ACCOUNT, self.project)

    def publish(self, text, revision=0):
        self.pilot.patch("chat-session", self.project, revision, {
            "progress": "私稿", "blocker": "批注", "next_step": "复习",
            "deadline": "2030-04-01",
        })
        preview = self.pilot.owner_preview("chat-session", text)["preview_id"]
        self.pilot.owner_approve("chat-session", preview)

    def read_ticket(self):
        reply = self.pilot.read_progress(PLATFORM, ACCOUNT)
        self.assertEqual(reply["status"], "ok")
        self.assertTrue(reply.get("share_ticket"))
        return reply["share_ticket"]

    def fake_self(self, remote):
        fake = types.SimpleNamespace(remote_memory=remote, pilot=None)
        fake._guard_pilot_send = types.MethodType(
            plugin_mod.CyreneMemoryPlugin._guard_pilot_send, fake
        )
        return fake

    def gate(self, event, remote):
        fake_self = self.fake_self(remote)
        run(plugin_mod.CyreneMemoryPlugin.pilot_qq_final_gate(fake_self, event))
        if event.result is not None and getattr(event.result, "chain", None):
            run(event.send(event.result))

class TicketGateTests(PilotCase):
    def test_rewritten_shared_reply_allowed_while_authorized(self):
        self.publish("示例分享正控段")
        ticket = self.read_ticket()
        event = FakeEvent("模型改写后的共享内容，完全不含原句")
        event.set_extra("_pilot_share_ticket", ticket)
        event.set_extra("_pilot_share_status", "ok")
        self.gate(event, FakeRemote(self.pilot))
        self.assertEqual(event.sent, ["模型改写后的共享内容，完全不含原句"])

    def test_rewritten_reply_cancelled_after_revoke_and_on_retry(self):
        self.publish("示例分享第二段")
        ticket = self.read_ticket()
        self.assertEqual(self.pilot.owner_revoke("chat-session")["status"], "updated")
        for attempt in range(2):
            event = FakeEvent(f"完全改写的旧进度-{attempt}")
            event.set_extra("_pilot_share_ticket", ticket)
            event.set_extra("_pilot_share_status", "ok")
            self.gate(event, FakeRemote(self.pilot))
            self.assertIsNone(event.result)
            self.assertEqual(event.sent, [])
        self.assertFalse(self.pilot.finish_gate(PLATFORM, ACCOUNT, ticket)["allow"])

    def test_auth_service_unavailable_cancels_whole_shared_reply(self):
        self.publish("示例分享第三段")
        ticket = self.read_ticket()
        event = FakeEvent("模型改写后的共享内容")
        event.set_extra("_pilot_share_ticket", ticket)
        event.set_extra("_pilot_share_status", "ok")
        self.gate(event, FakeRemote(unavailable=True))
        self.assertIsNone(event.result)
        self.assertEqual(event.sent, [])

    def test_missing_ticket_for_shared_turn_is_cancelled(self):
        event = FakeEvent("模型改写后的共享内容")
        event.set_extra("_pilot_share_status", "ok")
        self.gate(event, FakeRemote(self.pilot))
        self.assertIsNone(event.result)
        self.assertEqual(event.sent, [])

    def test_after_sent_log_has_no_body_or_session(self):
        event = FakeEvent("秘密正文内容")
        event.set_extra("_pilot_req_id", "req123")
        fake_self = types.SimpleNamespace(remote_memory=None, pilot=None)
        with mock.patch.object(plugin_mod.logger, "info") as info:
            run(plugin_mod.CyreneMemoryPlugin.pilot_qq_after_sent(fake_self, event))
        message = info.call_args.args[0]
        self.assertIn("req=req123", message)
        self.assertNotIn("秘密正文内容", message)
        self.assertNotIn(ACCOUNT, message)
        self.assertNotIn(PLATFORM, message)

    def test_send_failure_log_does_not_include_body(self):
        self.publish("示例分享发送异常段")
        ticket = self.read_ticket()
        event = FakeEvent("秘密发送正文")

        async def failing_send(_message):
            raise RuntimeError("adapter echoed 秘密发送正文")

        event.send = failing_send
        event.set_extra("_pilot_share_ticket", ticket)
        event.set_extra("_pilot_share_status", "ok")
        fake_self = self.fake_self(FakeRemote(self.pilot))
        run(plugin_mod.CyreneMemoryPlugin.pilot_qq_final_gate(fake_self, event))
        with mock.patch.object(plugin_mod.logger, "error") as error:
            with self.assertRaises(RuntimeError):
                run(event.send(event.result))
        logged = " ".join(str(c.args[0]) for c in error.call_args_list)
        self.assertIn("SEND_FAIL", logged)
        self.assertNotIn("秘密发送正文", logged)
        self.assertEqual(event.result.chain, [])


class FullBridgeChainTests(PilotCase):
    def setUp(self):
        super().setUp()
        self.server = BridgeServer(self.pilot)
        self.addCleanup(self.server.close)
        self.remote = self.server.remote()

    def test_interleaved_same_session_reads_keep_body_and_ticket_together(self):
        self.publish("第一条共享正文", 0)
        ready = threading.Event()
        release = threading.Event()

        def pause_first(_response):
            ready.set()
            self.assertTrue(release.wait(5))

        self.server.after_read = pause_first
        first_result = {}

        def first_request():
            first_result.update(run(self.remote.call(
                {"platform_id": PLATFORM, "sender_id": ACCOUNT, "session_id": ACCOUNT},
                "tool", name="cyrene_read_progress", arguments={},
            )))

        worker = threading.Thread(target=first_request, daemon=True)
        worker.start()
        self.assertTrue(ready.wait(5))
        self.assertEqual(self.pilot.owner_revoke("chat-session")["status"], "updated")
        self.publish("第二条共享正文", 1)
        second = run(self.remote.call(
            {"platform_id": PLATFORM, "sender_id": ACCOUNT, "session_id": ACCOUNT},
            "tool", name="cyrene_read_progress", arguments={},
        ))
        release.set()
        worker.join(timeout=5)
        first = first_result
        self.assertIn("第一条共享正文", first["reply"])
        self.assertIn("第二条共享正文", second["reply"])
        self.assertTrue(first.get("share_ticket"))
        self.assertTrue(second.get("share_ticket"))
        self.assertNotEqual(first["share_ticket"], second["share_ticket"])

    def test_shared_turn_with_lost_ticket_sends_zero_and_normal_still_sends(self):
        self.publish("示例分享丢票段")
        self.server.drop_ticket = True
        shared = FakeEvent("模型改写后的共享正文", broken_extras=True)
        fake_self = self.fake_self(self.remote)

        async def tool_call():
            parts = []
            async for part in plugin_mod.CyreneMemoryPlugin.cyrene_read_progress(
                fake_self, shared
            ):
                parts.append(part)
            return "\n".join(parts)

        run(tool_call())
        self.assertEqual(self.remote.share_state(shared)["shared"], True)
        self.assertIsNone(self.remote.share_state(shared)["ticket"])
        self.gate(shared, self.remote)
        self.assertIsNone(shared.result)
        self.assertEqual(shared.sent, [])

        normal = FakeEvent("普通回复正文，不含共享标记", broken_extras=True)
        self.gate(normal, self.remote)
        self.assertEqual(normal.sent, ["普通回复正文，不含共享标记"])


if __name__ == "__main__":
    unittest.main()
