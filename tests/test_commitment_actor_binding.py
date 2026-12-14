"""候选归属绑定到发起账号：同一主体换会话可确认，换账号不能代确认。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "acceptance"))
sys.path.insert(0, str(HERE.parent))

import stage3_acceptance as base

base.install_astrbot_stubs()
plugin_mod = base.load_plugin_module()

NAMESPACE = "synthetic-instance"
ACTOR_A = "100000001"
ACTOR_B = "100000002"
SUBJECT = "subject-a"
# 两个账号映射到同一个记忆主体，用来验证「换账号不能代确认」
MAPPING = {NAMESPACE: {ACTOR_A: SUBJECT, ACTOR_B: SUBJECT}}


def config(db_path: str) -> dict:
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": False},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "commitment_db": db_path,
        "commitment_subject_map": json.dumps(MAPPING),
    }


class _Result:
    def __init__(self, text: str) -> None:
        self.text = text
        self.chain = [types.SimpleNamespace(text=text)]


def event(content: str, *, session: str, actor: str = ACTOR_A, platform: str = NAMESPACE):
    item = base.FakeEvent(
        sender_id=actor,
        sender_name="Synthetic",
        session_id=session,
        platform_id=platform,
        message_type="FriendMessage",
    )
    item.message_str = content
    item.plain_result = lambda text: _Result(text)
    return item


def _make_plugin(case: unittest.TestCase, mapping=None):
    directory = Path(case.enterContext(tempfile.TemporaryDirectory()))
    core_db = directory / "core.db"
    core_db.touch()  # Core 只认已存在的库文件，空库也行
    cfg = config(str(core_db))
    if mapping is not None:
        cfg["commitment_subject_map"] = json.dumps(mapping)
    # 插件库和 Core 库独立；仅构造插件时覆盖环境，不使用宿主默认库。
    with patch.dict(os.environ, CYRENE_DB=str(directory / "plugin.db")):
        plugin = plugin_mod.CyreneMemoryPlugin(types.SimpleNamespace(), cfg)
    if plugin.commitments is not None:
        case.addCleanup(plugin.commitments.close)
    return plugin


def say(plugin, command: str, *, session: str, actor: str = ACTOR_A, platform: str = NAMESPACE):
    ev = event(command, session=session, actor=actor, platform=platform)
    name = "/" + command.strip().split()[0].lstrip("/")
    handler = {
        "/cyrene_commit": plugin.cyrene_commit,
        "/cyrene_confirm": plugin.cyrene_confirm,
        "/cyrene_commitments": plugin.cyrene_commitments,
    }[name]

    async def run():
        return [r.text async for r in handler(ev)]

    return asyncio.run(run())


class CrossActorConfirmTest(unittest.TestCase):
    def setUp(self):
        self.plugin = _make_plugin(self)

    def test_other_actor_cannot_confirm(self):
        out = say(self.plugin, "/cyrene_commit 周六把志愿时长证明交了", session="session-A")
        self.assertIn("待确认候选", out[0])
        candidate = out[0].split("待确认候选 ")[1].split("\n")[0].strip()

        # B 与 A 映射到同一主体，但账号不同：不能代确认
        denied = say(
            self.plugin,
            f"/cyrene_confirm {candidate}",
            session="session-B",
            actor=ACTOR_B,
        )
        self.assertIn("拒绝", denied[0])

        # 确认前的库仍是空的
        empty = say(self.plugin, "/cyrene_commitments 志愿", session="session-B", actor=ACTOR_B)
        self.assertIn("没有找到", empty[0])

    def test_same_actor_other_session_can_confirm(self):
        out = say(self.plugin, "/cyrene_commit 周六把志愿时长证明交了", session="session-A")
        candidate = out[0].split("待确认候选 ")[1].split("\n")[0].strip()
        ok = say(self.plugin, f"/cyrene_confirm {candidate}", session="session-B")
        self.assertIn("已确认承诺", ok[0])
        found = say(self.plugin, "/cyrene_commitments 志愿", session="session-B")
        self.assertIn("周六把志愿时长证明交了", found[0])


class CrossPlatformConfirmTest(unittest.TestCase):
    """两个平台里发送者 ID 恰好相同，也不能互相代确认。"""

    def setUp(self):
        # 两个平台各有一个同 ID 账号，映射到同一主体
        mapping = {
            "platform-one": {ACTOR_A: SUBJECT},
            "platform-two": {ACTOR_A: SUBJECT},
        }
        self.plugin = _make_plugin(self, mapping)

    def test_other_platform_cannot_confirm(self):
        out = say(
            self.plugin,
            "/cyrene_commit 周六把志愿时长证明交了",
            session="session-A",
            platform="platform-one",
        )
        self.assertIn("待确认候选", out[0])
        candidate = out[0].split("待确认候选 ")[1].split("\n")[0].strip()

        denied = say(
            self.plugin,
            f"/cyrene_confirm {candidate}",
            session="session-A",
            platform="platform-two",
        )
        self.assertIn("拒绝", denied[0])

        # 原平台仍可确认
        ok = say(
            self.plugin,
            f"/cyrene_confirm {candidate}",
            session="session-B",
            platform="platform-one",
        )
        self.assertIn("已确认承诺", ok[0])


if __name__ == "__main__":
    unittest.main()
