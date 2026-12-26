"""Scheduler control tests against the real SQLite queue, synthetic runners only."""

import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker.archive import Archive
from thinker.jobs import Scheduler, settings


class SyntheticThinker:
    """Only the scheduler and SQLite archive/store are real in these tests."""

    def __init__(self, folder, *, timeout=2.0):
        self.archive = Archive(folder, "scheduler-test", persistent=True)
        self.timeout = timeout
        self.starts = []
        self.in_flight = 0
        self.peak = 0
        self.gates = {}
        self.ignore_cancel = set()

    def prepare_job(self, data, probe=False):
        request = data["request_id"]
        payload = {
            "question": data.get("question", "fixed probe"),
            "scope_id": "@probe" if probe else "test",
            "model": "synthetic",
            "prompt": "",
            "selected_scope": None if probe else {"event_ids": [1], "task_ids": [],
                                                    "since": 0, "until": 100},
            "request_id": request, "timeout": self.timeout, "probe": probe,
        }
        payload["fingerprint"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return payload

    async def execute_job(self, claim, store, cancelled):
        bound = store.bound_archive(claim["job_id"], claim["token"])
        key = claim["run_id"]
        request = claim["request_id"]
        if not await asyncio.to_thread(bound.transition, key, "running"):
            return
        if not await asyncio.to_thread(store.may_dispatch, claim["job_id"], claim["token"]):
            return
        self.starts.append(request)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            gate = self.gates.get(request)
            if gate is not None:
                if request in self.ignore_cancel:
                    await gate.wait()
                else:
                    waits = [asyncio.create_task(gate.wait()),
                             asyncio.create_task(cancelled.wait())]
                    _, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.to_thread(bound.transition, key, "completed",
                                    conclusion="synthetic result", model_calls=1)
        finally:
            self.in_flight -= 1


def new(thinker, **options):
    return Scheduler(thinker, {"enabled": True, "poll_seconds": .02,
                               "lease_seconds": .6, **options})


async def submit(scheduler, request_id, priority=0):
    return await scheduler.request("POST", "job_submit", {},
        {"request_id": request_id, "scope_id": "test", "question": request_id, "priority": priority})


async def get(scheduler, job_id):
    return await scheduler.request("GET", "job_detail", {"job_id": job_id}, None)


async def until(predicate, timeout=4):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(.02)
    pytest.fail("scheduler predicate timed out")


async def state(scheduler, job_id, expected):
    return (await get(scheduler, job_id))["status"] == expected


def test_idle_priority_fifo_queue_bound_and_idempotence(tmp_path):
    async def test():
        thinker = SyntheticThinker(tmp_path)
        thinker.gates["first"] = asyncio.Event()
        scheduler = new(thinker, queue_limit=3)
        scheduler.start()
        try:
            await asyncio.sleep(.08)
            assert thinker.starts == []
            first = await submit(scheduler, "first")
            await until(lambda: state(scheduler, first["job_id"], "running"))
            second = await submit(scheduler, "second")
            third = await submit(scheduler, "third")
            fourth = await submit(scheduler, "fourth")
            same = await submit(scheduler, "second")
            assert same["job_id"] == second["job_id"]
            with pytest.raises(ValueError):
                await submit(scheduler, "overflow")
            promoted = await scheduler.request("POST", "job_expedite", {}, {"job_id": fourth["job_id"]})
            assert promoted["priority"] == 1
            listing = await scheduler.request("GET", "jobs", {"page": 1}, None)
            assert listing["jobs"][0]["job_id"] == first["job_id"]
            assert listing["jobs"][1]["job_id"] == fourth["job_id"]
            assert listing["page"] == 1 and not listing["has_more"]
            thinker.gates["first"].set()
            await until(lambda: state(scheduler, third["job_id"], "completed"))
            assert thinker.starts == ["first", "fourth", "second", "third"]
            assert thinker.peak == 1
            assert (await get(scheduler, second["job_id"]))["result"]["conclusion"] == "synthetic result"
        finally:
            await scheduler.close()
    asyncio.run(test())


def test_competing_schedulers_global_cap_and_cancel_late(tmp_path):
    async def test():
        a = SyntheticThinker(tmp_path)
        b = SyntheticThinker(tmp_path)
        gate = asyncio.Event()
        for thinker in (a, b):
            thinker.gates["hold"] = gate
            thinker.ignore_cancel.add("hold")
        sa, sb = new(a, concurrency=1), new(b, concurrency=2)
        try:
            one = await submit(sa, "hold")
            await until(lambda: state(sa, one["job_id"], "running"))
            sb.start()
            two = await submit(sb, "skip")
            three = await submit(sa, "next")
            cancelled = await sb.request("POST", "job_cancel", {}, {"job_id": two["job_id"]})
            assert cancelled["status"] == "cancelled"
            await asyncio.sleep(.08)
            assert a.starts + b.starts == ["hold"]
            cancelled = await sb.request("POST", "job_cancel", {}, {"job_id": one["job_id"]})
            assert cancelled["status"] == "cancelling"
            await asyncio.sleep(.06)
            assert "next" not in a.starts + b.starts
            gate.set()
            await until(lambda: state(sa, one["job_id"], "cancelled"))
            await until(lambda: state(sa, three["job_id"], "completed"))
            info = await get(sa, one["job_id"])
            assert info["result"]["status"] == "cancelled"
            assert not info["result"]["conclusion"]
            assert Counter(a.starts + b.starts) == {"hold": 1, "next": 1}
        finally:
            gate.set()
            await asyncio.gather(sa.close(), sb.close())
    asyncio.run(test())


def test_legacy_submission_is_same_queue_and_result_is_stable(tmp_path):
    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        try:
            payload = {"request_id": "legacy", "scope_id": "test", "question": "legacy"}
            ticket = await scheduler.legacy_submit(payload)
            repeat = await scheduler.legacy_submit(payload)
            assert repeat["run_id"] == ticket["run_id"]
            await until(lambda: state(scheduler, ticket["run_id"], "completed"))
            result = await scheduler.legacy_result(ticket["run_id"])
            assert result["run_id"] == ticket["run_id"] and result["status"] == "completed"
            assert result["conclusion"] == "synthetic result"
            assert (await scheduler.legacy_state())["busy"] is False
            assert thinker.starts == ["legacy"]
        finally:
            await scheduler.close()
    asyncio.run(test())


def test_timeout_and_drain_do_not_permanently_occupy_queue(tmp_path):
    async def test():
        thinker = SyntheticThinker(tmp_path, timeout=.12)
        thinker.gates["slow"] = asyncio.Event()
        thinker.ignore_cancel.add("slow")
        scheduler = new(thinker)
        try:
            one = await submit(scheduler, "slow")
            await until(lambda: state(scheduler, one["job_id"], "running"))
            two = await submit(scheduler, "next")
            await until(lambda: state(scheduler, one["job_id"], "timed_out"))
            await until(lambda: state(scheduler, two["job_id"], "completed"))
            assert thinker.starts == ["slow", "next"]
            assert (await get(scheduler, one["job_id"]))["result"]["status"] == "timed_out"
        finally:
            thinker.gates["slow"].set()
            await scheduler.close()
    asyncio.run(test())


def test_database_error_halts_dispatch(tmp_path, monkeypatch):
    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        import sqlite3
        def break_claim(*args):
            raise sqlite3.OperationalError("synthetic private path")
        monkeypatch.setattr(scheduler.store, "claim", break_claim)
        scheduler.start()
        try:
            async def halted():
                return not (await scheduler.request("GET", "job_status", {}, None))["scheduler"]["healthy"]
            await until(halted)
            status = await scheduler.request("GET", "job_status", {}, None)
            assert status["scheduler"] == {"running": False, "healthy": False,
                                           "error": "database_unavailable"}
            with pytest.raises(ValueError):
                await submit(scheduler, "blocked")
            assert thinker.starts == []
        finally:
            await scheduler.close()
    asyncio.run(test())


@pytest.mark.parametrize("invalid", [
    {"enabled": False}, {"enabled": True, "concurrency": True},
    {"enabled": True, "concurrency": 5}, {"enabled": True, "queue_limit": 0},
    {"enabled": True, "lease_seconds": float("nan")},
    {"enabled": True, "lease_seconds": .3, "poll_seconds": .2},
    {"enabled": True, "unknown": 1},
])
def test_invalid_scheduler_config_fails_closed(invalid):
    with pytest.raises(ValueError):
        settings(invalid)


def test_legacy_cancel_stale_attempt_cannot_cancel_new_attempt(tmp_path, monkeypatch):
    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        store = scheduler.store
        prepared = thinker.prepare_job({"request_id": "stale", "question": "stale"})
        old = store.submit(prepared["request_id"], prepared, prepared["fingerprint"], 2.)
        first = store.claim("worker-first", 1, 5.)
        old_run = first["run_id"]
        assert store.may_dispatch(old["job_id"], first["token"])
        # Cache a response to get_by_run_id (as if the read completed just
        # before another controller recovered and confirmed this attempt).
        observed_old = store.get_by_run_id(old_run)
        assert store.finish(old["job_id"], first["token"], "review")
        store.retry(old["job_id"], first["attempt_no"], True)
        second = store.claim("worker-second", 1, 5.)
        assert second["attempt_no"] == 2 and second["run_id"] != old_run
        original = store.get_by_run_id
        monkeypatch.setattr(store, "get_by_run_id", lambda run: observed_old if run == old_run else original(run))
        try:
            with pytest.raises(ValueError):
                await scheduler.legacy_cancel(old_run)
            current = store.get(old["job_id"])
            assert current["status"] == "running" and current["attempt_no"] == 2
            assert store.finish(old["job_id"], second["token"], "interrupted")
        finally:
            await scheduler.close()
    asyncio.run(test())


def test_busy_releases_without_restarting_or_replaying(tmp_path):
    import sqlite3

    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        lock = sqlite3.connect(thinker.archive.path)
        try:
            lock.execute("BEGIN IMMEDIATE")
            scheduler.start()
            original = scheduler.task

            async def stalled():
                return scheduler.error == "database_busy"

            await until(stalled)
            assert scheduler.healthy and not original.done()
            with pytest.raises(ValueError, match="暂忙"):
                await submit(scheduler, "contended")
            lock.rollback()

            async def recovered():
                return scheduler.healthy and not scheduler.error

            await until(recovered)
            assert scheduler.task is original
            job = await submit(scheduler, "normal")
            await until(lambda: state(scheduler, job["job_id"], "completed"))
            assert thinker.starts == ["normal"]
        finally:
            lock.close()
            await scheduler.close()
    asyncio.run(test())


def test_persistent_busy_eventually_halts(tmp_path, monkeypatch):
    import sqlite3
    from thinker import jobs

    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        monkeypatch.setattr(jobs, "_MAX_BUSY_POLLS", 2, raising=False)
        polls = []
        reconcile = scheduler.store.reconcile

        def counted():
            polls.append(True)
            return reconcile()

        monkeypatch.setattr(scheduler.store, "reconcile", counted)
        lock = sqlite3.connect(thinker.archive.path)
        try:
            lock.execute("BEGIN IMMEDIATE")
            scheduler.start()
            await asyncio.wait_for(scheduler.task, 4)
            assert len(polls) == 2
            assert not scheduler.healthy and scheduler.error == "database_unavailable"
            assert not thinker.starts
        finally:
            lock.close()
            await scheduler.close()
    asyncio.run(test())


def test_inflight_busy_goes_to_review_without_replay(tmp_path, monkeypatch):
    import sqlite3
    from thinker import JobStoreUnavailable

    async def test():
        thinker = SyntheticThinker(tmp_path)
        scheduler = new(thinker)
        lock = sqlite3.connect(thinker.archive.path)

        async def interrupted(claim, store, cancelled):
            assert store.may_dispatch(claim["job_id"], claim["token"])
            thinker.starts.append(claim["request_id"])
            lock.execute("BEGIN IMMEDIATE")
            try:
                await asyncio.to_thread(store.reconcile)
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                raise JobStoreUnavailable("archive unavailable") from None
            finally:
                lock.rollback()

        monkeypatch.setattr(thinker, "execute_job", interrupted)
        try:
            job = await submit(scheduler, "sent")
            await until(lambda: state(scheduler, job["job_id"], "review"))
            assert scheduler.healthy and thinker.starts == ["sent"]
        finally:
            await scheduler.close()
            lock.close()
    asyncio.run(test())


def test_archive_identity_failure_halts_on_read(tmp_path):
    async def run():
        scheduler = new(SyntheticThinker(tmp_path))
        try:
            path = scheduler.thinker.archive.path
            path.rename(tmp_path / "previous.db")
            path.touch()
            with pytest.raises(ValueError, match="档案文件发生变化"):
                await scheduler._db(scheduler.store.list)
            assert not scheduler.healthy
            assert scheduler.error == "database_unavailable"
        finally:
            await scheduler.close()

    asyncio.run(run())


def test_late_busy_does_not_clear_halt(tmp_path, monkeypatch):
    from thinker.jobs import _Busy

    async def run():
        scheduler = new(SyntheticThinker(tmp_path))
        entered, release = asyncio.Event(), asyncio.Event()

        async def poll():
            entered.set()
            await release.wait()
            raise _Busy("busy")

        monkeypatch.setattr(scheduler, "_poll", poll)
        try:
            scheduler.start()
            await asyncio.wait_for(entered.wait(), 2)
            scheduler._halt()
            release.set()
            await asyncio.wait_for(scheduler.task, 2)
            assert scheduler.error == "database_unavailable"
            assert not scheduler.healthy
        finally:
            release.set()
            await scheduler.close()

    asyncio.run(run())
