"""Fix02 durable observability: only temporary synthetic thinker archives."""
import json
from pathlib import Path
import sqlite3
import sys
from contextlib import closing
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from thinker.archive import Archive


def reserve(archive, request="fix02"):
    return archive.reserve(request, "synthetic", "Question?", "stub", False)[0]["run_id"]


def synthesis_start(archive, key):
    initial = {"round": 0, "method": "initial", "matched": 1, "added": 1}
    follow = {"round": 1, "method": "anchor", "matched": 1, "added": 1}
    empty = {"round": 2, "method": "keyword", "matched": 0, "added": 0,
             "reason": "no_new_evidence"}
    evidence = [{"ref": "event:1", "quote": "Original synthetic fact"},
                {"ref": "event:2", "quote": "Synthetic correction"}]
    attempts = [{"usage": {"prompt_tokens": 4}}, {"usage": {"prompt_tokens": 7}}]
    assert archive.transition(key, "running", initial_evidence_count=1,
                              retrieval_log=[initial, follow, empty],
                              evidence=evidence, additional_rounds=2,
                              retrieval_stop_reason="no_new_evidence",
                              final_synthesis_entered=True, final_answer_status="pending",
                              attempts=attempts, model_calls=2,
                              usage={"prompt_tokens": 11}, elapsed_ms=8)
    return [initial, follow, empty], evidence


@pytest.mark.parametrize("end", ["cancelled", "timed_out", "interrupted"])
def test_terminal_archive_preserves_retrieval_receipt_and_blocks_late_final(tmp_path, end):
    archive = Archive(tmp_path, "owner")
    key = reserve(archive)
    started = archive.read(key)
    assert started["initial_evidence_count"] is None
    assert started["model_calls"] == 0
    assert started["final_synthesis_entered"] is False
    assert started["final_answer_status"] == "not_entered"
    log, evidence = synthesis_start(archive, key)
    pending = archive.read(key)
    assert pending["final_answer_status"] == "pending"
    assert pending["retrieval_stop_reason"] == "no_new_evidence"

    if end == "cancelled":
        assert archive.cancel(key, stop_reason="cancelled")
    elif end == "timed_out":
        assert archive.transition(key, "timed_out", stop_reason="timeout")
    else:
        archive = Archive(tmp_path, "owner")  # lost process, no late result accepted

    terminal = archive.read(key)
    assert terminal["status"] == terminal["final_answer_status"] == end
    assert terminal["final_synthesis_entered"] is True
    assert terminal["retrieval_stop_reason"] == "no_new_evidence"
    assert terminal["retrieval_log"] == log
    assert terminal["evidence"] == evidence
    assert terminal["initial_evidence_count"] == 1
    assert terminal["model_calls"] == 2  # durable count, not an invented late result
    assert terminal["final_refs"] == []
    assert terminal["conclusion"] == ""
    assert not archive.transition(key, "completed", conclusion="late",
                                  sources=[evidence[1]], model_calls=3)
    assert not archive.transition(key, "running", retrieval_log=[])
    assert Archive(tmp_path, "owner").read(key) == terminal


def test_terminal_synthesis_publishes_only_winning_receipt(tmp_path):
    archive = Archive(tmp_path, "owner")
    key = reserve(archive)
    log, evidence = synthesis_start(archive, key)
    barrier = Barrier(2)

    def cancel():
        barrier.wait()
        return archive.cancel(key)

    def finish():
        barrier.wait()
        return archive.transition(key, "completed", conclusion="The correction is known",
                                  sources=[evidence[1]], attempts=[{}, {}, {}],
                                  evidence_gap="Other synthetic facts remain unknown")

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled, finished = tuple(f.result() for f in (pool.submit(cancel), pool.submit(finish)))
    assert cancelled != finished
    receipt = Archive(tmp_path, "owner").read(key)
    assert receipt["retrieval_stop_reason"] == "no_new_evidence"
    assert receipt["retrieval_log"] == log
    assert receipt["final_synthesis_entered"]
    assert receipt["final_answer_status"] == receipt["status"]
    if finished:
        assert receipt["status"] == "completed"
        assert receipt["final_refs"] == ["event:2"]
        assert receipt["model_calls"] == 3
    else:
        assert receipt["status"] == "cancelled"
        assert receipt["final_refs"] == []
        assert receipt["model_calls"] == 2


def test_old_archives_keep_known_counts_but_do_not_invent_observations(tmp_path):
    archive = Archive(tmp_path, "owner")
    key = reserve(archive)
    old_details = {"prompt_hash": "", "retrieval_log": [{"round": 0, "added": 4}],
                   "stop_reason": "no_new_evidence", "attempts": [{}],
                   "sources": [{"ref": "event:7"}], "conclusion": "Synthetic"}
    with closing(sqlite3.connect(archive.path)) as db, db:
        db.execute("UPDATE thinker_runs SET status='completed',details=? WHERE run_id=?",
                   (json.dumps(old_details), key))
    result = Archive(tmp_path, "owner").read(key)
    assert result["status"] == result["final_answer_status"] == "completed"
    assert result["initial_evidence_count"] == 4
    assert result["model_calls"] == 1
    assert result["final_refs"] == ["event:7"]
    assert result["final_synthesis_entered"] is None
    assert result["retrieval_stop_reason"] is None
    assert result["stop_reason"] == "no_new_evidence"


def test_new_observation_fields_retain_privacy_and_owner_isolation(tmp_path):
    archive = Archive(tmp_path, "owner")
    key = reserve(archive)
    synthesis_start(archive, key)
    outsider = Archive(tmp_path, "outsider")
    assert not outsider.cancel(key)
    with pytest.raises(KeyError):
        outsider.read(key)
    assert archive.transition(key, "completed", decision_summary="password=fixture-secret-55",
                              evidence_gap="token=fixture-secret-56")
    with closing(sqlite3.connect(archive.path)) as db:
        stored = db.execute("SELECT details FROM thinker_runs").fetchone()[0]
    for secret in ("fixture-secret-55", "fixture-secret-56"):
        assert secret not in stored
    assert "[REDACTED]" in stored
