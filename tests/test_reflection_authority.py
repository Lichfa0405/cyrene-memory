"""Focused authority invariants on fresh synthetic Memory databases."""
import copy
import sqlite3

import pytest

from storage import CyreneStorage
from reflection_authority import ReflectionAuthority, ReflectionAuthorityError


OWNER = "synthetic-owner"


@pytest.fixture
def setup(tmp_path):
    store = CyreneStorage(str(tmp_path / "synthetic.db"))
    for i in range(3):
        store.append_chat_turn(OWNER, "s", "sample " + str(i))
    clock = [100.]
    authority = ReflectionAuthority(store.db_path, clock=lambda: clock[0])
    return store, authority, clock


def rows(store, sql, params=()):
    with sqlite3.connect(store.db_path) as conn:
        return conn.execute(sql, params).fetchall()


def claim_legacy(a, ids=(1, 2), request="a", ttl=20):
    mode, epoch = a.get_mode(OWNER)
    return a.claim(OWNER, mode, epoch, request, list(ids), ttl=ttl,
                   expected_manifest=a.observe_raw(OWNER, list(ids))["manifest"])


def test_mode_default_and_real_receipt_atomic(setup):
    store, a, _ = setup
    assert a.get_mode(OWNER) == ("off", 0)
    assert a.initialize_mode(OWNER, "legacy") == ("legacy", 1)
    assert a.initialize_mode(OWNER, "thinker_review") == ("legacy", 1)
    c = a.mark_dispatched(claim_legacy(a))
    def effects(conn):
        conn.execute("INSERT INTO l0_profile(user_id,category,key,value,confidence,created_at,updated_at)"
                     " VALUES(?,?,?,?,?,?,?)", (OWNER, "identity", "k", "v", .8, 101, 101))
        return {"effects": 1}
    receipt = a.commit_legacy(c, apply_effects=effects, result_digest="synthetic-result")
    assert receipt["state"] == "consumed"
    assert a.lookup_receipt(OWNER, "a") == receipt
    assert a.commit_legacy(c, apply_effects=effects, result_digest="synthetic-result") == receipt
    assert rows(store, "SELECT count(*) FROM l0_profile") == [(1,)]
    assert rows(store, "SELECT is_reflected FROM raw_logs ORDER BY id") == [(1,), (1,), (0,)]
    with pytest.raises(ReflectionAuthorityError, match="request_conflict"):
        a.commit_legacy(c, apply_effects=effects, result_digest="different")


def test_reserved_material_cannot_be_replaced_or_replayed(setup):
    store, a, _ = setup
    a.initialize_mode(OWNER, "legacy")
    c = claim_legacy(a)
    changed = copy.deepcopy(c)
    changed["materials"][0]["content"] = "wrong"
    with pytest.raises(ReflectionAuthorityError, match="claim_material_mismatch"):
        a.mark_dispatched(changed)
    a.mark_dispatched(c)
    with pytest.raises(ReflectionAuthorityError, match="already_dispatched"):
        a.mark_dispatched(c)
    with pytest.raises(ReflectionAuthorityError):
        claim_legacy(a, (2, 3), "b")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE raw_logs SET content='changed' WHERE id=1")
    with pytest.raises(ReflectionAuthorityError, match="input_changed"):
        a.commit_legacy(c, result_digest="y")
    assert rows(store, "SELECT is_reflected FROM raw_logs") == [(0,), (0,), (0,)]
    assert rows(store, "SELECT state FROM reflection_work") == [("hold",)]
    assert a.select_legacy(OWNER)["raw_ids"] == [3]


def test_callback_failures_roll_back_fact_and_flags(setup):
    store, a, _ = setup
    a.initialize_mode(OWNER, "legacy")
    c = a.mark_dispatched(claim_legacy(a))
    def effects(conn):
        conn.execute("INSERT INTO l0_profile(user_id,category,key,value,confidence,created_at,updated_at)"
                     " VALUES(?,?,?,?,?,?,?)", (OWNER, "identity", "k", "v", .8, 101, 101))
        conn.commit()  # forbidden; caller cannot commit partial facts
    with pytest.raises(sqlite3.DatabaseError):
        a.commit_legacy(c, apply_effects=effects, result_digest="y")
    assert rows(store, "SELECT count(*) FROM l0_profile") == [(0,)]
    assert rows(store, "SELECT count(*) FROM reflection_apply_receipts") == [(0,)]
    assert rows(store, "SELECT is_reflected FROM raw_logs") == [(0,), (0,), (0,)]
    a.hold(c, "callback_failed")


def test_candidate_terminal_receipt_and_shared_occupancy(setup):
    store, a, _ = setup
    a.initialize_mode(OWNER, "thinker_review")
    snap = a.resolve_events(OWNER, [2, 1])
    assert snap["raw_ids"] == [1, 2]
    assert [r["id"] for r in snap["event_rows"]] == [2, 1]
    c = a.claim(OWNER, "thinker_review", 1, "review", snap["raw_ids"],
                expected_manifest=snap["manifest"], event_ids=[2, 1])
    c = a.mark_dispatched(c)
    receipt = a.finish_review(c, result_digest="stub", status="no_change")
    assert receipt["state"] == "reviewed"
    assert rows(store, "SELECT is_reflected FROM raw_logs") == [(0,), (0,), (0,)]
    assert rows(store, "SELECT count(*) FROM l0_profile") == [(0,)]
    assert a.switch_mode(OWNER, "legacy", 1) == 2
    assert a.select_legacy(OWNER)["raw_ids"] == [3]
    with pytest.raises(ReflectionAuthorityError, match="overlap"):
        claim_legacy(a, (1, 3), "overlap")


def test_expired_then_clock_rollback_and_restart(setup):
    store, a, clock = setup
    a.initialize_mode(OWNER, "legacy")
    c = a.mark_dispatched(claim_legacy(a, ttl=5))
    clock[0] = 105
    a2 = ReflectionAuthority(store.db_path, clock=lambda: clock[0])
    with pytest.raises(ReflectionAuthorityError):
        a2.check(c)
    assert rows(store, "SELECT state FROM reflection_work") == [("hold",)]
    clock[0] = 101
    with pytest.raises(ReflectionAuthorityError, match="clock_rollback"):
        a2.commit_legacy(c, result_digest="late")


def test_historical_migration_quarantines_before_mode(tmp_path):
    store = CyreneStorage(str(tmp_path / "history.db"))
    store.append_raw_log(OWNER, "user", "unbound")
    old_id, state = store.claim_reflection(OWNER, store.get_unreflected_l1(OWNER))
    assert old_id and state == "claimed"
    a = ReflectionAuthority(store.db_path)
    assert a.get_mode(OWNER) == ("off", 0)
    assert rows(store, "SELECT state FROM reflection_source_items") == [("legacy_unknown",)]
    assert a.initialize_mode(OWNER, "legacy") == ("legacy", 1)
    assert not a.select_legacy(OWNER)["raw_ids"]


def test_event_link_rechecked_at_finish(setup):
    store, a, _ = setup
    a.initialize_mode(OWNER, "thinker_review")
    snap = a.resolve_events(OWNER, [1])
    c = a.mark_dispatched(a.claim(OWNER, "thinker_review", 1, "event", snap["raw_ids"],
                                  event_ids=[1], expected_manifest=snap["manifest"]))
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE event_stream SET role='assistant' WHERE id=1")
    with pytest.raises(ReflectionAuthorityError, match="input_changed"):
        a.finish_review(c, result_digest="stub", status="proposed")
    assert rows(store, "SELECT state FROM reflection_work") == [("hold",)]
    assert rows(store, "SELECT is_reflected FROM raw_logs") == [(0,), (0,), (0,)]
