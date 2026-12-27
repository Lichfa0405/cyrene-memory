"""Observe actual lstat results during synthetic concurrent SQLite commits.

Only temporary, fabricated records are written. --repo selects clean source
at an exact SHA; no existing database path is accepted.

    python tests/r2101_fix02_sidecar_stress.py --repo /path/to/checkout \
      --sha EXACT_COMMIT --expect baseline --cycles 2000

Counts are scheduler/filesystem dependent. Zero observations do not establish
absence of races. The wrapper returns the untouched kernel stat result.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from threading import Event, Lock, local
from time import monotonic
from unittest.mock import patch


def check_checkout(repo, sha):
    actual = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    if actual != sha:
        raise ValueError(f"Expected pinned {sha}, found {actual}")
    if subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"], text=True
    ).strip():
        raise ValueError("Checkout must be clean")


def run(repo, sha, cycles, expected):
    if not __debug__:
        raise ValueError("Run without -O")
    if not 1 <= cycles <= 20000:
        raise ValueError("--cycles must be within 1..20000")
    check_checkout(repo, sha)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    from thinker.archive import Archive

    with tempfile.TemporaryDirectory(prefix="journal-natural-") as folder:
        root = Path(folder)
        archive = Archive(root, "synthetic-owner")
        identity = archive.identity
        with archive.connect() as db:
            db.execute(
                "INSERT INTO thinker_runs(run_id,owner,request_id,scope_id,question,"
                "model,created_at,status) VALUES(?,?,?,?,?,?,?,?)",
                ("synthetic-run", "synthetic-owner", "synthetic-request", "scope",
                 "fabricated", "stub", "fixture", "accepted"),
            )
        journal = archive.path.with_name(archive.path.name + "-journal")
        original = Path.lstat
        stop = Event()
        lock = Lock()
        per_thread = local()
        samples = {"regular_one": 0, "regular_zero": 0, "other": 0, "missing": 0}
        zero_initial = {"accepted": 0, "rejected": 0, "no_recheck": 0,
                        "recheck_missing": 0, "recheck_regular_one": 0,
                        "recheck_regular_zero": 0, "recheck_other": 0,
                        "more_than_one_recheck": 0}
        errors, other_errors = {}, {}
        recheck_outcomes = {}
        zero_examples = []
        checks = writes = 0

        def observed(path, *args, **kwargs):
            if path != journal:
                return original(path, *args, **kwargs)
            trace = getattr(per_thread, "trace", None)
            try:
                result = original(path, *args, **kwargs)
            except FileNotFoundError:
                with lock:
                    samples["missing"] += 1
                if trace is not None:
                    trace.append("missing")
                raise
            regular = stat.S_ISREG(result.st_mode)
            category = (
                "regular_one" if regular and result.st_nlink == 1 else
                "regular_zero" if regular and result.st_nlink == 0 else "other"
            )
            with lock:
                samples[category] += 1
                if category == "regular_zero" and len(zero_examples) < 3:
                    zero_examples.append({
                        "regular": True, "nlink": result.st_nlink,
                        "device": result.st_dev, "inode": result.st_ino,
                    })
            if trace is not None:
                trace.append(category)
            return result

        def read():
            nonlocal checks
            while not stop.is_set():
                trace = per_thread.trace = []
                error = None
                try:
                    assert archive._check() == identity
                except (ValueError, FileNotFoundError) as exc:
                    error = f"{type(exc).__name__}: {exc}"
                with lock:
                    checks += 1
                    if error is not None:
                        errors[error] = errors.get(error, 0) + 1
                    if trace and trace[0] == "regular_zero":
                        zero_initial["rejected" if error else "accepted"] += 1
                        if len(trace) == 1:
                            zero_initial["no_recheck"] += 1
                        else:
                            zero_initial["recheck_" + trace[1]] += 1
                            key = trace[1] + ":" + ("rejected" if error else "accepted")
                            recheck_outcomes[key] = recheck_outcomes.get(key, 0) + 1
                            if len(trace) > 2:
                                zero_initial["more_than_one_recheck"] += 1
                    elif error is not None:
                        other_errors[error] = other_errors.get(error, 0) + 1

        def write():
            nonlocal writes
            with closing(sqlite3.connect(archive.path, timeout=2)) as db:
                assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                for n in range(cycles):
                    with db:
                        db.execute(
                            "UPDATE thinker_runs SET question=? WHERE run_id=?",
                            (f"fixture-{n}", "synthetic-run"),
                        )
                    writes += 1

        start = monotonic()
        with patch.object(Path, "lstat", observed), ThreadPoolExecutor(max_workers=3) as pool:
            readers = [pool.submit(read) for _ in range(2)]
            try:
                pool.submit(write).result()
            finally:
                stop.set()
                for reader in readers:
                    reader.result()
        elapsed = round(monotonic() - start, 3)
        assert archive._check() == identity
        assert writes == cycles
        with archive.connect() as db:
            assert db.execute(
                "SELECT question FROM thinker_runs WHERE run_id='synthetic-run'"
            ).fetchone() == (f"fixture-{cycles-1}",)

        # Existing unsafe objects remain forbidden; use actual links only
        # after all SQLite threads/connections have terminated.
        target = root / "synthetic-negative-control"
        target.write_bytes(b"fabricated")
        negative_controls = {}
        safety_failures = []
        for suffix in ("-journal", "-wal", "-shm"):
            side = archive.path.with_name(archive.path.name + suffix)
            for kind in ("symlink", "hardlink"):
                if kind == "symlink":
                    side.symlink_to(target)
                else:
                    os.link(target, side)
                label = suffix + ":" + kind
                try:
                    archive._check()
                except ValueError as exc:
                    negative_controls[label] = str(exc)
                else:
                    safety_failures.append(label)
                finally:
                    side.unlink()
        assert archive._check() == identity
    check_checkout(repo, sha)
    guard_failures = list(other_errors) + safety_failures
    if expected == "baseline":
        if zero_initial["accepted"] or sum(recheck_outcomes.values()):
            guard_failures.append("baseline unexpectedly accepted/rechecked unlinked journal")
    else:
        if zero_initial["no_recheck"] or zero_initial["more_than_one_recheck"]:
            guard_failures.append("candidate failed bounded one-recheck contract")
        for key in ("missing:rejected", "regular_one:rejected",
                    "regular_zero:accepted", "other:accepted"):
            if recheck_outcomes.get(key):
                guard_failures.append("candidate violated recheck outcome: " + key)
    print(json.dumps({
        "revision": sha, "expect": expected, "sqlite_version": sqlite3.sqlite_version,
        "writes": writes, "checks": checks, "wall_seconds": elapsed,
        "observed_samples": samples,
        "zero_initial_checks": zero_initial, "recheck_outcomes": recheck_outcomes,
        "actual_zero_stat_examples": zero_examples,
        "errors": errors, "errors_without_initial_zero": other_errors,
        "negative_controls": negative_controls, "safety_failures": safety_failures,
        "warning": "Observed frequency depends on scheduling; zero observations do not prove race absence.",
        "guard_failures": guard_failures, "paid_api_calls": 0,
    }, ensure_ascii=False, indent=2))
    if guard_failures:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--cycles", type=int, default=2000)
    parser.add_argument("--expect", choices=("baseline", "candidate"), required=True)
    args = parser.parse_args()
    run(args.repo.resolve(), args.sha, args.cycles, args.expect)
