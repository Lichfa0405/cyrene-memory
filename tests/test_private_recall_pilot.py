"""授权私聊 Core 回忆接线的合成策略测试。

只使用合成策略对象，不访问 Core 私有仓库、真实库、日志或账号。
"""

import asyncio
import logging
import os
import sys
import types
import unittest
from datetime import UTC, datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import private_recall  # noqa: E402

NAMESPACE = "synthetic-instance"
ACTOR = "synthetic-actor"
SUBJECT = "synthetic-subject"
AUTHORIZED = {NAMESPACE: {ACTOR: SUBJECT}}


def message(**overrides):
    base = {
        "session_id": "synthetic-session",
        "sender_id": ACTOR,
        "sender_name": "Synthetic",
        "content": "synthetic query",
        "timestamp": 1700000000,
        "message_type": "FriendMessage",
        "host_namespace": NAMESPACE,
    }
    base.update(overrides)
    return base


def answer_policy(**overrides):
    policy = {
        "decision": "answer",
        "evidence": [
            {
                "evidence_id": "ev-1",
                "text": "synthetic evidence one",
                "source_ref": "core:mem:1",
            },
            {
                "evidence_id": "ev-2",
                "text": "synthetic evidence two",
                "source_ref": "core:ev:2",
            },
        ],
        "missing": [],
        "render": {
            "clarify": "synthetic clarify",
            "blank": "synthetic blank",
        },
    }
    policy.update(overrides)
    return policy


def run(coro):
    return asyncio.run(coro)


_REF = datetime(2026, 12, 7, 19, 30, tzinfo=UTC)


def hit(record_id, text, source_ref="core:mem:1"):
    return types.SimpleNamespace(
        score=1.0,
        memory=types.SimpleNamespace(record_id=record_id, content=text),
        source_refs=(source_ref,),
    )


def recall_query_stub():
    root = types.ModuleType("cyrene_mind")
    domain = types.ModuleType("cyrene_mind.domain")
    models = types.ModuleType("cyrene_mind.domain.models")

    class RecallQuery:
        def __init__(self, subject_id, query, limit):
            self.subject_id = subject_id
            self.query = query
            self.limit = limit

    models.RecallQuery = RecallQuery
    return {
        "cyrene_mind": root,
        "cyrene_mind.domain": domain,
        "cyrene_mind.domain.models": models,
    }


def decision(kind, evidence_ids=(), must_state=(), ask=None):
    return types.SimpleNamespace(
        kind=kind,
        evidence_ids=tuple(evidence_ids),
        must_state=tuple(must_state),
        ask=ask,
    )


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class PrivateRecallPilotTest(unittest.TestCase):
    def setUp(self):
        self.log = logging.getLogger(f"test.private_recall.{id(self)}")
        self.log.handlers.clear()
        self.log.propagate = False
        self.log.setLevel(logging.DEBUG)
        self.capture = _LogCapture()
        self.log.addHandler(self.capture)

    def pilot(self, *, enabled=True, subject_map=None, provider=None):
        return private_recall.PrivateRecallPilot(
            enabled=enabled,
            subject_map=AUTHORIZED if subject_map is None else subject_map,
            provider=provider,
            log=self.log,
        )

    def test_default_off_does_not_call_provider(self):
        calls = []
        pilot = self.pilot(
            enabled=False,
            provider=lambda request: calls.append(request) or answer_policy(),
        )
        self.assertIsNone(run(pilot.plan(message())))
        self.assertEqual(calls, [])
        self.assertEqual(pilot.skips.get("switch_off"), 1)

    def test_gates_reuse_trusted_private_mapping(self):
        cases = [
            ("non_private", message(message_type="GroupMessage")),
            ("no_authorization", message(sender_id="synthetic-unknown")),
            ("missing_namespace", {k: v for k, v in message().items()
                                   if k != "host_namespace"}),
            ("event_fields", message(content="")),
        ]
        for reason, msg in cases:
            calls = []
            pilot = self.pilot(
                provider=lambda request: calls.append(request) or answer_policy()
            )
            self.assertIsNone(run(pilot.plan(msg)), reason)
            self.assertEqual(calls, [], reason)
            self.assertEqual(pilot.skips.get(reason), 1, reason)

    def test_missing_map_and_multiple_entries_skip(self):
        pilot = self.pilot(subject_map={}, provider=lambda _r: answer_policy())
        self.assertIsNone(run(pilot.plan(message())))
        self.assertEqual(pilot.skips.get("no_authorization"), 1)

        two_entries = {
            NAMESPACE: {ACTOR: SUBJECT, "synthetic-actor-2": "synthetic-subject-2"}
        }
        pilot = self.pilot(subject_map=two_entries,
                           provider=lambda _r: answer_policy())
        self.assertIsNone(run(pilot.plan(message())))
        self.assertEqual(pilot.skips.get("pilot_entry_not_unique"), 1)

    def test_missing_policy_source_skips(self):
        pilot = self.pilot(provider=None)
        self.assertIsNone(run(pilot.plan(message())))
        self.assertEqual(pilot.skips.get("policy_source_missing"), 1)

    def test_answer_uses_only_selected_evidence_and_citations(self):
        seen = {}

        def provider(request):
            seen.update(request)
            return answer_policy()

        pilot = self.pilot(provider=provider)
        plan = run(pilot.plan(message()))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.mode, "direct")
        self.assertEqual(plan.decision, "answer")
        self.assertEqual(plan.evidence_ids, ("ev-1", "ev-2"))
        self.assertEqual(plan.citations, ("core:mem:1", "core:ev:2"))
        self.assertIn("synthetic evidence one", plan.text)
        self.assertIn("synthetic evidence two", plan.text)
        self.assertIn("[core:mem:1]", plan.text)
        self.assertIn("[core:ev:2]", plan.text)
        self.assertIn("只允许使用下列已选定证据回答", plan.text)
        self.assertNotIn("synthetic evidence three", plan.text)
        # 策略请求带授权主体，插件不自行猜测
        self.assertEqual(seen.get("subject_id"), SUBJECT)

    def test_partial_carries_missing_slots_and_options(self):
        policy = answer_policy(
            decision="partial",
            evidence=[answer_policy()["evidence"][0]],
            missing=[{"slot": "synthetic-slot", "options": ["opt-a", "opt-b"]}],
        )
        pilot = self.pilot(provider=lambda _r: policy)
        plan = run(pilot.plan(message()))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.decision, "partial")
        self.assertEqual(plan.missing_slots, ("synthetic-slot",))
        self.assertIn("部分支持", plan.text)
        self.assertIn("synthetic-slot", plan.text)
        self.assertIn("opt-a / opt-b", plan.text)

    def test_clarify_and_blank_use_policy_rendering(self):
        clarify = {
            "decision": "clarify",
            "evidence": [],
            "missing": [],
            "render": {"clarify": "synthetic clarify text", "blank": "unused"},
        }
        pilot = self.pilot(provider=lambda _r: clarify)
        plan = run(pilot.plan(message()))
        self.assertEqual(plan.mode, "direct")
        self.assertEqual(plan.decision, "clarify")
        self.assertEqual(plan.text, "synthetic clarify text")
        self.assertEqual(plan.block, "")

        blank = {
            "decision": "blank",
            "evidence": [],
            "missing": [],
            "render": {"clarify": "unused", "blank": "synthetic blank text"},
        }
        pilot = self.pilot(provider=lambda _r: blank)
        plan = run(pilot.plan(message()))
        self.assertEqual(plan.mode, "direct")
        self.assertEqual(plan.decision, "blank")
        self.assertEqual(plan.text, "synthetic blank text")

    def test_attribute_style_policy_is_accepted(self):
        policy = types.SimpleNamespace(
            decision="sufficient",
            evidence=[
                types.SimpleNamespace(
                    evidence_id="ev-obj",
                    text="synthetic object evidence",
                    source_ref="core:obj:1",
                )
            ],
            missing=[],
            render=types.SimpleNamespace(clarify="c", blank="b"),
        )
        pilot = self.pilot(provider=lambda _r: policy)
        plan = run(pilot.plan(message()))
        self.assertEqual(plan.decision, "answer")
        self.assertEqual(plan.evidence_ids, ("ev-obj",))
        self.assertIn("synthetic object evidence", plan.text)

    def test_invalid_policies_fall_back_with_fixed_reasons(self):
        cases = [
            ("policy_invalid", None),
            ("policy_decision_invalid", answer_policy(decision="unknown")),
            ("policy_evidence_invalid",
             answer_policy(evidence=[{"evidence_id": "ev-x", "text": ""}])),
            ("policy_missing_invalid",
             answer_policy(missing=[{"options": ["no-slot"]}])),
        ]
        for reason, policy in cases:
            pilot = self.pilot(provider=lambda _r, p=policy: p)
            self.assertIsNone(run(pilot.plan(message())), reason)
            self.assertEqual(pilot.skips.get(reason), 1, reason)

    def test_provider_exception_is_counted_not_raised(self):
        def boom(_request):
            raise RuntimeError("synthetic boom")

        pilot = self.pilot(provider=boom)
        self.assertIsNone(run(pilot.plan(message())))
        self.assertEqual(pilot.failures.get("RuntimeError"), 1)

    def test_async_provider_is_supported(self):
        async def provider(_request):
            return answer_policy(evidence=[answer_policy()["evidence"][0]])

        pilot = self.pilot(provider=provider)
        plan = run(pilot.plan(message()))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.evidence_ids, ("ev-1",))

    def test_logs_do_not_contain_raw_actor_namespace_or_text(self):
        policy = answer_policy(evidence=[{
            "evidence_id": "ev-secret",
            "text": "SECRET-EVIDENCE-BODY",
            "source_ref": "SECRET-REF",
        }])
        pilot = self.pilot(provider=lambda _r: policy)
        self.assertIsNotNone(run(pilot.plan(message(
            sender_id=ACTOR,
            host_namespace=NAMESPACE,
            content="SECRET-QUERY",
        ))))
        pilot_missing = self.pilot(provider=lambda _r: {"decision": "nope"})
        self.assertIsNone(run(pilot_missing.plan(message())))
        text = "\n".join(self.capture.lines)
        for raw in ("SECRET-EVIDENCE-BODY", "SECRET-REF", "SECRET-QUERY",
                    NAMESPACE, ACTOR):
            self.assertNotIn(raw, text)


    def test_decision_mapping_uses_only_selected_evidence(self):
        hits = [hit("ev-1", "selected one"), hit("ev-2", "unselected two")]
        policy = private_recall._decision_to_policy(
            decision("answer", ("ev-1",)), hits, blank_text="blank"
        )
        self.assertEqual(policy["decision"], "answer")
        self.assertEqual(
            [item["evidence_id"] for item in policy["evidence"]], ["ev-1"]
        )
        self.assertEqual(policy["evidence"][0]["source_ref"], "core:mem:1")
        self.assertNotIn("unselected two", str(policy))

    def test_decision_mapping_covers_four_outcomes(self):
        hits = [hit("ev-1", "selected one")]

        answer = private_recall._decision_to_policy(
            decision("answer", ("ev-1",)), hits, blank_text="blank"
        )
        partial = private_recall._decision_to_policy(
            decision("partial", ("ev-1",), ("必须说明缺少：人员（带队老师等）",)),
            hits,
            blank_text="blank",
        )
        clarify = private_recall._decision_to_policy(
            decision("clarify", ask="你指的是哪一场？"), [], blank_text="blank"
        )
        blank = private_recall._decision_to_policy(
            decision("blank"), [], blank_text="blank"
        )

        self.assertEqual(answer["decision"], "answer")
        self.assertEqual(partial["decision"], "partial")
        self.assertIn("人员", partial["missing"][0]["slot"])
        self.assertEqual(clarify["decision"], "clarify")
        self.assertEqual(clarify["render"]["clarify"], "你指的是哪一场？")
        self.assertEqual(blank["decision"], "blank")
        self.assertEqual(blank["render"]["blank"], "blank")

    def test_decision_without_selected_evidence_becomes_blank(self):
        policy = private_recall._decision_to_policy(
            decision("answer", ("ev-1",)),
            [types.SimpleNamespace(
                score=1.0,
                memory=types.SimpleNamespace(record_id="ev-1", content="x"),
                source_refs=(),
            )],
            blank_text="blank",
        )
        self.assertEqual(policy["decision"], "blank")
        self.assertEqual(policy["evidence"], [])

    def test_core_provider_passes_question_hits_and_reference_to_decide(self):
        hits = [hit("ev-1", "selected one")]
        seen = {}

        class Service:
            def recall(self, query):
                seen["query"] = query
                return hits

        def decide(question, received_hits, reference_time):
            seen["question"] = question
            seen["hits"] = received_hits
            seen["reference_time"] = reference_time
            return decision("answer", ("ev-1",))

        provider = private_recall.CoreRecallProvider(
            "unused.db",
            decide=decide,
            now=lambda: _REF,
        )
        provider._service = Service()
        with mock.patch.dict(sys.modules, recall_query_stub()):
            policy = provider(
                {"subject_id": SUBJECT, "content": "班会几点开始"}
            )

        self.assertEqual(seen["question"], "班会几点开始")
        self.assertEqual(seen["hits"], hits)
        self.assertEqual(seen["reference_time"], _REF)
        self.assertEqual(seen["query"].query, "班会几点开始")
        self.assertEqual(policy["decision"], "answer")
        self.assertEqual(policy["evidence"][0]["source_ref"], "core:mem:1")

    def test_concurrent_requests_do_not_cross_wire(self):
        async def provider(request):
            key = request["content"]
            await asyncio.sleep(0)
            if key == "query-one":
                item = hit("ev-1", "evidence one", "core:one")
                selected = ("ev-1",)
            else:
                item = hit("ev-2", "evidence two", "core:two")
                selected = ("ev-2",)
            return private_recall._decision_to_policy(
                decision("answer", selected), [item], blank_text="blank"
            )

        async def gather():
            return await asyncio.gather(
                pilot.plan(message(content="query-one")),
                pilot.plan(message(content="query-two")),
            )

        pilot = self.pilot(provider=provider)
        first, second = run(gather())

        self.assertEqual(first.evidence_ids, ("ev-1",))
        self.assertEqual(first.citations, ("core:one",))
        self.assertIn("evidence one", first.text)
        self.assertNotIn("evidence two", first.text)
        self.assertEqual(second.evidence_ids, ("ev-2",))
        self.assertEqual(second.citations, ("core:two",))
        self.assertIn("evidence two", second.text)
        self.assertNotIn("evidence one", second.text)


class ClarificationFollowUpTest(unittest.TestCase):
    """合成两场班会：澄清候选保存、短回复解析与隔离。"""

    CLARIFY = "你指的是哪一场？可选：2026-10-29、2026-11-05"
    OPTIONS = [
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

    def setUp(self):
        self.clock = {"now": 1000.0}

    def clarify_policy(self):
        return {
            "decision": "clarify",
            "evidence": [],
            "missing": [],
            "render": {"clarify": self.CLARIFY, "blank": "synthetic blank"},
            "options": self.OPTIONS,
        }

    def evidence_policy(self, record_id, text, source_ref):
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
            "render": {"clarify": "", "blank": "synthetic blank"},
        }

    def blank_policy(self):
        return {
            "decision": "blank",
            "evidence": [],
            "missing": [],
            "render": {"clarify": "", "blank": "synthetic blank"},
        }

    def core(self):
        class TwoMeetingCore:
            def __init__(self):
                self.queries = []

            def __call__(self, request):
                query = request["content"]
                self.queries.append(query)
                if query == "班会几点开始":
                    return self_outer.clarify_policy()
                if query.startswith("10月29日"):
                    return self_outer.evidence_policy(
                        "m1", "10月29日 16:00 开班会", "core:m1"
                    )
                if query.startswith("11月5日"):
                    return self_outer.evidence_policy(
                        "m2", "11月5日 16:00 开班会", "core:m2"
                    )
                return self_outer.blank_policy()

        self_outer = self
        return TwoMeetingCore()

    def pilot(self, provider=None):
        return private_recall.PrivateRecallPilot(
            enabled=True,
            subject_map=AUTHORIZED,
            provider=provider or self.core(),
            now=lambda: self.clock["now"],
        )

    def remember(self, pilot, content="班会几点开始", session_id="synthetic-session"):
        msg = message(content=content, session_id=session_id)
        plan = run(pilot.plan(msg))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.decision, "clarify")
        self.assertEqual(len(plan.options), 2)
        self.assertTrue(pilot.remember_clarification(msg, plan))
        return msg

    def test_four_inputs_and_ordinal_rewrite(self):
        core = self.core()
        pilot = self.pilot(core)
        # 1. 完整日期独立作答
        complete = run(pilot.plan(message(content="10月29日班会几点开始")))
        self.assertEqual(complete.decision, "answer")
        self.assertEqual(complete.evidence_ids, ("m1",))
        # 2. 带「那场」的日期：插件先去掉指代词再交给 Core
        na_chang = run(
            pilot.plan(message(content="10月29日那场班会几点开始"))
        )
        self.assertEqual(na_chang.decision, "answer")
        self.assertEqual(na_chang.evidence_ids, ("m1",))
        self.assertEqual(core.queries[-1], "10月29日班会几点开始")
        # 3/4. 先澄清，再用「第二场」续答
        self.remember(pilot)
        second = run(pilot.plan(message(content="第二场")))
        self.assertEqual(second.decision, "answer")
        self.assertEqual(second.evidence_ids, ("m2",))
        self.assertEqual(core.queries[-1], "11月5日班会几点开始")
        self.assertEqual(pilot.pending_clarifications(), 0)

    def test_ordinary_quantity_is_not_a_selection(self):
        core = self.core()
        pilot = self.pilot(core)
        self.remember(pilot)
        plan = run(pilot.plan(message(content="我明天有两个会")))
        self.assertEqual(plan.decision, "blank")
        self.assertEqual(core.queries[-1], "我明天有两个会")
        self.assertEqual(plan.evidence_ids, ())
        self.assertNotIn("11月5日", plan.text)
        self.assertNotIn("m2", plan.text)

    def test_same_day_selection_binds_to_second_evidence(self):
        options = [
            {
                "evidence_id": "d1",
                "event_time": "2026-11-05T09:00:00+08:00",
                "summary": "11月5日第一场",
            },
            {
                "evidence_id": "d2",
                "event_time": "2026-11-05T16:00:00+08:00",
                "summary": "11月5日第二场",
            },
        ]
        clarify = {
            "decision": "clarify",
            "evidence": [],
            "missing": [],
            "render": {"clarify": "哪一场？", "blank": "synthetic blank"},
            "options": options,
        }
        both = {
            "decision": "answer",
            "evidence": [
                {
                    "evidence_id": "d1",
                    "text": "11月5日 09:00 第一场班会",
                    "source_ref": "core:d1",
                },
                {
                    "evidence_id": "d2",
                    "text": "11月5日 16:00 第二场班会",
                    "source_ref": "core:d2",
                },
            ],
            "missing": [],
            "render": {"clarify": "", "blank": "synthetic blank"},
        }
        pilot = self.pilot(
            lambda request: clarify
            if request["content"] == "班会几点开始"
            else both
        )
        first_msg = message(content="班会几点开始")
        first = run(pilot.plan(first_msg))
        self.assertEqual(
            first.text,
            "第 1 场：11 月 5 日 09:00；第 2 场：11 月 5 日 16:00",
        )
        self.assertTrue(pilot.remember_clarification(first_msg, first))
        plan = run(pilot.plan(message(content="第二场")))
        self.assertEqual(plan.decision, "answer")
        self.assertEqual(plan.evidence_ids, ("d2",))
        self.assertIn("[core:d2]", plan.text)
        self.assertNotIn("d1", plan.text)
        self.assertNotIn("core:d1", plan.text)

        first_only = {
            "decision": "answer",
            "evidence": [both["evidence"][0]],
            "missing": [],
            "render": {"clarify": "", "blank": "synthetic blank"},
        }
        pilot = self.pilot(
            lambda request: clarify
            if request["content"] == "班会几点开始"
            else first_only
        )
        self.remember(pilot)
        missing = run(pilot.plan(message(content="第二场")))
        self.assertEqual(missing.decision, "clarify")
        self.assertNotIn("d1", missing.evidence_ids)
        self.assertNotIn("core:d1", missing.text)

    def test_ordinal_and_date_conflict_requests_clarification(self):
        core = self.core()
        pilot = self.pilot(core)
        self.remember(pilot)
        calls = len(core.queries)
        conflict = run(pilot.plan(message(content="第二场，10月29日")))
        self.assertEqual(conflict.decision, "clarify")
        self.assertIn("序号和日期不一致", conflict.text)
        self.assertEqual(len(core.queries), calls)
        # 冲突不消费候选，改成一致后仍可用
        ok = run(pilot.plan(message(content="第二场，11月5日")))
        self.assertEqual(ok.evidence_ids, ("m2",))
        self.assertEqual(core.queries[-1], "11月5日班会几点开始")

    def test_expired_session_and_subject_do_not_reuse(self):
        core = self.core()
        pilot = self.pilot(core)
        self.remember(pilot)
        calls = len(core.queries)
        self.clock["now"] += private_recall.CLARIFY_TTL_SECONDS + 1
        expired = run(pilot.plan(message(content="第二场")))
        self.assertEqual(expired.decision, "clarify")
        self.assertIn("请重述具体日期或活动名", expired.text)
        self.assertEqual(expired.evidence_ids, ())
        self.assertEqual(len(core.queries), calls)

        pilot = self.pilot(core)
        self.remember(pilot, session_id="session-a")
        calls = len(core.queries)
        other_session = run(
            pilot.plan(message(content="第二场", session_id="session-b"))
        )
        self.assertEqual(other_session.decision, "clarify")
        self.assertIn("请重述具体日期或活动名", other_session.text)
        self.assertEqual(other_session.evidence_ids, ())
        self.assertEqual(len(core.queries), calls)

        pilot = self.pilot(core)
        self.remember(pilot)
        calls = len(core.queries)
        pilot.subject_map = {NAMESPACE: {ACTOR: "another-subject"}}
        other_subject = run(pilot.plan(message(content="第二场")))
        self.assertEqual(other_subject.decision, "clarify")
        self.assertIn("请重述具体日期或活动名", other_subject.text)
        self.assertEqual(other_subject.evidence_ids, ())
        self.assertEqual(len(core.queries), calls)

    def test_topic_switch_and_complete_date_clear_pending(self):
        core = self.core()
        pilot = self.pilot(core)
        self.remember(pilot)
        switched = run(pilot.plan(message(content="今天天气怎么样")))
        self.assertEqual(switched.decision, "blank")
        self.assertEqual(pilot.pending_clarifications(), 0)
        no_context = run(pilot.plan(message(content="第二场")))
        self.assertEqual(no_context.decision, "clarify")
        self.assertIn("请重述具体日期或活动名", no_context.text)
        self.assertEqual(no_context.evidence_ids, ())

        self.remember(pilot)
        independent = run(
            pilot.plan(message(content="10月29日班会几点开始"))
        )
        self.assertEqual(independent.evidence_ids, ("m1",))
        self.assertEqual(pilot.pending_clarifications(), 0)

    def test_out_of_range_requests_clarification_without_provider(self):
        core = self.core()
        pilot = self.pilot(core)
        self.remember(pilot)
        calls = len(core.queries)
        out = run(pilot.plan(message(content="第三场")))
        self.assertEqual(out.decision, "clarify")
        self.assertIn("只找到 2 场", out.text)
        self.assertEqual(len(core.queries), calls)
        self.assertEqual(pilot.pending_clarifications(), 1)


if __name__ == "__main__":
    unittest.main()
