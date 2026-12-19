"""Regression: pilot integration must keep production allowlist semantics."""

from __future__ import annotations

import os

from remote_memory import RemoteMemory

TOKEN = "a" * 40


class FakeEvent:
    def __init__(self, platform, sender, umo=""):
        self.platform = platform
        self.sender = sender
        self.unified_msg_origin = umo

    def get_message_type(self):
        return "FriendMessage"

    def get_platform_id(self):
        return self.platform

    def get_sender_id(self):
        return self.sender

    def get_session_id(self):
        return "private-main"

    def get_extra(self, *_args, **_kwargs):
        return None

    def set_extra(self, *_args, **_kwargs):
        return None


def _mem(**overrides):
    old = os.environ.get("CYRENE_ASTRBOT_BRIDGE_TOKEN")
    os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"] = TOKEN
    try:
        config = {
            "endpoint": "http://127.0.0.1:8765",
            "platform_id": "pilot-platform",
            "platform_ids": ["pilot-platform"],
            "sender_id": "owner",
            "sender_ids": ["owner"],
        }
        config.update(overrides)
        return RemoteMemory(config)
    finally:
        if old is None:
            os.environ.pop("CYRENE_ASTRBOT_BRIDGE_TOKEN", None)
        else:
            os.environ["CYRENE_ASTRBOT_BRIDGE_TOKEN"] = old


def test_unlisted_webchat_and_astrbot_are_rejected():
    mem = _mem()
    assert mem.identity(FakeEvent("webchat", "astrbot")) is None
    assert mem.identity(FakeEvent("pilot-platform", "astrbot")) is None
    assert mem.identity(FakeEvent("pilot-platform", "owner")) == {
        "platform_id": "pilot-platform",
        "sender_id": "owner",
        "session_id": "private-main",
    }


def test_configured_allowlist_entries_still_work():
    mem = _mem(platform_ids=["pilot-platform", "webchat"], sender_ids=["owner", "astrbot"])
    assert mem.identity(FakeEvent("webchat", "astrbot")) == {
        "platform_id": "webchat",
        "sender_id": "owner",
        "session_id": "private-main",
    }
    assert mem.identity(FakeEvent("pilot-platform", "owner")) is not None


def test_defaults_do_not_add_implicit_webchat_or_astrbot():
    mem = _mem(platform_id="custom_platform", platform_ids=[], sender_id="owner", sender_ids=[])
    assert mem.identity(FakeEvent("webchat", "astrbot")) is None
    assert mem.identity(FakeEvent("custom_platform", "owner")) is not None
