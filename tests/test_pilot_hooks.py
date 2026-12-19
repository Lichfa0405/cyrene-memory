"""Synthetic hook-level coverage for concurrency, direct replies and fallback."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "acceptance"))

import stage3_acceptance as base

base.install_astrbot_stubs()
os.environ.setdefault(
    "CYRENE_DB", str(Path(tempfile.mkdtemp(prefix="pilot-hooks-")) / "plugin.db")
)
plugin_mod = base.load_plugin_module()
private_recall = plugin_mod.private_recall

NAMESPACE = "synthetic-instance"
ACTOR = "synthetic-actor"
SUBJECT = "synthetic-subject"
AUTHORIZED = {NAMESPACE: {ACTOR: SUBJECT}}


def run(coro):
    return asyncio.run(coro)


def config():
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": True, "max_chars": 800},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": False,
        "core_shadow_subject_map": json.dumps(AUTHORIZED),
    }


def event(content: str, *, session: str) -> base.FakeEvent:
    item = base.FakeEvent(
        sender_id=ACTOR,
        sender_name="Synthetic",
        session_id=session,
        platform_id=NAMESPACE,
        message_type="FriendMessage",
    )
    item.message_str = content
    return item


def clarify_policy(text: str, options=None) -> dict:
    return {
        "decision": "clarify",
        "evidence": [],
        "missing": [],
        "render": {"clarify": text, "blank": "unused-blank"},
        "options": options or [],
    }


def meeting_answer(record_id: str, text: str, source_ref: str) -> dict:
    return {
        "decision": "answer",
        "evidence": [
            {
                "evidence_id": record_id,
                "text": text,
                "source_ref": source_ref,
            }
        ],
        "missing": [],
        "render": {"clarify": "", "blank": "unused-blank"},
    }


TWO_MEETING_OPTIONS = [
    {
        "evidence_id": "m1",
        "event_time": "2026-10-29T16:00:00+08:00",
        "summary": "10月29日班会",
    },
    {
        "evidence_id": "m2",
        "event_time": "2026-11-05T16:00:00+08:00",
        "summary": "11月5日班会",
    },
]


def blank_policy(text: str) -> dict:
    return {
        "decision": "blank",
        "evidence": [],
        "missing": [],
        "render": {"clarify": "unused-clarify", "blank": text},
    }


def answer_policy(query: str) -> dict:
    return {
        "decision": "answer",
        "evidence": [
            {
                "evidence_id": f"ev-{query}",
                "text": f"EVIDENCE-{query}",
                "source_ref": f"core:{query}",
            }
        ],
        "missing": [],
        "render": {"clarify": "", "blank": "unused-blank"},
    }


class PluginHookSyntheticTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="pilot-hooks-")
        os.environ["CYRENE_DB"] = str(Path(self.tmp.name) / "plugin.db")
        self.plugin = plugin_mod.CyreneMemoryPlugin(
            types.SimpleNamespace(), config()
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        try:
            run(self.plugin.terminate())
        finally:
            self.tmp.cleanup()

    def attach(self, provider) -> None:
        self.plugin.private_pilot = private_recall.PrivateRecallPilot(
            enabled=True,
            subject_map=AUTHORIZED,
            provider=provider,
        )

    def test_concurrent_direct_replies_do_not_cross(self) -> None:
        async def provider(request):
            query = request["content"]
            await asyncio.sleep(0)
            return clarify_policy(f"CLARIFY-{query}")

        self.attach(provider)
        first = event("query-one", session="session-one")
        second = event("query-two", session="session-two")
        first_req = types.SimpleNamespace(prompt="ORIGINAL-ONE")
        second_req = types.SimpleNamespace(prompt="ORIGINAL-TWO")

        async def go():
            await asyncio.gather(
                self.plugin.on_llm_request(first, first_req),
                self.plugin.on_llm_request(second, second_req),
            )

        run(go())

        self.assertTrue(first.stopped)
        self.assertTrue(second.stopped)
        self.assertEqual(first.sent, ["CLARIFY-query-one"])
        self.assertEqual(second.sent, ["CLARIFY-query-two"])
        self.assertEqual(first_req.prompt, "ORIGINAL-ONE")
        self.assertEqual(second_req.prompt, "ORIGINAL-TWO")
        self.assertEqual(self.plugin._pilot_direct, {})

    def test_concurrent_answer_replies_keep_their_own_evidence(self) -> None:
        async def provider(request):
            query = request["content"]
            await asyncio.sleep(0)
            return answer_policy(query)

        self.attach(provider)
        first = event("query-one", session="session-one")
        second = event("query-two", session="session-two")
        first_req = types.SimpleNamespace(prompt="ORIGINAL-ONE")
        second_req = types.SimpleNamespace(prompt="ORIGINAL-TWO")
        first_resp = types.SimpleNamespace(completion_text="MODEL-ONE")
        second_resp = types.SimpleNamespace(completion_text="MODEL-TWO")

        async def go():
            await asyncio.gather(
                self.plugin.on_llm_request(first, first_req),
                self.plugin.on_llm_request(second, second_req),
            )
            await asyncio.gather(
                self.plugin.on_llm_response(first, first_resp),
                self.plugin.on_llm_response(second, second_resp),
            )

        run(go())

        self.assertIn("EVIDENCE-query-one", first_req.prompt)
        self.assertNotIn("EVIDENCE-query-two", first_req.prompt)
        self.assertIn("EVIDENCE-query-two", second_req.prompt)
        self.assertNotIn("EVIDENCE-query-one", second_req.prompt)
        self.assertIn("EVIDENCE-query-one", first_resp.completion_text)
        self.assertNotIn("EVIDENCE-query-two", first_resp.completion_text)
        self.assertIn("EVIDENCE-query-two", second_resp.completion_text)
        self.assertNotIn("EVIDENCE-query-one", second_resp.completion_text)

    def test_clarify_and_blank_direct_send_stops_before_model(self) -> None:
        cases = [
            ("clarify", clarify_policy("DIRECT-CLARIFY"), "DIRECT-CLARIFY"),
            ("blank", blank_policy("DIRECT-BLANK"), "DIRECT-BLANK"),
        ]
        for name, policy, expected in cases:
            with self.subTest(name=name):
                self.attach(lambda _request, p=policy: p)
                item = event(f"{name}-query", session=f"{name}-session")
                req = types.SimpleNamespace(prompt="ORIGINAL")

                run(self.plugin.on_llm_request(item, req))

                self.assertTrue(item.stopped)
                self.assertEqual(item.sent, [expected])
                self.assertEqual(req.prompt, "ORIGINAL")
                self.assertEqual(self.plugin._pilot_direct, {})

    def test_direct_send_unavailable_falls_back_to_prompt(self) -> None:
        self.attach(lambda _request: clarify_policy("FALLBACK-CLARIFY"))
        item = event("fallback-query", session="fallback-session")
        item.send = None  # type: ignore[method-assign]
        req = types.SimpleNamespace(prompt="ORIGINAL")

        run(self.plugin.on_llm_request(item, req))

        self.assertFalse(item.stopped)
        self.assertIn("FALLBACK-CLARIFY", req.prompt)
        self.assertNotEqual(self.plugin._pilot_direct, {})

        resp = types.SimpleNamespace(completion_text="MODEL")
        run(self.plugin.on_llm_response(item, resp))
        self.assertEqual(resp.completion_text, "FALLBACK-CLARIFY")

    def test_provenance_failure_code_is_stable_across_retries(self) -> None:
        cyrene = types.ModuleType("cyrene_mind")
        cyrene.__file__ = "/tmp/fake/cyrene_mind/__init__.py"
        cyrene.__version__ = "0.1.0"
        runtime = types.ModuleType("cyrene_mind.runtime")
        runtime.build_runtime = lambda *_a, **_kw: None
        runtime.legacy_pipeline = lambda: None
        policy_mod = types.ModuleType("cyrene_mind.policy")
        policy_mod.decide_answer = lambda *_a, **_kw: None

        provider = private_recall.CoreRecallProvider("/tmp/unused.db")
        error = private_recall.core_shadow.CoreProvenanceError(
            "core_artifact_mismatch"
        )
        modules = {
            "cyrene_mind": cyrene,
            "cyrene_mind.runtime": runtime,
            "cyrene_mind.policy": policy_mod,
        }
        with mock.patch.dict(sys.modules, modules), mock.patch.object(
            private_recall.core_shadow,
            "_verify_provenance",
            side_effect=error,
        ):
            for _ in range(2):
                with self.assertRaises(private_recall.PolicyError) as caught:
                    provider({"subject_id": SUBJECT, "content": "query"})
                self.assertEqual(caught.exception.code, "core_artifact_mismatch")

            pilot = private_recall.PrivateRecallPilot(
                enabled=True, subject_map=AUTHORIZED, provider=provider
            )
            self.assertIsNone(
                run(
                    pilot.plan(
                        {
                            "session_id": "session",
                            "sender_id": ACTOR,
                            "sender_name": "Synthetic",
                            "content": "query",
                            "timestamp": 1700000000,
                            "message_type": "FriendMessage",
                            "host_namespace": NAMESPACE,
                        }
                    )
                )
            )
            self.assertEqual(
                pilot.failures.get("core_artifact_mismatch"), 1
            )

    def test_api_mismatch_failure_code_is_stable(self) -> None:
        cyrene = types.ModuleType("cyrene_mind")
        cyrene.__file__ = "/tmp/fake/cyrene_mind/__init__.py"
        runtime = types.ModuleType("cyrene_mind.runtime")
        runtime.build_runtime = None
        runtime.legacy_pipeline = lambda: None
        policy_mod = types.ModuleType("cyrene_mind.policy")
        policy_mod.decide_answer = lambda *_a, **_kw: None

        provider = private_recall.CoreRecallProvider("/tmp/unused.db")
        modules = {
            "cyrene_mind": cyrene,
            "cyrene_mind.runtime": runtime,
            "cyrene_mind.policy": policy_mod,
        }
        with mock.patch.dict(sys.modules, modules), mock.patch.object(
            private_recall.core_shadow, "_verify_provenance", return_value=None
        ):
            for _ in range(2):
                with self.assertRaises(private_recall.PolicyError) as caught:
                    provider({"subject_id": SUBJECT, "content": "query"})
                self.assertEqual(
                    caught.exception.code, "core_api_incompatible"
                )

    def test_direct_send_exception_does_not_escape(self) -> None:
        class RaisingEvent(base.FakeEvent):
            async def send(self, message) -> None:
                raise RuntimeError("synthetic send failure")

        self.attach(lambda _request: blank_policy("FALLBACK-BLANK"))
        item = RaisingEvent(
            sender_id=ACTOR,
            sender_name="Synthetic",
            session_id="raising-session",
            platform_id=NAMESPACE,
            message_type="FriendMessage",
        )
        item.message_str = "raising-query"
        req = types.SimpleNamespace(prompt="ORIGINAL")

        run(self.plugin.on_llm_request(item, req))

        self.assertEqual(item.sent, [])
        self.assertIn("FALLBACK-BLANK", req.prompt)
        self.assertNotEqual(self.plugin._pilot_direct, {})


    def test_failed_direct_send_cannot_replace_next_legacy_reply(self) -> None:
        first = event("which meeting", session="shared-session")
        first.send = mock.AsyncMock(side_effect=RuntimeError("synthetic send failure"))
        self.attach(lambda request: clarify_policy("STALE-CLARIFICATION"))
        first_req = types.SimpleNamespace(prompt="ORIGINAL-FIRST")
        run(self.plugin.on_llm_request(first, first_req))
        self.assertTrue(first.stopped)
        self.assertIn("STALE-CLARIFICATION", first_req.prompt)

        self.plugin.private_pilot.enabled = False
        second = event("new question", session="shared-session")
        run(self.plugin.on_llm_request(second, types.SimpleNamespace(prompt="ORIGINAL-SECOND")))
        response = types.SimpleNamespace(completion_text="NEW-LEGACY-REPLY")
        run(self.plugin.on_llm_response(second, response))

        self.assertEqual(response.completion_text, "NEW-LEGACY-REPLY")

    def test_clarify_options_power_second_turn_after_direct_send(self) -> None:
        queries: list[str] = []

        def provider(request):
            query = request["content"]
            queries.append(query)
            if query == "班会几点开始":
                return clarify_policy(
                    "你指的是哪一场？可选：10月29日、11月5日",
                    options=TWO_MEETING_OPTIONS,
                )
            if query.startswith("11月5日"):
                return meeting_answer("m2", "11月5日 16:00 开班会", "core:m2")
            if query.startswith("10月29日"):
                return meeting_answer("m1", "10月29日 16:00 开班会", "core:m1")
            return blank_policy("NO-CONTEXT")

        self.attach(provider)
        first = event("班会几点开始", session="clarify-session")
        first_req = types.SimpleNamespace(prompt="ORIGINAL-CLARIFY")
        run(self.plugin.on_llm_request(first, first_req))
        self.assertTrue(first.stopped)
        self.assertEqual(
            first.sent,
            ["第 1 场：10 月 29 日 16:00；第 2 场：11 月 5 日 16:00"],
        )
        self.assertEqual(self.plugin.private_pilot.pending_clarifications(), 1)

        second = event("第二场", session="clarify-session")
        second_req = types.SimpleNamespace(prompt="ORIGINAL-SECOND")
        run(self.plugin.on_llm_request(second, second_req))
        self.assertFalse(second.stopped)
        self.assertEqual(queries[-1], "11月5日班会几点开始")
        self.assertIn("11月5日 16:00 开班会", second_req.prompt)
        self.assertIn("[core:m2]", second_req.prompt)
        self.assertNotIn("10月29日 16:00 开班会", second_req.prompt)
        resp = types.SimpleNamespace(completion_text="MODEL")
        run(self.plugin.on_llm_response(second, resp))
        self.assertIn("11月5日 16:00 开班会", resp.completion_text)
        self.assertNotIn("10月29日 16:00 开班会", resp.completion_text)
        self.assertEqual(self.plugin.private_pilot.pending_clarifications(), 0)

    def test_direct_send_failure_does_not_register_clarify_options(self) -> None:
        class RaisingEvent(base.FakeEvent):
            async def send(self, message) -> None:
                raise RuntimeError("synthetic send failure")

        queries: list[str] = []

        def provider(request):
            query = request["content"]
            queries.append(query)
            if query == "班会几点开始":
                return clarify_policy(
                    "你指的是哪一场？可选：10月29日、11月5日",
                    options=TWO_MEETING_OPTIONS,
                )
            if query.startswith("11月5日"):
                return meeting_answer("m2", "11月5日 16:00 开班会", "core:m2")
            return blank_policy("NO-CONTEXT")

        self.attach(provider)
        first = RaisingEvent(
            sender_id=ACTOR,
            sender_name="Synthetic",
            session_id="failure-session",
            platform_id=NAMESPACE,
            message_type="FriendMessage",
        )
        first.message_str = "班会几点开始"
        first_req = types.SimpleNamespace(prompt="ORIGINAL-CLARIFY")
        run(self.plugin.on_llm_request(first, first_req))
        self.assertEqual(first.sent, [])
        self.assertIn("第 1 场：10 月 29 日 16:00", first_req.prompt)
        self.assertIn("第 2 场：11 月 5 日 16:00", first_req.prompt)
        self.assertEqual(self.plugin.private_pilot.pending_clarifications(), 0)
        first_resp = types.SimpleNamespace(completion_text="MODEL")
        run(self.plugin.on_llm_response(first, first_resp))
        self.assertIn("第 1 场：10 月 29 日 16:00", first_resp.completion_text)
        self.assertIn("第 2 场：11 月 5 日 16:00", first_resp.completion_text)

        second = event("第二场", session="failure-session")
        second_req = types.SimpleNamespace(prompt="ORIGINAL-SECOND")
        run(self.plugin.on_llm_request(second, second_req))
        self.assertEqual(queries[-1], "班会几点开始")
        self.assertTrue(second.stopped)
        self.assertEqual(
            second.sent,
            ["请重述具体日期或活动名（例如：5 月 20 日那场）。"],
        )
        resp = types.SimpleNamespace(completion_text="MODEL")
        run(self.plugin.on_llm_response(second, resp))
        self.assertEqual(resp.completion_text, "MODEL")


if __name__ == "__main__":
    unittest.main()
