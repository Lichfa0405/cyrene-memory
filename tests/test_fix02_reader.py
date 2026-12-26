"""Reader-level real SQLite tests for retrieval stop/recovery; synthetic only."""
from copy import deepcopy

import pytest

from thinker import memory_access, retrieval
from test_r203_loop import fixture, SCOPE


def reader(db, **budget):
    scope = memory_access.narrow_scope(SCOPE, {"project": "project-a"})
    return retrieval.Retrieval(db, "owner", scope, retrieval.limits(budget))


def test_success_then_zero_new_preserves_evidence(fixture):
    r = reader(fixture, max_chars=1000)
    assert r.read()
    first = deepcopy(r.rows)
    assert r.read({"from_ref":"l2:1"})
    added = deepcopy(r.rows)
    assert len(added) > len(first)
    assert not r.read({"refs":["event:1"]})
    assert r.rows == added and not r.can_query
    assert r.stop_reason == "no_new_evidence"
    assert r.details()["initial_evidence_count"] == len(first)
    assert [entry["method"] for entry in r.log] == ["initial", "anchor", "reference"]
    assert [entry["added"] for entry in r.log] == [len(first), len(added)-len(first), 0]


def test_miss_one_anchor_recovery_only_and_bound(fixture):
    r = reader(fixture, max_chars=1000, max_rounds=8)
    assert r.read()
    assert not r.read({"keyword":"NO_SYNTHETIC_MATCH", "sources":["event"]})
    assert r.can_query and r.recovery_only
    assert r.recovery_anchors == {"l2:1"}
    assert r.details()["remaining_additional_queries"] == 1
    assert r.read({"from_ref":"l2:1"})
    assert not r.can_query and not r.recovery_only
    assert r.stop_reason == "recovery_complete"
    assert r.rounds == 2
    assert "event:1" in r.seen_refs
    kept = deepcopy(r.rows)
    assert not r.read({"keyword":"ignored"})
    assert r.rows == kept and r.rounds == 2


@pytest.mark.parametrize("query", [{"from_ref":"l2:2"}, {"keyword":"fallback keyword"},
                                  {"from_ref":"l2:1", "sources":["event"]},
                                  {"subject":"wrong"}])
def test_recovery_rejects_unauthorized_or_non_anchor_requests(fixture, query, monkeypatch):
    r = reader(fixture, max_chars=1000)
    assert r.read()
    assert not r.read({"keyword":"NO_SYNTHETIC_MATCH"})
    assert r.recovery_only
    def forbidden(*a, **kw):
        raise AssertionError("invalid recovery dispatched to memory query")
    monkeypatch.setattr(memory_access, "query", forbidden)
    with pytest.raises(retrieval.ResponseError):
        r.read(query)
    assert not r.can_query and r.stop_reason == "query_rejected"
    assert r.log[-1]["query"] == {}


def test_repeated_keyword_stops_recovery_without_dispatch(fixture, monkeypatch):
    r = reader(fixture, max_chars=1000)
    assert r.read()
    query = {"keyword":"NO_SYNTHETIC_MATCH"}
    assert not r.read(query) and r.recovery_only
    before = deepcopy(r.rows)
    def forbidden(*a, **kw):
        raise AssertionError("repeated query dispatched")
    monkeypatch.setattr(memory_access, "query", forbidden)
    assert not r.read(query)
    assert r.stop_reason == "duplicate_query" and not r.can_query and r.rows == before
    assert r.rounds == 2


def test_no_extra_recovery_when_rounds_exhausted(fixture):
    r = reader(fixture, max_chars=1000, max_rounds=1)
    assert r.read()
    assert not r.read({"keyword":"NO_SYNTHETIC_MATCH"})
    assert not r.can_query and not r.recovery_only and r.rounds == 1


def test_zero_rounds_latched_and_evidence_counted(fixture):
    r = reader(fixture, max_rounds=0, max_chars=1000)
    assert r.read()
    assert not r.can_query and r.stop_reason == "round_limit"
    assert r.details()["initial_evidence_count"] == len(r.rows)
    r.stop("model_final")
    assert r.stop_reason == "round_limit"
