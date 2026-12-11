"""承诺入口的两条守门规则：群聊一律拒绝，卸载时关闭 Core 句柄。"""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "acceptance"))
sys.path.insert(0, str(HERE.parent))

import stage3_acceptance as base

base.install_astrbot_stubs()
plugin_mod = base.load_plugin_module()


class _Event:
    """只实现 _commit_identity 会用到的那几个字段。"""

    def __init__(self, umo: str, sender: str = "100000001") -> None:
        self.unified_msg_origin = umo
        self.message_str = "/cyrene_commitments"
        self.message_obj = types.SimpleNamespace(timestamp=1700000000, sender=None)
        self._sender = sender
        self.platform_id = "synthetic-instance"

    def get_sender_id(self):
        return self._sender

    def get_platform_id(self):
        return self.platform_id

    def get_session_id(self):
        return "session-g"

    def plain_result(self, text):
        return text


class _StubCommitments:
    def __init__(self) -> None:
        self.closed = False

    def resolve_subject(self, namespace, actor):
        return "subject-a"

    def close(self):
        self.closed = True


def _bare_plugin(commitments):
    plugin = object.__new__(plugin_mod.CyreneMemoryPlugin)
    plugin.commitments = commitments
    return plugin


class CommitmentGuardTest(unittest.TestCase):
    def test_group_chat_is_refused(self):
        plugin = _bare_plugin(_StubCommitments())
        event = _Event("synthetic:FriendMessage:group:123")
        self.assertIsNone(plugin._commit_identity(event))

        async def collect():
            return [x async for x in plugin.cyrene_commitments(event)]

        replies = asyncio.run(collect())
        self.assertEqual(len(replies), 1)
        self.assertNotIn("已确认承诺", replies[0])

    def test_private_chat_passes(self):
        plugin = _bare_plugin(_StubCommitments())
        event = _Event("synthetic:FriendMessage:session-g")
        ident = plugin._commit_identity(event)
        self.assertIsNotNone(ident)
        self.assertEqual(ident[0], "subject-a")

    def test_terminate_closes_entry(self):
        commitments = _StubCommitments()
        plugin = _bare_plugin(commitments)
        plugin._bg_tasks = set()
        plugin._qvec_cache = {}
        asyncio.run(plugin.terminate())
        self.assertTrue(commitments.closed)
        self.assertIsNone(plugin.commitments)


if __name__ == "__main__":
    unittest.main()
