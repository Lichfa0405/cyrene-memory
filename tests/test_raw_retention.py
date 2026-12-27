"""Synthetic safeguards for automatic and explicit raw archival."""
from contextlib import closing
import json
import os
import time
import zipfile

import pytest
from storage import CyreneStorage


@pytest.fixture
def store(tmp_path):
    return CyreneStorage(str(tmp_path / "synthetic.db"))


def seed(store, n, owner="owner", flag=0):
    with closing(store._conn()) as db, db:
        db.executemany("""INSERT INTO raw_logs
            (user_id,role,content,created_at,expires_at,is_reflected)
            VALUES (?,'user','synthetic',1,2,?)""", [(owner, flag)] * n)


def rows(store):
    with closing(store._conn()) as db:
        return [tuple(r) for r in db.execute("SELECT * FROM raw_logs ORDER BY id")]


@pytest.mark.parametrize("flag", [0, None, 2])
def test_unprocessed_age_never_enough(store, tmp_path, flag):
    seed(store, 51, flag=flag)
    before = rows(store)
    assert not store.get_raw_logs("owner")
    assert store.archive_batch_for_user("owner") == "empty"
    assert rows(store) == before
    assert not list(tmp_path.rglob("*.zip"))


@pytest.mark.parametrize("linked", [False, True])
def test_auto_archive_threshold_and_multiple_owners(store, linked):
    seed(store, 98)
    seed(store, 1, "other")
    before = rows(store)
    if linked:
        event, _ = store.append_chat_turn("owner", "synthetic", "new")
        assert store.resolve_reflection_raw_ids("owner", [event]) == [100]
    else:
        store.append_raw_log("owner", "user", "new")
    assert rows(store)[:99] == before
    assert len(rows(store)) == 100


def test_expired_event_still_resolves(store):
    event, _ = store.append_chat_turn("owner", "synthetic", "history")
    # Move the wall clock forward without changing the linked material.
    from unittest.mock import patch
    with patch("time.time", return_value=time.time() + 60 * 86400):
        assert store.get_raw_logs("owner") == []
        assert store.archive_batch_for_user("owner") == "empty"
        assert store.resolve_reflection_raw_ids("owner", [event]) == [1]


def test_only_reflected_in_chunks(store, tmp_path):
    seed(store, 5)
    seed(store, 51, flag=1)
    for _ in range(2):
        assert store.archive_batch_for_user("owner") == "committed"
    assert store.archive_batch_for_user("owner") == "empty"
    assert [r[0] for r in rows(store)] == list(range(1, 6))
    ids = []
    for path in tmp_path.rglob("*.zip"):
        with zipfile.ZipFile(path) as z:
            ids.extend(json.loads(line)["id"] for line in z.read("raw_logs.jsonl").splitlines())
    assert sorted(ids) == list(range(6, 57))


def test_consumption_and_owner_must_agree(store):
    seed(store, 1)
    seed(store, 1, flag=1)
    with closing(store._conn()) as db, db:
        db.execute("CREATE TABLE reflection_source_items(raw_id INTEGER PRIMARY KEY,owner TEXT,state TEXT)")
        db.execute("INSERT INTO reflection_source_items VALUES(1,'owner','consumed'),(2,'other','consumed')")
    assert store.archive_batch_for_user("owner") == "empty"
    assert len(rows(store)) == 2


def test_flag_revoked_during_zip(store, monkeypatch):
    seed(store, 1, flag=1)
    replace = os.replace

    def revoke(src, dst):
        replace(src, dst)
        with closing(store._conn()) as db, db:
            db.execute("UPDATE raw_logs SET is_reflected=0")

    monkeypatch.setattr(os, "replace", revoke)
    with pytest.raises(RuntimeError, match="source changed"):
        store.archive_batch_for_user("owner")
    assert len(rows(store)) == 1
    assert store.archive_batch_for_user("owner") == "empty"


def test_aggregate_is_scoped_and_read_only(store):
    seed(store, 3)
    seed(store, 2, "other")
    seed(store, 4, flag=1)
    store.append_raw_log("owner", "user", "recent")
    before = rows(store)
    assert store.raw_retention_stats("owner") == dict(
        pending=4, hidden=3, older_than_30d=3, oldest_at=1)
    assert store.raw_retention_stats("absent") == dict(
        pending=0, hidden=0, older_than_30d=0, oldest_at=None)
    assert rows(store) == before


@pytest.mark.parametrize("manifest,state", [("1", "pending"), ("1", "failed"),
                                            ("bad", "committed")])
def test_legacy_pins_override_reflected_flag(store, manifest, state):
    seed(store, 1)
    batch, result = store.claim_reflection("owner", store.get_unreflected_l1("owner"))
    assert result == "claimed"
    with closing(store._conn()) as db, db:
        db.execute("UPDATE raw_logs SET is_reflected=1")
        db.execute("UPDATE reflection_batches SET raw_ids=?,state=? WHERE batch_id=?",
                   (manifest, state, batch))
    assert store.archive_batch_for_user("owner") == "empty"
    assert len(rows(store)) == 1


def test_repeated_auto_archive_keeps_only_unprocessed_and_other_owner(store):
    seed(store, 110)
    seed(store, 2, flag=1)
    seed(store, 1, "other")
    for n in range(3):
        store.append_raw_log("owner", "user", str(n))
    assert [r[0] for r in rows(store)] == list(range(1, 111)) + [113, 114, 115, 116]
