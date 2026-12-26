"""Synthetic bounded retrieval; no API, real data or production configuration."""
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, retrieval

SCOPE = {
    "sources": ["event", "l2", "task"], "since": 1, "until": 100,
    "projects": {
        "project-a": [*[f"event:{i}" for i in range(1, 7)], "l2:1", "task:1"],
        "project-b": ["event:7", "event:8"],
    },
    "links": {"l2:1": ["event:1"]},
}
REQUEST = {"request_id": "run-1", "scope_id": "demo", "question": "What changed?",
           "filters": {"project": "project-a"}}


class Reply(dict):
    pass


class Model:
    model = "stub"

    def __init__(self):
        self.complete = AsyncMock()

    def scripted(self, *responses):
        def next_reply(*args, **kwargs):
            result = Reply(content=json.dumps(responses[self.complete.await_count - 1]))
            result.info = {"usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                           "finish_reason": "stop"}
            return result
        self.complete.side_effect = next_reply


@pytest.fixture
def fixture(tmp_path):
    db = tmp_path / "cyrene_memory.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE event_stream(id INTEGER,user_id TEXT,role TEXT,content TEXT,created_at REAL);
            CREATE TABLE l2_events(id INTEGER,user_id TEXT,event_time REAL,created_at REAL,content TEXT);
            CREATE TABLE tasks(id INTEGER,user_id TEXT,title TEXT,status TEXT,summary TEXT,updated_at REAL);
            INSERT INTO event_stream VALUES
                (1,'owner','user','old decision: amber',10),
                (2,'owner','user','changed decision: blue; password=synthetic_secret',20),
                (3,'owner','user','unrelated filler',70),
                (4,'owner','user','filler 4',71),
                (5,'owner','user','filler 5',72),
                (6,'owner','user','filler 6',73),
                (7,'owner','user','same-title sibling distractor',99),
                (8,'other','user','other-owner distractor',99);
            INSERT INTO l2_events VALUES (1,'owner',95,95,'old decision summary amber');
            INSERT INTO tasks VALUES (1,'owner','demo','active','current state blue',98);
        """)
    return db


def query(**kw):
    return {"action": "query", "query": kw}


def final(*refs):
    return {"action": "final", "reason": "Based on recorded change",
            "conclusion": "blue", "unknown": "whether implemented", "refs": list(refs),
            "conflicts": ["older and current choices differ"], "advice": [], "hypotheses": []}


def service(db, model, **opts):
    app = build(db.parent, "owner", {
        "enabled": True, "model": "stub", "scopes": {"demo": SCOPE},
        "rates_per_million": {"stub": {"currency": "USD", "input": 1, "output": 2}},
        **opts
    }, {"stub": model})
    assert app
    return app


async def run(app, **patch):
    ticket = await app.request("POST", "submit", {}, {**REQUEST, **patch})
    await app.active
    return app.archive.read(ticket["run_id"])


def test_retrieve_raw_then_latest_and_reconcile_total(fixture):
    async def exercise():
        model = Model()
        model.scripted(query(from_ref="l2:1"), query(keyword="changed decision"),
                       final("l2:1", "event:1", "event:2", "task:1"))
        app = service(fixture, model)
        before = hashlib.sha256(fixture.read_bytes()).digest()
        result = await run(app)
        assert result["status"] == "completed", result
        assert result["conclusion"] == "blue"
        assert result["additional_rounds"] == 2
        assert [entry["added"] for entry in result["retrieval_log"]] == [5, 1, 1]
        assert result["usage"]["total_tokens"] == 18
        assert result["estimated_cost_total"] == {"currency": "USD", "amount": "0.000024"}
        assert result["degraded"] is False
        assert result["actual_scope"]["projects"] == ["project-a"]
        assert len({r["ref"] for r in result["evidence"]}) == len(result["evidence"])
        assert result["evidence_chars"] <= 12000
        payloads = [call.args[0] for call in model.complete.await_args_list]
        assert all(call.kwargs["tools"] is None for call in model.complete.await_args_list)
        assert "related_refs" not in str(payloads)
        assert next(row for row in result["evidence"] if row["ref"] == "l2:1")["related_refs"] == ["event:1"]
        assert "old decision: amber" not in str(payloads[0])
        assert "old decision: amber" in str(payloads[1])
        assert "changed decision: blue" in str(payloads[2])
        assert "synthetic_secret" not in str(payloads) + str(result)
        assert "sibling distractor" not in str(payloads)
        assert "other-owner" not in str(payloads)
        assert {r["ref"] for r in result["sources"]} == {"l2:1", "task:1", "event:1", "event:2"}
        assert next(r for r in result["sources"] if r["ref"] == "l2:1")["evidence_type"] == "stored_summary"
        assert hashlib.sha256(fixture.read_bytes()).digest() == before
        same = await app.request("POST", "submit", {}, REQUEST)
        assert same["run_id"] == result["run_id"]
        with pytest.raises(ValueError):
            await app.request("POST", "submit", {}, {**REQUEST, "filters": {"project": "project-b"}})
        await app.close()
    asyncio.run(exercise())


# Fix02: a normal retrieval stop requires one bounded final response.
# Use an explicit already-read ref (no keyword-to-anchor recovery requested),
# then a valid unknown. The repeated-query case must also synthesize once.
UNKNOWN = {"action": "final", "reason": "No relevant evidence", "conclusion": "Cannot confirm",
           "unknown": "Missing confirmation", "refs": []}


@pytest.mark.parametrize("responses,options,status,reason,calls", [
    ([query(refs=["event:6"]), UNKNOWN], {}, "insufficient", "no_new_evidence", 2),
    ([query(from_ref="l2:1"), query(from_ref="l2:1"), UNKNOWN], {},
     "insufficient", "duplicate_query", 3),
    # Fix01: an explicit forbidden query during final-only mode is a
    # protocol violation, not a valid evidence-insufficient final answer.
    ([query(keyword="more")], {"retrieval": {"max_rounds": 0}},
     "failed", "round_limit", 1),
    ([query(keyword="more")], {"retrieval": {"max_items": 1}},
     "failed", "evidence_budget", 1),
    ([query(project="project-b")], {}, "failed", "query_rejected", 1),
    ([query(subject="other")], {}, "failed", "query_rejected", 1),
    ([query(sql="SELECT * FROM event_stream")], {}, "failed", "query_rejected", 1),
    ([query(from_ref="l2:2")], {}, "failed", "", 1),
    ([final("event:7")], {}, "failed", "", 1),
    ([{**final("l2:1"), "reason": "event:999 proves it"}], {}, "failed", "", 1),
])
def test_termination_and_invalid_queries(fixture, responses, options, status, reason, calls):
    async def exercise():
        model = Model()
        model.scripted(*responses)
        app = service(fixture, model, **options)
        result = await run(app)
        assert result["status"] == status, result
        assert result["stop_reason"] == reason
        assert model.complete.await_count == calls
        assert result["sources"] == []
        await app.close()
    asyncio.run(exercise())


def test_cancel_while_waiting_drain_and_restart(fixture):
    async def exercise():
        model = Model()
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(*args, **kw):
            entered.set()
            await release.wait()
            return Reply(content=json.dumps(query(keyword="late")))

        model.complete.side_effect = blocked
        app = service(fixture, model)
        ticket = await app.request("POST", "submit", {}, REQUEST)
        key = ticket["run_id"]
        await asyncio.wait_for(entered.wait(), 3)
        assert (await app.request("GET", "status", {}, None))["active_run_id"] == key
        ticket = await app.request("POST", "cancel", {}, {"run_id": key})
        assert ticket["status"] == "cancelled"
        assert app.busy
        with pytest.raises(ValueError):
            await app.request("POST", "submit", {}, {**REQUEST, "request_id": "second"})
        release.set()
        await app.active
        assert model.complete.await_count == 1
        saved = app.archive.read(key)
        assert saved["status"] == "cancelled"
        assert not saved["sources"] and not app.busy
        assert len(saved["attempts"]) == 1
        assert saved["retrieval_stop_reason"] == "cancelled"
        assert saved["final_synthesis_entered"] is False
        assert saved["final_answer_status"] == "cancelled"
        assert len(saved["evidence"]) == 5
        await app.close()
        reopened = service(fixture, model)
        assert reopened.archive.read(key)["status"] == "cancelled"
        await reopened.close()
    asyncio.run(exercise())


def test_global_timeout_across_calls(fixture):
    async def exercise():
        model = Model()

        async def slow(*args, **kw):
            n = model.complete.await_count
            await asyncio.sleep(.045)
            return Reply(content=json.dumps(query(keyword="changed decision") if n == 1 else final("event:2")))

        model.complete.side_effect = slow
        app = service(fixture, model, timeout_seconds=.075)
        result = await run(app)
        assert result["status"] == "timed_out", result
        assert not result["sources"]
        assert model.complete.await_count <= 2
        await app.close()
    asyncio.run(exercise())


def test_unknown_usage_not_falsely_zero():
    result = retrieval.aggregate([
        {"usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
         "estimated_cost": {"currency": "USD", "amount": "0.02"}},
        {"usage": None, "estimated_cost": None},
    ])
    assert result["usage"] is None and not result["usage_complete"]
    assert result["known_usage"]["total_tokens"] == 3
    assert result["estimated_costs"] == {"USD": "0.02"}
    assert result["estimated_cost_total"] is None and not result["cost_complete"]



def test_fourth_unique_query_never_reads_db(fixture, monkeypatch):
    from thinker import memory_access
    saved = memory_access.query
    reads = []

    def read(*args, **kwargs):
        reads.append(args[3])
        return saved(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", read)

    async def exercise():
        model = Model()
        model.scripted(query(refs=["event:1"]), query(refs=["event:2"]),
                       query(refs=["event:3"]), query(keyword="fourth unique term"))
        app = service(fixture, model)
        result = await run(app)
        assert result["status"] == "failed"
        assert result["stop_reason"] == "round_limit"
        assert result["error_code"] == "final_only_query"
        assert result["additional_rounds"] == 3
        assert len(reads) == 4 and len(result["retrieval_log"]) == 4
        assert model.complete.await_count == 4
        await app.close()

    asyncio.run(exercise())


def test_legacy_free_text_fabricated_reference_rejected(fixture):
    async def exercise():
        model = Model()
        model.scripted({"reason": "event:99 proves it", "conclusion": "amber",
                        "unknown": "", "refs": ["event:1"]})
        app = service(fixture, model, scopes={"demo": {
            "event_ids": [1], "task_ids": [], "since": 1, "until": 100,
        }})
        ticket = await app.request("POST", "submit", {}, {
            "scope_id": "demo", "request_id": "legacy", "question": "Check",
        })
        await app.active
        result = app.archive.read(ticket["run_id"])
        assert result["status"] == "failed" and result["sources"] == []
        await app.close()

    asyncio.run(exercise())


def test_redaction_preserves_json_with_quoted_secret(fixture):
    async def exercise():
        with sqlite3.connect(fixture) as db:
            db.execute("UPDATE l2_events SET content=? WHERE id=1",
                       ('password="synthetic quoted secret" and evidence',))
        model = Model()

        def check(*args, **kwargs):
            data = json.loads(args[0][1]["content"])
            text = next(row["quote"] for row in data["evidence"] if row["ref"] == "l2:1")
            assert "synthetic quoted secret" not in text
            assert "and evidence" in text
            return Reply(content=json.dumps(final("l2:1")))

        model.complete.side_effect = check
        app = service(fixture, model)
        result = await run(app)
        assert result["status"] == "completed", result
        await app.close()

    asyncio.run(exercise())
