"""R3-A00 auto reflection invariants on synthetic SQLite and stub models."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from storage import CyreneStorage, _source_sha256, resolve_reflection_raw_ids
from reflection_authority import ReflectionAuthority, ReflectionAuthorityError
from reflection_auto import (
    CATEGORIES, ReflectionAuto, ReflectionAutoError, SYSTEM_WAKE_MARKERS,
    _discover, _scope, diagnose, normalize_settings, status_for,
)

OWNER = "auto-owner"
OTHER = "other-owner"
SESSION = "synthetic-session"
SCOPE = {"sources": ["event"], "projects": {"daily": {"sessions": [SESSION]}}}


def make_settings(**overrides):
    base = {
        "enabled": True, "scope": SCOPE, "min_new_items": 1,
        "min_interval_seconds": 0.0, "idle_seconds": 0.0, "max_batch_items": 8,
        "max_concurrent": 1, "lease_seconds": 30.0, "poll_seconds": 60.0,
    }
    base.update(overrides)
    return base


def proposal(category="preference", suggestion="用户偏好蓝色", support=(("event:1", "蓝色"),),
             counter=(), risk="low", rationale="用户原话", outcome="proposed"):
    cite = lambda items: [{"ref": ref, "quote": quote} for ref, quote in items]
    items = [] if outcome != "proposed" else [{
        "category": category, "suggestion": suggestion, "rationale": rationale,
        "support": cite(support), "counter": cite(counter), "risk": risk,
    }]
    return {"outcome": outcome, "reason": "合成依据", "candidates": items}


def dynamic_payload(messages):
    rows = json.loads(messages[-1]["content"])["evidence"]
    first = rows[0]
    return proposal("preference", "候选：" + first["text"][:10],
                    [(first["ref"], first["text"][:2])], rationale="引用首批材料")


class Model:
    model = "stub"
    endpoint = "http://127.0.0.1:1/v1/chat/completions"

    def __init__(self, payload=dynamic_payload, hook=None):
        self.calls = 0
        self.messages = []
        self.payload = payload
        self.hook = hook

    async def complete(self, messages, tools=None, **kwargs):
        assert tools is None
        self.calls += 1
        self.messages.append(json.loads(json.dumps(messages)))
        if self.hook:
            self.hook()
        data = self.payload(messages) if callable(self.payload) else self.payload
        return {"content": json.dumps(data, ensure_ascii=False)}


def seed_db(path, *, turns=None, owner=OWNER, ttl_days=1.0):
    store = CyreneStorage(str(path))
    if turns is None:
        turns = [
            (100.0, owner, SESSION, "我喜欢蓝色", "好的，记住蓝色"),
            (200.0, owner, SESSION, "现在改用绿色吧", "好的，改用绿色"),
        ]
    for ts, uid, session, user, assistant in turns:
        with patch("storage.time.time", return_value=ts):
            store.append_chat_turn(uid, session, user, assistant, ttl_days=ttl_days)
    return store


def formal(path):
    with sqlite3.connect(path) as db:
        names = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {n: db.execute("SELECT * FROM " + n + " ORDER BY rowid").fetchall()
                for n in names
                if not n.startswith("reflection_") and n != "sqlite_sequence"}


def schema_snapshot(path):
    with sqlite3.connect(path) as db:
        master = db.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        names = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = {n: db.execute("SELECT * FROM " + n + " ORDER BY rowid").fetchall()
                for n in names}
        version = db.execute("PRAGMA user_version").fetchone()[0]
    return {"master": master, "rows": rows, "user_version": version}


def world(tmp_path, *, model=None, settings=None, now=1000.0, turns=None,
          owner=OWNER, ttl_days=1.0, mode="thinker_review", started=True):
    path = tmp_path / "cyrene_memory.db"
    seed_db(path, turns=turns, owner=owner, ttl_days=ttl_days)
    clock = [now]
    authority = ReflectionAuthority(str(path), clock=lambda: clock[0])
    if mode is not None:
        authority.initialize_mode(owner, mode)
    model = Model() if model is None else model
    auto = ReflectionAuto(str(path), owner, settings=settings or make_settings(),
                          authority=authority, model=model, clock=lambda: clock[0])
    if started:
        auto.start()
    return SimpleNamespace(path=path, clock=clock, authority=authority, model=model, auto=auto)


def run(auto, **kwargs):
    return asyncio.run(auto.run_round(**kwargs))


def insert_pair(path, raw_id, event_id, *, owner=OWNER, session=SESSION, role="user",
                content="合成的关联对话", created=300.0, expires=100000.0,
                kind="chat", source="live", raw_user=None, event_user=None,
                link_owner=None, is_reflected=0, raw_content=None, event_content=None,
                with_link=True):
    raw = {"id": raw_id, "user_id": raw_user or owner, "role": role,
           "content": raw_content if raw_content is not None else content,
           "created_at": created, "expires_at": expires}
    event = {"id": event_id, "session": session, "user_id": event_user or owner,
             "kind": kind, "role": role,
             "content": event_content if event_content is not None else content,
             "sha256": hashlib.sha256(
                 (event_content if event_content is not None else content).encode()).hexdigest(),
             "ref": None, "source": source, "created_at": created}
    with sqlite3.connect(path) as db:
        db.execute("INSERT OR REPLACE INTO raw_logs"
                   "(id,user_id,role,content,created_at,expires_at,is_reflected)"
                   " VALUES(?,?,?,?,?,?,?)",
                   (raw_id, raw["user_id"], role, raw["content"], created, expires, is_reflected))
        db.execute("INSERT OR REPLACE INTO event_stream"
                   "(id,session,user_id,kind,role,content,sha256,ref,source,created_at)"
                   " VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (event_id, session, event["user_id"], kind, role, event["content"],
                    event["sha256"], None, source, created))
        if with_link:
            db.execute("INSERT OR REPLACE INTO reflection_raw_event_links"
                       "(raw_id,event_id,owner,raw_sha256,event_sha256) VALUES(?,?,?,?,?)",
                       (raw_id, event_id, link_owner or owner,
                        _source_sha256(raw, raw=True), _source_sha256(event)))
        db.commit()


# ------------------------------------------------------------ configuration

def test_default_off_and_config_never_implies_running(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    seed_db(path)
    authority = ReflectionAuthority(str(path), clock=lambda: 1000.0)
    authority.initialize_mode(OWNER, "thinker_review")
    assert ReflectionAuto.from_settings(str(path), OWNER, {}) is None
    assert ReflectionAuto.from_settings(str(path), OWNER, {"enabled": False}) is None
    with pytest.raises(ValueError):
        normalize_settings({"enabled": True, "unexpected": 1})
    with pytest.raises(ValueError):
        normalize_settings({"enabled": True, "scope": {**SCOPE, "refs": ["event:1"]}})
    with pytest.raises(ValueError):
        normalize_settings({"enabled": True, "scope": {"sources": ["event"], "projects": {
            "daily": {"sessions": [SESSION], "refs": ["event:1"]}}}})
    with pytest.raises(ValueError):
        ReflectionAuto.from_settings(str(path), OWNER, {"enabled": True, "scope": SCOPE,
                                                        "min_new_items": 99})
    before = schema_snapshot(path)
    status = status_for(str(path), OWNER, {"enabled": False})
    assert status["status"] == "off" and status["formal_consumed"] is False
    assert schema_snapshot(path) == before, "status/off must not create auto tables"
    status = status_for(str(path), OWNER, make_settings(), model_configured=False)
    assert status["status"] == "missing_model"
    assert schema_snapshot(path) == before
    status = status_for(str(path), OWNER, make_settings(), model_configured=True)
    assert status["status"] == "enabled_not_started"
    assert schema_snapshot(path) == before
    with pytest.raises(ReflectionAutoError):
        ReflectionAuto(str(tmp_path / "missing.db"), OWNER, settings=make_settings(),
                       authority=authority, model=Model(), clock=lambda: 1000.0)
    # Explicit construction initializes additive tables but persists stopped.
    auto = ReflectionAuto(str(path), OWNER, settings=make_settings(), authority=authority,
                          model=Model(), clock=lambda: 1000.0)
    snapshot = schema_snapshot(path)
    assert auto.status()["status"] == "enabled_not_started"
    assert auto.status()["control_state"] == "stopped"
    assert auto.start() == "running"
    assert [b["state"] for b in auto.batches()] == []
    assert schema_snapshot(path)["rows"]["reflection_auto_candidates"] == []
    assert snapshot["rows"]["reflection_auto_control"][0][1] == "stopped"


# ------------------------------------------------------------- diagnostics

def test_readonly_diagnostics_refusals_leave_database_unchanged(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    seed_db(path)
    authority = ReflectionAuthority(str(path), clock=lambda: 1000.0)
    authority.initialize_mode(OWNER, "thinker_review")
    before = schema_snapshot(path)
    diag = diagnose(str(path), OWNER)
    assert diag["ok"] and not diag["refused"], diag
    assert diag["checks"]["old_batches"]["present"] is False
    assert "old_batches_table_absent" in diag["warnings"]
    assert schema_snapshot(path) == before

    def case(mutate):
        copy = tmp_path / ("case-" + mutate.__name__ + ".db")
        shutil.copyfile(path, copy)
        mutate(copy)
        snapshot = schema_snapshot(copy)
        result = diagnose(str(copy), OWNER)
        assert result["refused"] and not result["ok"]
        assert schema_snapshot(copy) == snapshot, "diagnostics modified the database"
        return result["refusal_codes"]

    def missing_links(db):
        with sqlite3.connect(db) as c:
            c.execute("DROP TABLE reflection_raw_event_links")

    def authority_version(db):
        with sqlite3.connect(db) as c:
            c.execute("UPDATE reflection_authority_meta SET schema_version=2")

    def missing_authority_table(db):
        with sqlite3.connect(db) as c:
            c.execute("DROP TABLE reflection_apply_receipts")

    def no_authority(db):
        with sqlite3.connect(db) as c:
            for t in ("reflection_authority_meta", "reflection_control", "reflection_work",
                      "reflection_source_items", "reflection_apply_receipts"):
                c.execute("DROP TABLE " + t)

    def uninitialized_owner(db):
        with sqlite3.connect(db) as c:
            c.execute("DELETE FROM reflection_control")

    def migration_error(db):
        with sqlite3.connect(db) as c:
            c.execute("UPDATE reflection_control SET migration_error='invalid_legacy_manifest'")

    def bad_old_manifest(db):
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE reflection_batches(id INTEGER PRIMARY KEY,user_id TEXT,"
                      "raw_ids TEXT,state TEXT)")
            c.execute("INSERT INTO reflection_batches(user_id,raw_ids,state) VALUES(?,?,?)",
                      (OWNER, "1,x", "pending"))

    def committed_unreflected(db):
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE reflection_batches(id INTEGER PRIMARY KEY,user_id TEXT,"
                      "raw_ids TEXT,state TEXT)")
            c.execute("INSERT INTO reflection_batches(user_id,raw_ids,state) VALUES(?,?,?)",
                      (OWNER, "1", "committed"))

    def missing_receipt(db):
        a = ReflectionAuthority(str(db), clock=lambda: 1000.0)
        snap = a.resolve_events(OWNER, [1])
        claim = a.claim(OWNER, "thinker_review", 1, "diag-1", snap["raw_ids"],
                        event_ids=[1], ttl=60)
        claim = a.mark_dispatched(claim)
        a.finish_review(claim, result_digest="d", status="no_change")
        with sqlite3.connect(db) as c:
            c.execute("DELETE FROM reflection_apply_receipts")

    def orphan_receipt(db):
        with sqlite3.connect(db) as c:
            c.execute("INSERT INTO reflection_apply_receipts VALUES(?,?,?,?,?)",
                      (OWNER, "ghost", "d", "no_change", "{}"))

    def partial_auto(db):
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE reflection_auto_meta(schema_version INTEGER NOT NULL,"
                      "database_id TEXT NOT NULL UNIQUE,authority_database_id TEXT,"
                      "singleton INTEGER PRIMARY KEY CHECK(singleton=1))")

    def auto_consumed(db):
        auto = ReflectionAuto(str(db), OWNER, settings=make_settings(), authority=None,
                              model=Model(), clock=lambda: 1000.0)
        with sqlite3.connect(db) as c:
            c.execute("PRAGMA ignore_check_constraints=ON")
            c.execute("INSERT INTO reflection_auto_candidates(candidate_id,owner,batch_id,"
                      "request_id,category,suggestion,rationale,evidence_refs,evidence_quotes,"
                      "counter_refs,time_start,time_end,risk,review_status,flags,generation_batch,"
                      "created_at,updated_at,formal_consumed) VALUES('c1',?,'b','r','fact','s',"
                      "'r','[]','{}','[]',NULL,NULL,'low','pending','[]',1,1,1,1)", (OWNER,))

    assert "missing_raw_event_links" in case(missing_links)
    assert "authority_schema_mismatch" in case(authority_version)
    assert "authority_schema_mismatch" in case(missing_authority_table)
    assert "authority_missing" in case(no_authority)
    assert "owner_uninitialized" in case(uninitialized_owner)
    assert "legacy_history_unknown" in case(migration_error)
    assert "old_batch_manifest_invalid" in case(bad_old_manifest)
    assert "old_batch_receipts_unverified" in case(committed_unreflected)
    assert "authority_receipt_missing" in case(missing_receipt)
    assert "authority_receipt_orphaned" in case(orphan_receipt)
    assert "auto_schema_mismatch" in case(partial_auto)
    assert "formal_consumption_invariant" in case(auto_consumed)
    assert diagnose(str(tmp_path / "absent.db"), OWNER)["refusal_codes"] == ["missing_database"]
    assert not (tmp_path / "absent.db").exists()


# --------------------------------------------------------------- discovery

def test_discovery_uses_only_explicit_valid_links(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    seed_db(path)  # raw/event ids 1..4, created 100 and 200
    authority = ReflectionAuthority(str(path), clock=lambda: 1000.0)
    authority.initialize_mode(OWNER, "thinker_review")
    now = 1000.0
    # Duplicate text with distinct explicit links: both are real material.
    insert_pair(path, 10, 110, content="重复内容")
    insert_pair(path, 11, 111, content="重复内容")
    insert_pair(path, 12, 112, with_link=False)
    insert_pair(path, 13, 113, raw_user=OTHER, content="owner-a")
    insert_pair(path, 14, 114, event_user=OTHER, content="owner-b")
    insert_pair(path, 15, 115, link_owner=OTHER, content="owner-c")
    insert_pair(path, 16, 116, content="原始内容")
    with sqlite3.connect(path) as c:
        c.execute("UPDATE event_stream SET content='被篡改' WHERE id=116")
    insert_pair(path, 17, 117, kind="wake")
    insert_pair(path, 18, 118, source="cron")
    insert_pair(path, 19, 119, role="system")
    insert_pair(path, 20, 120, content=SYSTEM_WAKE_MARKERS[0] + " 合成唤醒内容")
    insert_pair(path, 21, 121, expires=now)             # boundary: expired
    insert_pair(path, 22, 122, expires=now + 0.001)     # boundary: still valid
    insert_pair(path, 23, 123, content="占用中")
    insert_pair(path, 24, 124, content="历史挂起")
    insert_pair(path, 25, 125, content="历史未知")
    insert_pair(path, 26, 126, content="已复核")
    insert_pair(path, 27, 127, content="已消费", is_reflected=1)
    insert_pair(path, 28, 128, content="超" * 2001)
    insert_pair(path, 29, 129, session="other-session", content="范围外")
    insert_pair(path, 31, 131, content="旧批次材料")
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE reflection_batches(id INTEGER PRIMARY KEY,user_id TEXT,"
                  "raw_ids TEXT,state TEXT)")
        c.execute("INSERT INTO reflection_batches(user_id,raw_ids,state) VALUES(?,?,?)",
                  (OWNER, "31", "pending"))
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        c.execute("INSERT INTO reflection_source_items(raw_id,owner,request_id,state) VALUES(23,?,?, 'reserved')", (OWNER, "x"))
        c.execute("INSERT INTO reflection_source_items(raw_id,owner,request_id,state) VALUES(24,?,NULL,'hold')", (OWNER,))
        c.execute("INSERT INTO reflection_source_items(raw_id,owner,request_id,state) VALUES(25,?,NULL,'legacy_unknown')", (OWNER,))
        c.execute("INSERT INTO reflection_source_items(raw_id,owner,request_id,state) VALUES(26,?,NULL,'reviewed')", (OWNER,))
        c.commit()
    insert_pair(path, 32, 132, with_link=False)
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO reflection_raw_event_links(raw_id,event_id,owner,raw_sha256,"
                  "event_sha256) VALUES(32,132,?,'a','b')", (OWNER,))
        c.execute("INSERT INTO reflection_raw_event_links(raw_id,event_id,owner,raw_sha256,"
                  "event_sha256) VALUES(900,901,?,'a','b')", (OWNER,))
        c.commit()

    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        found = _discover(c, OWNER, _scope(SCOPE), now=now)
    eligible = sorted(item["event_id"] for item in found["eligible"])
    assert eligible == [1, 2, 3, 4, 110, 111, 122], eligible
    assert [item for item in found["eligible"] if item["text"] == "重复内容"]
    assert len([item for item in found["eligible"] if item["text"] == "重复内容"]) == 2
    ex = found["exclusions"]
    for code in ("unlinked_raw", "wrong_owner", "tampered_source", "wrong_permission",
                 "system_wake", "expired", "in_flight", "unresolved_hold",
                 "unresolved_legacy", "already_reviewed", "consumed",
                 "unsupported_content", "out_of_scope", "old_batch", "missing_source"):
        assert ex.get(code, 0) >= 1, (code, ex)

    # Window boundaries: since inclusive, until exclusive.
    window = {"sources": ["event"], "projects": {
        "daily": {"sessions": [SESSION], "since": 100.0, "until": 200.0}}}
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        found = _discover(c, OWNER, _scope(window), now=now)
    assert sorted(item["event_id"] for item in found["eligible"]) == [1, 2]


def test_old_batch_malformed_refuses_round_without_model_call(tmp_path):
    w = world(tmp_path)
    with sqlite3.connect(w.path) as c:
        c.execute("CREATE TABLE reflection_batches(id INTEGER PRIMARY KEY,user_id TEXT,"
                  "raw_ids TEXT,state TEXT)")
        c.execute("INSERT INTO reflection_batches(user_id,raw_ids,state) VALUES(?,?,?)",
                  (OWNER, "1,x", "pending"))
    result = run(w.auto)
    assert result["outcome"] == "refused" and result["reason"] == "incompatible_ledger"
    assert "old_batch_manifest_invalid" in result["detail"]["refusal_codes"]
    assert w.model.calls == 0


# ------------------------------------------------------------------ rounds

def test_round_persists_candidate_zero_calls_after_restart_and_no_formal_write(tmp_path):
    w = world(tmp_path)
    before = formal(w.path)
    result = run(w.auto)
    assert result["outcome"] == "candidate_stored", result
    assert result["model_calls"] == 1 and result["candidates_stored"] == 1
    assert result["receipt_state"] == "reviewed"
    assert w.model.calls == 1
    evidence_sent = json.loads(w.model.messages[0][-1]["content"])["evidence"]
    assert [e["ref"] for e in evidence_sent] == ["event:1", "event:2", "event:3", "event:4"]
    assert evidence_sent[0]["text"] == "我喜欢蓝色"
    assert formal(w.path) == before, "candidate flow must not modify formal memory or raw rows"
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("reviewed",)]
        assert c.execute("SELECT DISTINCT state FROM reflection_source_items").fetchall() == [("reviewed",)]
        assert c.execute("SELECT disposition FROM reflection_apply_receipts").fetchall() == [("proposed",)]
        assert c.execute("SELECT DISTINCT is_reflected FROM raw_logs").fetchall() == [(0,)]
    items = w.auto.list_candidates()
    assert len(items) == 1
    item = items[0]
    assert item["type"] == item["category"] == "preference"
    assert item["evidence_refs"] == ["event:1"]
    assert item["time_range"] == {"start": 100.0, "end": 100.0}
    assert item["risk"] == "low" and item["review_status"] == "pending"
    assert item["generation_batch"] == 1 and item["formal_consumed"] is False
    assert item["rationale"] and item["suggestion"]

    second = run(w.auto)
    assert second["outcome"] == "no_valid_material" and second["model_calls"] == 0
    assert second["exclusions"].get("already_reviewed") == 4
    assert w.model.calls == 1

    # Restart: new authority + new worker on the same database.
    restarted_authority = ReflectionAuthority(str(w.path), clock=lambda: w.clock[0])
    restarted = ReflectionAuto(str(w.path), OWNER, settings=make_settings(),
                               authority=restarted_authority, model=w.model,
                               clock=lambda: w.clock[0])
    third = run(restarted)
    assert third["outcome"] == "no_valid_material" and w.model.calls == 1
    manual = run(restarted, manual=True)
    assert manual["model_calls"] == 0 and w.model.calls == 1
    assert restarted.status()["status"] == "no_valid_material"

    # New synthetic material produces the next generation only.
    with patch("storage.time.time", return_value=300.0):
        CyreneStorage(str(w.path)).append_chat_turn(OWNER, SESSION, "新的合成请求", "")
    before_second = formal(w.path)
    fourth = run(restarted)
    assert fourth["outcome"] == "candidate_stored" and fourth["model_calls"] == 1
    assert w.model.calls == 2
    items = restarted.list_candidates()
    assert len(items) == 2
    newest = [i for i in items if i["generation_batch"] == 2][0]
    assert newest["evidence_refs"] == ["event:5"]
    assert formal(w.path) == before_second


@pytest.mark.parametrize("category,refs,floor", [
    ("preference", 1, "low"), ("fact", 1, "low"),
    ("duplicate_or_contradiction", 2, "medium"), ("stale_info", 2, "medium"),
    ("unfinished_item", 1, "low"), ("relationship_change", 2, "high"),
    ("stage_experience", 1, "low"), ("self_behavior", 1, "medium"),
    ("answer_quality", 1, "medium"),
])
def test_nine_categories_and_risk_floor(tmp_path, category, refs, floor):
    assert category in CATEGORIES
    def payload(messages):
        rows = json.loads(messages[-1]["content"])["evidence"]
        support = [(row["ref"], row["text"][:2]) for row in rows[:refs]]
        return proposal(category, "候选建议 " + category, support, rationale="合成理由", risk="low")
    w = world(tmp_path, model=Model(payload=payload))
    result = run(w.auto)
    assert result["outcome"] == "candidate_stored", result
    item = w.auto.list_candidates()[0]
    assert item["category"] == category
    assert item["risk"] == floor
    assert len(item["evidence_refs"]) == refs
    assert item["time_range"]["start"] <= item["time_range"]["end"]
    assert item["review_status"] == "pending"


def test_model_cannot_lower_high_risk_topics_and_counter_sets_hold(tmp_path):
    def payload(messages):
        rows = json.loads(messages[-1]["content"])["evidence"]
        return proposal("preference", "建议修改用户的人格设定", [("event:1", "蓝色")],
                        counter=[("event:2", "记住")], risk="low", rationale="绕过审核")
    w = world(tmp_path, model=Model(payload=payload))
    result = run(w.auto)
    assert result["outcome"] == "candidate_stored"
    item = w.auto.list_candidates()[0]
    assert item["risk"] == "high"
    assert item["review_status"] == "hold"
    assert any(flag["code"] == "explicit_counter" for flag in item["flags"])


def test_bad_citations_insufficient_multi_evidence_and_no_change(tmp_path):
    bad = [
        proposal("preference", "错误引文", [("event:1", "不在原文里的片段")]),
        proposal("preference", "错误编号", [("event:999", "蓝色")]),
        proposal("preference", "额外字段", [("event:1", "蓝色")]),
        {"outcome": "proposed", "reason": "空候选", "candidates": []},
        {"outcome": "proposed", "reason": "缺字段", "candidates": []},
    ]
    bad[2]["candidates"][0]["approved"] = True
    bad[4] = {"outcome": "proposed", "reason": "缺字段"}
    for index, payload in enumerate(bad):
        case = tmp_path / ("bad%d" % index)
        case.mkdir()
        w = world(case, model=Model(payload=payload))
        result = run(w.auto)
        assert result["outcome"] == "insufficient", (index, result)
        assert result["model_calls"] == 1 and w.auto.list_candidates() == []
        with sqlite3.connect(w.path) as c:
            assert c.execute("SELECT state FROM reflection_work").fetchall() == [("hold",)]
            assert c.execute("SELECT DISTINCT state FROM reflection_source_items").fetchall() == [("hold",)]
        again = run(w.auto)
        assert again["model_calls"] == 0 and w.model.calls == 1

    case = tmp_path / "multi"
    case.mkdir()
    w = world(case, model=Model(payload=proposal(
        "duplicate_or_contradiction", "仅一条证据", [("event:1", "蓝色")])))
    assert run(w.auto)["outcome"] == "insufficient"
    assert w.auto.list_candidates() == []

    case = tmp_path / "nochange"
    case.mkdir()
    w = world(case, model=Model(payload=proposal(outcome="no_change")))
    result = run(w.auto)
    assert result["outcome"] == "no_change" and result["model_calls"] == 1
    assert w.auto.list_candidates() == []
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("reviewed",)]
    assert run(w.auto)["model_calls"] == 0

    case = tmp_path / "unknown"
    case.mkdir()
    w = world(case, model=Model(payload=proposal(outcome="unknown")))
    result = run(w.auto)
    assert result["outcome"] == "insufficient"
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("hold",)]
    assert run(w.auto)["model_calls"] == 0


def test_human_review_is_metadata_only_and_candidates_not_regenerated(tmp_path):
    w = world(tmp_path)
    before = formal(w.path)
    run(w.auto)
    cid = w.auto.list_candidates()[0]["candidate_id"]
    rejected = w.auto.review_candidate(cid, "reject", reviewer="synthetic-reviewer",
                                       note="合成拒绝")
    assert rejected == {"candidate_id": cid, "review_status": "rejected",
                        "formal_consumed": False, "changed": True}
    again = w.auto.review_candidate(cid, "reject", reviewer="synthetic-reviewer")
    assert again["changed"] is False
    with pytest.raises(ReflectionAutoError, match="candidate_closed"):
        w.auto.review_candidate(cid, "accept", reviewer="synthetic-reviewer")
    assert formal(w.path) == before
    history = w.auto.review_history(candidate_id=cid)
    assert [h["action"] for h in history] == ["reject", "created"]
    assert history[0]["from_status"] == "pending" and history[0]["to_status"] == "rejected"
    assert w.auto.list_candidates(review_status="rejected")[0]["formal_consumed"] is False
    # Rejection never frees the raw material for regeneration.
    result = run(w.auto, manual=True)
    assert result["model_calls"] == 0 and w.model.calls == 1
    assert len(w.auto.list_candidates()) == 1


# ------------------------------------------------------------- concurrency

def test_dual_worker_race_calls_model_once(tmp_path):
    w = world(tmp_path)
    second_authority = ReflectionAuthority(str(w.path), clock=lambda: w.clock[0])
    second_model = Model()
    second = ReflectionAuto(str(w.path), OWNER, settings=make_settings(),
                            authority=second_authority, model=second_model,
                            clock=lambda: w.clock[0])
    async def race():
        return await asyncio.gather(w.auto.run_round(), second.run_round())
    first, other = asyncio.run(race())
    total = w.model.calls + second_model.calls
    assert total == 1, (first, other)
    assert sorted([first["outcome"], other["outcome"]])[0] in (
        "candidate_stored", "skipped", "no_valid_material"), (first, other)
    assert "candidate_stored" in (first["outcome"], other["outcome"])
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT COUNT(*) FROM reflection_auto_batches").fetchone()[0] == 1
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("reviewed",)]
        assert c.execute("SELECT COUNT(*) FROM reflection_apply_receipts").fetchone()[0] == 1
    assert len(w.auto.list_candidates()) == 1


def test_manual_batch_competition_and_partial_overlap(tmp_path):
    # Manual batch owns events 1 and 2; auto may only discover the rest.
    w = world(tmp_path)
    snap = w.authority.resolve_events(OWNER, [1, 2])
    claim = w.authority.claim(OWNER, "thinker_review", 1, "manual-1", snap["raw_ids"],
                              event_ids=[1, 2], expected_manifest=snap["manifest"])
    w.authority.mark_dispatched(claim)
    result = run(w.auto)
    assert result["outcome"] == "candidate_stored"
    sent = json.loads(w.model.messages[0][-1]["content"])["evidence"]
    assert [row["ref"] for row in sent] == ["event:3", "event:4"]
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT raw_ids FROM reflection_auto_batches").fetchone()[0] == "[3,4]"
        assert c.execute("SELECT state FROM reflection_work WHERE request_id='manual-1'"
                         ).fetchone()[0] == "dispatched"
    conn = sqlite3.connect(w.path)
    conn.row_factory = sqlite3.Row
    assert resolve_reflection_raw_ids(conn, OWNER, [1, 2]) == [1, 2]
    conn.close()
    # The same material cannot be claimed a second time while in flight.
    other_authority = ReflectionAuthority(str(w.path), clock=lambda: w.clock[0])
    with pytest.raises(ReflectionAuthorityError):
        other_authority.claim(OWNER, "thinker_review", 1, "manual-again", snap["raw_ids"],
                              event_ids=[1, 2], expected_manifest=snap["manifest"])
    # Partial overlap in a fresh DB: manual reserves raw 3; auto takes 1,2,4.
    case = tmp_path / "partial"
    case.mkdir()
    w2 = world(case)
    snap2 = w2.authority.resolve_events(OWNER, [3])
    claim2 = w2.authority.claim(OWNER, "thinker_review", 1, "manual-3", snap2["raw_ids"],
                                event_ids=[3], expected_manifest=snap2["manifest"])
    result2 = run(w2.auto)
    assert result2["outcome"] == "candidate_stored"
    sent2 = json.loads(w2.model.messages[0][-1]["content"])["evidence"]
    assert [row["ref"] for row in sent2] == ["event:1", "event:2", "event:4"]
    with sqlite3.connect(w2.path) as c:
        assert c.execute("SELECT raw_ids FROM reflection_auto_batches").fetchone()[0] == "[1,2,4]"
        assert c.execute("SELECT state FROM reflection_work WHERE request_id='manual-3'"
                         ).fetchone()[0] == "reserved"
    # Lost overlap at claim time is skipped without any model call.
    case = tmp_path / "lost"
    case.mkdir()
    w3 = world(case)
    raced = Model()
    raced_auto = ReflectionAuto(str(w3.path), OWNER, settings=make_settings(),
                               authority=w3.authority, model=raced, clock=lambda: w3.clock[0])
    original_claim = w3.authority.claim
    def raced_claim(*args, **kwargs):
        original_claim(OWNER, "thinker_review", 1, "manual-race",
                       [1, 2, 3, 4], event_ids=[1, 2, 3, 4], ttl=60)
        return original_claim(*args, **kwargs)
    w3.authority.claim = raced_claim
    result3 = run(raced_auto)
    assert result3["outcome"] == "skipped" and raced.calls == 0, result3
    assert raced.messages == []


def test_cross_owner_isolation_with_same_numeric_ids(tmp_path):
    path = tmp_path / "cyrene_memory.db"
    seed_db(path, turns=[
        (100.0, OWNER, SESSION, "甲主人的蓝色", "甲的回复"),
        (110.0, OTHER, "other-session", "乙主人的绿色", "乙的回复"),
    ])
    clock = [1000.0]
    authority = ReflectionAuthority(str(path), clock=lambda: clock[0])
    authority.initialize_mode(OWNER, "thinker_review")
    authority.initialize_mode(OTHER, "thinker_review")
    # Owner A: raw 1/2 events 1/2. Owner B: raw 3/4 events 3/4.
    # Forge a link claiming owner A owns event id 1 but raw id 3 (owner B's row).
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        raw_b = c.execute("SELECT * FROM raw_logs WHERE id=3").fetchone()
        event_a = c.execute("SELECT * FROM event_stream WHERE id=1").fetchone()
        raw_a = c.execute("SELECT * FROM raw_logs WHERE id=1").fetchone()
        event_b = c.execute("SELECT * FROM event_stream WHERE id=3").fetchone()
    # Cross-owner same numeric IDs across namespaces are pinned separately.
    assert (raw_a["user_id"], event_a["user_id"]) == (OWNER, OWNER)
    assert (raw_b["user_id"], event_b["user_id"]) == (OTHER, OTHER)
    # A raw id of B linked under A's event must not be accepted for A.
    insert_pair(path, 9, 91, owner=OWNER, session=SESSION, content="错配原料",
                raw_user=OTHER, event_user=OWNER, created=300.0)
    model_a, model_b = Model(), Model()
    auto_a = ReflectionAuto(str(path), OWNER, settings=make_settings(scope={
        "sources": ["event"], "projects": {"daily": {"sessions": [SESSION]}}}),
        authority=authority, model=model_a, clock=lambda: clock[0])
    auto_b = ReflectionAuto(str(path), OTHER, settings=make_settings(scope={
        "sources": ["event"], "projects": {"daily": {"sessions": ["other-session"]}}}),
        authority=authority, model=model_b, clock=lambda: clock[0])
    auto_a.start()
    auto_b.start()
    ra = run(auto_a)
    rb = run(auto_b)
    assert ra["outcome"] == "candidate_stored" and rb["outcome"] == "candidate_stored"
    sent_a = json.dumps(model_a.messages, ensure_ascii=False)
    sent_b = json.dumps(model_b.messages, ensure_ascii=False)
    assert "甲主人的蓝色" in sent_a and "乙主人" not in sent_a and "错配原料" not in sent_a
    assert "乙主人的绿色" in sent_b and "甲主人" not in sent_b
    assert auto_a.list_candidates()[0]["evidence_refs"][0].startswith("event:")
    assert auto_b.list_candidates()[0]["evidence_refs"][0].startswith("event:")
    assert len(auto_a.list_candidates()) == 1 and len(auto_b.list_candidates()) == 1


# ----------------------------------------------------- expiry / tampering

def test_expiry_boundary_is_strictly_expires_after_now(tmp_path):
    def build(sub, now):
        path = tmp_path / sub / "cyrene_memory.db"
        path.parent.mkdir()
        seed_db(path, turns=[(100.0, OWNER, SESSION, "边界材料", "回复")], ttl_days=0.001)
        with sqlite3.connect(path) as c:
            expiry, created = c.execute(
                "SELECT expires_at, created_at FROM raw_logs WHERE id=1").fetchone()
        clock = [now(expiry)]
        authority = ReflectionAuthority(str(path), clock=lambda: clock[0])
        authority.initialize_mode(OWNER, "thinker_review")
        model = Model()
        auto = ReflectionAuto(str(path), OWNER, settings=make_settings(),
                              authority=authority, model=model, clock=lambda: clock[0])
        auto.start()
        return auto, model
    expired, model1 = build("expired", lambda expiry: expiry)
    r1 = run(expired)
    assert r1["outcome"] == "no_valid_material"
    assert r1["exclusions"].get("expired") == 2 and model1.calls == 0
    valid, model2 = build("valid", lambda expiry: expiry - 0.001)
    r2 = run(valid)
    assert r2["outcome"] == "candidate_stored" and model2.calls == 1


def test_source_replacement_during_call_holds_without_candidate(tmp_path):
    w = world(tmp_path)
    def tamper():
        with sqlite3.connect(w.path) as c:
            c.execute("UPDATE event_stream SET content='被替换的内容' WHERE id=1")
    w.model.hook = tamper
    result = run(w.auto)
    assert result["outcome"] == "failed" and result["reason"] == "receipt_input_changed"
    assert w.auto.list_candidates() == []
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("hold",)]
        assert c.execute("SELECT DISTINCT state FROM reflection_source_items").fetchall() == [("hold",)]
        assert c.execute("SELECT COUNT(*) FROM reflection_apply_receipts").fetchone()[0] == 0
    assert run(w.auto)["model_calls"] == 0 and w.model.calls == 1


def test_mode_and_epoch_changes_block_dispatch_and_receipt(tmp_path):
    # Mode changed before a round: refuse without touching the model.
    w = world(tmp_path)
    assert w.authority.switch_mode(OWNER, "legacy", 1) == 2
    refused = run(w.auto)
    assert refused["outcome"] == "refused" and refused["reason"] == "missing_authority"
    assert w.model.calls == 0
    assert w.auto.list_candidates() == []
    assert run(w.auto, manual=True)["model_calls"] == 0
    assert w.model.calls == 0
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT COUNT(*) FROM reflection_auto_batches").fetchone()[0] == 0
    # Switch back to thinker_review: new epoch works on the still-unused material.
    assert w.authority.switch_mode(OWNER, "thinker_review", 2) == 3
    ok = run(w.auto)
    assert ok["outcome"] == "candidate_stored", ok
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT epoch FROM reflection_work").fetchone()[0] == 3

    # Mode changed during the model call: result is discarded and held.
    case = tmp_path / "inflight"
    case.mkdir()
    w2 = world(case)
    w2.model.hook = lambda: w2.authority.switch_mode(OWNER, "legacy", 1)
    result = run(w2.auto)
    assert result["outcome"] == "failed" and result["reason"] == "control_changed_at_receipt"
    assert w2.auto.list_candidates() == []
    with sqlite3.connect(w2.path) as c:
        assert c.execute("SELECT state, mode, epoch FROM reflection_work").fetchall() == [("hold", "thinker_review", 1)]
        assert c.execute("SELECT state FROM reflection_auto_batches").fetchall() == [("unknown",)]
        assert c.execute("SELECT mode, epoch FROM reflection_control").fetchall() == [("legacy", 2)]
    assert run(w2.auto, manual=True)["model_calls"] == 0 and w2.model.calls == 1


# ---------------------------------------------------------- pause / stop

def test_pause_resume_emergency_stop_and_restart(tmp_path):
    w = world(tmp_path, started=False)
    assert w.auto.status()["status"] == "enabled_not_started"
    assert w.auto.start() == "running"
    assert w.auto.pause("synthetic pause") == "paused"
    refused = run(w.auto)
    assert refused["outcome"] == "refused" and refused["reason"] == "control_paused"
    assert w.model.calls == 0
    assert w.auto.status()["status"] == "waiting"
    assert w.auto.status()["next_condition"] == {"type": "resume"}
    # Restart keeps the persisted pause.
    reopened = ReflectionAuto(str(w.path), OWNER, settings=make_settings(),
                              authority=w.authority, model=w.model, clock=lambda: w.clock[0])
    assert reopened.status()["control_state"] == "paused"
    assert reopened.start() == "paused"
    assert run(reopened)["model_calls"] == 0
    assert reopened.resume() == "running"
    assert reopened.emergency_stop("synthetic stop") == "stopped"
    stopped = run(reopened)
    assert stopped["refused"] if "refused" in stopped else stopped["reason"] == "control_stopped"
    assert reopened.status()["control_state"] == "stopped"
    assert w.model.calls == 0
    assert reopened.start() == "running"

    # Pause while a model call is in flight: result discarded, source held.
    case = tmp_path / "inflight"
    case.mkdir()
    w2 = world(case)
    w2.auto.start()
    w2.model.hook = lambda: w2.auto.pause("during call")
    result = run(w2.auto)
    assert result["outcome"] == "failed" and result["reason"] == "control_changed_at_receipt"
    assert w2.auto.list_candidates() == []
    with sqlite3.connect(w2.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("hold",)]
        assert c.execute("SELECT state FROM reflection_auto_batches").fetchall() == [("unknown",)]
    assert w2.auto.resume() == "running"
    after = run(w2.auto)
    assert after["outcome"] == "no_valid_material" and after["model_calls"] == 0
    assert w2.model.calls == 1


def test_crash_during_model_call_unknown_never_redispatch_and_late_result(tmp_path):
    w = world(tmp_path)
    w.auto.start()
    def crash():
        raise SystemExit("synthetic worker crash")
    w.model.hook = crash
    with pytest.raises(SystemExit):
        asyncio.run(w.auto.run_round())
    assert w.model.calls == 1
    with sqlite3.connect(w.path) as c:
        c.row_factory = sqlite3.Row
        assert c.execute("SELECT state FROM reflection_auto_batches").fetchone()[0] == "dispatched"
        work = c.execute("SELECT * FROM reflection_work").fetchone()
        assert work["state"] == "dispatched"
        late_claim = {"owner": OWNER, "request_id": work["request_id"], "token": work["token"],
                      "mode": work["mode"], "epoch": work["epoch"],
                      "raw_ids": json.loads(work["raw_ids"]),
                      "event_ids": json.loads(work["event_ids"]),
                      "manifest": json.loads(work["manifest"])}
    # Restart after lease expiry: recovery marks unknown/hold, no new model call.
    w.clock[0] += 31
    new_authority = ReflectionAuthority(str(w.path), clock=lambda: w.clock[0])
    new_model = Model()
    restarted = ReflectionAuto(str(w.path), OWNER, settings=make_settings(),
                               authority=new_authority, model=new_model,
                               clock=lambda: w.clock[0])
    result = run(restarted)
    assert result["outcome"] == "no_valid_material" and result["model_calls"] == 0
    assert new_model.calls == 0 and w.model.calls == 1
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state, reason FROM reflection_auto_batches").fetchall() == [
            ("held", "dispatch_unknown")]
        assert c.execute("SELECT state, hold_reason FROM reflection_work").fetchall() == [
            ("hold", "dispatch_unknown")]
        assert c.execute("SELECT DISTINCT state FROM reflection_source_items").fetchall() == [("hold",)]
        assert c.execute("SELECT COUNT(*) FROM reflection_apply_receipts").fetchone()[0] == 0
    # A late result from the lost worker cannot take effect.
    with pytest.raises(ReflectionAuthorityError):
        w.authority.finish_review(late_claim, result_digest="late-result", status="proposed")
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state FROM reflection_work").fetchall() == [("hold",)]
        assert c.execute("SELECT COUNT(*) FROM reflection_auto_candidates").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM reflection_apply_receipts").fetchone()[0] == 0
    assert restarted.list_candidates() == []


def test_cancel_during_model_call_holds_without_redispatch(tmp_path):
    w = world(tmp_path)
    w.auto.start()
    def cancel():
        raise asyncio.CancelledError()
    w.model.hook = cancel
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(w.auto.run_round())
    with sqlite3.connect(w.path) as c:
        assert c.execute("SELECT state, reason FROM reflection_auto_batches").fetchall() == [
            ("unknown", "cancelled_inflight")]
        assert c.execute("SELECT state, hold_reason FROM reflection_work").fetchall() == [
            ("hold", "cancelled_inflight")]
        assert c.execute("SELECT COUNT(*) FROM reflection_auto_candidates").fetchone()[0] == 0
    assert run(w.auto)["model_calls"] == 0 and w.model.calls == 1


# -------------------------------------------------------- gating / status

def test_threshold_interval_idle_batch_limit_and_no_self_wake(tmp_path):
    # New-item threshold with single-event turns (empty assistant text).
    case = tmp_path / "threshold"
    case.mkdir()
    w = world(case, settings=make_settings(min_new_items=2),
              turns=[(100.0, OWNER, SESSION, "第一条", "")])
    first = run(w.auto)
    assert first["outcome"] == "no_valid_material" and first["model_calls"] == 0
    assert first["next_condition"] == {"type": "new_items", "needed": 2, "have": 1}
    with patch("storage.time.time", return_value=200.0):
        CyreneStorage(str(w.path)).append_chat_turn(OWNER, SESSION, "第二条", "")
    second = run(w.auto)
    assert second["outcome"] == "candidate_stored" and w.model.calls == 1

    # Minimum interval gate; manual trigger bypasses it but still re-checks.
    case = tmp_path / "interval"
    case.mkdir()
    w = world(case, settings=make_settings(min_interval_seconds=100.0))
    w.auto.start()
    assert run(w.auto)["model_calls"] == 1
    with patch("storage.time.time", return_value=300.0):
        CyreneStorage(str(w.path)).append_chat_turn(OWNER, SESSION, "新增材料", "")
    w.clock[0] = 1005.0
    gated = run(w.auto)
    assert gated["outcome"] == "skipped" and gated["reason"] == "min_interval"
    assert gated["model_calls"] == 0
    assert w.auto.status()["next_condition"] == {"type": "interval", "ready_at": 1100.0}
    forced = run(w.auto, manual=True)
    assert forced["outcome"] == "candidate_stored" and forced["model_calls"] == 1
    assert w.model.calls == 2

    # Idle window gate.
    case = tmp_path / "idle"
    case.mkdir()
    w = world(case, now=200.0, settings=make_settings(idle_seconds=50.0))
    idle = run(w.auto)
    assert idle["outcome"] == "skipped" and idle["reason"] == "idle_window"
    assert idle["model_calls"] == 0
    w.clock[0] = 251.0
    ready = run(w.auto)
    assert ready["outcome"] == "candidate_stored" and w.model.calls == 1

    # Batch limit splits material into bounded batches and never re-calls.
    case = tmp_path / "limit"
    case.mkdir()
    w = world(case, settings=make_settings(max_batch_items=2))
    assert run(w.auto)["model_calls"] == 1
    assert run(w.auto)["model_calls"] == 1
    assert run(w.auto)["model_calls"] == 0
    assert w.model.calls == 2
    batches = sorted(w.auto.batches(), key=lambda b: b["generation"])
    assert [json.loads(r[0]) for r in sqlite3.connect(w.path).execute(
        "SELECT event_ids FROM reflection_auto_batches ORDER BY generation")] == [[1, 2], [3, 4]]
    # No self-wake: further scheduled rounds create nothing.
    with sqlite3.connect(w.path) as c:
        before = (c.execute("SELECT COUNT(*) FROM raw_logs").fetchone()[0],
                  c.execute("SELECT COUNT(*) FROM event_stream").fetchone()[0],
                  c.execute("SELECT COUNT(*) FROM reflection_auto_candidates").fetchone()[0])
    for _ in range(4):
        assert run(w.auto)["model_calls"] == 0
    assert w.model.calls == 2
    with sqlite3.connect(w.path) as c:
        after = (c.execute("SELECT COUNT(*) FROM raw_logs").fetchone()[0],
                 c.execute("SELECT COUNT(*) FROM event_stream").fetchone()[0],
                 c.execute("SELECT COUNT(*) FROM reflection_auto_candidates").fetchone()[0])
    assert after == before


def test_status_distinguishes_missing_model_authority_incompatible_and_matrix(tmp_path):
    w = world(tmp_path)
    w.auto.start()
    assert run(w.auto)["outcome"] == "candidate_stored"
    status = w.auto.status()
    assert status["status"] == "no_valid_material" and status["formal_consumed"] is False
    assert status["last_success_at"] == w.clock[0]
    assert status["backlog"]["candidates_pending_review"] == 1
    assert status["backlog"]["eligible"] == 0
    assert len(status["review_history"]) == 1
    contract = w.auto.matrix_status()
    assert contract["contract"] == "reflection_auto.status.v1"
    assert contract["status"] == "no_valid_material"
    assert contract["formal_consumed"] is False and contract["candidate_action"] == "metadata_only"
    text = json.dumps(contract, ensure_ascii=False)
    assert "我喜欢蓝色" not in text and "候选：" not in text
    for key in ("last_success_at", "last_failure", "next_condition", "backlog",
                "exclusions", "failures", "candidates", "ledger", "review_history_count"):
        assert key in contract

    # Missing model never calls anything.
    case = tmp_path / "nomodel"
    case.mkdir()
    w2 = world(case)
    no_model = ReflectionAuto(str(w2.path), OWNER, settings=make_settings(),
                              authority=w2.authority, model=None, clock=lambda: w2.clock[0])
    assert no_model.status()["status"] == "missing_model"
    assert run(no_model)["reason"] == "missing_model" and run(no_model)["model_calls"] == 0

    # Mode off / legacy means missing authority for this capability.
    case = tmp_path / "offmode"
    case.mkdir()
    path = case / "cyrene_memory.db"
    seed_db(path)
    off_authority = ReflectionAuthority(str(path), clock=lambda: 1000.0)
    off_authority.initialize_mode(OWNER, "off")
    off_auto = ReflectionAuto(str(path), OWNER, settings=make_settings(),
                              authority=off_authority, model=Model(), clock=lambda: 1000.0)
    assert off_auto.status()["status"] == "missing_authority"
    assert run(off_auto)["reason"] == "missing_authority"
    legacy = off_authority.switch_mode(OWNER, "legacy", 0)
    assert run(off_auto)["reason"] == "missing_authority"
    assert off_auto.model.calls == 0

    # Unknown authority schema version reports incompatible_ledger, no calls.
    case = tmp_path / "incompatible"
    case.mkdir()
    w3 = world(case)
    with sqlite3.connect(w3.path) as c:
        c.execute("UPDATE reflection_authority_meta SET schema_version=99")
    assert w3.auto.status()["status"] == "incompatible_ledger"
    bad = run(w3.auto)
    assert bad["outcome"] == "refused" and bad["reason"] == "incompatible_ledger"
    assert w3.model.calls == 0


# First-batch pilot uses the same authority, never the continuous scheduler.
def pilot_settings(pairs=None, **overrides):
    pilot = {"owner": OWNER, "epoch": 1, "excluded_sessions": ["synthetic-smoke"],
             "pairs": [[3, 4]] if pairs is None else pairs}
    return make_settings(max_batch_items=20, pilot={**pilot, **overrides})


def pilot_worker(w):
    return ReflectionAuto(w.path, OWNER, settings=w.auto.settings, model=w.model,
                          authority=w.authority, clock=lambda: w.clock[0])


def test_pilot_exact_ten_turns_and_no_replay(tmp_path):
    turns = [(float(i + 1), OWNER, SESSION, f"材料{i}", f"答复{i}") for i in range(12)]
    pairs = [[i, i + 1] for i in range(3, 23, 2)]
    w = world(tmp_path, turns=turns, settings=pilot_settings(pairs))
    before = schema_snapshot(w.path)
    preview = w.auto.preview_pilot()
    assert preview["pairs"] == 10 and preview["items"] == 20
    assert before == schema_snapshot(w.path)
    assert run(w.auto, manual=True)["model_calls"] == 0
    assert asyncio.run(w.auto.run_pilot("wrong"))["model_calls"] == 0
    assert not w.auto.batches()
    result = asyncio.run(w.auto.run_pilot(preview["approval"]))
    assert result["outcome"] == "candidate_stored", result
    evidence = json.loads(w.model.messages[0][-1]["content"])["evidence"]
    assert [e["ref"] for e in evidence] == [f"event:{i}" for i in range(3, 23)]
    with sqlite3.connect(w.path) as db:
        assert [r[0] for r in db.execute(
            "SELECT raw_id FROM reflection_source_items ORDER BY raw_id")] == list(range(3, 23))
    again = pilot_worker(w)
    assert again.start(initial_only=True) == again.start() == "stopped"
    assert again.start_background() is None
    assert again.matrix_status()["next_condition"] == {"type": "human_review"}
    assert asyncio.run(again.run_pilot(preview["approval"]))["model_calls"] == 0
    assert w.model.calls == 1 and len(again.batches()) == 1
    assert all(formal(w.path)[k] == before["rows"][k] for k in formal(w.path))


@pytest.mark.parametrize("pairs", [[], [[True, 2]], [[1, 2], [2, 3]], [[0, 1]], [[1]], [[1, "2"]]])
def test_pilot_malformed(pairs):
    with pytest.raises(ValueError):
        normalize_settings(pilot_settings(pairs))


@pytest.mark.parametrize("pairs", [[[1, 4]], [[2, 3]], [[4, 3]], [[1, 2], [3, 99]]])
def test_pilot_no_partial_or_repaired_pairs(tmp_path, pairs):
    w = world(tmp_path, settings=pilot_settings(pairs))
    with pytest.raises(ReflectionAutoError):
        w.auto.preview_pilot()
    assert asyncio.run(w.auto.run_pilot("x"))["model_calls"] == 0
    assert w.model.calls == 0 and not w.auto.batches()


@pytest.mark.parametrize("case", ["excluded", "oversize", "epoch", "foreign", "expired", "unlinked"])
def test_pilot_whole_list_refusal(tmp_path, case):
    settings = pilot_settings([[1, 2], [3, 4]])
    turns = None
    if case == "excluded":
        settings["pilot"]["excluded_sessions"] = [SESSION]
    if case == "oversize":
        turns = [(float(i), OWNER, SESSION, "甲"*1600, "乙"*1600) for i in range(4)]
        settings = pilot_settings([[1, 2], [3, 4], [5, 6], [7, 8]])
    w = world(tmp_path, settings=settings, turns=turns)
    if case == "epoch":
        w.authority.switch_mode(OWNER, "legacy", 1)
        w.authority.switch_mode(OWNER, "thinker_review", 2)
    if case == "foreign":
        insert_pair(w.path, 3, 3, owner=OTHER)
    if case == "expired":
        w.clock[0] = 86500.0
    if case == "unlinked":
        with sqlite3.connect(w.path) as db:
            db.execute("DELETE FROM reflection_raw_event_links WHERE raw_id=4")
    with pytest.raises(ReflectionAutoError):
        w.auto.preview_pilot()
    assert asyncio.run(w.auto.run_pilot("x"))["model_calls"] == 0
    assert not w.auto.batches() and w.model.calls == 0


def test_pilot_replaced_after_preview(tmp_path):
    w = world(tmp_path, settings=pilot_settings())
    approval = w.auto.preview_pilot()["approval"]
    insert_pair(w.path, 3, 3, created=200.0, content="新材料")
    assert asyncio.run(w.auto.run_pilot(approval))["reason"] == "pilot_approval_mismatch"
    assert not w.auto.batches() and w.model.calls == 0


@pytest.mark.parametrize("stage", ["check", "mark_dispatched", "inflight", "cancel", "unknown"])
def test_pilot_failures_never_redeliver(tmp_path, stage):
    w = world(tmp_path, settings=pilot_settings())
    approval = w.auto.preview_pilot()["approval"]

    def fail(*args):
        raise RuntimeError("synthetic failure")

    if stage in ("check", "mark_dispatched"):
        setattr(w.authority, stage, fail)
    elif stage == "inflight":
        w.model.hook = lambda: w.auto.emergency_stop()
    elif stage == "unknown":
        w.model.hook = fail
    else:
        def cancel():
            raise asyncio.CancelledError
        w.model.hook = cancel
    if stage == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(w.auto.run_pilot(approval))
    else:
        assert asyncio.run(w.auto.run_pilot(approval))["outcome"] == "failed"
    assert not w.auto.list_candidates()
    assert w.model.calls == int(stage not in ("check", "mark_dispatched"))
    assert asyncio.run(pilot_worker(w).run_pilot(approval))["model_calls"] == 0
    assert w.auto.matrix_status()["control_state"] == "stopped"


def _pilot_process(path, approval, barrier, crash):
    import os

    authority = ReflectionAuthority(path, clock=lambda: 1000.0)
    model = Model()
    worker = ReflectionAuto(path, OWNER, settings=pilot_settings(), authority=authority,
                            model=model, clock=lambda: 1000.0)
    if crash:
        model.hook = lambda: os._exit(37)
    else:
        barrier.wait(timeout=12)
    result = asyncio.run(worker.run_pilot(approval))
    assert model.calls == result["model_calls"]
    if model.calls:
        assert result["outcome"] == "candidate_stored"
    else:
        assert result["reason"] == "pilot_not_armed"


@pytest.mark.parametrize("crash", [False, True])
def test_pilot_separate_processes_and_abrupt_exit(tmp_path, crash):
    import multiprocessing

    w = world(tmp_path, settings=pilot_settings())
    approval = w.auto.preview_pilot()["approval"]
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    workers = [ctx.Process(target=_pilot_process, args=(str(w.path), approval, barrier, crash))
               for _ in range(1 if crash else 2)]
    for proc in workers:
        proc.start()
    try:
        for proc in workers:
            proc.join(20)
            assert proc.exitcode == (37 if crash else 0)
    finally:
        for proc in workers:
            if proc.is_alive():
                proc.terminate()
                proc.join()
    w.clock[0] += 120
    again = pilot_worker(w)
    assert asyncio.run(again.run_pilot(approval))["model_calls"] == 0
    assert again.start(initial_only=True) == "stopped"
    assert len(again.list_candidates()) == int(not crash)
    with sqlite3.connect(w.path) as db:
        assert db.execute("SELECT model_calls FROM reflection_auto_batches").fetchall() == [(1,)]
        assert db.execute("SELECT COUNT(*) FROM reflection_work").fetchone()[0] == 1


@pytest.mark.parametrize("boundary", ["claim", "marker", "receipt"])
def test_pilot_changes_at_authority_boundary(tmp_path, boundary):
    w = world(tmp_path, settings=pilot_settings())
    approval = w.auto.preview_pilot()["approval"]
    if boundary == "claim":
        original = w.authority.claim

        def replace(*args, **kwargs):
            insert_pair(w.path, 3, 3, created=200.0, content="替换后的材料")
            return original(*args, **kwargs)

        w.authority.claim = replace
    elif boundary == "marker":
        original = w.authority.mark_dispatched

        def stop(*args, **kwargs):
            result = original(*args, **kwargs)
            w.auto.emergency_stop()
            return result

        w.authority.mark_dispatched = stop
    else:
        original = w.authority.finish_review

        def revoke(*args, **kwargs):
            result = original(*args, **kwargs)
            w.authority.switch_mode(OWNER, "legacy", 1)
            return result

        w.authority.finish_review = revoke
    result = asyncio.run(w.auto.run_pilot(approval))
    assert result["outcome"] == ("discarded" if boundary == "receipt" else "failed")
    assert w.model.calls == int(boundary == "receipt")
    assert not w.auto.list_candidates()
    assert asyncio.run(pilot_worker(w).run_pilot(approval))["model_calls"] == 0


@pytest.mark.parametrize("metadata", [None, "", "synthetic-only"])
def test_reasoning_content_does_not_affect_candidate(metadata):
    from reflection_auto import parse_candidates

    rows = [{"ref": "event:1", "role": "user", "text": "喜欢蓝色", "created_at": 1.0}]
    message = {"role": "assistant", "content": json.dumps(proposal())}
    expected = parse_candidates(message, rows)
    assert parse_candidates({**message, "reasoning_content": metadata}, rows) == expected


@pytest.mark.parametrize("override", [
    {"role": "tool"}, {"tool_calls": [{"id": "blocked"}]}, {"function_call": {"name": "blocked"}},
    {"unknown_field": "blocked"}, {"reasoning_content": {"content": "blocked"}},
    {"content": None}, {"content": ""}, {"content": "not-json"},
    {"content": json.dumps({**proposal(), "reasoning_content": "nested"})},
    {"content": json.dumps(proposal(support=[("event:999", "蓝色")]))},
    {"content": json.dumps(proposal(support=[("event:1", "不存在的引文")]))},
])
def test_reasoning_content_cannot_bypass_protocol(override):
    from reflection_auto import parse_candidates

    rows = [{"ref": "event:1", "role": "user", "text": "喜欢蓝色", "created_at": 1.0}]
    valid = json.dumps(proposal())
    message = {"role": "assistant", "content": valid, "reasoning_content": valid, **override}
    with pytest.raises(ValueError):
        parse_candidates(message, rows)


def test_pilot_null_route_preview_cannot_authorize_remote_route(tmp_path):
    settings = pilot_settings()
    w = world(tmp_path, settings=settings)
    old = w.auto.preview_pilot()["approval"]
    route = {"base_url": "https://example.invalid/v1", "model": "fixture",
             "api_key_env": "CYRENE_TEST_ONLY_KEY"}
    auto = ReflectionAuto(w.path, OWNER, settings=dict(settings, model=route),
                          model=w.model, authority=w.authority, clock=lambda: w.clock[0])
    current = auto.preview_pilot()["approval"]
    assert old != current
    assert asyncio.run(auto.run_pilot(old))["reason"] == "pilot_approval_mismatch"
    assert w.model.calls == 0 and not auto.batches()
    assert asyncio.run(auto.run_pilot(current))["outcome"] == "candidate_stored"
    assert w.model.calls == 1
