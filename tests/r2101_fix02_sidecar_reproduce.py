"""Deterministic real-inode reproduction of the SQLite rollback-journal race.

Run on Linux/POSIX against a clean pinned checkout, with Python stdlib only.
For the original rejection:

    python tests/r2101_fix02_sidecar_reproduce.py --repo /path/to/old-checkout \
      --sha 33b15dd0502f112bea99a60c22a7aa5cd3277a88 --expected reject

For a reviewed candidate, provide its exact SHA and --expected accept.
This does not modify the checkout, read real data or call any model.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch


def check_checkout(repo, expected_sha):
    sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    if sha != expected_sha:
        raise ValueError(f"Expected pinned {expected_sha}, found {sha}")
    if subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"], text=True
    ).strip():
        raise ValueError("Checkout must be clean")


def snapshot(info):
    return {
        "regular": stat.S_ISREG(info.st_mode),
        "nlink": info.st_nlink,
        "device": info.st_dev,
        "inode": info.st_ino,
    }


def run(repo, sha, expected):
    if not __debug__:
        raise ValueError("Run without -O")
    check_checkout(repo, sha)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    from thinker.archive import Archive

    original_lstat = Path.lstat
    evidence = {}
    with tempfile.TemporaryDirectory(prefix="journal-unlink-fixture-") as folder:
        directory = Path(folder)
        archive = Archive(directory, "synthetic-owner")
        journal = directory / "thinker.db-journal"
        database_identity = archive.identity
        with closing(sqlite3.connect(archive.path)) as writer:
            assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO thinker_runs(run_id,owner,request_id,scope_id,question,"
                "model,created_at,status) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "synthetic-run", "synthetic-owner", "synthetic-request",
                    "scope", "fabricated question", "mock", "fixture", "accepted",
                ),
            )
            evidence["journal_path_before_commit"] = snapshot(original_lstat(journal))
            checked = False

            def lstat_interleaved(path, *args, **kwargs):
                nonlocal checked
                if path != journal or checked:
                    return original_lstat(path, *args, **kwargs)
                checked = True
                # Resolve/open the actual journal inode before the real SQLite
                # writer's COMMIT. Hold it alive after the directory entry is
                # removed, then acquire a genuine kernel stat result. This
                # controls the lookup-vs-unlink interleaving; it does not claim
                # that Python lstat naturally yielded zero in this exact run.
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    before = os.fstat(fd)
                    writer.commit()
                    after = os.fstat(fd)
                    evidence["held_before_commit"] = snapshot(before)
                    evidence["held_after_commit"] = snapshot(after)
                    evidence["journal_exists_after_commit"] = journal.exists()
                    assert stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                    assert stat.S_ISREG(after.st_mode) and after.st_nlink == 0
                    assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
                    assert not journal.exists()
                    # No fabricated stat object: exact stat of the same open,
                    # now unlinked, real SQLite rollback-journal inode.
                    return after
                finally:
                    os.close(fd)

            with patch.object(Path, "lstat", lstat_interleaved):
                try:
                    identity = archive._check()
                except ValueError as exc:
                    outcome = "reject"
                    evidence["error_type"] = type(exc).__name__
                    evidence["error"] = str(exc)
                    assert str(exc) == "档案辅助文件无效"
                else:
                    outcome = "accept"
                    assert identity == database_identity
                assert checked, "The intended path observation never ran"
            evidence["outcome"] = outcome
            assert outcome == expected, evidence
            assert archive._check() == database_identity
            with archive.connect() as db:
                assert db.execute(
                    "SELECT count(*) FROM thinker_runs WHERE run_id='synthetic-run'"
                ).fetchone() == (1,)
            evidence["committed_row_preserved"] = True
            evidence["main_archive_identity_preserved"] = True
    check_checkout(repo, sha)
    print(json.dumps({
        "revision": sha,
        "sqlite_version": sqlite3.sqlite_version,
        "method": "actual SQLite COMMIT + fstat of held unlinked journal inode; controlled lstat boundary",
        "evidence": evidence,
        "paid_api_calls": 0,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--expected", choices=("reject", "accept"), required=True)
    args = parser.parse_args()
    run(args.repo.resolve(), args.sha, args.expected)
