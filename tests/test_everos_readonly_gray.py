import json
from pathlib import Path
from types import SimpleNamespace

from experiments.everos_adapter.adapter import AdapterConfig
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
