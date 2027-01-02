"""Trusted raw/event linkage, old namespace denial and archive pinning."""
from pathlib import Path
import sqlite3
import time

import pytest
from storage import CyreneStorage

def _query(store, sql, params=()):
    conn = store._conn()
    try:
        return [tuple(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()

def _execute(store, sql, params=()):
    conn = store._conn()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def test_pair_explicit_mismatched_namespace(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    # Tool event and raw-only historical insert make matching integer IDs
    # inherently wrong. Neither is inferred as the other source.
    old_ev = store.append_event("tool", "same text", "old", "owner", kind="tool")
    store.append_event("user", "same text", "old", "owner")
    store.append_raw_log("owner", "user", "same text")
    user_ev, assistant_ev = store.append_chat_turn("owner", "s1", "same text", "answer")
    assert (user_ev, assistant_ev) == (3, 4)
    assert store.resolve_reflection_raw_ids("owner", [user_ev, assistant_ev]) == [2, 3]
    assert store.resolve_reflection_raw_ids("owner", [assistant_ev, user_ev]) == [3, 2]
    assert _query(store, "SELECT raw_id,event_id,owner FROM reflection_raw_event_links ORDER BY raw_id") == [
        (2, 3, "owner"), (3, 4, "owner")]
    for invalid in ([old_ev], [2], [user_ev, user_ev], [str(user_ev)], [True], []):
        with pytest.raises(ValueError):
            store.resolve_reflection_raw_ids("owner", invalid)
    with pytest.raises(ValueError):
        store.resolve_reflection_raw_ids("other", [user_ev])


def test_identical_content_and_time_not_linked(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "hello")
    [(when,)] = _query(store, "SELECT created_at FROM raw_logs WHERE id=1")
    legacy_event = store.append_event("user", "hello", "legacy", "owner",
                                     created_at=when, ref="raw:1", source="backfill")
    assert legacy_event == 1
    newer, _ = store.append_chat_turn("owner", "s", "hello")
    assert newer == 2
    with pytest.raises(ValueError):
        store.resolve_reflection_raw_ids("owner", [legacy_event])
    assert store.resolve_reflection_raw_ids("owner", [newer]) == [2]


@pytest.mark.parametrize("side", ["raw", "event"])
def test_original_source_changed_rejected(tmp_path, side):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    event, _ = store.append_chat_turn("owner", "s", "original")
    [raw] = store.resolve_reflection_raw_ids("owner", [event])
    if side == "raw":
        _execute(store, "UPDATE raw_logs SET content='new' WHERE id=?", (raw,))
    else:
        _execute(store, "UPDATE event_stream SET content='new' WHERE id=?", (event,))
    with pytest.raises(ValueError, match="changed"):
        store.resolve_reflection_raw_ids("owner", [event])


def test_whole_turn_atomic_on_second_event_failure(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    before, _ = store.append_chat_turn("owner", "s", "old")
    _execute(store, """
        CREATE TRIGGER fail_assistant_event BEFORE INSERT ON event_stream
        WHEN NEW.role='assistant' BEGIN SELECT RAISE(ABORT, 'synthetic insert fault'); END
    """)
    with pytest.raises(sqlite3.IntegrityError):
        store.append_chat_turn("owner", "s", "user", "assistant")
    assert _query(store, "SELECT content FROM raw_logs") == [("old",)]
    assert _query(store, "SELECT content FROM event_stream") == [("old",)]
    assert _query(store, "SELECT raw_id,event_id FROM reflection_raw_event_links") == [(1, before)]


def _install_pin_table(store):
    # Minimal SQL contract used by the unified authority; direct guard test
    # intentionally exercises the actual archive and historical storage APIs.
    _execute(store, """CREATE TABLE reflection_source_items (
        raw_id INTEGER PRIMARY KEY, owner TEXT, request_id TEXT, state TEXT NOT NULL
    )""")


def test_old_lowlevel_apis_fenced_under_authority(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "old")
    rows = store.get_unreflected_l1("owner")
    old, status = store.claim_reflection("owner", rows)
    assert status == "claimed"
    _install_pin_table(store)
    with pytest.raises(RuntimeError, match="authority"):
        store.claim_reflection("owner", rows)
    with pytest.raises(RuntimeError, match="authority"):
        store.set_reflection_state(old, "writing")
    with pytest.raises(RuntimeError, match="authority"):
        store.commit_reflection(old, [rows[0]["id"]], "owner")
    with pytest.raises(RuntimeError, match="authority"):
        store.mark_l1_reflected([rows[0]["id"]])
    assert _query(store, "SELECT is_reflected FROM raw_logs") == [(0,)]


def test_archiver_pins_all_nonconsumed_source_states(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    states = ["reserved", "hold", "reviewed", "legacy_unknown", "consumed"]
    for state in states:
        store.append_chat_turn("owner", "s", state)
    # Eligible at selection so the independent pin / byte check is exercised.
    _execute(store, "UPDATE raw_logs SET is_reflected=1")
    _execute(store, "UPDATE raw_logs SET created_at=?", (time.time()-40*86400,))
    _install_pin_table(store)
    for i, state in enumerate(states, 1):
        _execute(store, "INSERT INTO reflection_source_items VALUES (?,?,'r',?)", (i,"owner",state))
    assert store.archive_batch_for_user("owner") == "committed"
    assert _query(store, "SELECT content FROM raw_logs ORDER BY id") == [(s,) for s in states[:-1]]
    assert len(_query(store, "SELECT * FROM reflection_source_items")) == 5


def test_archiver_rechecks_pin_after_zip_before_delete(tmp_path, monkeypatch):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "source")
    # Eligible at selection so the independent pin / byte check is exercised.
    _execute(store, "UPDATE raw_logs SET is_reflected=1")
    _execute(store, "UPDATE raw_logs SET created_at=?", (time.time()-40*86400,))
    _install_pin_table(store)
    import os
    orig = os.replace

    def replace_with_claim(src, dest):
        orig(src, dest)
        _execute(store, "INSERT INTO reflection_source_items VALUES(1,'owner','r','reserved')")

    monkeypatch.setattr(os, "replace", replace_with_claim)
    with pytest.raises(RuntimeError, match="owned"):
        store.archive_batch_for_user("owner")
    assert _query(store, "SELECT content FROM raw_logs") == [("source",)]
    assert _query(store, "SELECT state FROM archive_batches") == [("candidate",)]


def test_historical_unresolved_raw_pinned_before_migration(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "possibly partially written")
    old, status = store.claim_reflection("owner", store.get_unreflected_l1("owner"))
    assert status == "claimed"
    _execute(store, "UPDATE raw_logs SET created_at=?", (time.time()-40*86400,))
    # No authority table / no migration yet: old pending still protected.
    assert store.archive_batch_for_user("owner") == "empty"
    store.set_reflection_state(old, "failed")
    assert store.archive_batch_for_user("owner") == "empty"
    assert _query(store, "SELECT content FROM raw_logs") == [("possibly partially written",)]


def test_malformed_old_manifest_holds_archive_instead_of_guessing(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "old")
    old, status = store.claim_reflection("owner", store.get_unreflected_l1("owner"))
    assert status == "claimed"
    _execute(store, "UPDATE raw_logs SET created_at=?", (time.time()-40*86400,))
    _execute(store, "UPDATE reflection_batches SET raw_ids='bad-manifest',state='failed' WHERE batch_id=?", (old,))
    assert store.archive_batch_for_user("owner") == "empty"
    assert _query(store, "SELECT content FROM raw_logs") == [("old",)]


def test_additive_unrelated_columns_and_consumption_flag_do_not_rewrite_origin(tmp_path):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    event, _ = store.append_chat_turn("owner", "s", "original")
    [raw] = store.resolve_reflection_raw_ids("owner", [event])
    _execute(store, "ALTER TABLE raw_logs ADD COLUMN additive_note TEXT")
    _execute(store, "ALTER TABLE event_stream ADD COLUMN additive_note TEXT")
    _execute(store, "UPDATE raw_logs SET is_reflected=1")
    assert store.resolve_reflection_raw_ids("owner", [event]) == [raw]


def test_archiver_rechecks_original_bytes_after_zip(tmp_path, monkeypatch):
    store = CyreneStorage(str(tmp_path/"synth.db"))
    store.append_raw_log("owner", "user", "before")
    # Eligible at selection so the independent pin / byte check is exercised.
    _execute(store, "UPDATE raw_logs SET is_reflected=1")
    _execute(store, "UPDATE raw_logs SET created_at=?", (time.time()-40*86400,))
    import os
    orig = os.replace

    def replace_and_mutate(src, dest):
        orig(src, dest)
        _execute(store, "UPDATE raw_logs SET content='changed' WHERE id=1")

    monkeypatch.setattr(os, "replace", replace_and_mutate)
    with pytest.raises(RuntimeError, match="source changed"):
        store.archive_batch_for_user("owner")
    assert _query(store, "SELECT content FROM raw_logs") == [("changed",)]
