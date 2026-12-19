"""首版回答策略的合成对象测试（不依赖 Core wheel / 真实数据）。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import answer_policy  # noqa: E402
import private_recall as pr  # noqa: E402


def parse(decision, *, evidence=None, missing=None, clarify="", blank=""):
    return pr.parse_policy({
        "decision": decision,
        "evidence": evidence or [],
        "missing": missing or [],
        "render": {"clarify": clarify, "blank": blank},
    })


def evidence(item_id, text, ref):
    return {"evidence_id": item_id, "text": text, "source_ref": ref}


class AnswerPolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = answer_policy.AnswerPolicy()

    def test_sufficient_evidence_renders_only_selected_with_citations(self):
        policy = self.policy.decide(parse(
            "answer",
            evidence=[
                evidence("ev-1", "selected one", "core:1"),
                evidence("ev-2", "selected two", "core:2"),
            ],
        ))
        text = answer_policy.render_answer(policy)
        self.assertEqual(policy.decision, pr.ANSWER)
        self.assertIn("证据充分", text)
        self.assertIn("selected one [core:1]", text)
        self.assertIn("selected two [core:2]", text)
        self.assertIn("只允许使用下列已选定证据回答", text)
        self.assertNotIn("unselected", text)

    def test_partial_with_missing_keeps_options(self):
        policy = self.policy.decide(parse(
            "partial",
            evidence=[evidence("ev-1", "selected", "core:1")],
            missing=[{"slot": "时间", "options": ["周三", "周四"]}],
        ))
        text = answer_policy.render_answer(policy)
        self.assertEqual(policy.decision, pr.PARTIAL)
        self.assertIn("部分支持", text)
        self.assertIn("时间：周三 / 周四", text)

    def test_partial_without_missing_downgrades_to_answer(self):
        policy = self.policy.decide(parse(
            "partial", evidence=[evidence("ev-1", "selected", "core:1")]
        ))
        self.assertEqual(policy.decision, pr.ANSWER)
        self.assertNotIn("还需要确认", answer_policy.render_answer(policy))

    def test_answer_without_evidence_uses_clarify_rendering(self):
        policy = self.policy.decide(parse(
            "answer", evidence=[], clarify="请确认时间范围"
        ))
        self.assertEqual(policy.decision, pr.CLARIFY)
        self.assertEqual(answer_policy.render_answer(policy), "请确认时间范围")

    def test_answer_without_evidence_or_clarify_uses_blank_default(self):
        policy = self.policy.decide(parse("answer", evidence=[]))
        self.assertEqual(policy.decision, pr.BLANK)
        self.assertEqual(
            answer_policy.render_answer(policy),
            answer_policy.DEFAULT_BLANK_TEXT,
        )

    def test_clarify_without_rendering_falls_back_to_blank(self):
        policy = self.policy.decide(parse(
            "clarify", clarify="", blank="没有相关记忆"
        ))
        self.assertEqual(policy.decision, pr.BLANK)
        self.assertEqual(answer_policy.render_answer(policy), "没有相关记忆")

    def test_blank_without_rendering_uses_safe_default(self):
        policy = self.policy.decide(parse("blank", blank=""))
        self.assertEqual(policy.decision, pr.BLANK)
        self.assertEqual(
            answer_policy.render_answer(policy),
            answer_policy.DEFAULT_BLANK_TEXT,
        )

    def test_evidence_is_deduped_by_id_and_capped(self):
        policy = self.policy.decide(parse(
            "answer",
            evidence=[
                evidence("ev-1", "first", "core:1"),
                evidence("ev-1", "duplicate", "core:1b"),
                evidence("ev-2", "second", "core:2"),
            ],
        ))
        self.assertEqual(
            [item.evidence_id for item in policy.evidence], ["ev-1", "ev-2"]
        )
        self.assertIn("first", answer_policy.render_answer(policy))
        self.assertNotIn("duplicate", answer_policy.render_answer(policy))

    def test_duplicate_only_evidence_does_not_blank_valid_answer(self):
        policy = self.policy.decide(parse(
            "answer",
            evidence=[
                evidence("ev-1", "kept", "core:1"),
                evidence("ev-1", "ignored", "core:1"),
            ],
        ))
        self.assertEqual(policy.decision, pr.ANSWER)
        self.assertEqual(len(policy.evidence), 1)


if __name__ == "__main__":
    unittest.main()
