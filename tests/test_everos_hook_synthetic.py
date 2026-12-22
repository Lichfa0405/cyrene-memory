"""Synthetic hook-level test for the optional EverOS adapter wiring."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "acceptance"))

import stage3_acceptance as base  # noqa: E402

base.install_astrbot_stubs()
os.environ.setdefault(
    "CYRENE_DB", str(Path(tempfile.mkdtemp(prefix="everos-hook-")) / "plugin.db")
)
plugin_mod = base.load_plugin_module()


def run(coro):
    return asyncio.run(coro)


def config():
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": False},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": False,
    }


def event(content: str, *, session: str) -> base.FakeEvent:
    item = base.FakeEvent(
        sender_id="synthetic-actor",
        sender_name="Synthetic",
        session_id=session,
        platform_id="synthetic-instance",
        message_type="FriendMessage",
    )
    item.message_str = content
    return item


class FakeAdapter:
    query_timeout_seconds = 2.0

    def __init__(self, result: dict):
        self.result = result
        self.calls: list[tuple[str, str]] = []

    def should_handle(self, session: str) -> bool:
        return True

    def answer_context(self, session: str, query: str) -> dict:
        self.calls.append((session, query))
        return dict(self.result)


class EverOSHookSyntheticTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="everos-hook-")
        os.environ["CYRENE_DB"] = str(Path(self.tmp.name) / "plugin.db")
        self.plugin = plugin_mod.CyreneMemoryPlugin(types.SimpleNamespace(), config())
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        try:
            run(self.plugin.terminate())
        finally:
            self.tmp.cleanup()

    def test_context_is_prefixed_and_stops_further_injection(self) -> None:
        adapter = FakeAdapter({
            "enabled": True,
            "route": "course_requirement",
            "context": "EVEROS-CONTEXT",
            "sources": ["everos://knowledge/demo/1"],
            "clarify": None,
            "everos_calls": 1,
            "injection_chars": len("EVEROS-CONTEXT"),
            "writes": 0,
        })
        self.plugin.everos_adapter = adapter
        item = event("课程要求是什么？", session="session-course-demo")
        request = types.SimpleNamespace(prompt="ORIGINAL")
        with mock.patch.object(self.plugin, "_is_private_chat", return_value=False):
            run(self.plugin.on_llm_request(item, request))
        self.assertEqual(request.prompt, "EVEROS-CONTEXT\n\nORIGINAL")
        self.assertFalse(item.stopped)
        self.assertEqual(adapter.calls, [("session-course-demo", "课程要求是什么？")])
        self.assertEqual(self.plugin.last_everos_result["route"], "course_requirement")

    def test_legacy_clarify_is_ignored_and_message_continues(self) -> None:
        """R1 / Issue #16: even a legacy adapter clarify must never stop the
        event; the original message keeps flowing into the normal chain."""
        adapter = FakeAdapter({
            "enabled": True,
            "route": "ambiguous_update",
            "context": "",
            "sources": [],
            "clarify": "CLARIFY-SYNTHETIC",
            "everos_calls": 0,
            "injection_chars": 0,
            "writes": 0,
        })
        self.plugin.everos_adapter = adapter
        item = event("帮我把示例任务的进度更新一下", session="everos-test-a")
        request = types.SimpleNamespace(prompt="ORIGINAL")
        with mock.patch.object(self.plugin, "_is_private_chat", return_value=False):
            run(self.plugin.on_llm_request(item, request))
        self.assertFalse(item.stopped)
        self.assertEqual(item.sent, [])
        self.assertEqual(request.prompt, "ORIGINAL")
        self.assertEqual(adapter.calls, [("everos-test-a", "帮我把示例任务的进度更新一下")])

    def test_fallback_continues_original_path(self) -> None:
        adapter = FakeAdapter({
            "enabled": False,
            "route": "fallback_everos_unavailable",
            "context": "",
            "sources": [],
            "fallback": "everos_unavailable",
            "everos_calls": 1,
            "injection_chars": 0,
            "writes": 0,
        })
        self.plugin.everos_adapter = adapter
        item = event("课程要求是什么？", session="session-course-demo")
        request = types.SimpleNamespace(prompt="ORIGINAL")
        with mock.patch.object(self.plugin, "_is_private_chat", return_value=False):
            run(self.plugin.on_llm_request(item, request))
        self.assertFalse(item.stopped)
        self.assertEqual(request.prompt, "ORIGINAL")
        self.assertEqual(len(adapter.calls), 1)

    def _enable_old_memory(self) -> None:
        self.plugin.inject_enabled = True
        self.plugin.inject_l0 = False
        self.plugin.inject_l1 = False
        self.plugin.inject_l2 = True
        self.plugin.inject_lm = False
        self.plugin.inject_recall = False
        self.plugin.max_chars = 1200
        self.plugin.storage.append_l2(
            "synthetic-actor",
            "合成旧记忆：旧记忆 验证 明确命中内容",
            importance=0.95,
        )

    def test_empty_everos_result_falls_back_to_cyrene_old_memory(self) -> None:
        self._enable_old_memory()
        adapter = FakeAdapter({
            "enabled": True,
            "route": "course_requirement",
            "context": "",
            "sources": [],
            "clarify": None,
            "everos_calls": 1,
            "injection_chars": 0,
            "writes": 0,
        })
        self.plugin.everos_adapter = adapter
        item = event("旧记忆 验证", session="session-empty-demo")
        request = types.SimpleNamespace(prompt="ORIGINAL-EMPTY")
        run(self.plugin.on_llm_request(item, request))
        self.assertEqual(adapter.calls, [("session-empty-demo", "旧记忆 验证")])
        self.assertIn("合成旧记忆", request.prompt)
        self.assertIn("明确命中内容", request.prompt)
        self.assertTrue(request.prompt.endswith("ORIGINAL-EMPTY"))

    def test_timeout_falls_back_to_cyrene_old_memory_with_bounded_wait(self) -> None:
        self._enable_old_memory()

        class SlowAdapter(FakeAdapter):
            query_timeout_seconds = 0.15

            def should_handle(self, session: str) -> bool:
                return session == "session-timeout-demo"

            def answer_context(self, session: str, query: str) -> dict:
                self.calls.append((session, query))
                time.sleep(0.6)
                return {
                    "enabled": True,
                    "route": "course_requirement",
                    "context": "SHOULD-NOT-ARRIVE",
                    "sources": [],
                    "clarify": None,
                    "everos_calls": 1,
                    "injection_chars": 0,
                    "writes": 0,
                }

        adapter = SlowAdapter({})
        self.plugin.everos_adapter = adapter
        item = event("旧记忆 验证", session="session-timeout-demo")
        request = types.SimpleNamespace(prompt="ORIGINAL-TIMEOUT")

        async def go():
            started = time.monotonic()
            await self.plugin.on_llm_request(item, request)
            return time.monotonic() - started

        elapsed = run(go())
        self.assertLess(elapsed, 0.45)
        self.assertEqual(adapter.calls, [("session-timeout-demo", "旧记忆 验证")])
        self.assertIn("合成旧记忆", request.prompt)
        self.assertIn("明确命中内容", request.prompt)
        self.assertTrue(request.prompt.endswith("ORIGINAL-TIMEOUT"))
        self.assertEqual(
            self.plugin.last_everos_result["route"], "fallback_everos_unavailable"
        )
        self.assertEqual(self.plugin.last_everos_result["fallback"], "everos_timeout")

    def test_slow_everos_query_does_not_block_another_session(self) -> None:
        class SlowAdapter(FakeAdapter):
            query_timeout_seconds = 0.5

            def should_handle(self, session: str) -> bool:
                return session == "session-slow-demo"

            def answer_context(self, session: str, query: str) -> dict:
                self.calls.append((session, query))
                time.sleep(1.0)
                return {
                    "enabled": True,
                    "route": "course_requirement",
                    "context": "SHOULD-NOT-ARRIVE",
                    "sources": [],
                    "clarify": None,
                    "everos_calls": 1,
                    "injection_chars": 0,
                    "writes": 0,
                }

        self.plugin.everos_adapter = SlowAdapter({})

        async def go():
            slow_item = event("课程要求是什么？", session="session-slow-demo")
            slow_request = types.SimpleNamespace(prompt="ORIGINAL-SLOW")
            slow_task = asyncio.create_task(
                self.plugin.on_llm_request(slow_item, slow_request)
            )
            await asyncio.sleep(0.05)
            fast_item = event("普通消息", session="session-normal-demo")
            fast_request = types.SimpleNamespace(prompt="ORIGINAL-FAST")
            started = time.monotonic()
            await asyncio.wait_for(
                self.plugin.on_llm_request(fast_item, fast_request), timeout=0.4
            )
            fast_elapsed = time.monotonic() - started
            slow_still_running = not slow_task.done()
            wait_started = time.monotonic()
            await asyncio.wait_for(slow_task, timeout=1.5)
            remaining_slow_wait = time.monotonic() - wait_started
            return (
                fast_elapsed,
                slow_still_running,
                remaining_slow_wait,
                slow_request.prompt,
                fast_request.prompt,
            )

        fast_elapsed, slow_still_running, remaining, slow_prompt, fast_prompt = run(go())
        self.assertTrue(slow_still_running)
        self.assertLess(fast_elapsed, 0.25)
        self.assertLess(remaining, 0.7)
        self.assertEqual(slow_prompt, "ORIGINAL-SLOW")
        self.assertEqual(fast_prompt, "ORIGINAL-FAST")


if __name__ == "__main__":
    unittest.main()
