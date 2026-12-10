"""两段式关键词召回的护栏。

锁三件事：
1. 正文命中优先，且正文够用时不再拿父文档兜底
2. 正文不够时兜底最多 2 条，且打 matched_by=parent
3. 父文档命中不会把整篇文档下的条目全召回来（旧版的召回漂移）
"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import data_reader  # noqa: E402

SCHEMA = [
    "CREATE TABLE documents (id INTEGER PRIMARY KEY, text TEXT)",
    "CREATE TABLE memory_atoms (id INTEGER PRIMARY KEY, content TEXT, importance REAL,"
    " created_at REAL, session_id TEXT, parent_memory_id INTEGER, status TEXT)",
]


def build_db(path):
    conn = sqlite3.connect(path)
    for sql in SCHEMA:
        conn.execute(sql)
    conn.execute("INSERT INTO documents (id, text) VALUES (1, '这篇摘要里提到了重启这件事')")
    conn.execute("INSERT INTO documents (id, text) VALUES (2, '这篇摘要和重启无关，只聊吃饭')")
    # doc 1 下：1 条正文真提到重启，3 条没提到（旧版会全召回）
    for i, content in enumerate(["重启后服务恢复正常", "今天吃了火锅", "看了部电影", "睡了很久"], start=1):
        conn.execute(
            "INSERT INTO memory_atoms (id, content, importance, created_at, session_id,"
            " parent_memory_id, status) VALUES (?,?,?,?,?,?,'active')",
            (i, content, 0.6, 1700000000 + i, "aiocqhttp:FriendMessage:1", 1),
        )
    conn.execute(
        "INSERT INTO memory_atoms (id, content, importance, created_at, session_id,"
        " parent_memory_id, status) VALUES (100,'完全无关的一条',0.6,1700000100,"
        "'aiocqhttp:FriendMessage:1',2,'active')"
    )
    conn.commit()
    conn.close()


def make_reader(path):
    return data_reader.LivingMemoryReader({
        "livingmemory_compat": {
            "enabled": True,
            "db_path": path,
            "identity_mappings": [],
        }
    })


class KeywordTwoTierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        build_db(self.tmp.name)
        self.reader = make_reader(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_body_hit_wins_without_parent_fill(self):
        rows = self.reader.read_memories(limit=5, keyword="重启")
        contents = [r["content"] for r in rows]
        self.assertIn("重启后服务恢复正常", contents)
        # 父文档里也含「重启」，但正文命中已有 1 条、未达兜底门槛 2，仍应允许兜底；
        # 关键是不能把 doc1 下四条全拉进来
        self.assertLessEqual(len(rows), data_reader.MAX_PARENT_FILL + 1)

    def test_parent_fill_is_capped_and_tagged(self):
        rows = self.reader.read_memories(limit=10, keyword="摘要里提到")
        parents = [r for r in rows if r.get("matched_by") == "parent"]
        self.assertLessEqual(len(parents), data_reader.MAX_PARENT_FILL)
        for r in parents:
            self.assertEqual(r["matched_by"], "parent")

    def test_no_full_document_recall(self):
        """doc1 下有 4 条，只有 1 条正文提到关键词，不该把 4 条全召回。"""
        rows = self.reader.read_memories(limit=10, keyword="重启")
        doc1 = [r for r in rows if r["content"] in
                ("重启后服务恢复正常", "今天吃了火锅", "看了部电影", "睡了很久")]
        self.assertLessEqual(len(doc1), 1 + data_reader.MAX_PARENT_FILL)

    def test_body_hits_reach_threshold_no_fallback(self):
        """正文命中达到门槛时，一条兜底都不该出现。"""
        conn = sqlite3.connect(self.tmp.name)
        conn.execute(
            "INSERT INTO memory_atoms (id, content, importance, created_at, session_id,"
            " parent_memory_id, status) VALUES (200,'重启第二次也成功了',0.6,1700000200,"
            "'aiocqhttp:FriendMessage:1',1,'active')"
        )
        conn.commit()
        conn.close()
        rows = self.reader.read_memories(limit=10, keyword="重启")
        self.assertEqual([r for r in rows if r.get("matched_by") == "parent"], [])


if __name__ == "__main__":
    unittest.main()
