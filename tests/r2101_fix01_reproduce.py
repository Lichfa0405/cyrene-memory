"""Deterministic diagnostic for the original R2.1-01 J04 assertion.

Use a separate, clean checkout pinned to 38e4b90, and a Python interpreter
with pytest installed. The original application and test are never edited.

    python tests/r2101_fix01_reproduce.py --repo /path/to/pinned-original

Only fabricated data and the original in-process model replacement are used.
The gate controls A's preparation, not the order of actual SQLite claims.
"""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from pathlib import Path
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import traceback

BASE = "38e4b90c36932ea29004764e186b9d45f2f70413"
ORIGINAL_ASSERTION = 'assert m.calls == ["Exhibit A", "Exhibit B"]'


def verify_checkout(repo):
    head = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != BASE:
        raise ValueError(f"Expected original revision {BASE}, got {head}")
    if subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"], text=True
    ).strip():
        raise ValueError("Original checkout must be clean")
    return head


def run(repo):
    if not __debug__:
        raise ValueError("Run without -O; the original assertions must remain active")
    verify_checkout(repo)
    sys.dont_write_bytecode = True
    source = repo / "tests/test_r2101_blind.py"
    spec = importlib.util.spec_from_file_location("original_j04", source)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    from thinker import Thinker
    from thinker.job_store import JobStore

    original_execute = Thinker.execute_job
    original_complete = m.Model.complete
    original_claim = JobStore.claim

    claims, arrivals, completions = [], [], []
    b_arrived = asyncio.Event()

    def claim(self, *args, **kwargs):
        result = original_claim(self, *args, **kwargs)
        if result is not None:
            claims.append(result["payload"]["question"])
        return result

    async def execute(self, attempt, store, cancelled):
        if attempt["payload"]["question"] == "Exhibit A":
            # Hold preparation until the independently claimed B arrives.
            await asyncio.wait_for(b_arrived.wait(), 2.0)
        return await original_execute(self, attempt, store, cancelled)

    async def model_complete(self, messages, tools=None, **kw):
        question = m.question(messages)
        arrivals.append(question)
        if question == "Exhibit B":
            b_arrived.set()
        result = await original_complete(self, messages, tools, **kw)
        completions.append(question)
        return result

    Thinker.execute_job = execute
    m.Model.complete = model_complete
    JobStore.claim = claim
    try:
        with tempfile.TemporaryDirectory(prefix="j04-original-") as folder:
            try:
                m.test_J04_concurrency(Path(folder))
            except AssertionError as exc:
                frame = traceback.extract_tb(exc.__traceback__)[-1]
                if Path(frame.filename).resolve() != source.resolve() or frame.line != ORIGINAL_ASSERTION:
                    raise
                assert claims == ["Exhibit A", "Exhibit B"]
                assert arrivals == ["Exhibit B", "Exhibit A"]
                old = {
                    "file": "tests/test_r2101_blind.py",
                    "line": frame.lineno,
                    "assertion": frame.line,
                    "claims": claims.copy(),
                    "arrivals": arrivals.copy(),
                    "completions_after_cleanup": completions.copy(),
                }
            else:
                raise AssertionError("Original assertion did not fail with inverted arrival")

        claims.clear()
        arrivals.clear()
        completions.clear()

        async def observe(path):
            nonlocal b_arrived
            b_arrived = asyncio.Event()
            m.seed(path)
            model = m.Model(["Exhibit A", "Exhibit B"])
            app = m.app(path, model, concurrency=2)
            try:
                ids = [await m.submit(app, i) for i in "ABCD"]
                await m.entered(model, "Exhibit A")
                await m.entered(model, "Exhibit B")
                with closing(sqlite3.connect(path / "thinker.db")) as db:
                    db_claims = db.execute(
                        "SELECT j.request_id, a.attempt_no FROM thinker_job_attempts a "
                        "JOIN thinker_jobs j ON a.job_id=j.job_id ORDER BY a.rowid"
                    ).fetchall()
                first_states = [(await m.detail(app, job))["status"] for job in ids]
                first = {
                    "database_attempts": db_claims,
                    "claims": claims.copy(),
                    "arrivals": arrivals.copy(),
                    "states": first_states,
                    "active": model.shared["active"],
                    "peak": model.shared["peak"],
                }
                assert db_claims == [("case-A", 1), ("case-B", 1)]
                assert claims == ["Exhibit A", "Exhibit B"]
                assert arrivals == ["Exhibit B", "Exhibit A"]
                assert first_states == ["running", "running", "queued", "queued"]
                assert model.shared["active"] == model.shared["peak"] == 2

                # Release B first, keep A in flight, then observe queued C/D.
                model.release("Exhibit B")
                for i in (1, 2, 3):
                    assert (await m.terminal(app, ids[i]))["status"] == "completed"
                assert completions == ["Exhibit B", "Exhibit C", "Exhibit D"]
                model.release("Exhibit A")
                assert (await m.terminal(app, ids[0]))["status"] == "completed"
                with closing(sqlite3.connect(path / "thinker.db")) as db:
                    final_rows = db.execute(
                        "SELECT j.request_id,a.attempt_no,a.may_dispatch,j.status "
                        "FROM thinker_job_attempts a JOIN thinker_jobs j "
                        "ON a.job_id=j.job_id ORDER BY a.rowid"
                    ).fetchall()
                assert final_rows == [(f"case-{n}", 1, 1, "completed") for n in "ABCD"]
                assert Counter(arrivals) == Counter(f"Exhibit {x}" for x in "ABCD")
                assert completions == ["Exhibit B", "Exhibit C", "Exhibit D", "Exhibit A"]
                assert model.shared["peak"] == 2
                return {
                    "first_batch": first,
                    "final_database_rows": final_rows,
                    "final_arrivals": arrivals.copy(),
                    "final_model_completions": completions.copy(),
                    "peak": model.shared["peak"],
                }
            finally:
                model.release_all()
                await app.close()

        with tempfile.TemporaryDirectory(prefix="j04-observed-") as folder:
            observed = asyncio.run(observe(Path(folder)))
        verify_checkout(repo)
        print(json.dumps({
            "baseline": BASE,
            "original_failure": old,
            "independent_observation": observed,
            "paid_api_calls": 0,
        }, indent=2))
    finally:
        Thinker.execute_job = original_execute
        m.Model.complete = original_complete
        JobStore.claim = original_claim


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True,
                        help="Clean original checkout at the pinned revision")
    run(parser.parse_args().repo.resolve())
