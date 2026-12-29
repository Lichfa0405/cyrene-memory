"""One-command offline demo for Memory-side continuous reflection (R3-A00).

Run from the cyrene-memory checkout:

    python -m reflection_auto_demo

Uses only a temporary SQLite database, a synthetic owner/session, fixed clock
and an in-process stub model. No network, credentials, production database or
real conversation is touched. Exits non-zero if any invariant fails.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from reflection_auto import ReflectionAuto, diagnose
from reflection_authority import ReflectionAuthority
from storage import CyreneStorage

OWNER = "demo-owner"
SESSION = "synthetic-demo-session"
SCOPE = {"sources": ["event"], "projects": {
    "daily": {"sessions": [SESSION]}}}
SETTINGS = {
    "enabled": True, "scope": SCOPE, "min_new_items": 1,
    "min_interval_seconds": 0, "idle_seconds": 0, "max_batch_items": 8,
    "max_concurrent": 1, "lease_seconds": 30, "poll_seconds": 5,
}
CANDIDATE = {
    "outcome": "proposed", "reason": "用户明确表达饮品偏好，仅供人工复核",
    "candidates": [{
        "category": "preference", "suggestion": "用户偏好不加糖的茶",
        "support": [{"ref": "event:1", "quote": "我更喜欢不加糖的茶"}],
        "counter": [], "rationale": "用户原话直接表达了偏好", "risk": "low",
    }],
}


class StubModel:
    model = "stub"
    endpoint = "http://127.0.0.1:1/v1/chat/completions"

    def __init__(self):
        self.calls = 0
        self.requests = []

    async def complete(self, messages, tools=None, **kwargs):
        assert tools is None
        self.calls += 1
        self.requests.append(json.loads(json.dumps(messages)))
        return {"content": json.dumps(CANDIDATE, ensure_ascii=False)}


def formal_snapshot(path):
    """Tables that hold formal memory and immutable raw sources."""
    with sqlite3.connect(path) as conn:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: conn.execute("SELECT * FROM " + name + " ORDER BY rowid").fetchall()
                for name in names
                if not name.startswith("reflection_") and name != "sqlite_sequence"}


def build_fixture(directory):
    path = Path(directory) / "cyrene_memory.db"
    store = CyreneStorage(str(path))
    # Synthetic material written through the real trusted ingress boundary.
    store.append_chat_turn(OWNER, SESSION, "我更喜欢不加糖的茶", "记下了：你偏好不加糖的茶。",
                           ttl_days=3650)
    store.append_chat_turn(OWNER, SESSION, "明天上午提醒我看一下报告", "好的，明天上午提醒你。",
                           ttl_days=3650)
    # Stored timestamps are wall-clock; the auto clock uses the same scale.
    return path


def main():
    with tempfile.TemporaryDirectory(prefix="reflection-auto-demo-") as tmp:
        path = build_fixture(tmp)
        authority = ReflectionAuthority(str(path), clock=time.time)
        assert authority.initialize_mode(OWNER, "thinker_review") == ("thinker_review", 1)
        auto = ReflectionAuto(str(path), OWNER, settings=SETTINGS, authority=authority,
                              model=StubModel(), clock=time.time)
        before = formal_snapshot(path)
        diag_before = diagnose(str(path), OWNER)
        assert diag_before["ok"], diag_before

        assert auto.status()["status"] == "enabled_not_started"
        assert auto.start() == "running"

        async def scenario():
            first = await auto.run_round(trigger="manual")
            assert first["outcome"] == "candidate_stored", first
            assert first["model_calls"] == 1 and first["candidates_stored"] == 1, first
            candidates = auto.list_candidates()
            assert len(candidates) == 1
            candidate = candidates[0]
            assert candidate["category"] == "preference"
            assert candidate["review_status"] == "pending"
            assert candidate["evidence_refs"] == ["event:1"]
            assert candidate["time_range"]["start"] == candidate["time_range"]["end"]
            assert candidate["generation_batch"] == 1
            assert candidate["formal_consumed"] is False
            assert auto.model.calls == 1
            assert "我更喜欢不加糖的茶" not in json.dumps(auto.matrix_status())

            # Metadata-only human review; never touches formal memory.
            reviewed = auto.review_candidate(candidate["candidate_id"], "reject",
                                             reviewer="demo-reviewer", note="演示拒绝")
            assert reviewed["review_status"] == "rejected"
            assert reviewed["formal_consumed"] is False
            history = auto.review_history(candidate_id=candidate["candidate_id"])
            assert [entry["action"] for entry in history] == ["reject", "created"]

            # Restart: new authority + auto instances on the same database.
            await auto.close()
            restarted_authority = ReflectionAuthority(str(path), clock=time.time)
            restarted = ReflectionAuto(str(path), OWNER, settings=SETTINGS,
                                       authority=restarted_authority, model=auto.model,
                                       clock=time.time)
            assert restarted.status()["control_state"] == "running"
            second = await restarted.run_round(trigger="scheduled")
            assert second["outcome"] == "no_valid_material", second
            assert second["model_calls"] == 0, second
            assert restarted.model.calls == 1, "restart rescan must not call the model"

            # Explicit manual trigger with no new material also costs nothing.
            third = await restarted.run_round(trigger="manual")
            assert third["model_calls"] == 0, third
            assert restarted.model.calls == 1

            await restarted.close()
            return {"first": first, "second": second, "matrix": restarted.matrix_status()}

        summary = asyncio.run(scenario())
        after = formal_snapshot(path)
        assert after == before, "candidate flow modified formal memory or raw sources"
        diag_after = diagnose(str(path), OWNER)
        assert diag_after["ok"], diag_after
        print(json.dumps({
            "ok": True,
            "command": "python -m reflection_auto_demo",
            "first_round": {k: summary["first"][k] for k in
                            ("outcome", "model_calls", "candidates_stored", "receipt_state")},
            "second_round": {k: summary["second"].get(k) for k in ("outcome", "reason", "model_calls")},
            "model_calls_total": 1,
            "formal_memory_unchanged": True,
            "diagnostics": {"before": diag_before["ok"], "after": diag_after["ok"]},
            "matrix_status": summary["matrix"]["status"],
        }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
