"""Host-mode compatibility and persisted authority: synthetic databases only."""
import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reflection_config import configured_reflection_mode, old_thinker_reflection_enabled


@pytest.mark.parametrize("cfg,thinker,expected", [
    ({}, False, "off"),
    ({"enabled": False}, False, "off"),
    ({"enabled": True}, False, "legacy"),
    ({"enabled": True, "mode": ""}, True, "legacy"),
    ({"enabled": False}, True, "thinker_review"),
    ({"enabled": True, "mode": "off"}, True, "off"),
    ({"enabled": True, "mode": "thinker_review"}, True, "thinker_review"),
    ({"mode": "legacy"}, False, "legacy"),
    ({"mode": "invalid", "enabled": True}, True, "off"),
    ({"enabled": "true"}, True, "off"),
    ({"mode": []}, False, "off"),
    (None, True, "off"),
])
def test_config_resolution(cfg, thinker, expected):
    assert configured_reflection_mode(cfg, thinker_enabled=thinker) == expected


def test_schema_preserves_saved_legacy_flag_but_defaults_off():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8-sig"))
    entries = schema["reflection"]["items"]
    defaults = {k: entries[k]["default"] for k in ("mode", "enabled")}
    assert configured_reflection_mode(defaults) == "off"
    assert configured_reflection_mode({**defaults, "enabled": True}) == "legacy"


def test_old_thinker_requires_explicit_enabled_scheduler():
    old = {"enabled": True, "reflection": {"enabled": True}, "scheduler": {"enabled": True}}
    assert old_thinker_reflection_enabled(old)
    assert not old_thinker_reflection_enabled({**old, "scheduler": {}})
    assert not old_thinker_reflection_enabled({**old, "enabled": False})
    assert not old_thinker_reflection_enabled({**old, "reflection": {"enabled": "yes"}})


def _settings(mode=None):
    memory = {
        "embedding": {"enabled": False},
        "memory_injection": {"enabled": False},
    }
    if mode is not None:
        memory["reflection"] = {"mode": mode}
    return {
        "owner_user_id": "synthetic-owner", "subject_id": "synthetic-owner",
        "memory": memory,
    }


def _make_chat(data_dir, config):
    import standalone
    return standalone.LocalChat(data_dir, config)


def test_host_initial_seed_default_off_and_mismatch_does_not_switch(tmp_path):
    first = _make_chat(tmp_path, {})
    try:
        owner = first.actor
        authority = first.plugin.reflection_authority
        assert authority.get_mode(owner)[0] == "off"
        assert first.reflection_mode == "off"
    finally:
        asyncio.run(first.close())
    # A different configuration is not authority to switch persisted mode.
    new = _make_chat(tmp_path, {"memory": {"reflection": {"mode": "legacy"}}})
    try:
        assert new.reflection_mode == "off"
        assert new.plugin.config["reflection"]["enabled"] is False
        assert new.plugin.reflection_authority.get_mode(owner)[0] == "off"
        assert new.history("a" * 32) == []
    finally:
        asyncio.run(new.close())


def test_host_restarts_and_explicit_cas_mode_switch(tmp_path):
    config = _settings("legacy")
    first = _make_chat(tmp_path, config)
    try:
        auth = first.plugin.reflection_authority
        assert first.reflection_mode == "legacy"
        mode, epoch = auth.get_mode(first.actor)
        assert mode == "legacy"
    finally:
        asyncio.run(first.close())

    other = _make_chat(tmp_path, _settings("thinker_review"))
    try:
        assert other.reflection_mode == "off"
        assert other.plugin.reflection_authority.get_mode(other.actor) == (mode, epoch)
        # This trusted operator action is not performed by host startup.
        new_epoch = other.plugin.reflection_authority.switch_mode(other.actor, "thinker_review", epoch)
    finally:
        asyncio.run(other.close())

    next_host = _make_chat(tmp_path, _settings("thinker_review"))
    try:
        assert next_host.reflection_mode == "thinker_review"
        assert next_host.plugin.reflection_authority.get_mode(next_host.actor) == ("thinker_review", new_epoch)
        assert next_host.plugin.config["reflection"]["enabled"] is False
    finally:
        asyncio.run(next_host.close())


def test_old_explicit_legacy_flag_is_compatible_on_fresh_owner(tmp_path):
    config = _settings()
    config["memory"]["reflection"] = {"enabled": True}
    host = _make_chat(tmp_path, config)
    try:
        assert host.reflection_mode == "legacy"
        assert host.plugin.reflection_authority.get_mode(host.actor)[0] == "legacy"
    finally:
        asyncio.run(host.close())


def test_nonreflection_thinker_not_disabled_by_mode_conflict(tmp_path, monkeypatch):
    import standalone
    package = standalone.__package__
    thinker_module = importlib.import_module(package + ".thinker")
    calls = []
    class Stub:
        async def close(self): pass
    def fake_build(directory, actor, opts, models, **kwargs):
        calls.append((opts, kwargs))
        return Stub()
    monkeypatch.setattr(thinker_module, "build", fake_build)
    host = _make_chat(tmp_path, _settings("legacy"))
    asyncio.run(host.close())
    config = _settings("thinker_review")
    config["thinker"] = {"enabled": True, "reflection": {"enabled": True}}
    conflict = _make_chat(tmp_path, config)
    try:
        assert conflict.thinker is not None
        opts, kwargs = calls[-1]
        assert opts["reflection"] == {}
        assert kwargs["reflection_authority"] is None
        assert conflict.plugin.reflection_authority.get_mode(conflict.actor)[0] == "legacy"
    finally:
        asyncio.run(conflict.close())


def test_old_review_settings_seed_shared_authority_only_when_legacy_disabled(tmp_path, monkeypatch):
    import standalone
    thinker_module = importlib.import_module(standalone.__package__ + ".thinker")
    calls = []
    class Stub:
        async def close(self): pass
    def fake_build(directory, actor, opts, models, **kwargs):
        calls.append((opts, kwargs))
        return Stub()
    monkeypatch.setattr(thinker_module, "build", fake_build)
    config = _settings()
    config["memory"]["reflection"] = {"enabled": False}
    config["thinker"] = {"enabled": True, "scheduler": {"enabled": True},
                         "reflection": {"enabled": True}}
    host = _make_chat(tmp_path, config)
    try:
        assert host.reflection_mode == "thinker_review"
        assert host.plugin.reflection_authority.get_mode(host.actor)[0] == "thinker_review"
        opts, kwargs = calls[-1]
        assert opts["reflection"] == {"enabled": True}
        assert kwargs["reflection_authority"] is host.plugin.reflection_authority
        assert host.plugin.config["reflection"]["enabled"] is False
    finally:
        asyncio.run(host.close())
