"""LivingMemory 读取及提示词格式化的合成冒烟测试；导入本文件不打开数据库。"""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class ReaderSmokeTest(unittest.TestCase):
    def test_only_mapped_active_memory_reaches_prompt(self):
        from data_reader import LivingMemoryReader

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = directory / "archive.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE documents (id INTEGER PRIMARY KEY, text TEXT);
                CREATE TABLE memory_atoms (
                    id INTEGER PRIMARY KEY, content TEXT, importance REAL,
                    created_at REAL, session_id TEXT, parent_memory_id INTEGER, status TEXT
                );
                INSERT INTO memory_atoms VALUES
                    (1, 'synthetic-visible', 0.8, 1700000000, 'fixture:alpha', NULL, 'active'),
                    (2, 'synthetic-other', 0.9, 1700000001, 'fixture:beta', NULL, 'active'),
                    (3, 'synthetic-old', 0.9, 1700000002, 'fixture:alpha', NULL, 'inactive');
            """)

        reader = LivingMemoryReader({
            "livingmemory_compat": {
                "enabled": True,
                "db_path": str(db),
                "identity_mappings": ["fixture:alpha"],
            }
        })
        memories = reader.read_memories(limit=5)
        self.assertEqual([item["id"] for item in memories], [1])
        prompt = reader.format_for_prompt(memories)
        self.assertIn("synthetic-visible", prompt)
        self.assertNotIn("synthetic-other", prompt)
        self.assertNotIn("synthetic-old", prompt)


if __name__ == "__main__":
    unittest.main()
