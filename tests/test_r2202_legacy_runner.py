"""Synthetic actual legacy runner tests (no provider/embedding API or host)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import types

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "acceptance"))
import stage3_acceptance as base

base.install_astrbot_stubs()
mod = base.load_plugin_module()
OWNER = "legacy-runner-synthetic"
RESULT = json.dumps({
    "l0": [{"category": "preference", "key": "tea", "value": "green tea"}],
    "l2": [{"content": "Synthetic lived experience", "sentiment": "neutral", "importance": 0.7}]
})


def make_run(tmp_path, result=RESULT):
    storage = mod.CyreneStorage(str(tmp_path / "synth.db"))
    auth = mod.ReflectionAuthority(storage.db_path)
    mode, epoch = auth.initialize_mode(OWNER, "legacy")
    storage.append_chat_turn(OWNER, "synthetic-session", "I prefer green tea", "Synthetic reply")
    selected = auth.select_legacy(OWNER)
    claim = auth.claim(OWNER, mode, epoch, "demo", selected["raw_ids"],
                       expected_manifest=selected["manifest"])
    calls = []
    async def provider(prompt, primary, fallback, retries, *, fence=None):
        fence()
        calls.append(prompt)
        return result
    runner = types.SimpleNamespace(storage=storage, reflection_authority=auth,
                                   _call_llm_with_retry=provider)
    return runner, claim, calls


def run(runner, claim=None, *, messages=None, batch=None):
    asyncio.run(mod.CyreneMemoryPlugin._run_reflection(
        runner, OWNER, [] if messages is None else messages, {}, batch, claim=claim))


def state(runner):
    with runner.storage._conn() as conn:
        return (
            conn.execute("SELECT COUNT(*) FROM l0_profile").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM l1_working").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM l2_events").fetchone()[0],
            list(conn.execute("SELECT is_reflected FROM raw_logs ORDER BY id")),
        )


def flags(runner):
    return [row[0] for row in state(runner)[3]]


def test_actual_runner_atomic_positive_and_replay(tmp_path):
    runner, claim, calls = make_run(tmp_path)
    run(runner, claim, messages=[{"role": "user", "content": "UNBOUND INPUT"}])
    assert len(calls) == 1 and "I prefer green tea" in calls[0] and "UNBOUND INPUT" not in calls[0]
    assert state(runner)[:3] == (1, 0, 1)
    assert flags(runner) == [1, 1]
    receipt = runner.reflection_authority.lookup_receipt(OWNER, "demo")
    assert receipt and receipt["raw_ids"] == claim["raw_ids"]
    assert [entry["kind"] for entry in receipt["effects"]] == ["l0_upsert", "l2_append"]
    assert all(entry["record_id"] > 0 for entry in receipt["effects"])
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (1, 0, 1)
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") == receipt


@pytest.mark.parametrize("result", [
    "", "not_json", "{broken}", '{"unrelated":[]}', '{"l0":[]}', '[]',
    '{"l0":[],"l0":[],"l2":[]}',
    json.dumps({"l0":[{"category":"preference","key":"tea","value":"green"}], "l2":[{"content":""}]}),
])
def test_bad_output_no_prefix_effects_or_consumption(tmp_path, result):
    runner, claim, calls = make_run(tmp_path, result)
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [0, 0]
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") is None
    run(runner, claim)
    assert len(calls) == 1  # HOLD, no model replay


def test_legacy_empty_result_is_valid_not_malformed(tmp_path):
    runner, claim, calls = make_run(tmp_path, '{"l0":[],"l2":[]}')
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [1, 1]
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") is not None


def test_old_unbound_batch_never_calls_provider_or_marks(tmp_path):
    runner, claim, calls = make_run(tmp_path)
    run(runner, messages=claim["materials"], batch="former-raw-batch")
    assert len(calls) == 0
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [0, 0]


def test_partial_callback_error_rolls_back_entire_runner(tmp_path, monkeypatch):
    runner, claim, calls = make_run(tmp_path)
    original = mod.apply_legacy_effects
    def effect(conn, owner, plan, vectors):
        original(conn, owner, plan, vectors)
        # These writes already executed on the actual connection but are not
        # committed. Simulate a late failure before flags/receipt.
        assert conn.execute("SELECT COUNT(*) FROM l0_profile").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM l2_events").fetchone()[0] == 1
        raise RuntimeError("synthetic late failure")
    monkeypatch.setattr(mod, "apply_legacy_effects", effect)
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [0, 0]
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") is None
    run(runner, claim)
    assert len(calls) == 1


def test_real_source_mutation_after_model_call_prevents_apply(tmp_path):
    runner, claim, calls = make_run(tmp_path)
    async def changed(prompt, *args, fence=None):
        calls.append(prompt)
        # Simulates external sanctioned source replacement, not a model SQL tool.
        with runner.storage._conn() as conn:
            conn.execute("UPDATE raw_logs SET content=? WHERE id=?", ("replacement", claim["raw_ids"][0]))
            conn.commit()
        return RESULT
    runner._call_llm_with_retry = changed
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [0, 0]
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") is None


@pytest.mark.parametrize("reflection,persisted,expected_calls", [
    ({}, None, 0),
    ({"mode": "off", "enabled": True, "trigger_count": 2}, None, 0),
    ({"enabled": True, "trigger_count": 2}, None, 1),
    ({"mode": "legacy", "trigger_count": 2}, "off", 0),
    ({"mode": "legacy", "trigger_count": 2}, "thinker_review", 0),
    ({"mode": "thinker_review", "enabled": True, "trigger_count": 2}, None, 0),
])
def test_actual_response_hook_uses_only_configured_and_persisted_legacy(tmp_path, reflection,
                                                                 persisted, expected_calls):
    storage = mod.CyreneStorage(str(tmp_path / "hook.db"))
    auth = mod.ReflectionAuthority(storage.db_path)
    if persisted is not None:
        auth.initialize_mode(OWNER, persisted)
    tasks = []
    calls = []
    async def provider(prompt, *_args, fence=None):
        fence()
        calls.append(prompt)
        return RESULT
    runner = types.SimpleNamespace(
        storage=storage, reflection_authority=auth, config={"reflection": reflection},
        inject_enabled=True,
        _apply_pilot_direct_response=lambda *a: None,
        _is_private_chat=lambda e: True,
        _is_cron_event=lambda e: False,
        _is_system_wake=lambda text: False,
        _spawn_event_embed=lambda *a: None,
        _extract_facts=lambda *a: None,
        _track=tasks.append, _call_llm_with_retry=provider,
    )
    runner._run_reflection = types.MethodType(mod.CyreneMemoryPlugin._run_reflection, runner)
    async def hook():
        event = base.FakeEvent(sender_id=OWNER, session_id="synthetic-hook-session")
        event.message_str = "I prefer green tea"
        response = types.SimpleNamespace(completion_text="Synthetic reply")
        await mod.CyreneMemoryPlugin.on_llm_response(runner, event, response)
        await asyncio.gather(*tasks)
    asyncio.run(hook())
    assert len(calls) == expected_calls
    assert state(runner)[:3] == (expected_calls, 0, expected_calls)
    assert flags(runner) == [expected_calls, expected_calls]
    if persisted:
        assert auth.get_mode(OWNER)[0] == persisted


@pytest.mark.parametrize("alias,canonical", [
    ("environment", "environment"), (" ENVIRONMENT ", "environment"), ("env", "environment"),
    ("preference", "preference"), (" PREF ", "preference"), ("preference/quality", "preference"),
    ("identity", "identity"), ("IDENT", "identity"),
    ("relationship", "relationship"), ("ReLaT", "relationship"),
])
def test_legacy_category_aliases_commit_canonical_only(tmp_path, alias, canonical):
    result = json.dumps({
        "l0": [{"category": alias, "key": "synthetic_key", "value": "synthetic value"}],
        "l2": [],
    })
    runner, claim, calls = make_run(tmp_path, result)
    run(runner, claim)
    assert len(calls) == 1
    assert flags(runner) == [1, 1]
    with runner.storage._conn() as conn:
        assert list(tuple(row) for row in conn.execute("SELECT category,key,value FROM l0_profile")) == [
            (canonical, "synthetic_key", "synthetic value"),
        ]
    receipt = runner.reflection_authority.lookup_receipt(OWNER, "demo")
    assert receipt and receipt["effects"][0]["kind"] == "l0_upsert"


@pytest.mark.parametrize("category", [
    "unrelated", "confidential", "envelope", "prefabricated", "unidentified",
    "preference/identity", "environment/preference/identity", "taboo", "unknown",
    "not preference", "preference_other", "preferences?",
    "", 7, None, ["preference"],
])
def test_legacy_category_rejection_atomic_no_effects_or_consumption(tmp_path, category):
    # A valid L0 prefix and L2 suffix ensure invalid category aborts *all* effects.
    result = json.dumps({
        "l0": [
            {"category": "preference", "key": "valid_prefix", "value": "synthetic value"},
            {"category": category, "key": "invalid_category", "value": "synthetic value"},
        ],
        "l2": [{"content": "synthetic experience", "importance": 0.7, "sentiment": "neutral"}],
    })
    runner, claim, calls = make_run(tmp_path, result)
    run(runner, claim)
    assert len(calls) == 1
    assert state(runner)[:3] == (0, 0, 0)
    assert flags(runner) == [0, 0]
    assert runner.reflection_authority.lookup_receipt(OWNER, "demo") is None
    run(runner, claim)
    assert len(calls) == 1
