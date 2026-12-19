"""Synthetic hook-level test for the optional EverOS adapter wiring."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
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

    def test_clarify_stops_without_touching_prompt(self) -> None:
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
        run(self.plugin.on_llm_request(item, request))
        self.assertTrue(item.stopped)
        self.assertEqual(item.sent, ["CLARIFY-SYNTHETIC"])
        self.assertEqual(request.prompt, "ORIGINAL")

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


if __name__ == "__main__":
    unittest.main()
