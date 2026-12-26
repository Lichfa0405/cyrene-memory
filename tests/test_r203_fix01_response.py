"""Synthetic protocol tests: no external model, fixtures independent of real topics."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker.response import ResponseError, messages, parse

ROWS = [
    {"ref": "l2:412", "quote": "Museum crate record: restored lid", "kind": "l2",
     "evidence_type": "stored_summary", "related_refs": ["event:9222", "event:9223"]},
    {"ref": "task:701", "quote": "Exhibit inspection pending", "kind": "task"},
]
LINKS = {"l2:412": True, "task:701": False, "event:9999": True}
BUDGET = {"max_rounds": 3, "max_items": 30, "max_chars": 12000}


def reply(**kwargs):
    return {"content": json.dumps(kwargs)}


def final(**changes):
    return reply(**({"action": "final", "reason": "The exhibit record mentions the lid.",
                     "conclusion": "The lid was restored.", "unknown": "",
                     "refs": ["l2:412"]} | changes))


def assert_error(code, output, **kwargs):
    with pytest.raises(ResponseError) as exc:
        parse(output, ROWS, **kwargs)
    assert exc.value.code == code


def test_f01_final_only_accepts_grounded_answer():
    payload = messages("Did restoration finish?", ROWS, "", BUDGET | {"max_rounds": 0},
                       0, available_links=LINKS)
    data = json.loads(payload[1]["content"])
    assert data["allowed_actions"] == ["final"]
    assert data["remaining_additional_queries"] == 0
    assert '"action":"query"' not in payload[0]["content"]
    assert "from_ref" not in payload[0]["content"]
    action, parsed = parse(final(), ROWS, allow_query=False)
    assert action == "final" and parsed["sources"] == [ROWS[0]]


def test_f02_valid_uncertainty_vs_invalid_missing_evidence():
    answer = final(conclusion="Cannot confirm", reason="No suitable evidence",
                   unknown="Inspection result", refs=[])
    assert parse(answer, ROWS, allow_query=False) == ("insufficient", {})
    assert_error("insufficient_without_unknown", final(refs=[]), allow_query=False)


def test_f03_reject_query_when_final_only():
    assert_error("final_only_query", reply(action="query", query={"keyword": "crate"}),
                 allow_query=False)


def test_f04_last_round_and_actual_evidence_capacity_change_prompt():
    for used, options in ((3, {}), (2, {"remaining_items": 0}),
                          (2, {"remaining_chars": 0}), (2, {"allow_query": False})):
        payload = messages("Question", ROWS, "", BUDGET, used, **options)
        assert json.loads(payload[1]["content"])["allowed_actions"] == ["final"]
        assert '"action":"query"' not in payload[0]["content"]


def test_f05_capability_and_previous_query_metadata():
    payload = messages("Question", ROWS, "", BUDGET, 1,
                       available_links=LINKS, previous_query={"query": "private",
                           "added": 1, "matched": 1, "reason": "ok"})
    data = json.loads(payload[1]["content"])
    assert data["allowed_actions"] == ["query", "final"]
    assert data["remaining_additional_queries"] == 2
    assert data["remaining_items"] == BUDGET["max_items"] - len(ROWS)
    assert data["remaining_chars"] == BUDGET["max_chars"] - sum(len(row["quote"]) for row in ROWS)
    assert [r["raw_link_available"] for r in data["evidence"]] == [True, False]
    assert data["previous_query"] == {"added": 1, "matched": 1, "reason": "ok"}
    for forbidden in ("event:9222", "event:9223", "event:9999", "related_refs", "private"):
        assert forbidden not in payload[1]["content"]
    assert "from_ref" in payload[0]["content"]
    assert '"action":"query"' in payload[0]["content"]
    assert '"event:1"' not in payload[0]["content"]
    assert '"l2:1"' not in payload[0]["content"]
    query = {"from_ref": "l2:412"}
    assert parse(reply(action="query", query=query), ROWS,
                 available_links=LINKS) == ("query", query)


def test_f06_f08_bad_anchor_rejected_without_leaking_ids():
    with pytest.raises(ResponseError) as exc:
        parse(reply(action="query", query={"from_ref": "event:8"}),
              ROWS + [{"ref": "event:8", "quote": "raw"}])
    assert exc.value.code == "invalid_query_target"
    assert_error("invalid_query_target",
                 reply(action="query", query={"from_ref": "task:701"}),
                 available_links=LINKS)
    assert_error("invalid_reference", reply(action="query", query={"from_ref": "event:9999"}),
                 available_links=LINKS)


@pytest.mark.parametrize("output,expected", [
    ({"content": '{"reason": invalid}'}, "invalid_json"),
    ({"content": '{"action":"final","action":"query"}'}, "invalid_fields"),
    ({"content": '{"action":NaN}'}, "invalid_json"),
    ({"content": "[]"}, "invalid_field_type"),
    (final(action=4), "invalid_field_type"),
    (final(reason=4), "invalid_field_type"),
    (final(refs="l2:412"), "invalid_field_type"),
    (final(refs=[1]), "invalid_field_type"),
    (final(conflicts=[None]), "invalid_field_type"),
    (final(reason=""), "invalid_field_value"),
    (final(reason="\u0000"), "invalid_field_value"),
    (final(conclusion="\ud800"), "invalid_field_value"),
    (final(refs=["event:9222"]), "invalid_reference"),
    (final(refs=["l2:412", "l2:412"]), "invalid_reference"),
    (final(reason="event:9222 proves it"), "invalid_reference"),
    (final(reason="task:701 proves it"), "invalid_reference"),
    (reply(action="query", query={"from_ref": None}), "invalid_field_type"),
    (reply(action="query", query={"from_ref": []}), "invalid_field_type"),
    (reply(action="query", query={"sources": "event"}), "invalid_field_type"),
    (reply(action="query", query={"since": True}), "invalid_field_type"),
    ({"tool_calls":[{}]}, "tool_request"),
])
def test_f07_strict_diagnostic_categories(output, expected):
    assert_error(expected, output)
