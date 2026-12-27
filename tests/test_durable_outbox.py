"""Developer tests for the isolated durable delivery ledger (synthetic only)."""
import os
import multiprocessing
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from durable_outbox import DurableOutbox, OutboxError

IDENTITY = {"platform_id": "lab", "sender_id": "owner", "session_id": "room"}
KEY = "a" * 32


class Clock:
    now = 1000

    def __call__(self):
        return self.now


def payload(key=KEY, **changes):
    return {"receipt_id": key, "name": "sample", "arguments": "demo",
            "output": "harmless fixture output", **changes}


def store(tmp_path, clock=None, **kwargs):
    return DurableOutbox(tmp_path / "queue" / "outbox.db",
                         allowed_tools=("sample",), clock=clock or Clock(), **kwargs)


def raw(o):
    with closing(sqlite3.connect(o.path)) as db:
        return db.execute("SELECT identity_json,payload_json,byte_count,state FROM outbox_records").fetchall()


def test_restart_keeps_original_receipt_and_confirmation_scrubs_payload(tmp_path):
    p = payload()
    a = store(tmp_path, binding="lab-owner")
    assert a.enqueue(IDENTITY, p) == KEY
    b = store(tmp_path, binding="lab-owner")
    lease = b.claim()
    assert lease.receipt_id == KEY and lease.payload == p and lease.identity == IDENTITY
    assert lease.attempt == 1
    assert b.confirm(lease, 42, True)
    c = store(tmp_path, binding="lab-owner")
    assert c.claim() is None
    assert raw(c) == [(None, None, 0, "confirmed")]
    assert b"harmless fixture output" not in c.path.read_bytes()
    assert not Path(str(c.path) + "-journal").exists()
    row, = c.inspect()
    assert row["event_id"] == 42 and row["duplicate"] is True
    assert not {"identity", "payload", "identity_json", "payload_json", "token"} & row.keys()


def test_same_receipt_conflicting_payload_or_actor_never_replaces(tmp_path):
    o = store(tmp_path)
    assert o.enqueue(IDENTITY, payload()) == o.enqueue(IDENTITY, payload())
    for identity, p in ((IDENTITY, payload(output="changed")),
                        ({**IDENTITY, "sender_id": "stranger"}, payload())):
        with pytest.raises(OutboxError, match="receipt_conflict"):
            o.enqueue(identity, p)
    lease = o.claim()
    assert lease.payload == payload()
    assert o.confirm(lease, 1, False)
    # Tombstone still binds the original body; idempotent exact replay doesn't
    # recreate pending work or delete the confirmation.
    assert o.enqueue(IDENTITY, payload()) == KEY
    with pytest.raises(OutboxError, match="receipt_conflict"):
        o.enqueue(IDENTITY, payload(output="changed"))
    assert o.claim() is None and o.inspect()[0]["state"] == "confirmed"


def test_late_attempt_and_mutated_claim_cannot_change_newer_attempt(tmp_path):
    clock = Clock()
    o = store(tmp_path, clock, lease_seconds=2)
    o.enqueue(IDENTITY, payload())
    old = o.claim()
    old.payload["output"] = "mutated"
    assert not o.check(old)
    assert not o.confirm(old, 1, False)
    assert not o.review(old, "invalid_ack")
    assert not o.retry(old, "transport_error")
    old.payload["output"] = payload()["output"]
    clock.now += 3
    another = store(tmp_path, clock, lease_seconds=2)
    current = another.claim()
    assert current.attempt == 2 and current.token != old.token
    assert not o.check(old)
    assert not another.confirm(old, 1, False)
    assert not another.retry(old, "cancelled")
    assert not another.review(old, "authorization_denied")
    assert another.check(current) and another.confirm(current, 2, True)
    assert another.inspect()[0]["event_id"] == 2


def test_retry_backoff_attempt_cap_and_no_manual_override(tmp_path):
    clock = Clock()
    o = store(tmp_path, clock, max_attempts=2)
    o.enqueue(IDENTITY, payload())
    first = o.claim()
    assert first.attempt == 1
    assert o.retry(first, "transport_error")
    assert o.claim() is None
    clock.now += 1
    second = o.claim()
    assert second.attempt == 2 and second.receipt_id == KEY
    assert o.retry(second, "timeout")
    row, = o.inspect()
    assert row["state"] == "review" and row["reason"] == "attempt_limit"
    assert o.claim() is None and not o.reconsider(KEY)
    clock.now += o.max_age
    assert o.inspect()[0]["state"] == "expired" and raw(o)[0][:3] == (None,None,0)


def test_manual_reconsider_preserves_id_and_denial_is_not_retriable(tmp_path):
    o = store(tmp_path)
    o.enqueue(IDENTITY, payload())
    first = o.claim()
    assert o.review(first, "invalid_ack")
    assert o.claim() is None and o.reconsider(KEY)
    second = o.claim()
    assert second.attempt == 2 and second.payload == first.payload
    assert o.review(second, "authorization_denied")
    assert not o.reconsider(KEY) and o.claim() is None
    assert raw(o) == [(None, None, 0, "review")]


def test_manual_review_does_not_store_arbitrary_error_text(tmp_path):
    o = store(tmp_path)
    o.enqueue(IDENTITY, payload())
    assert o.review(o.claim(), "unsafe diagnostic text")
    assert o.inspect()[0]["reason"] == "manual_review"
    assert b"unsafe diagnostic text" not in o.path.read_bytes()


def test_clock_rollback_does_not_revive_expired_lease_or_payload(tmp_path):
    c = Clock()
    o = store(tmp_path, c, max_age=10, lease_seconds=2)
    o.enqueue(IDENTITY, payload())
    l = o.claim()
    c.now += 4
    assert not o.check(l)
    c.now -= 100
    assert not o.check(l)
    new = o.claim()
    assert new.attempt == 2 and new.lease_until > l.lease_until
    c.now = 1011
    assert not o.confirm(new, 1, False)
    c.now = 999
    assert o.inspect()[0]["state"] == "expired" and o.claim() is None


def test_record_cap_includes_tombstones_without_evicting_unconfirmed(tmp_path):
    o = store(tmp_path, max_records=2)
    o.enqueue(IDENTITY, payload())
    o.enqueue(IDENTITY, payload("b"*32))
    with pytest.raises(OutboxError, match="capacity_records"):
        o.enqueue(IDENTITY, payload("c"*32))
    first = o.claim()
    assert o.confirm(first, 10, False)
    # Capacity may evict only the payload-free terminal row, not pending work.
    o.enqueue(IDENTITY, payload("c"*32))
    rows = o.inspect()
    assert len(rows) == 2 and {r["receipt_id"] for r in rows} == ({"c"*32, "b"*32, KEY} - {first.receipt_id})
    assert o.cleanup()["pending"] == 2


def test_byte_budget_exact_payload_sum_and_release_on_confirm(tmp_path):
    o = store(tmp_path, max_bytes=250, max_records=10)
    o.enqueue(IDENTITY, payload())
    assert 0 < o.inspect()[0]["byte_count"] <= 250
    with pytest.raises(OutboxError, match="capacity_bytes"):
        o.enqueue(IDENTITY, payload("b"*32))
    assert o.confirm(o.claim(), 12, False)
    o.enqueue(IDENTITY, payload("b"*32))
    assert o.cleanup()["pending"] == 1


def test_binding_change_and_narrowed_age_fail_closed(tmp_path):
    c = Clock()
    o = store(tmp_path, c, max_age=1000, binding="one")
    o.enqueue(IDENTITY, payload())
    with pytest.raises(OutboxError, match="binding_mismatch"):
        store(tmp_path, c, binding="two")
    c.now += 3
    narrower = store(tmp_path, c, max_age=2, binding="one")
    assert narrower.inspect()[0]["state"] == "expired"


def test_tighter_allowlist_denies_recovery_without_persisted_output(tmp_path):
    o = store(tmp_path)
    o.enqueue(IDENTITY, payload())
    blocked = DurableOutbox(o.path, clock=o.clock, allowed_tools=())
    assert blocked.claim() is None
    assert blocked.inspect()[0]["reason"] == "privacy_denied"
    assert raw(blocked)[0][:3] == (None, None, 0)
    assert not blocked.reconsider(KEY)


def test_corrupt_db_is_not_recreated_and_busy_not_silently_swallowed(tmp_path):
    o = store(tmp_path)
    with closing(sqlite3.connect(o.path)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.Error) as e:
            o.enqueue(IDENTITY, payload())
        assert e.value.sqlite_errorcode & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        lock.rollback()
    assert o.inspect() == []
    data = b"not a database synthetic corruption"
    o.path.write_bytes(data)
    with pytest.raises(sqlite3.DatabaseError):
        store(tmp_path)
    assert o.path.read_bytes() == data


def test_real_sqlite_full_transaction_does_not_fake_queueing(tmp_path):
    o = store(tmp_path)
    with closing(sqlite3.connect(o.path)) as db:
        n = db.execute("PRAGMA page_count").fetchone()[0]
        page = db.execute("PRAGMA page_size").fetchone()[0]
    # Deterministic SQLite page exhaustion, not merely a mocked error string.
    o.max_db_bytes = n * page
    with pytest.raises(sqlite3.DatabaseError) as e:
        o.enqueue(IDENTITY, payload(output="harmless long example. " * 5000))
    assert e.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert o.inspect() == []


def _compete(path, ready, gate, results):
    try:
        q = DurableOutbox(path, clock=Clock(), allowed_tools=("sample",), lease_seconds=2)
        ready.put("ready")
        gate.wait(10)
        lease = q.claim()
        results.put(lease)
    except BaseException as exc:
        results.put((type(exc).__name__, str(exc)))


def test_real_two_process_claim_same_row_once(tmp_path):
    o = store(tmp_path, lease_seconds=2)
    o.enqueue(IDENTITY, payload())
    ctx = multiprocessing.get_context("spawn")
    ready, results, gate = ctx.Queue(), ctx.Queue(), ctx.Event()
    children = [ctx.Process(target=_compete, args=(str(o.path), ready, gate, results)) for _ in range(2)]
    try:
        for child in children:
            child.start()
        assert [ready.get(timeout=10) for _ in children] == ["ready", "ready"]
        gate.set()
        result = [results.get(timeout=10) for _ in children]
        assert sum(x is None for x in result) == 1
        lease, = [x for x in result if x is not None]
        assert lease.receipt_id == KEY and lease.attempt == 1
        assert o.confirm(lease, 66, False)
    finally:
        for child in children:
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join()


def _claim_then_wait(path, results, wait):
    q = DurableOutbox(path, clock=Clock(), allowed_tools=("sample",), lease_seconds=2)
    results.put(q.claim())
    wait.wait(60)


def test_kill_active_process_preserves_backlog_and_original_receipt(tmp_path):
    clock = Clock()
    o = store(tmp_path, clock, lease_seconds=2)
    for i in range(8):
        o.enqueue(IDENTITY, payload(f"{i:032x}"))
    ctx = multiprocessing.get_context("spawn")
    result, wait = ctx.Queue(), ctx.Event()
    child = ctx.Process(target=_claim_then_wait, args=(str(o.path), result, wait))
    child.start()
    try:
        old = result.get(timeout=10)
        assert old.attempt == 1
        child.kill()
        child.join(5)
        assert child.exitcode != 0
        reopened = store(tmp_path, clock, lease_seconds=2)
        assert reopened.cleanup()["sending"] == 1
        clock.now += 3
        found = {}
        while (lease := reopened.claim()) is not None:
            assert not reopened.confirm(old, 999, False)
            found[lease.receipt_id] = lease.attempt
            assert reopened.confirm(lease, len(found), lease.attempt > 1)
        assert set(found) == {f"{i:032x}" for i in range(8)}
        assert found[old.receipt_id] == 2
        assert reopened.cleanup()["confirmed"] == 8
    finally:
        if child.is_alive():
            child.kill()
        child.join(5)


def test_later_higher_attempt_limit_does_not_expand_original_receipt_budget(tmp_path):
    clock = Clock()
    original = store(tmp_path, clock, max_attempts=2)
    original.enqueue(IDENTITY, payload())
    assert original.retry(original.claim(), "transport_error")
    clock.now += 1
    newer = store(tmp_path, clock, max_attempts=5)
    with pytest.raises(OutboxError, match="configuration_mismatch"):
        original.claim()
    second = newer.claim()
    assert second.attempt == 2
    assert newer.retry(second, "timeout")
    assert newer.inspect()[0]["attempt_limit"] == 2
    assert newer.inspect()[0]["state"] == "review"
    assert not newer.reconsider(KEY)


def test_changed_identity_policy_stops_old_instance_claim_and_settlement(tmp_path):
    from durable_outbox import receipt_policy_fingerprint

    p1 = receipt_policy_fingerprint("lab", ["lab", "webchat"], "owner", ["owner", "astrbot"])
    p2 = receipt_policy_fingerprint("lab", ["lab"], "owner", ["owner"])
    assert p1 != p2
    o = store(tmp_path, policy=p1, lease_seconds=2)
    o.enqueue({**IDENTITY, "source_actor": "astrbot"}, payload())
    l = o.claim()
    q = store(tmp_path, policy=p2, lease_seconds=2)
    with pytest.raises(OutboxError, match="configuration_mismatch"):
        o.check(l)
    with pytest.raises(OutboxError, match="configuration_mismatch"):
        o.confirm(l, 1, False)
    assert q.peek()[0]["state"] == "sending"


def test_preexisting_empty_db_is_not_silently_initialized(tmp_path):
    d = tmp_path / "queue"
    d.mkdir(mode=0o700)
    path = d / "outbox.db"
    path.touch(mode=0o600)
    with pytest.raises(OutboxError, match="empty_database"):
        store(tmp_path)
    assert path.read_bytes() == b""


def test_operator_inspection_exact_config_and_existing_only(tmp_path, capsys):
    from durable_outbox import _operator_store, main, receipt_policy_fingerprint
    import hashlib
    import json

    config = {
        "endpoint": "http://127.0.0.1:7291", "platform_id": "lab",
        "platform_ids": ["lab"], "sender_id": "owner", "sender_ids": ["owner"],
        "durable_outbox_max_records": 1024, "durable_outbox_max_bytes": 16_000_000,
        "durable_outbox_max_age": 86400, "durable_outbox_max_attempts": 12,
        "durable_outbox_lease_seconds": 30, "durable_outbox_allowed_tools": ["sample"],
    }
    binding = hashlib.sha256(json.dumps(["http://127.0.0.1:7291/api/v1/astrbot/memory", "owner"],
                                         ensure_ascii=False).encode()).hexdigest()
    policy = receipt_policy_fingerprint("lab", ["lab"], "owner", ["owner"])
    o = DurableOutbox(tmp_path/"queue"/"outbox.db", binding=binding, policy=policy,
                      allowed_tools=("sample",))
    o.enqueue(IDENTITY, payload())
    o.review(o.claim(), "invalid_ack")
    before = o.path.read_bytes()
    for altered in ({"durable_outbox_max_age": 1}, {"sender_ids": ["other"]},
                    {"durable_outbox_max_attempts": 1}):
        with pytest.raises(OutboxError, match="configuration_mismatch"):
            _operator_store(o.path, {**config, **altered})
        assert o.path.read_bytes() == before
    assert _operator_store(o.path, config).peek()[0]["state"] == "review"
    assert o.path.read_bytes() == before
    with pytest.raises(OutboxError, match="database_missing"):
        _operator_store(tmp_path/"misspelled"/"outbox.db", config)
    assert not (tmp_path/"misspelled").exists()
    file = tmp_path/"operator.json"
    file.write_text(json.dumps(config))
    args = ["--db",str(o.path),"--config",str(file)]
    assert main(args+["inspect"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output)[0]["receipt_id"] == KEY
    assert "harmless fixture output" not in output and '"owner"' not in output
    assert o.path.read_bytes() == before
    assert main(args+["reconsider","--receipt-id",KEY]) == 0
    assert o.claim().receipt_id == KEY


def test_retired_policy_cannot_be_reactivated_even_before_revocation_cleanup(tmp_path):
    from durable_outbox import receipt_policy_fingerprint

    p1 = receipt_policy_fingerprint("lab", ["lab", "webchat"], "owner", ["owner", "astrbot"])
    p2 = receipt_policy_fingerprint("lab", ["lab"], "owner", ["owner"])
    a = store(tmp_path, policy=p1)
    a.enqueue({**IDENTITY, "source_actor": "astrbot"}, payload())
    b = store(tmp_path, policy=p2)
    # Original pending payload hasn't even reached the worker-side ACL check.
    original = raw(b)
    assert original[0][3] == "pending"
    with pytest.raises(OutboxError, match="configuration_retired"):
        store(tmp_path, policy=p1)
    assert raw(b) == original
    with pytest.raises(OutboxError, match="configuration_mismatch"):
        a.claim()
    lease = b.claim()
    assert b.review(lease, "authorization_denied")
    assert raw(b) == [(None, None, 0, "review")]
    with pytest.raises(OutboxError, match="configuration_retired"):
        store(tmp_path, policy=p1)
    assert b.claim() is None


def _open_policy(path, policy, gate, results):
    gate.wait(10)
    try:
        q = DurableOutbox(path, clock=Clock(), allowed_tools=("sample",), policy=policy)
        results.put(("ok", q.peek()[0]["state"]))
    except OutboxError as exc:
        results.put(("error", exc.reason))


def test_retired_policy_fence_serializes_stale_and_current_process_open(tmp_path):
    a = store(tmp_path, policy="old")
    a.enqueue(IDENTITY, payload())
    b = store(tmp_path, policy="new")
    ctx = multiprocessing.get_context("spawn")
    gate, results = ctx.Event(), ctx.Queue()
    processes = [ctx.Process(target=_open_policy,args=(str(b.path),policy,gate,results))
                 for policy in ("old","new")]
    try:
        for process in processes:
            process.start()
        gate.set()
        got = {results.get(timeout=10) for _ in processes}
        assert got == {("error","configuration_retired"), ("ok","pending")}
        assert b.peek()[0]["state"] == "pending"
    finally:
        for process in processes:
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join()


def test_retired_history_is_bounded_and_never_evicts_old_policy(tmp_path, monkeypatch):
    import durable_outbox

    monkeypatch.setattr(durable_outbox, "_MAX_RETIRED_CONFIGS", 2)
    a = store(tmp_path, policy="first")
    a.enqueue(IDENTITY, payload())
    store(tmp_path, policy="second")
    c = store(tmp_path, policy="third")
    with pytest.raises(OutboxError, match="policy_history_full"):
        store(tmp_path, policy="fourth")
    with pytest.raises(OutboxError, match="configuration_retired"):
        store(tmp_path, policy="first")
    assert c.peek()[0]["state"] == "pending"
    with closing(sqlite3.connect(c.path)) as db:
        assert db.execute("SELECT count(*) FROM outbox_retired_config").fetchone()[0] == 2
