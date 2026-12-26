"""Scheduled modern jobs may suggest one follow-up, never authorize one."""
import asyncio
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker import build, response
from test_r2101_execution import BODY, OWNER, FINAL, Stub, fixture_db, settings

FOLLOWUP = {"delay_seconds": 3600, "reason": "event:1 lacks a receipt", "question": "Is it deployed?"}
ROWS = [{"ref": "event:1"}, {"ref": "event:2"}]


def reply(proposal=FOLLOWUP, **fields):
    return {"content": json.dumps({**FINAL, "followup": proposal, **fields})}


@pytest.mark.parametrize("invalid", [
    None, [], {}, {**FOLLOWUP, "scope_id": "other"}, {**FOLLOWUP, "priority": 1},
    *[{**FOLLOWUP, "delay_seconds": v} for v in (True, 59, 2592001, 60.0, "60")],
    {**FOLLOWUP, "reason": "a" * 301}, {**FOLLOWUP, "question": "a" * 1001},
    {**FOLLOWUP, "reason": "event:2"}, {**FOLLOWUP, "question": "task:123"},
    {**FOLLOWUP, "reason": " "}, {**FOLLOWUP, "question": "\x00"},
])
def test_model_cannot_expand_proposal(invalid):
    with pytest.raises(response.ResponseError):
        response.parse(reply(invalid), ROWS, allow_followup=True)


def test_proposal_requires_grant_final_and_citations():
    with pytest.raises(response.ResponseError):
        response.parse(reply(), ROWS)
    with pytest.raises(response.ResponseError):
        response.parse(reply(refs=[]), ROWS, allow_followup=True)
    with pytest.raises(response.ResponseError):
        response.parse(reply(action="query", query={"keyword": "blue"}), ROWS, allow_followup=True)
    for delay in (60, 2592000):
        action, parsed = response.parse(reply({**FOLLOWUP, "delay_seconds": delay,
                                              "reason": "token=hidden"}), ROWS, allow_followup=True)
        assert action == "final"
        assert parsed["followup"]["delay_seconds"] == delay
        assert "hidden" not in parsed["followup"]["reason"]


@pytest.mark.parametrize("source,enabled,allowed", [
    ("panel", True, False), ("schedule", False, False), ("schedule", True, True)
])
def test_scheduled_worker_archive_only(tmp_path, source, enabled, allowed):
    fixture_db(tmp_path / "cyrene_memory.db")

    class Suggest(Stub):
        async def complete(self, messages, **kwargs):
            self.events.append(messages)
            return reply()

    async def run():
        calls = []
        cfg = settings()
        cfg["scheduler"]["plans"] = {"enabled": True, "proposals_enabled": enabled}
        app = build(tmp_path, OWNER, cfg, {"stub": Suggest(calls)})
        try:
            store = app.scheduler.store
            payload = app.prepare_job({**BODY, "request_id": "wake_spoof"})
            job = store.submit(payload["request_id"], payload, payload["fingerprint"], payload["timeout"])
            with app.archive.connect() as db:
                db.execute("UPDATE thinker_jobs SET source=? WHERE job_id=?", (source, job["job_id"]))
            active = store.claim("worker", concurrency=1, lease_seconds=30)
            await app.execute_job(active, store, asyncio.Event())
            assert len(calls) == 1
            assert ("followup" in calls[0][0]["content"]) is allowed
            result = app.archive.read(active["run_id"])
            if allowed:
                assert result["status"] == "completed"
                assert result["followup"] == FOLLOWUP
                assert result["final_refs"] == ["event:1"]
            else:
                assert result["status"] == "failed"
                assert "followup" not in result
            assert len(store.list()) == 1
        finally:
            await app.close()

    asyncio.run(run())


def test_schedules_status_when_scheduler_disabled(tmp_path):
    async def run():
        app = build(tmp_path, OWNER, settings(False), {"stub": Stub([])})
        try:
            assert await app.request("GET", "schedules", {}, None) == {"enabled": False}
            with pytest.raises(KeyError):
                await app.request("POST", "schedule_create", {}, {})
        finally:
            await app.close()

    asyncio.run(run())
