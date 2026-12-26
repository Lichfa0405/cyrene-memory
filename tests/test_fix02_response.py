"""Synthetic tests for Fix02 evidence checks and conditional retrieval prompts."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker.response import ResponseError, messages, parse

ROWS = [
    {"ref": "l2:519", "quote": "The telescope mount was re-aligned.", "kind": "l2",
     "related_refs": ["event:6198"]},
    {"ref": "task:807", "quote": "Calibration signoff pending.", "kind": "task"},
]
LINKS = {"l2:519": True, "task:807": False, "event:6198": True}
BUDGET = {"max_rounds": 3, "max_items": 30, "max_chars": 12000}


def payload(**changes):
    arguments = {"question": "What caused the mount's re-alignment?", "rows": ROWS,
                 "prompt": "", "budget": BUDGET, "used_rounds": 0,
                 "available_links": LINKS}
    result = messages(**(arguments | changes))
    return result[0]["content"], json.loads(result[1]["content"])


def reply(**fields):
    return {"content": json.dumps(fields)}


def final(**changes):
    return reply(**({"action": "final", "reason": "The mount summary confirms it was re-aligned.",
                     "conclusion": "Re-alignment occurred.", "unknown": "Original cause",
                     "refs": ["l2:519"]} | changes))


def test_link_first_guidance_is_conditional_and_no_hardcoded_ref():
    instructions, data = payload()
    assert data["allowed_actions"] == ["query", "final"]
    assert '"action":"query","query":{"from_ref":' in instructions
    for concept in ("原始原因", "历史纠正", "执行过程", "优先单独使用", "更有效",
                    "部分有依据", "材料已经充分时直接回答"):
        assert concept in instructions
    for ref in ("l2:519", "task:807", "event:6198"):
        assert ref not in instructions
    assert "event:6198" not in json.dumps(data)
    instructions, data = payload(available_links={})
    assert '"action":"query","query":{"keyword":' in instructions
    assert data["allowed_actions"] == ["query", "final"]


def test_recovery_only_discloses_seen_eligible_refs_and_effective_cap():
    instructions, data = payload(used_rounds=1,
                                 recovery_anchors=["l2:519", "task:807", "event:6198"],
                                 previous_query={"added": 0, "matched": 0,
                                                 "method": "keyword", "reason": "no_new_evidence",
                                                 "query": "NOT SHARED"})
    assert data["recovery_anchors"] == ["l2:519"]
    assert data["remaining_additional_queries"] == 1  # nominal capacity is 2
    assert data["allowed_actions"] == ["query", "final"]
    assert data["previous_query"] == {"added": 0, "matched": 0,
                                      "method": "keyword", "reason": "no_new_evidence"}
    assert "不得重复关键词查询" in instructions and "不添加关键词" in instructions
    assert '"keyword":' not in instructions and "event:6198" not in json.dumps(data)


@pytest.mark.parametrize("changes", [
    {"used_rounds": 3},
    {"allow_query": False},
    {"recovery_anchors": ["event:6198", "task:807"]},
    {"remaining_items": 0}
])
def test_recovery_or_final_only_exhausted_does_not_offer_query(changes):
    instructions, data = payload(retrieval_stop_reason="no_new_evidence", **changes)
    assert data["allowed_actions"] == ["final"]
    assert data["remaining_additional_queries"] == 0
    assert data["retrieval_stop_reason"] == "no_new_evidence"
    assert "recovery_anchors" not in data
    assert "from_ref" not in instructions and '"action":"query"' not in instructions
    assert "并不使之前的证据失效" in instructions
    assert "部分有依据时明确已知及未知" in instructions
    assert "内部思考过程" in instructions
    for status in ("sufficient", "partial", "linked_source", "unavailable"):
        assert status in instructions


def test_query_evidence_check_not_forwarded_as_query_params():
    decisions = {}
    query = {"from_ref": "l2:519"}
    action, parsed = parse(reply(action="query", query=query,
                                 evidence_status="linked_source",
                                 evidence_gap="Original cause isn't specified.",
                                 decision_summary="Consult l2:519 raw evidence."),
                           ROWS, available_links=LINKS, decision_out=decisions)
    assert action == "query" and parsed == query
    assert decisions == {"evidence_status": "linked_source",
                         "evidence_gap": "Original cause isn't specified.",
                         "decision_summary": "Consult l2:519 raw evidence."}


def test_partial_and_unknown_final_keep_short_evidence_check_separate():
    decisions = {}
    action, answer = parse(final(evidence_status="partial", evidence_gap="Cause is not recorded.",
                                 decision_summary="Answer what is known."),
                           ROWS, allow_query=False, decision_out=decisions)
    assert action == "final"
    assert answer["unknown"] and answer["sources"] == [ROWS[0]]
    assert "evidence_status" not in answer
    assert decisions["evidence_status"] == "partial"
    decisions = {}
    assert parse(final(refs=[], conclusion="Cannot confirm", evidence_status="unavailable",
                       decision_summary="No relevant material."),
                 ROWS, decision_out=decisions, allow_query=False) == ("insufficient", {})
    assert decisions["evidence_status"] == "unavailable"


def test_credentials_are_filtered_in_observations():
    decisions = {}
    parse(final(evidence_gap="api_key=example-secret", decision_summary="Confirm signoff."),
          ROWS, decision_out=decisions)
    assert "[REDACTED]" in decisions["evidence_gap"]
    assert "example-secret" not in json.dumps(decisions)


@pytest.mark.parametrize("changes, code", [
    ({"evidence_status": []}, "invalid_field_type"),
    ({"evidence_status": "made_up"}, "invalid_field_value"),
    ({"evidence_gap": ["A"]}, "invalid_field_type"),
    ({"decision_summary": "x" * 301}, "invalid_field_value"),
    ({"evidence_gap": "See event:6198"}, "invalid_reference"),
    ({"decision_summary": "See task:807"}, "invalid_reference"),
])
def test_invalid_observations_are_rejected_before_exposure(changes, code):
    decisions = {}
    with pytest.raises(ResponseError) as err:
        parse(final(**changes), ROWS, decision_out=decisions)
    assert err.value.code == code
    assert decisions == {}


def test_query_observation_rejects_undelivered_citations():
    decisions = {}
    with pytest.raises(ResponseError) as err:
        parse(reply(action="query", query={"from_ref": "l2:519"},
                    decision_summary="Consult event:6198 next."),
              ROWS, available_links=LINKS, decision_out=decisions)
    assert err.value.code == "invalid_reference"
    assert decisions == {}


def test_old_response_without_decision_still_valid():
    decision = {}
    assert parse(final(), ROWS, decision_out=decision)[0] == "final"
    assert decision == {}
    query = {"keyword": "telescope"}
    assert parse(reply(action="query", query=query), ROWS, decision_out=decision) == ("query", query)
    assert decision == {}


def test_final_only_still_rejects_query_with_decision_metadata():
    decisions = {}
    with pytest.raises(ResponseError) as err:
        parse(reply(action="query", query={"from_ref": "l2:519"},
                    decision_summary="One more query."), ROWS, allow_query=False,
              decision_out=decisions)
    assert err.value.code == "final_only_query"
    assert decisions == {}
