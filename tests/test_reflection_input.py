"""Reflection input checks use a synthetic, isolated source."""
import sqlite3
from contextlib import closing

import pytest

from thinker.reflection_input import configure, read


@pytest.fixture
def scope():
    return {"sources": ["event", "task"], "since": 10, "until": 20,
            "projects": {"p": ["event:1", "event:2", "event:3", "task:1"],
                         "other": ["event:4"]}}


@pytest.fixture
def spec():
    return {"scope_id": "main", "project": "p", "refs": ["event:3", "event:2", "event:1"]}


@pytest.fixture
def path(tmp_path):
    source = tmp_path / "events ?#.sqlite"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("CREATE TABLE event_stream(id INTEGER PRIMARY KEY, user_id, role, content, created_at)")
        db.executemany("INSERT INTO event_stream VALUES (?, ?, ?, ?, ?)", [
            (1, "alice", "assistant", "ok", 20),
            (2, "alice", "user", "password=x", 10),
            (3, "alice", "assistant", "回复", 10),
            (4, "alice", "user", "other", 15),
        ])
    return source


def test_off_and_frozen(scope, spec):
    assert configure({}, {}) == configure({"enabled": False}, {}) == {}
    raw = {"enabled": True, "batches": {"b": spec}}
    result = configure(raw, {"main": scope})
    assert result == {"b": spec}
    spec["refs"].clear()
    assert len(result["b"]["refs"]) == 3


@pytest.mark.parametrize("bad", [
    {"enabled": 1}, {"enabled": True}, {"enabled": True, "batches": {}},
    {"enabled": True, "batches": []}, {"unexpected": True}, None,
])
def test_bad_settings(bad):
    with pytest.raises(ValueError):
        configure(bad, {})


@pytest.mark.parametrize("change", [
    {"scope_id": "missing"}, {"project": "other"}, {"owner": "alice"},
    {"refs": []}, {"refs": ["event:1"] * 2}, {"refs": ["task:1"]},
    {"refs": ["event:01"]}, {"refs": ["event:4"]}, {"refs": [{}]},
])
def test_invalid_grants(scope, spec, change):
    with pytest.raises(ValueError):
        configure({"enabled": True, "batches": {"b": {**spec, **change}}}, {"main": scope})


def test_batch_boundaries(scope, spec):
    refs = [f"event:{i}" for i in range(1, 102)]
    scope["projects"]["p"] = refs
    batches = {f"b{i}": {**spec, "refs": [ref]} for i, ref in enumerate(refs)}
    raw = {"enabled": True, "batches": batches}
    with pytest.raises(ValueError):
        configure(raw, {"main": scope})
    batches.pop("b100")
    assert len(configure(raw, {"main": scope})) == 100
    for invalid in ({"../": spec}, {"a": spec, "b": {**spec, "refs": ["event:2"]}},
                    {"a": {**spec, "refs": refs[:21]}}):
        with pytest.raises(ValueError):
            configure({**raw, "batches": invalid}, {"main": scope})


def test_no_legacy_or_non_event_scope(scope, spec):
    for invalid in ({"event_ids": [1], "task_ids": [], "since": 10, "until": 20},
                    {**scope, "sources": ["task"], "projects": {"p": ["task:1"]}}):
        with pytest.raises(ValueError):
            configure({"enabled": True, "batches": {"b": spec}}, {"main": invalid})


def test_complete_sorted_redacted(path, scope, spec):
    assert read(path, "alice", scope, spec, {"max_items": 3, "max_chars": 23}) == [
        {"ref": "event:2", "role": "user", "text": "password=[REDACTED]", "created_at": 10.0},
        {"ref": "event:3", "role": "assistant", "text": "回复", "created_at": 10.0},
        {"ref": "event:1", "role": "assistant", "text": "ok", "created_at": 20.0},
    ]


@pytest.mark.parametrize("column,value", [
    ("user_id", "bob"), ("role", "system"), ("created_at", 21), ("created_at", 9),
    ("content", "a\x00b"), ("content", "x" * 2001), ("content", "   "),
    ("content", b"bytes"), ("content", None), ("id", 7),
])
def test_never_partial(path, scope, spec, column, value):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE event_stream SET {column}=? WHERE id=1", (value,))
    with pytest.raises(ValueError):
        read(path, "alice", scope, spec, {})


def test_budget_and_revocation(path, scope, spec):
    for budget in ({"max_items": 2}, {"max_chars": 22}):
        with pytest.raises(ValueError):
            read(path, "alice", scope, spec, budget)
    scope["projects"]["p"].remove("event:1")
    with pytest.raises(ValueError):
        read(path, "alice", scope, spec, {})


def test_read_only_missing_source(tmp_path, scope, spec):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(ValueError):
        read(path, "alice", scope, spec, {})
    assert not path.exists()
