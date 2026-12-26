"""Local SQLite fixtures; no tokens, network, or real memory."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build
from thinker.wake_evidence import fingerprint


class NeverCalled:
    model = "stub"

    async def complete(self, *args, **kwargs):
        pytest.fail("wake-up checks must not call a model")


def make(tmp_path, *, legacy=False, limit=5):
    with sqlite3.connect(tmp_path / "cyrene_memory.db") as db:
        db.executescript("""
          CREATE TABLE event_stream(id INTEGER PRIMARY KEY, user_id TEXT,
                                    created_at REAL, role TEXT, content TEXT);
          INSERT INTO event_stream VALUES
              (1,'one',20,'user','note password=first'),
              (2,'other',29,'user','wrong owner'),
              (3,'one',35,'user','wrong day'),
              (4,'one',26,'user','wrong project'),
              (5,'one',10,'user','earlier'),
              (6,'one',21,'user','ungranted');
        """)
    scope = {"since": 10, "until": 30}
    body = {"question": "what changed?", "request_id": "wake", "scope_id": "daily"}
    if legacy:
        scope.update(event_ids=[1, 2, 3, 5], task_ids=[])
    else:
        scope.update(sources=["event"], projects={
            "a": ["event:1", "event:2", "event:3", "event:5"], "b": ["event:4"]})
        body["filters"] = {"project": "a"}
    cfg = {"enabled": True, "model": "stub", "scopes": {"daily": scope},
           "retrieval": {"max_items": limit}}
    app = build(tmp_path, "one", cfg, {"stub": NeverCalled()})
    return app, app.prepare_job(body)


@pytest.mark.parametrize("legacy", [False, True])
def test_initial_visible_evidence_only(tmp_path, legacy):
    app, payload = make(tmp_path, legacy=legacy)
    archives = [app.source, app.archive.path]
    before = [p.read_bytes() for p in archives]
    first = fingerprint(app, payload)
    assert first and len(first) == 64
    assert first == fingerprint(app, payload)
    assert before == [p.read_bytes() for p in archives]
    with sqlite3.connect(app.source) as db:
        db.execute("UPDATE event_stream SET content='unrelated' WHERE id IN (2,3,4,6)")
        db.execute("UPDATE event_stream SET content='note password=rotated' WHERE id=1")
    assert fingerprint(app, payload) == first
    with sqlite3.connect(app.source) as db:
        db.execute("UPDATE event_stream SET content='new information' WHERE id=5")
    assert fingerprint(app, payload) != first
    with sqlite3.connect(app.source) as db:
        db.execute("DELETE FROM event_stream WHERE id IN (1,5)")
    assert fingerprint(app, payload) is None


def test_no_changes_beyond_initial_budget(tmp_path):
    app, payload = make(tmp_path, limit=1)
    first = fingerprint(app, payload)
    assert first
    with sqlite3.connect(app.source) as db:
        db.execute("UPDATE event_stream SET content='changed but not delivered' WHERE id=5")
    assert fingerprint(app, payload) == first
    with sqlite3.connect(app.source) as db:
        db.execute("UPDATE event_stream SET created_at=25 WHERE id=5")
    assert fingerprint(app, payload) != first


@pytest.mark.parametrize("legacy", [False, True])
def test_revoked_grant_rejected_before_open(tmp_path, legacy):
    app, payload = make(tmp_path, legacy=legacy)
    app.source.unlink()
    with pytest.raises(FileNotFoundError):
        fingerprint(app, payload)
    app.scopes["daily"]["until"] = 15
    with pytest.raises(ValueError):
        fingerprint(app, payload)
    assert not app.source.exists()


def test_source_selection_and_unseen_link_availability(tmp_path):
    app, _ = make(tmp_path, limit=8)
    app.scopes["daily"] = {
        "since": 10, "until": 30, "sources": ["event", "l1"],
        "projects": {"a": ["l1:1", "event:5", "event:1", "event:4", "event:6", "event:7"]},
        "links": {"l1:1": ["event:5"]},
    }
    with sqlite3.connect(app.source) as db:
        db.executescript("""
          CREATE TABLE l1_working(id INTEGER PRIMARY KEY, user_id TEXT,
                                  updated_at REAL, key TEXT, value TEXT);
          INSERT INTO l1_working VALUES (1,'one',30,'key','summary');
          INSERT INTO event_stream VALUES (7,'one',22,'user','more recent');
        """)
    body = {"question": "status", "request_id": "night", "scope_id": "daily"}
    all_rows = app.prepare_job(body)
    summary = app.prepare_job({**body, "filters": {"sources": ["l1"]}})
    before = fingerprint(app, all_rows)
    summary_before = fingerprint(app, summary)
    with sqlite3.connect(app.source) as db:
        db.execute("UPDATE event_stream SET content='unseen new version' WHERE id=5")
    assert fingerprint(app, all_rows) == before  # Only the availability flag was sent.
    with sqlite3.connect(app.source) as db:
        db.execute("DELETE FROM event_stream WHERE id=5")
    assert fingerprint(app, all_rows) != before
    assert fingerprint(app, summary) == summary_before
