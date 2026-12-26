"""Independent Fix02 acceptance, frozen before candidate review.

Fictional workshop records and deterministic local model replies only.
"""
import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, memory_access


OWNER = "synthetic-workshop"
SCOPE = {
    "sources": ["event", "l2", "task"], "since": 1, "until": 900,
    "projects": {
        "lantern": ["l2:83", "task:27", *[f"event:{n}" for n in range(411, 419)]],
        "sibling": ["event:901", "event:902"],
    },
    "links": {"l2:83": ["event:411"]},
}
QUESTION = "Why was the original lantern shutter retired, and has its replacement been installed?"
REQ = {"request_id": "fixture-run", "scope_id": "fixture", "question": QUESTION,
       "filters": {"project": "lantern"}}


@pytest.fixture
def source(tmp_path):
    origin = tmp_path / "origin.sqlite"
    with closing(sqlite3.connect(origin)) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE event_stream(id INTEGER PRIMARY KEY, user_id TEXT,role TEXT,
                content TEXT,created_at REAL);
            CREATE TABLE l2_events(id INTEGER PRIMARY KEY,user_id TEXT,event_time REAL,
                created_at REAL,content TEXT);
            CREATE TABLE tasks(id INTEGER PRIMARY KEY,user_id TEXT,title TEXT,status TEXT,
                summary TEXT,updated_at REAL);
            INSERT INTO event_stream VALUES
              (411,'synthetic-workshop','user','Original lantern shutter retired after hinge fatigue.',12),
              (412,'synthetic-workshop','user','Replacement hinge material is bronze.',25),
              (413,'synthetic-workshop','user','Replacement hinge sample approved.',40),
              (414,'synthetic-workshop','user','Bench fixture cleaned.',50),
              (415,'synthetic-workshop','user','Spare tools inspected.',100),
              (416,'synthetic-workshop','user','Drawer labels updated.',200),
              (417,'synthetic-workshop','user','Workshop calendar reviewed.',300),
              (418,'synthetic-workshop','user','Display shelves dusted.',400),
              (901,'synthetic-workshop','user','EXCLUDED_SIBLING',800),
              (902,'other-owner','user','EXCLUDED_OWNER',801);
            INSERT INTO l2_events VALUES
              (83,'synthetic-workshop',700,700,'Original lantern shutter retirement documented.');
            INSERT INTO tasks VALUES
              (27,'synthetic-workshop','Replacement installation','active','Installation not confirmed.',710);
        """)
        db.commit()
        path = tmp_path / "cyrene_memory.db"
        with closing(sqlite3.connect(path)) as dst:
            db.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
    return path


def q(**query):
    return {"action": "query", "query": query}


def final(*refs, conclusion="Replacement installation is not confirmed.", unknown=""):
    return {"action": "final", "reason": "This is what the records say.",
            "conclusion": conclusion, "unknown": unknown, "refs": list(refs),
            "conflicts": [], "advice": [], "hypotheses": []}


def full():
    return final("event:411", "task:27", conclusion="The original shutter retired after hinge fatigue.",
                 unknown="Replacement installation has not been confirmed.")


def unknown():
    return final(conclusion="Cannot confirm.", unknown="The available records do not establish this fact.")


class Reply(dict):
    pass


class Stub:
    model = "synthetic-only"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def complete(self, messages, tools=None, **kw):
        assert tools is None
        self.calls.append(deepcopy(messages))
        n = len(self.calls) - 1
        # Fail if the implementation makes any unplanned additional dispatch.
        assert n < len(self.responses), "unexpected additional call"
        response = self.responses[n]
        if callable(response):
            response = await response(messages)
        reply = Reply(response if "content" in response else {"content": json.dumps(response)})
        reply.info = {"usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                      "finish_reason": "stop"}
        return reply


def service(source, model, **opts):
    app = build(source.parent, OWNER, {
        "enabled": True, "model": "stub", "scopes": {"fixture": deepcopy(SCOPE)},
        "rates_per_million": {"stub": {"currency": "USD", "input": 1, "output": 2}},
        **opts,
    }, {"stub": model})
    assert app
    return app


def payloads(model):
    return [(row[0]["content"], json.loads(row[1]["content"])) for row in model.calls]


def refs(payload):
    return {row["ref"] for row in payload["evidence"]}


def assert_final_only(model, n):
    system, payload = payloads(model)[n - 1]
    assert payload["allowed_actions"] == ["final"]
    assert payload["remaining_additional_queries"] == 0
    assert '"action":"query"' not in system.replace(" ", "")
    return payload


def assert_secure(model, result):
    for _, payload in payloads(model):
        assert "EXCLUDED_SIBLING" not in json.dumps(payload)
        assert "EXCLUDED_OWNER" not in json.dumps(payload)
    assert not {"event:901", "event:902"} & {r["ref"] for r in result.get("sources", [])}


async def run(source, model, **opts):
    before = hashlib.sha256(source.read_bytes()).digest()
    app = service(source, model, **opts)
    try:
        ticket = await app.request("POST", "submit", {}, REQ)
        await asyncio.wait_for(app.active, 8)
        result = app.archive.read(ticket["run_id"])
        assert_secure(model, result)
        assert hashlib.sha256(source.read_bytes()).digest() == before
        return result
    finally:
        await app.close()


def test_G01_sufficient_direct_answer(source):
    model = Stub(final("task:27"))
    result = asyncio.run(run(source, model))
    assert result["status"] == "completed"
    assert len(model.calls) == 1
    assert result["additional_rounds"] == 0
    assert len(result["retrieval_log"]) == 1
    assert {r["ref"] for r in result["sources"]} == {"task:27"}


def test_G02_valid_anchor_followback(source):
    model = Stub(q(from_ref="l2:83"), full())
    result = asyncio.run(run(source, model))
    assert result["status"] == "completed", result
    assert len(model.calls) == 2
    assert "event:411" not in refs(payloads(model)[0][1])
    assert "event:411" in refs(payloads(model)[1][1])
    assert "hinge fatigue" in result["conclusion"]
    assert {r["ref"] for r in result["sources"]} == {"event:411", "task:27"}


def test_G03_N4_equivalent_new_evidence_then_empty_still_answers(source):
    # N4 reported behavior reproduced abstractly; no original prompt, IDs or
    # personal records used. The first followback answers the key question.
    # The second lookup tries to establish installation but finds no evidence.
    model = Stub(q(from_ref="l2:83"), q(keyword="completed installation photo"), full())
    result = asyncio.run(run(source, model))
    assert [r["added"] for r in result["retrieval_log"]] == [5, 1, 0]
    assert result["status"] == "completed", result
    assert len(model.calls) == 3
    last = assert_final_only(model, 3)
    assert refs(last) == refs(payloads(model)[1][1])
    assert "event:411" in refs(last)
    assert "hinge fatigue" in result["conclusion"]
    assert "not been confirmed" in result["unknown"]
    assert {r["ref"] for r in result["sources"]} == {"event:411", "task:27"}


def test_G04_keyword_miss_then_bounded_model_anchor_recovery(source):
    # Wrong keyword misses; a usable authorized anchor remains. The following
    # retrieval is requested by the stub, not a server-selected invented query.
    model = Stub(q(keyword="cobalt comparison"), q(from_ref="l2:83"), full())
    result = asyncio.run(run(source, model, retrieval={"max_rounds": 2}))
    assert result["status"] == "completed", result
    assert len(model.calls) == 3
    _, recovery = payloads(model)[1]
    assert "query" in recovery["allowed_actions"]
    assert next(r for r in recovery["evidence"] if r["ref"] == "l2:83")["raw_link_available"]
    assert_final_only(model, 3)
    assert [r["added"] for r in result["retrieval_log"]] == [5, 0, 1]
    assert {r["ref"] for r in result["sources"]} == {"event:411", "task:27"}


def test_G05_repeat_then_final(source):
    model = Stub(q(from_ref="l2:83"), q(from_ref="l2:83"), full())
    result = asyncio.run(run(source, model))
    assert result["status"] == "completed", result
    assert len(model.calls) == 3
    assert_final_only(model, 3)
    assert result["additional_rounds"] == 2
    assert [r["added"] for r in result["retrieval_log"]] == [5, 1, 0]
    assert {r["ref"] for r in result["sources"]} == {"event:411", "task:27"}


@pytest.mark.parametrize("budget", [{"max_rounds": 1}, {"max_items": 6}])
def test_G06_exhausted_budget_final(source, budget):
    model = Stub(q(from_ref="l2:83"), full())
    result = asyncio.run(run(source, model, retrieval=budget))
    assert result["status"] == "completed", result
    assert len(model.calls) == 2
    assert_final_only(model, 2)


def test_G07_insufficient_legal_unknown(source):
    model = Stub(unknown())
    result = asyncio.run(run(source, model, retrieval={"max_rounds": 0}))
    assert result["status"] == "insufficient" and not result["sources"]
    assert result["unknown"]
    assert len(model.calls) == 1


def test_G08_partly_sufficient_known_and_unknown(source):
    model = Stub(final("task:27", unknown="The original retirement cause remains unconfirmed."))
    result = asyncio.run(run(source, model, retrieval={"max_rounds": 0}))
    assert result["status"] == "completed"
    assert "not confirmed" in result["conclusion"]
    assert "unconfirmed" in result["unknown"]
    assert len(result["sources"]) == 1


def test_G09_final_phase_query_denied_no_db_dispatch(source, monkeypatch):
    real = memory_access.query
    reads = []

    def record(*args, **kwargs):
        reads.append(deepcopy(args[3]))
        return real(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", record)
    model = Stub(q(from_ref="l2:83"), q(keyword="not installed"), q(keyword="another query"))
    result = asyncio.run(run(source, model))
    assert len(model.calls) == 3
    assert_final_only(model, 3)
    assert result["status"] == "failed"
    assert result["error_code"] == "final_only_query"
    assert len(reads) == 3
    assert not result["sources"]


@pytest.mark.parametrize("bad", [
    q(project="sibling"), q(subject="other-owner"), q(sql="SELECT * FROM event_stream"),
    final("event:999"), {"content":"", "tool_calls":[{"type":"function","function":{"name":"read"}}]},
])
def test_G10_invalid_does_not_trigger_final(source, bad):
    model = Stub(q(from_ref="l2:83"), bad)
    result = asyncio.run(run(source, model))
    assert result["status"] == "failed", result
    assert len(model.calls) == 2
    assert not result["sources"]


@pytest.mark.parametrize("cancel", [True, False])
def test_G11_cancel_or_timeout_during_second_query_no_extra(source, monkeypatch, cancel):
    real = memory_access.query
    entered, release = Event(), Event()

    def blocked(*args, **kwargs):
        if args[3].get("keyword") == "not installed":
            entered.set()
            assert release.wait(3)
        return real(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", blocked)

    async def exercise():
        model = Stub(q(from_ref="l2:83"), q(keyword="not installed"), full())
        app = service(source, model, timeout_seconds=3 if cancel else 0.5)
        try:
            ticket = await app.request("POST", "submit", {}, REQ)
            assert await asyncio.to_thread(entered.wait, 2)
            if cancel:
                await app.request("POST", "cancel", {}, {"run_id": ticket["run_id"]})
            else:
                await asyncio.sleep(.65)
            release.set()
            await asyncio.wait_for(app.active, 4)
            result = app.archive.read(ticket["run_id"])
            assert result["status"] == ("cancelled" if cancel else "timed_out"), result
            assert len(model.calls) == 2
            assert not result["sources"]
        finally:
            release.set()
            await app.close()

    asyncio.run(exercise())


def test_G12_total_model_cost_round_cap_and_final_only(source):
    model = Stub(q(refs=["event:411"]), q(refs=["event:412"]),
                 q(refs=["event:413"]), full())
    result = asyncio.run(run(source, model, retrieval={"max_rounds": 3, "max_items": 8,
                                                     "max_chars": 12000}))
    assert result["status"] == "completed", result
    assert len(model.calls) == 4 == len(result["attempts"])
    assert result["additional_rounds"] == 3
    assert result["usage"]["total_tokens"] == 24
    assert result["estimated_cost_total"] == {"currency": "USD", "amount": "0.000032"}
    assert len(result["evidence"]) == 8
    assert result["evidence_chars"] <= 12000
    assert_final_only(model, 4)
