"""承诺入口的逐步验收：登记 → 确认前为空 → 确认 → 重开进程 → 换会话找回 → 换身份查空。"""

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
SUBJECT_A = "subject-a"
SUBJECT_B = "subject-b"
MAPPING = {NAMESPACE: {ACTOR_A: SUBJECT_A, ACTOR_B: SUBJECT_B}}


def run(coro):
    return asyncio.run(coro)


def config(db_path: str) -> dict:
    return {
        "livingmemory_compat": {"enabled": False},
        "memory_injection": {"enabled": False},
        "embedding": {"enabled": False},
        "reflection": {"enabled": False},
        "core_shadow_enable": False,
        "core_recall_pilot_enable": False,
        "core_shadow_db": db_path,
        "core_shadow_subject_map": json.dumps(MAPPING),
    }


class _Result:
    """最小化的 plain_result 返回值：带 .text 便于断言。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.chain = [types.SimpleNamespace(text=text)]


def event(content: str, *, session: str, actor: str = ACTOR_A):
    item = base.FakeEvent(
        sender_id=actor,
        sender_name="Synthetic",
        session_id=session,
        platform_id=NAMESPACE,
        message_type="FriendMessage",
    )
    item.message_str = content
    item.plain_result = lambda text: _Result(text)  # type: ignore[attr-defined]
    return item


def say(plugin, content: str, *, session: str, actor: str = ACTOR_A) -> list[str]:
    async def collect():
        return [r async for r in plugin_call(plugin, content, session, actor)]

    return run(collect())


async def _iter(plugin, content: str, session: str, actor: str):
    ev = event(content, session=session, actor=actor)
    command = content.split(maxsplit=1)[0]
    handler = {
        "/cyrene_commit": plugin.cyrene_commit,
        "/cyrene_confirm": plugin.cyrene_confirm,
        "/cyrene_commitments": plugin.cyrene_commitments,
    }[command]
    async for result in handler(ev):
        yield getattr(result, "text", str(result))


def plugin_call(plugin, content, session, actor):
    return _iter(plugin, content, session, actor)


class CommitmentWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="commitment-wiring-")))
        self.db = str(directory / "core.db")
        from cyrene_mind.runtime import build_runtime

        build_runtime(self.db).close()  # 建表，模拟一个空的隔离 Core 库
        with patch.dict(os.environ, CYRENE_DB=str(directory / "plugin.db")):
            self.plugin = plugin_mod.CyreneMemoryPlugin(types.SimpleNamespace(), config(self.db))

    def tearDown(self) -> None:
        if getattr(self.plugin, "commitments", None) is not None:
            self.plugin.commitments.close()

    def test_full_flow(self) -> None:
        # 1. 会话 A 登记一句承诺，拿到待确认候选
        out = say(self.plugin, "/cyrene_commit 我计划周六把志愿时长证明交了", session="session-A")
        self.assertIn("待确认候选", out[0])
        candidate_id = out[0].split("待确认候选 ", 1)[1].split("\n", 1)[0].strip()

        # 2. 确认前查询为空
        out = say(self.plugin, "/cyrene_commitments 志愿", session="session-A")
        self.assertIn("没有找到已确认的承诺", out[0])

        # 3. 另一个身份既不能确认这条候选
        out = say(
            self.plugin,
            f"/cyrene_confirm {candidate_id}",
            session="session-B0",
            actor=ACTOR_B,
        )
        self.assertIn("拒绝确认", out[0])

        # 4. 同一授权身份显式确认
        out = say(self.plugin, f"/cyrene_confirm {candidate_id}", session="session-A")
        self.assertIn("已确认承诺", out[0])

        # 5. 重启运行 Core 的进程：重建入口，候选表清空，承诺仍在库里
        self.plugin.commitments.close()
        self.plugin.commitments = self.plugin._build_commitment_entry(config(self.db))

        # 6. 同一身份换会话 B 找回，并回查会话 A 的原话出处
        out = say(self.plugin, "/cyrene_commitments 志愿", session="session-B")
        self.assertIn("周六把志愿时长证明交了", out[0])
        self.assertIn("session-A#", out[0])

        # 7. 另一个测试身份查不到这条承诺
        out = say(self.plugin, "/cyrene_commitments 志愿", session="session-B", actor=ACTOR_B)
        self.assertIn("没有找到已确认的承诺", out[0])


if __name__ == "__main__":
    unittest.main()
