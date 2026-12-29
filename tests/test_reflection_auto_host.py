"""Standalone host wiring for R3-A00: default off, start/close, matrix status.

Synthetic local SQLite only. No model request is sent in this file.
"""
from __future__ import annotations

import asyncio
import importlib
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OWNER = "host-auto-owner"
SESSION = "a" * 32
AUTO_SCOPE = {"sources": ["event"], "projects": {"daily": {"sessions": [SESSION]}}}
DEDICATED_MODEL = {
    "base_url": "http://127.0.0.1:1/v1",
    "model": "reflection-auto-fixture",
    "api_key_env": "CYRENE_REFLECTION_AUTO_TEST_KEY",
}


def host_config(*, mode="thinker_review", auto=None, extra=None):
    config = {
        "owner_user_id": OWNER,
        "subject_id": OWNER,
        "memory": {
            "embedding": {"enabled": False},
            "memory_injection": {"enabled": False},
            "reflection": {"mode": mode},
        },
    }
    if auto is not None:
        config["reflection_auto"] = auto
    if extra:
        config.update(extra)
    return config


def auto_settings(**overrides):
    base = {
        "enabled": True,
        "scope": AUTO_SCOPE,
        "model": dict(DEDICATED_MODEL),
        "poll_seconds": 0.05,
        "min_interval_seconds": 0.0,
    }
    base.update(overrides)
    return base


def auto_tables(db_path):
    with sqlite3.connect(db_path) as db:
        return [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'reflection_auto_%'"
            " ORDER BY name")]


def ensure_links_table(db_path):
    """Host writes create this on first turn; fresh test DBs have no turns yet."""
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS reflection_raw_event_links ("
            "raw_id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL UNIQUE,"
            "owner TEXT NOT NULL, raw_sha256 TEXT NOT NULL, event_sha256 TEXT NOT NULL)")


def last_poll(db_path, owner):
    try:
        with sqlite3.connect(db_path) as db:
            row = db.execute(
                "SELECT last_poll_at FROM reflection_auto_control WHERE owner=?",
                (owner,)).fetchone()
            return row[0] if row else None
    except sqlite3.Error:
        return None


@pytest.fixture
def standalone(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.delenv("CYRENE_REFLECTION_AUTO_TEST_KEY", raising=False)
    return importlib.import_module("standalone")


def test_host_default_off_status_route_and_no_auto_tables(standalone, tmp_path):
    data = tmp_path / "host"
    db_path = data / "cyrene_memory.db"

    async def exercise():
        host = standalone.LocalChat(data, host_config())
        try:
            assert host.reflection_auto is None
            assert auto_tables(db_path) == []
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["status"] == "off"
            assert status["control_state"] == "off"
            assert status["formal_consumed"] is False
            host.start()
            assert host.reflection_auto is None
            assert auto_tables(db_path) == []
        finally:
            await host.close()
        with pytest.raises(KeyError):
            await host.dashboard(
                "POST", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, {})

    asyncio.run(exercise())


def test_host_dedicated_model_required_and_never_falls_back(standalone, tmp_path):
    data = tmp_path / "host"
    db_path = data / "cyrene_memory.db"
    config = host_config(
        auto={"enabled": True, "scope": AUTO_SCOPE, "poll_seconds": 0.05},
        extra={"models": {
            "default": {"model": "ordinary-chat-fixture", "base_url": "http://127.0.0.1:1/v1"},
            "reflection_auto": {"model": "ordinary-chat-fixture",
                                "base_url": "http://127.0.0.1:1/v1"},
        }},
    )

    async def exercise():
        host = standalone.LocalChat(data, config)
        try:
            ensure_links_table(db_path)
            assert host.reflection_auto is not None
            # No dedicated model config: ordinary chat aliases are not reused.
            assert host.reflection_auto.model is None
            assert host.reflection_auto.authority is host.plugin.reflection_authority
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["status"] == "missing_model"
            assert status["formal_consumed"] is False
            assert status["ledger"]["ok"] is True
            host.start()
            await asyncio.sleep(0.1)
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["status"] == "missing_model"
            assert host.reflection_auto._task is not None
            assert not host.reflection_auto._task.done()
            assert last_poll(db_path, OWNER) is None
            assert host.reflection_auto.list_candidates() == []
            assert host.reflection_auto.batches() == []
        finally:
            await host.close()

    asyncio.run(exercise())


def test_host_starts_background_worker_persists_running_and_closes(standalone, tmp_path):
    data = tmp_path / "host"
    db_path = data / "cyrene_memory.db"

    async def exercise():
        host = standalone.LocalChat(data, host_config(auto=auto_settings()))
        try:
            ensure_links_table(db_path)
            assert host.reflection_auto is not None
            assert host.reflection_auto.authority is host.plugin.reflection_authority
            assert host.reflection_auto.model is not None
            assert host.reflection_auto.model.name == "reflection_auto"
            assert host.reflection_auto.model.model == DEDICATED_MODEL["model"]
            before = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert before["control_state"] == "stopped"
            assert before["status"] == "enabled_not_started"
            assert before["next_condition"] == {"type": "start"}

            host.start()
            deadline = time.monotonic() + 2.0
            while last_poll(db_path, OWNER) is None and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert last_poll(db_path, OWNER) is not None
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["contract"] == "reflection_auto.status.v1"
            assert status["control_state"] == "running"
            assert status["status"] in ("running", "no_valid_material")
            assert status["formal_consumed"] is False
            assert status["candidate_action"] == "metadata_only"
            assert status["ledger"]["ok"] is True
            assert status["review_history_count"] == 0
            assert host.reflection_auto.list_candidates() == []
            assert host.reflection_auto.batches() == []
            task = host.reflection_auto._task
            assert task is not None and not task.done()
        finally:
            await host.close()
        assert task.done()
        assert host.reflection_auto._task is None

    asyncio.run(exercise())


def test_host_r24_pilot_never_coexists_with_reflection_auto(standalone, tmp_path, monkeypatch):
    package = standalone.__package__
    r24_module = importlib.import_module(package + ".r24_host")
    closed = []

    class ThinkerStub:
        def start(self):
            pass

        async def close(self):
            closed.append(True)

    class PreparedStub:
        def build(self, _data_dir, _actor):
            return ThinkerStub()

    monkeypatch.setattr(r24_module, "prepare", lambda *args, **kwargs: PreparedStub())
    config = host_config(
        mode="off",
        auto=auto_settings(),
        extra={"demiurge_r24": {"enabled": True},
               "models": {
                   "default": {"model": "ordinary-chat-fixture",
                               "base_url": "http://127.0.0.1:1/v1"},
                   "reflection_auto": dict(DEDICATED_MODEL),
               }},
    )
    data = tmp_path / "host-off"
    db_path = data / "cyrene_memory.db"

    async def exercise():
        host = standalone.LocalChat(data, config)
        try:
            ensure_links_table(db_path)
            assert host.thinker is not None
            assert host.reflection_auto is None
            assert auto_tables(db_path) == []
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["status"] == "missing_authority"
            assert status["formal_consumed"] is False
        finally:
            await host.close()
        assert closed == [True]
        assert auto_tables(db_path) == []

    asyncio.run(exercise())


def test_host_restart_preserves_emergency_stop(standalone, tmp_path):
    data = tmp_path / "host"

    async def exercise():
        for cycle in range(2):
            host = standalone.LocalChat(data, host_config(auto=auto_settings()))
            try:
                ensure_links_table(data / "cyrene_memory.db")
                host.start()
                auto = host.reflection_auto
                if cycle == 0:
                    assert auto.emergency_stop("initialized") == "stopped"
                else:
                    await asyncio.sleep(0.1)
                    status = await host.dashboard(
                        "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
                    assert status["control_state"] == "stopped"
                    assert last_poll(data / "cyrene_memory.db", OWNER) is None
                    assert auto.start() == "running"
            finally:
                await host.close()

    asyncio.run(exercise())


def test_pilot_host_never_polls_or_opens_continuous_worker(standalone, tmp_path):
    data = tmp_path / "host"
    config = host_config(auto=auto_settings(pilot={
        "pairs": [[1, 2]], "epoch": 1, "owner": OWNER, "excluded_sessions": []}))

    async def exercise():
        for _ in range(2):
            host = standalone.LocalChat(data, config)
            try:
                ensure_links_table(data / "cyrene_memory.db")
                host.start()
                await asyncio.sleep(0.12)
                assert host.reflection_auto is not None
                assert host.reflection_auto._task is None
                assert host.reflection_auto.matrix_status()["control_state"] == "stopped"
                assert last_poll(data / "cyrene_memory.db", OWNER) is None
            finally:
                await host.close()

    asyncio.run(exercise())


def test_host_pilot_local_approval_end_to_end(standalone, tmp_path, monkeypatch):
    import json

    data = tmp_path / "host"
    config = host_config(auto=auto_settings(pilot={
        "pairs": [[3, 4]], "epoch": 1, "owner": OWNER, "excluded_sessions": []}))
    calls = []

    async def complete(messages, tools=None):
        assert tools is None
        calls.append(json.loads(messages[-1]["content"])["evidence"])
        return {"content": json.dumps({"outcome": "no_change", "reason": "无需调整",
                                       "candidates": []})}

    async def exercise():
        host = standalone.LocalChat(data, config)
        try:
            host.plugin.storage.append_chat_turn(OWNER, SESSION, "不应出现", "其他内容")
            host.plugin.storage.append_chat_turn(OWNER, SESSION, "合成问题", "合成回答")
            host.start()
            auto = host.reflection_auto
            monkeypatch.setattr(auto.model, "complete", complete)
            preview = auto.preview_pilot()
            host.plugin.storage.append_chat_turn(OWNER, SESSION, "新消息", "不进入本批")
            assert not calls
            result = await auto.run_pilot(preview["approval"])
            assert result["outcome"] == "no_change", result
            assert len(calls) == 1
            assert [x["text"] for x in calls[0]] == ["合成问题", "合成回答"]
            status = await host.dashboard(
                "GET", standalone.PAGE_API_PREFIX + "/reflection_auto_status", {}, None)
            assert status["control_state"] == "stopped"
            assert preview["approval"] not in str(status) and SESSION not in str(status)
        finally:
            await host.close()
        host = standalone.LocalChat(data, config)
        try:
            host.start()
            monkeypatch.setattr(host.reflection_auto.model, "complete", complete)
            assert (await host.reflection_auto.run_pilot(preview["approval"]))["model_calls"] == 0
            assert host.reflection_auto._task is None and len(calls) == 1
        finally:
            await host.close()

    asyncio.run(exercise())


@pytest.mark.parametrize(("action", "expected"), [
    ("accept", "accepted_for_followup"), ("reject", "rejected"),
])
def test_provider_envelope_pilot_review(standalone, tmp_path, monkeypatch, action, expected):
    """Keep the real ChatModel decoder and stub only its HTTP response."""
    import io
    import json

    data = tmp_path / "host"
    config = host_config(auto=auto_settings(max_batch_items=20, pilot={
        "pairs": [[i, i + 1] for i in range(1, 21, 2)], "epoch": 1,
        "owner": OWNER, "excluded_sessions": []}))
    marker = "synthetic-provider-only-marker"
    requests = []

    def respond(request, timeout):
        payload = json.loads(request.data)
        requests.append(payload)
        evidence = json.loads(payload["messages"][-1]["content"])["evidence"]
        assert len(evidence) == 20
        content = {"outcome": "proposed", "reason": "合成案例", "candidates": [{
            "category": "preference", "suggestion": "用户偏好蓝色", "rationale": "明确表达",
            "risk": "low", "counter": [],
            "support": [{"ref": evidence[0]["ref"], "quote": "喜欢蓝色"}],
        }]}
        message = {"role": "assistant", "content": json.dumps(content), "reasoning_content": marker}
        return io.BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    module = importlib.import_module(standalone.__package__ + ".standalone_model")
    monkeypatch.setattr(module, "build_opener", lambda *_: SimpleNamespace(open=respond))
    monkeypatch.delenv(DEDICATED_MODEL["api_key_env"], raising=False)

    async def exercise():
        host = standalone.LocalChat(data, config)
        try:
            for i in range(10):
                host.plugin.storage.append_chat_turn(OWNER, SESSION, f"我喜欢蓝色 {i}", f"好的 {i}")
            host.start()
            auto = host.reflection_auto
            approval = auto.preview_pilot()["approval"]
            result = await auto.run_pilot(approval)
            assert result["outcome"] == "candidate_stored", result
            candidate, = auto.list_candidates()
            assert candidate["review_status"] == "pending"
            review = auto.review_candidate(candidate["candidate_id"], action)
            assert review["review_status"] == expected and review["formal_consumed"] is False
            assert (await auto.run_pilot(approval))["model_calls"] == 0
            assert len(requests) == 1
            assert marker not in str([result, auto.matrix_status(), auto.review_history()])
            with sqlite3.connect(data / "cyrene_memory.db") as db:
                assert marker not in "\n".join(db.iterdump())
                assert db.execute("SELECT COUNT(*) FROM raw_logs WHERE is_reflected=0").fetchone()[0] == 20
        finally:
            await host.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("credential", [None, "", "   ", "bad\nheader", " bad", "非ASCII"])
def test_remote_credential_refused_before_pilot(standalone, tmp_path, monkeypatch, credential):
    """No remote dispatch, no reservation and no fallback to ordinary chat."""
    model = dict(DEDICATED_MODEL, base_url="https://example.invalid/v1")
    monkeypatch.setenv("CYRENE_MODEL_API_KEY", "ordinary-chat-fixture")
    if credential is not None:
        monkeypatch.setenv(model["api_key_env"], credential)
    config = host_config(auto=auto_settings(model=model, pilot={
        "pairs": [[1, 2]], "epoch": 1, "owner": OWNER, "excluded_sessions": []}))

    async def exercise():
        host = standalone.LocalChat(tmp_path / "host", config)
        try:
            host.plugin.storage.append_chat_turn(OWNER, SESSION, "蓝色", "好的")
            host.start()
            auto = host.reflection_auto
            assert auto is not None and auto.model is None
            assert host.reflection_auto_status()["status"] == "missing_model"
            with pytest.raises(ValueError, match="missing_model"):
                auto.preview_pilot()
            result = await auto.run_pilot("old-approval")
            assert result == {"outcome": "refused", "reason": "missing_model", "model_calls": 0}
            assert not auto.batches()
            with sqlite3.connect(auto.db_path) as db:
                for table in ("reflection_work", "reflection_source_items", "reflection_apply_receipts"):
                    assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        finally:
            await host.close()

    asyncio.run(exercise())


def test_pilot_binds_model_route_not_secret(standalone, tmp_path, monkeypatch):
    model = dict(DEDICATED_MODEL, base_url="https://example.invalid/v1")
    pilot = {"pairs": [[1, 2]], "epoch": 1, "owner": OWNER, "excluded_sessions": []}

    async def preview(route, value, first=False):
        monkeypatch.setenv(route["api_key_env"], value)
        config = host_config(auto=auto_settings(model=route, pilot=pilot))
        host = standalone.LocalChat(tmp_path / "host", config)
        try:
            if first:
                host.plugin.storage.append_chat_turn(OWNER, SESSION, "蓝色", "好的")
            auto = host.reflection_auto
            assert auto.model is not None
            result = auto.preview_pilot()
            assert not auto.batches()
            return result["approval"]
        finally:
            await host.close()

    async def exercise():
        original = await preview(model, "fixture-one", first=True)
        assert await preview(model, "fixture-two") == original
        for change in ({"base_url": "https://example.invalid/v2"}, {"model": "other"},
                       {"api_key_env": "CYRENE_OTHER_TEST_KEY"}):
            assert await preview({**model, **change}, "fixture-two") != original

    asyncio.run(exercise())
