import json
from pathlib import Path
from types import SimpleNamespace

from experiments.everos_adapter.adapter import AdapterConfig, EverOSAdapter, SourceMap
import everos_gray


class Event:
    def __init__(self, umo, platform="093", session="demo-owner"):
        self.unified_msg_origin = umo
        self._platform = platform
        self._session = session
    def get_platform_id(self): return self._platform
    def get_session_id(self): return self._session


def test_qq_and_bridged_chatui_share_identity_but_other_projects_do_not():
    qq = Event("demo-instance:FriendMessage:demo-owner")
    chatui = Event("demo-instance:FriendMessage:demo-owner", platform="webchat", session="webchat!astrbot!x")
    project = Event("webchat:FriendMessage:webchat!astrbot!other", platform="webchat", session="webchat!astrbot!other")
    assert everos_gray.identity_key(qq) == everos_gray.identity_key(chatui) == "demo-instance:FriendMessage:demo-owner"
    assert everos_gray.identity_key(project) != everos_gray.identity_key(qq)
    allowed = ("demo-instance:FriendMessage:demo-owner",)
    assert everos_gray.route_allowed(allowed, everos_gray.identity_key(qq))
    assert everos_gray.route_allowed(allowed, everos_gray.identity_key(chatui))
    assert not everos_gray.route_allowed(allowed, everos_gray.identity_key(project))


def test_readonly_defaults_and_context_budget_and_dedupe(tmp_path):
    cfg = AdapterConfig()
    assert cfg.writes_enabled is False and cfg.max_injection_chars == 3500
    raw = "第一段\n重复\n重复\n" + "长" * 500
    ctx = everos_gray.prepare_context(raw, max_chars=120)
    assert len(ctx) <= 120
    assert everos_gray.LATEST_DECISION_RULE in ctx
    assert ctx.count("重复") == 1
    assert everos_gray.prepare_context("", max_chars=120) == ""


def test_observe_is_low_cost_jsonl(tmp_path):
    target = tmp_path / "obs.jsonl"
    everos_gray.observe(target, {"umo": "demo-instance:FriendMessage:demo-owner", "sources": 2, "injection_chars": 88})
    everos_gray.observe("", {"ignored": True})
    rows = [json.loads(x) for x in target.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["umo"].endswith("demo-owner") and rows[0]["injection_chars"] == 88


def test_natural_experience_fallback_is_opt_in():
    assert AdapterConfig().natural_experience_fallback is False
    assert AdapterConfig(natural_experience_fallback=True).natural_experience_fallback is True


def test_merge_budget_never_squeezes_original_memory():
    everos = "EVEROS-" + "甲" * 3000
    cyrene = "CYRENE-旧记忆-" + "乙" * 1200
    merged = everos_gray.merge_contexts(everos, cyrene, max_chars=3500)
    assert len(merged) <= 3500
    assert "EVEROS-" in merged and "CYRENE-旧记忆-" in merged
    assert len(merged) > 1000


def test_merge_budget_gives_short_original_memory_a_place():
    everos = "E" * 4000
    cyrene = "C"  # tiny but unique
    merged = everos_gray.merge_contexts(everos, cyrene, max_chars=60)
    assert len(merged) <= 60
    assert "C" in merged and "E" in merged
    only_second = everos_gray.merge_contexts("", "SECOND-" + "x" * 200, max_chars=50)
    assert len(only_second) <= 50 and only_second.startswith("SECOND-")


def test_session_routes_compatible_with_umo_gate():
    umo = "demo-instance:FriendMessage:demo-owner"
    legacy = "session-owner"
    assert everos_gray.resolve_route_key((umo,), umo, legacy) == umo
    assert everos_gray.resolve_route_key(("session-",), umo, legacy) == legacy
    routes = {umo: ["experience"]}
    assert everos_gray.resolve_route_key(("other-",), umo, legacy, routes) == umo
    legacy_routes = {legacy: ["experience"]}
    assert everos_gray.resolve_route_key(("other-",), umo, legacy, legacy_routes) == legacy
    other_routes = {"someone-else": ["experience"]}
    assert everos_gray.resolve_route_key((umo,), umo, legacy, other_routes) == ""
    assert everos_gray.resolve_route_key((umo,), "webchat:FriendMessage:other", "other") == ""
    assert everos_gray.resolve_route_key((umo,), "webchat:FriendMessage:other", "other") == ""


def test_adapter_writes_field_uses_real_counter(tmp_path):
    cfg = AdapterConfig(
        enabled=True, writes_enabled=False, base_url="http://unused",
        user_id="u", app_id="a", experience_project="p",
        natural_experience_fallback=True, allowed_prefixes=("demo:",),
    )
    ad = EverOSAdapter(cfg, source_map=SourceMap(tmp_path / "map.json"))

    def fake_experience(query):
        ad.metrics["everos_writes"] += 1
        return "CTX", ["everos://episode/x"], {"status": 200, "hit_count": 1}

    ad._experience_context = fake_experience
    result = ad.answer_context("demo:FriendMessage:owner", "普通自然交流")
    assert result["enabled"] is True and result["route"] == "experience"
    assert result["writes"] == 1


def test_adapter_is_instantiated_only_in_standalone_entry():
    root = Path(__file__).resolve().parents[1]
    main_src = (root / "main.py").read_text(encoding="utf-8")
    standalone_src = (root / "standalone_app.py").read_text(encoding="utf-8")
    assert "EverOSAdapter(" not in main_src
    assert standalone_src.count("EverOSAdapter(cfg)") == 1
