"""Synthetic R2.0-03 read-only queries against the current real schema."""
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import CyreneStorage
from thinker import memory_access as m

OWNER = "synthetic-owner"
SCOPE = {
    "sources": list(m.SOURCES), "since": 100, "until": 300,
    "projects": {
        "english-a": ["event:1", "event:2", "event:3", "event:4", "event:7", "event:8", "event:9",
                      "l0:1", "l0:2", "l1:1", "l2:1", "l2:2", "task:1", "task:3", "relationship:self"],
        "english-b": ["event:5", "task:2"],
    },
    "links": {"l2:1": ["event:1", "event:2", "event:3", "event:4", "event:5"],
              "l2:2": ["event:1"]},
}

@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    CyreneStorage(str(path))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany("INSERT INTO event_stream (id,user_id,role,content,created_at) VALUES (?,?,?,?,?)", [
            (1, OWNER, "user", "英语演示用琥珀版", 120),
            (2, OWNER, "user", "英语演示现在用蓝版", 150),
            (3, "other-owner", "user", "foreign secret", 160),
            (4, OWNER, "user", "outside time", 99),
            (5, OWNER, "user", "同名英语演示用琥珀版", 170),
            (6, OWNER, "user", "unassigned private data", 180),
            (7, OWNER, "user", "literal 100%_ token", 220),
            (8, OWNER, "user", "X" * 5000, 299),
            (9, OWNER, "user", "visible\x00hidden correction", 298),
        ])
        conn.executemany("INSERT INTO l0_profile (id,user_id,category,key,value,created_at,updated_at) VALUES (?,?,?,?,?,?,?)", [
            (1, OWNER, "preference", "演示", "蓝版", 130, 210),
            (2, "other-owner", "preference", "演示", "private", 130, 210),
        ])
        conn.execute("INSERT INTO l1_working (id,user_id,key,value,updated_at) VALUES (?,?,?,?,?)",
                     (1, OWNER, "工作", "准备图表", 200))
        conn.executemany("INSERT INTO l2_events (id,user_id,event_time,content,created_at) VALUES (?,?,?,?,?)", [
            (1, OWNER, 155, "已总结: 蓝版；文字声称 event:6 或 event:999，但不可信", 230),
            (2, "other-owner", 160, "foreign summary", 240),
        ])
        conn.executemany("INSERT INTO tasks (id,user_id,title,status,summary,updated_at) VALUES (?,?,?,?,?,?)", [
            (1, OWNER, "英语", "active", "最新蓝版进度", 240),
            (2, OWNER, "英语", "active", "另一项目琥珀版", 241),
            (3, "other-owner", "英语", "active", "foreign task", 250),
        ])
        conn.executemany("INSERT INTO relationship_state (user_id,stage,recent_mood,updated_at) VALUES (?,?,?,?)", [
            (OWNER, "fixture-stage", "fixture-mood", 190),
            ("other-owner", "foreign relationship", "hidden", 190),
        ])
    return path


def refs(rows):
    return [row["ref"] for row in rows]


def test_six_sources_current_schema_and_exact_owner_project(db):
    rows = m.query(db, OWNER, SCOPE, {"project": "english-a"})
    assert {r["kind"] for r in rows} == set(m.SOURCES)
    assert set(refs(rows)) == {"event:1", "event:2", "event:7", "event:8", "l0:1", "l1:1", "l2:1", "task:1", "relationship:self"}
    assert all(word not in str(rows) for word in ("foreign", "outside time", "unassigned private", "另一项目"))
    assert all(len(r["version"]) == 64 for r in rows)
    assert [r["timestamp"] for r in rows] == sorted([r["timestamp"] for r in rows], reverse=True)
    assert refs(m.query(db, OWNER, SCOPE, {"project":"english-b"})) == ["task:2", "event:5"]
    # Cross-owner refs explicitly misconfigured in a grant still do not escape.
    assert m.query(db, OWNER, SCOPE, {"refs":["event:3", "l0:2", "l2:2", "task:3"]}) == []


def test_raw_followback_only_explicit_eligible_links(db):
    rows = m.query(db, OWNER, SCOPE, {"project":"english-a", "refs":["l2:1"]})
    assert refs(rows) == ["l2:1"]
    assert rows[0]["related_refs"] == ["event:2", "event:1"]
    assert "event:6" in rows[0]["quote"]  # text is not a grant
    assert refs(m.query(db, OWNER, SCOPE, {"project":"english-a", "sources":["event"], "from_ref":"l2:1"})) == ["event:2", "event:1"]
    assert refs(m.query(db, OWNER, SCOPE, {"from_ref":"l2:1"})) == ["event:2", "event:1"]  # same-project link only
    assert m.query(db, OWNER, SCOPE, {"from_ref":"l2:2"}) == []  # anchor owned by someone else
    assert m.query(db, OWNER, SCOPE, {"from_ref":"l2:999"}) == []
    assert m.query(db, OWNER, SCOPE, {"project":"english-b", "from_ref":"l2:1"}) == []
    assert m.query(db, OWNER, SCOPE, {"from_ref":"l2:1", "refs":["event:6"]}) == []


def test_literal_keyword_and_time_and_ref_filters(db):
    assert refs(m.query(db, OWNER, SCOPE, {"keyword":"100%_"})) == ["event:7"]
    assert m.query(db, OWNER, SCOPE, {"keyword":"%' OR 1=1 --"}) == []
    assert m.query(db, OWNER, SCOPE, {"keyword":"foreign"}) == []
    assert refs(m.query(db, OWNER, SCOPE, {"keyword":"蓝版", "sources":["event"], "project":"english-a"})) == ["event:2"]
    assert refs(m.query(db, OWNER, SCOPE, {"since":150, "until":170, "sources":["l2"]})) == ["l2:1"]
    assert m.query(db, OWNER, SCOPE, {"since":230, "until":250, "sources":["l2"]}) == []  # event_time, not summary creation
    assert m.query(db, OWNER, SCOPE, {"refs":[]}) == []
    assert m.query(db, OWNER, SCOPE, {"refs":["event:6"]}) == []
    assert m.query(db, OWNER, SCOPE, {"refs":["event:9"]}) == []  # SQLite substr would hide everything after NUL


@pytest.mark.parametrize("params", [
    {"subject":"other-owner"}, {"project":"same-title"}, {"sources":["everos"]},
    {"sources":["event", "event"]}, {"since":0}, {"until":301}, {"since":True},
    {"until":float("nan")}, {"refs":["event:0"]}, {"refs":["event:9223372036854775808"]},
    {"refs":["/tmp/private"]}, {"file":"/tmp/private"}, {"sql":"SELECT * FROM raw_logs"},
    {"keyword": "\x00"}, {"from_ref":"event:1"}, {"project":None},
])
def test_malformed_or_broadening_requests_refused_without_opening_db(params, tmp_path):
    with pytest.raises(ValueError):
        m.query(tmp_path / "nonexistent.db", OWNER, SCOPE, params)


def test_no_implicit_owner_wide_scope_or_model_grant(db):
    for scope in ({**SCOPE,"projects":{}}, {**SCOPE,"sources":["event"]},
                  {**SCOPE,"links":{"l2:1":["event:6"]}},
                  {**SCOPE,"projects":{"p":["../secret"]}}):
        with pytest.raises(ValueError):
            m.query(db, OWNER, scope, {})
    assert m.query(db, OWNER, {**SCOPE, "projects":{"p":[]}, "links":{}}, {}) == []


def test_narrow_frozen_scope_and_safe_ui(db):
    before = deepcopy(SCOPE)
    narrow = m.narrow_scope(SCOPE, {"project":"english-a", "sources":["event"], "since":140})
    assert SCOPE == before
    assert m.scope_ui(narrow) == {"sources":["event"], "since":140,"until":300,"projects":["english-a"]}
    assert set(refs(m.query(db, OWNER, narrow, {}))) == {"event:2", "event:7", "event:8"}
    for request in ({"since":139}, {"project":"english-b"}, {"sources":["task"]}):
        with pytest.raises(ValueError):
            m.query(db, OWNER, narrow, request)
    assert m.query(db, OWNER, narrow, {"from_ref":"l2:1"}) == []


def test_read_only_budget_exclusion_and_stable_version(db, monkeypatch):
    before = sha256(db.read_bytes()).hexdigest()
    original_connect = sqlite3.connect
    openings = []
    def checked(*args, **kwargs):
        assert args[0].endswith("?mode=ro") and kwargs["uri"] is True
        conn = original_connect(*args, **kwargs)
        openings.append(conn)
        with closing(original_connect(*args, **kwargs)) as probe:
            with pytest.raises(sqlite3.OperationalError):
                probe.execute("DELETE FROM tasks")
        return conn
    monkeypatch.setattr(m.sqlite3, "connect", checked)
    first = m.query(db, OWNER, SCOPE, {"project":"english-a"}, limit=3, max_chars=200)
    assert len(first) <= 3 and sum(len(x["quote"]) for x in first) <= 200
    assert "event:8" not in refs(first)  # oversized records omitted whole
    assert refs(m.query(db, OWNER, SCOPE, {"project":"english-a"}, limit=1, max_chars=200)) == ["task:1"]
    second = m.query(db, OWNER, SCOPE, {"project":"english-a"}, exclude_refs=refs(first), limit=5, max_chars=200)
    assert not set(refs(first)) & set(refs(second))
    stable = m.query(db, OWNER, SCOPE, {"refs":["task:1"]})[0]
    assert stable["version"] == m.query(db, OWNER, SCOPE, {"refs":["task:1"]})[0]["version"]
    assert sha256(db.read_bytes()).hexdigest() == before
    assert openings
    for conn in openings:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_legacy_scope_still_supported(db):
    scope = {"event_ids":[1,2,3,4],"task_ids":[1],"since":100,"until":300}
    assert m.is_legacy_scope(scope)
    assert m.scope_ui(scope) == {"sources":["event","task"],"since":100,"until":300,"projects":[]}
    assert set(refs(m.query(db, OWNER, scope, {}))) == {"event:1","event:2","task:1"}
    narrowed = m.narrow_scope(scope,{"sources":["event"],"since":140})
    assert refs(m.query(db, OWNER, narrowed, {})) == ["event:2"]
    with pytest.raises(ValueError):
        m.narrow_scope(scope,{"project":"english-a"})
