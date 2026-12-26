"""Fix01 runtime protocol regressions through the real manual thinker entry.

All data are from the existing synthetic fixture; replies are local test stubs.
No actual API credentials, network, or user memory are used.
"""
import asyncio
import json

import pytest

from test_r203_loop import (Model, Reply, fixture, final, query, run, service)


def model_payload(model, n):
    payload = model.complete.await_args_list[n - 1].args[0]
    return payload[0]["content"], json.loads(payload[1]["content"])


def test_f01_zero_round_budget_direct_final(fixture):
    async def exercise():
        model = Model()
        model.scripted(final("task:1"))
        app = service(fixture, model, retrieval={"max_rounds": 0})
        try:
            result = await run(app)
            assert result["status"] == "completed"
            assert result["additional_rounds"] == 0
            assert model.complete.await_count == 1
            system, data = model_payload(model, 1)
            assert data["allowed_actions"] == ["final"]
            assert data["remaining_additional_queries"] == 0
            assert '"action":"query"' not in system
            assert data["previous_query"] is None
        finally:
            await app.close()
    asyncio.run(exercise())


def test_f02_zero_round_budget_valid_unknown(fixture):
    async def exercise():
        model = Model()
        model.scripted({
            "action": "final", "reason": "Insufficient basis",
            "conclusion": "Cannot confirm", "unknown": "Result not observed",
            "refs": [],
        })
        app = service(fixture, model, retrieval={"max_rounds": 0})
        try:
            result = await run(app)
            assert result["status"] == "insufficient"
            assert result["stop_reason"] == "model_uncertain"
            assert not result.get("error_code")
            assert not result["sources"] and result["unknown"]
            assert model.complete.await_count == 1
        finally:
            await app.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("budget", [
    {"max_rounds": 0},
    {"max_items": 1},
    # task quote in this fixture is exactly 47 chars; compute dynamically
    # below to test exact remaining-character exhaustion.
    {"max_chars": -1},
])
def test_f03_final_only_forbids_query_without_reader_dispatch(fixture, budget, monkeypatch):
    from thinker import memory_access
    import sqlite3

    budget = dict(budget)
    if budget.get("max_chars") == -1:
        with sqlite3.connect(fixture) as db:
            budget["max_chars"] = db.execute(
                "SELECT length('[' || updated_at || ' · task] ' || title || ' [' || status || ']'"
                " || char(10) || summary) FROM tasks WHERE id=1"
            ).fetchone()[0]
    read = memory_access.query
    reads = []

    def track(*args, **kwargs):
        reads.append(args[3])
        return read(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", track)
    async def exercise():
        model = Model()
        model.scripted(query(keyword="forbidden second query"))
        app = service(fixture, model, retrieval=budget)
        try:
            result = await run(app)
            assert result["status"] == "failed", result
            assert result["error_code"] == "final_only_query"
            assert result["additional_rounds"] == 0 and reads == [{}]
            assert model.complete.await_count == 1
            system, data = model_payload(model, 1)
            assert data["allowed_actions"] == ["final"]
            assert data["remaining_additional_queries"] == 0
            assert '"action":"query"' not in system
            assert result["sources"] == []
        finally:
            await app.close()
    asyncio.run(exercise())


def test_f04_last_additional_retrieval_switches_to_final_only_and_reports_budget(fixture):
    async def exercise():
        model = Model()
        model.scripted(query(from_ref="l2:1"), final("event:1", "task:1"))
        app = service(fixture, model, retrieval={"max_rounds": 1, "max_items": 7,
                                                "max_chars": 2000})
        try:
            result = await run(app)
            assert result["status"] == "completed", result
            assert result["additional_rounds"] == 1
            assert model.complete.await_count == 2
            system1, initial = model_payload(model, 1)
            system2, last = model_payload(model, 2)
            assert '"action":"query"' in system1 and '"action":"query"' not in system2
            assert initial["allowed_actions"] == ["query", "final"]
            assert initial["remaining_additional_queries"] == 1
            assert initial["remaining_items"] == 2
            assert initial["remaining_chars"] == 2000 - sum(
                len(row["quote"]) for row in initial["evidence"])
            assert initial["previous_query"] is None
            assert last["allowed_actions"] == ["final"]
            assert last["remaining_additional_queries"] == 0
            assert last["remaining_items"] == 1
            assert last["remaining_chars"] == 2000 - sum(
                len(row["quote"]) for row in last["evidence"])
            assert last["previous_query"] == {"matched": 1, "added": 1,
                                              "reason": "added_evidence", "method": "anchor"}
            assert next(row for row in initial["evidence"] if row["ref"] == "l2:1")["raw_link_available"]
            assert not next(row for row in last["evidence"] if row["ref"] == "l2:1")["raw_link_available"]
            assert "event:1" not in json.dumps(initial)
        finally:
            await app.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("content,code", [
    ("not a JSON object", "invalid_json"),
    (json.dumps({"action": "final", "reason": 3, "conclusion": "ok", "unknown": "", "refs": ["task:1"]}), "invalid_field_type"),
    (json.dumps(final("event:999")), "invalid_reference"),
    (json.dumps({"action": "final", "reason": "missing", "conclusion": "invent", "unknown": "", "refs": []}), "insufficient_without_unknown"),
    (json.dumps(query(from_ref="task:1")), "invalid_query_target"),
])
def test_f07_f08_distinct_static_failure_receipts(fixture, content, code, monkeypatch):
    from thinker import memory_access
    real_read = memory_access.query
    reads = []

    def track(*args, **kwargs):
        reads.append(args[3])
        return real_read(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", track)
    async def exercise():
        model = Model()
        model.complete.side_effect = lambda *a, **kw: Reply(content=content)
        app = service(fixture, model)
        try:
            result = await run(app)
            assert result["status"] == "failed" and result["error_code"] == code, result
            assert result["error"] and result["sources"] == []
            assert reads == [{}] and model.complete.await_count == 1
            assert content not in json.dumps(result, ensure_ascii=False)
        finally:
            await app.close()
    asyncio.run(exercise())
