"""Only disposable synthetic SQLite files; no runtime integration."""
import json
import sqlite3
from dataclasses import dataclass
import pytest
from prototype import Remote, Local, Denied, Conflict


@dataclass
class Clock:
    now: float = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def sites(tmp_path):
    clock = Clock()
    remote = Remote(tmp_path / "synthetic_remote.db", clock)
    local = Local(tmp_path / "synthetic_local.db", clock)
    remote.grant("qq-pair", "alice-qq", "alice", "alpha")
    remote.grant("web-pair", "alice-web", "alice", "alpha")
    remote.grant("web-sibling", "alice-web", "alice", "beta")
    remote.grant("qq-other", "bob-qq", "bob", "alpha")
    remote.put_fact("alice", "alpha", "a", "alpha old", offline_safe=True)
    remote.put_fact("alice", "alpha", "private", "never export without approval")
    remote.put_fact("alice", "beta", "b", "beta only", offline_safe=True)
    remote.put_fact("bob", "alpha", "a", "bob only", offline_safe=True)
    return clock, remote, local


def get_rows(path, table):
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT * FROM {table}").fetchall()


def packet(local, key):
    with sqlite3.connect(local.path) as db:
        return json.loads(db.execute("SELECT body_json FROM pending WHERE id=?", (key,)).fetchone()[0])


def state(local, key):
    with sqlite3.connect(local.path) as db:
        return db.execute("SELECT state,body_json,reason FROM pending WHERE id=?", (key,)).fetchone()


def stage(local, remote, message="new raw event"):
    local.sync(remote, "qq-pair", "alice-qq")
    local.disconnect()
    return local.stage("qq-pair", "alice-qq", message, offline_safe=True)


def test_end_to_end_explicit_offline_snapshot_reconnect(sites):
    clock, remote, local = sites
    local.sync(remote, "qq-pair", "alice-qq")
    with pytest.raises(Denied, match="offline_mode_not_selected"):
        local.recall("qq-pair", "alice-qq")
    local.disconnect()
    assert local.recall("qq-pair", "alice-qq")["items"] == [{"item": "a", "body": "alpha old"}]
    assert local.recall("qq-pair", "alice-qq")["stale"] is True
    remote.put_fact("alice", "alpha", "a", "remote changed", offline_safe=True)
    before = get_rows(remote.path, "facts")
    key = local.stage("qq-pair", "alice-qq", "new raw event", offline_safe=True)
    assert get_rows(remote.path, "events") == []
    with pytest.raises(Denied, match="offline"):
        local.reconcile_one(remote, key)
    local = Local(local.path, clock)  # restart defaults offline-disabled
    with pytest.raises(Denied, match="offline_mode_not_selected"):
        local.recall("qq-pair", "alice-qq")
    local.sync(remote, "qq-pair", "alice-qq")
    ack = local.reconcile_one(remote, key)
    assert ack["id"] == key and not ack["duplicate"]
    assert state(local, key) == ("confirmed", "", "")
    assert get_rows(remote.path, "events") == [(key, "alice", "alpha", "new raw event")]
    assert get_rows(remote.path, "facts") == before
    local.disconnect()
    assert local.recall("qq-pair", "alice-qq")["items"] == [{"item": "a", "body": "remote changed"}]
    assert not hasattr(local, "execute_tool") and not hasattr(local, "reflect")


def test_paired_routes_explicit_and_sibling_account_isolated(sites):
    _, remote, local = sites
    for route, actor in (("qq-pair", "alice-qq"), ("web-pair", "alice-web"),
                         ("web-sibling", "alice-web"), ("qq-other", "bob-qq")):
        local.sync(remote, route, actor)
    local.disconnect()
    assert local.recall("qq-pair", "alice-qq")["items"] == local.recall("web-pair", "alice-web")["items"]
    assert local.recall("web-sibling", "alice-web")["items"][0]["body"] == "beta only"
    assert local.recall("qq-other", "bob-qq")["items"][0]["body"] == "bob only"
    for route, actor in (("qq-other", "alice-qq"), ("web-sibling", "bob-qq"), ("group", "alice-qq")):
        with pytest.raises(Denied):
            local.recall(route, actor)
        with pytest.raises(Denied):
            local.stage(route, actor, "foreign raw", offline_safe=True)


def test_ack_lost_restart_same_id_and_duplicate_without_tool_rerun(sites):
    clock, remote, local = sites
    key = stage(local, remote)
    local.connect()
    with pytest.raises(ConnectionError, match="ack_lost"):
        local.reconcile_one(remote, key, lose_ack=True)
    assert state(local, key)[0] == "pending"
    assert len(get_rows(remote.path, "events")) == len(get_rows(remote.path, "receipts")) == 1
    local = Local(local.path, clock)
    ack = local.reconcile_one(remote, key)
    assert ack == {"id": key, "digest": ack["digest"], "duplicate": True}
    assert state(local, key) == ("confirmed", "", "")
    assert get_rows(remote.path, "events") == [(key, "alice", "alpha", "new raw event")]


def test_same_text_distinct_real_events_and_same_id_conflict(sites):
    _, remote, local = sites
    first = stage(local, remote, "same")
    second = local.stage("qq-pair", "alice-qq", "same", offline_safe=True)
    assert first != second
    p = packet(local, first)
    local.connect()
    local.reconcile_one(remote, second)
    local.reconcile_one(remote, first)
    assert len(get_rows(remote.path, "events")) == 2
    with pytest.raises(Conflict, match="id_conflict"):
        remote.ingest({**p, "body": "different"})
    assert len(get_rows(remote.path, "events")) == 2


def test_revoked_while_offline_never_replays_and_known_cache_purged(sites):
    _, remote, local = sites
    key = stage(local, remote)
    remote.revoke("qq-pair")
    # Unknowable remote revocation: old low-risk projection may be read
    # during short lease, explicitly marked stale. No remote write happens.
    assert local.recall("qq-pair", "alice-qq")["stale"]
    local.connect()
    with pytest.raises(Denied, match="grant_denied"):
        local.reconcile_one(remote, key)
    assert state(local, key) == ("review", "", "grant_denied")
    assert get_rows(remote.path, "events") == []
    local.disconnect()
    with pytest.raises(Denied, match="snapshot_unavailable"):
        local.recall("qq-pair", "alice-qq")


def test_refresh_rebind_cannot_relabel_pending_packet(sites):
    _, remote, local = sites
    key = stage(local, remote)
    remote.grant("qq-pair", "alice-qq", "alice", "beta")
    local.connect()
    local.sync(remote, "qq-pair", "alice-qq")
    assert state(local, key) == ("review", "", "grant_changed")
    with pytest.raises(Denied, match="not_pending"):
        local.reconcile_one(remote, key)
    assert get_rows(remote.path, "events") == []
    local.disconnect()
    assert local.recall("qq-pair", "alice-qq")["items"][0]["body"] == "beta only"


def test_delete_after_lost_ack_and_snapshot_removal(sites):
    _, remote, local = sites
    key = stage(local, remote)
    local.connect()
    with pytest.raises(ConnectionError):
        local.reconcile_one(remote, key, lose_ack=True)
    remote.delete_event(key, "alice", "alpha")
    remote.delete_fact("alice", "alpha", "a")
    local.sync(remote, "qq-pair", "alice-qq")
    with pytest.raises(Denied, match="event_deleted"):
        local.reconcile_one(remote, key)
    assert state(local, key) == ("review", "", "event_deleted")
    assert get_rows(remote.path, "events") == []
    assert len(get_rows(remote.path, "receipts")) == 1  # tombstone retained
    local.disconnect()
    assert local.recall("qq-pair", "alice-qq")["items"] == []


def test_expiry_and_clock_rollback_reject_offline_access(sites):
    clock, remote, local = sites
    local.sync(remote, "qq-pair", "alice-qq", seconds=15)
    local.disconnect()
    clock.now = 116
    with pytest.raises(Denied, match="snapshot_unavailable"):
        local.recall("qq-pair", "alice-qq")
    clock.now = 105
    with pytest.raises(Denied, match="snapshot_unavailable"):
        local.stage("qq-pair", "alice-qq", "late", offline_safe=True)


def test_no_implicit_classification_or_foreign_origin(sites, tmp_path):
    _, remote, local = sites
    local.sync(remote, "qq-pair", "alice-qq")
    local.disconnect()
    with pytest.raises(Denied, match="classification_required"):
        local.stage("qq-pair", "alice-qq", "potential secret")
    local.connect()
    foreign = Remote(tmp_path / "different_synthetic_remote.db", remote.clock)
    foreign.grant("qq-pair", "alice-qq", "alice", "alpha")
    with pytest.raises(Denied, match="wrong_origin"):
        local.sync(foreign, "qq-pair", "alice-qq")
    local.disconnect()
    assert not get_rows(local.path, "pending")
    assert local.recall("qq-pair", "alice-qq")["items"][0]["body"] == "alpha old"


def test_explicit_sync_denial_clears_cache_and_payload(sites):
    _, remote, local = sites
    key = stage(local, remote)
    local.connect()
    remote.revoke("qq-pair")
    with pytest.raises(Denied, match="grant_denied"):
        local.sync(remote, "qq-pair", "alice-qq")
    assert state(local, key) == ("review", "", "grant_denied")
    local.disconnect()
    with pytest.raises(Denied):
        local.recall("qq-pair", "alice-qq")
