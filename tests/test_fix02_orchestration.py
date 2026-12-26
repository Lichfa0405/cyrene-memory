"""Fix02 bounded lifecycle, exercised through a real Thinker job with stubs."""
import asyncio
import json

import pytest

from test_r203_loop import Model, Reply, fixture, final, query, run, service, REQUEST


def data(model, number):
    return json.loads(model.complete.await_args_list[number - 1].args[0][1]["content"])


@pytest.mark.parametrize("requests,responses,reason,rounds", [
    ({}, [query(from_ref="l2:1"), query(keyword="not recorded"), final("event:1")],
     "no_new_evidence", 2),
    ({}, [query(from_ref="l2:1"), query(from_ref="l2:1"), final("event:1")],
     "duplicate_query", 2),
    ({"max_rounds": 1}, [query(from_ref="l2:1"), final("event:1")], "round_limit", 1),
    ({"max_items": 6}, [query(from_ref="l2:1"), final("event:1")], "evidence_budget", 1),
])
def test_retrieval_stop_preserves_evidence_and_final(requests, responses, reason, rounds, fixture):
    async def exercise():
        model = Model()
        model.scripted(*responses)
        app = service(fixture, model, retrieval=requests)
        try:
            result = await run(app)
            assert result["status"] == "completed", result
            assert result["retrieval_stop_reason"] == reason
            assert result["final_answer_status"] == "completed"
            assert result["final_synthesis_entered"] is True
            assert result["additional_rounds"] == rounds
            assert result["model_calls"] == result["logical_model_calls"] == rounds + 1
            assert model.complete.await_count == rounds + 1
            assert result["final_refs"] == ["event:1"]
            assert result["unknown"] == "whether implemented"
            body = data(model, rounds + 1)
            assert body["allowed_actions"] == ["final"]
            assert body["remaining_additional_queries"] == 0
            assert "event:1" in {row["ref"] for row in body["evidence"]}
        finally:
            await app.close()
    asyncio.run(exercise())


def test_g04_keyword_miss_one_anchor_recovery(fixture):
    async def exercise():
        model = Model()
        model.scripted(query(keyword="not recorded"), query(from_ref="l2:1"), final("event:1"))
        app = service(fixture, model)
        try:
            result = await run(app)
            assert result["status"] == "completed", result
            assert result["retrieval_stop_reason"] == "recovery_complete"
            assert model.complete.await_count == 3
            assert [e["added"] for e in result["retrieval_log"]] == [5, 0, 1]
            assert data(model, 2)["allowed_actions"] == ["query", "final"]
            assert data(model, 3)["allowed_actions"] == ["final"]
            assert result["final_refs"] == ["event:1"]
        finally:
            await app.close()
    asyncio.run(exercise())


def test_g01_direct_answer_is_not_extra_synthesis(fixture):
    async def exercise():
        model = Model()
        model.scripted({**final("task:1"), "evidence_status": "sufficient",
                        "decision_summary": "Current record is sufficient"})
        app = service(fixture, model)
        try:
            result = await run(app)
            assert result["status"] == "completed", result
            assert result["final_synthesis_entered"] is False
            assert result["final_answer_status"] == "completed"
            assert result["retrieval_stop_reason"] == "final"
            assert result["model_calls"] == 1
            assert result["decision_checks"] == [{"call": 1, "evidence_status": "sufficient", "decision_summary": "Current record is sufficient"}]
        finally:
            await app.close()
    asyncio.run(exercise())


def test_g09_final_only_query_does_not_dispatch(fixture, monkeypatch):
    from thinker import memory_access
    calls = []
    original = memory_access.query

    def track(*args, **kwargs):
        calls.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", track)

    async def exercise():
        model = Model()
        model.scripted(query(from_ref="l2:1"), query(keyword="not recorded"), query(keyword="forbidden"))
        app = service(fixture, model)
        try:
            result = await run(app)
            assert result["status"] == "failed" and result["error_code"] == "final_only_query", result
            assert result["retrieval_stop_reason"] == "no_new_evidence"
            assert result["final_answer_status"] == "failed"
            assert result["final_synthesis_entered"] is True
            assert result["final_refs"] == []
            assert len(calls) == 3 and model.complete.await_count == 3
        finally:
            await app.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("cancel", [True, False])
def test_g11_terminal_during_synthesis_disallows_extra_work(fixture, cancel):
    async def exercise():
        model = Model()
        entered, release = asyncio.Event(), asyncio.Event()

        async def respond(*args, **kwargs):
            n = model.complete.await_count
            if n == 1:
                return Reply(content=json.dumps(query(from_ref="l2:1")))
            if n == 2:
                return Reply(content=json.dumps(query(keyword="not recorded")))
            entered.set()
            await release.wait()
            return Reply(content=json.dumps(query(keyword="forbidden")))

        model.complete.side_effect = respond
        app = service(fixture, model, timeout_seconds=3 if cancel else .3)
        try:
            ticket = await app.request("POST", "submit", {}, REQUEST)
            await asyncio.wait_for(entered.wait(), 2)
            if cancel:
                await app.request("POST", "cancel", {}, {"run_id": ticket["run_id"]})
            else:
                await asyncio.sleep(.35)
            release.set()
            await app.active
            result = app.archive.read(ticket["run_id"])
            status = "cancelled" if cancel else "timed_out"
            assert result["status"] == status, result
            assert result["retrieval_stop_reason"] == "no_new_evidence"
            assert result["final_answer_status"] == status
            assert result["final_synthesis_entered"] is True
            assert len(result["evidence"]) == 6
            assert result["model_calls"] == result["logical_model_calls"] == 3
            assert model.complete.await_count == 3
        finally:
            release.set()
            await app.close()
    asyncio.run(exercise())


@pytest.mark.parametrize("forbidden", ["event:7", "event:42"])
def test_g10_out_of_grant_refs_never_enter_synthesis(fixture, monkeypatch, forbidden):
    from thinker import memory_access
    calls = []
    original = memory_access.query

    def track(*args, **kwargs):
        calls.append(args[3])
        return original(*args, **kwargs)

    monkeypatch.setattr(memory_access, "query", track)

    async def exercise():
        model = Model()
        model.scripted(query(from_ref="l2:1"), query(refs=[forbidden]), final("event:1"))
        app = service(fixture, model)
        try:
            result = await run(app)
            assert result["status"] == "failed" and result["error_code"] == "query_rejected", result
            assert result["retrieval_stop_reason"] == "query_rejected"
            assert result["final_synthesis_entered"] is False
            assert result["final_refs"] == []
            assert len(result["evidence"]) == 6
            assert forbidden not in json.dumps(result)
            assert len(calls) == model.complete.await_count == 2
        finally:
            await app.close()
    asyncio.run(exercise())
