"""真实 SQLite 读写，全部使用临时合成看板。"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from experiments.task_lookup import find_open_task
from experiments.task_writeback import review_task, write_reviewed_task
from storage import CyreneStorage

OWNER = "fake-platform-a/7"
OTHER = "fake-platform-b/7"


class TaskWritebackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "board #1.db")
        self.db = CyreneStorage(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks(id, user_id, title, status, summary) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, OWNER, "Review", "active", "待复核"),
                    (2, OTHER, "Review", "active", "另一账号进度"),
                    (3, OWNER, "同名", "paused", "暂停中"),
                    (4, OWNER, "同名", "active", "继续"),
                    (5, OWNER, "结束", "done", "已收尾"),
                    (6, OWNER, "旧任务", "archived", "归档"),
                    (7, OWNER, "1", "active", None),
                ],
            )

    def read(self, **selector):
        return review_task(self.db, owner_id=OWNER, **selector)

    def write(self, reviewed, **changes):
        return write_reviewed_task(self.db, reviewed, owner_id=OWNER, **changes)

    def test_b_first_a_late_rejected_reopen_retains_b(self):
        a = self.read(title="Review")
        b_db = CyreneStorage(self.path)
        b = review_task(b_db, owner_id=OWNER, task_id=1)
        self.assertEqual(a, b)
        self.assertEqual(a.summary, "待复核")
        first = write_reviewed_task(b_db, b, owner_id=OWNER, summary="B 已复核", status="paused")
        self.assertEqual(first["status"], "updated")
        with patch.object(
            self.db, "update_task_if_current", wraps=self.db.update_task_if_current
        ) as cas:
            self.assertEqual(self.write(a, summary="A 待复核"), {"status": "conflict"})
            cas.assert_called_once_with(OWNER, 1, a.revision, summary="A 待复核", status=None)
        latest = review_task(CyreneStorage(self.path), owner_id=OWNER, task_id=1)
        self.assertEqual((latest.status, latest.summary), ("paused", "B 已复核"))
        self.assertEqual(latest.revision, first["task"]["revision"])
        self.assertNotEqual(latest.revision, a.revision)

    def test_writer_between_lookup_and_body_cannot_graft_a_new_revision(self):
        # 强制在两个 SELECT 之间由另一个连接完成提交，不靠 sleep 碰运气。
        b = self.read(task_id=1)

        def interleave(conn, **selector):
            ref = find_open_task(conn, **selector)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(self.write(b, summary="B 新进度")["status"], "updated")
            return ref

        with patch("experiments.task_writeback.find_open_task", side_effect=interleave):
            a = self.read(title="Review")
        self.assertEqual(a, b)
        self.assertEqual(self.write(a, summary="旧内容"), {"status": "conflict"})
        self.assertEqual(self.read(task_id=1).summary, "B 新进度")

    def test_duplicate_title_rejected_but_explicit_id_changes_only_that_row(self):
        other = self.read(task_id=4)
        self.assertIsNone(self.read(title="同名"))
        chosen = self.read(task_id=3)
        self.assertEqual(chosen.status, "paused")
        self.assertEqual(self.write(chosen, summary="只更新暂停项")["status"], "updated")
        self.assertEqual(self.read(task_id=3).summary, "只更新暂停项")
        self.assertEqual(self.read(task_id=4), other)

    def test_foreign_id_and_wrong_account_cannot_select_or_write(self):
        own = self.read(title="Review")
        foreign = review_task(self.db, owner_id=OTHER, title="Review")
        self.assertEqual((own.task_id, foreign.task_id), (1, 2))
        for task_id in (2, 999):
            self.assertIsNone(self.read(task_id=task_id))
        self.assertEqual(self.write(foreign, summary="错账号"), {"status": "not_found"})
        self.assertEqual(self.read(task_id=1), own)
        self.assertEqual(review_task(self.db, owner_id=OTHER, task_id=2), foreign)

    def test_identical_copy_is_not_the_reviewed_board(self):
        other_path = str(Path(self.path).with_name("copy.db"))
        with closing(sqlite3.connect(self.path)) as src, closing(sqlite3.connect(other_path)) as dst:
            src.backup(dst)
        copy = CyreneStorage(other_path)
        own = self.read(task_id=1)
        other = review_task(copy, owner_id=OWNER, task_id=1)
        self.assertEqual(own.revision, other.revision)
        result = write_reviewed_task(copy, own, owner_id=OWNER, summary="错看板")
        self.assertEqual(result, {"status": "not_found"})
        self.assertEqual(review_task(copy, owner_id=OWNER, task_id=1), other)

    def test_closed_task_is_not_redirected_to_an_open_namesake(self):
        for task_id in (5, 6):
            self.assertIsNone(self.read(task_id=task_id))
        self.assertIsNone(self.read(title="结束"))
        old = self.read(title="Review")
        self.assertEqual(self.write(old, status="done")["status"], "updated")
        self.db.upsert_task(OWNER, "Review", summary="同名新任务")
        fresh = self.read(title="Review")
        self.assertNotEqual(old.task_id, fresh.task_id)
        before = self.db.get_all_tasks(OWNER)
        self.assertEqual(self.write(old, summary="迟到", status="active"), {"status": "conflict"})
        self.assertIsNone(self.read(task_id=old.task_id))
        self.assertEqual(self.db.get_all_tasks(OWNER), before)

    def test_exact_selector_only_no_fallback(self):
        self.assertEqual(self.read(title="1").task_id, 7)
        for selector in (
            {},
            {"title": "Review", "task_id": 1},
            {"task_id": True},
            {"task_id": "1"},
            {"title": "review"},
            {"title": "Review "},
            {"title": "%"},
            {"title": "待复核"},
        ):
            with self.subTest(selector=selector):
                self.assertIsNone(self.read(**selector))
        self.assertIsNone(review_task(self.db, owner_id=" ", task_id=1))
        self.assertEqual(self.write(None, summary="无目标"), {"status": "invalid"})

    def test_whole_summary_omitted_replaced_or_cleared(self):
        base = self.read(task_id=7)
        self.assertEqual(self.write(base), {"status": "invalid"})
        paused = self.write(base, status="paused")["task"]
        self.assertIsNone(paused["summary"])
        patch_text = "进展：已检查\n阻塞：等复核\n下一步：回读"
        updated = self.write(self.read(task_id=7), summary=patch_text)["task"]
        self.assertEqual((updated["status"], updated["summary"]), ("paused", patch_text))
        reviewed = self.read(task_id=7)
        self.assertEqual(self.write(reviewed, summary=patch_text)["status"], "unchanged")
        self.assertEqual(self.write(reviewed, summary="")["task"]["summary"], "")

    def test_legacy_upsert_remains_an_unprotected_writer(self):
        stale = self.read(task_id=1)
        self.assertEqual(self.write(stale, summary="B 已复核")["status"], "updated")
        b = self.read(task_id=1)
        # 基线反例：旧入口本身不带修订号，仍可把 B 的内容覆盖掉。
        self.db.upsert_task(OWNER, stale.title, summary=stale.summary)
        self.assertEqual(self.read(task_id=1).summary, "待复核")
        self.assertEqual(self.write(b, status="done"), {"status": "conflict"})

    def test_read_failure_not_treated_as_no_match_or_new_board(self):
        Path(self.path).rename(Path(self.path).with_name("moved.db"))
        with self.assertRaises(sqlite3.OperationalError):
            self.read(title="Review")
        self.assertFalse(Path(self.path).exists())


class DemoIsolationTest(unittest.TestCase):
    def test_cli_needs_no_core_and_ignores_ambient_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            unused = Path(tmp) / "not-the-demo.db"
            run = subprocess.run(
                [sys.executable, "-B", "-S", "-m", "experiments.task_writeback"],
                cwd=Path(__file__).resolve().parents[1],
                env=dict(os.environ, PYTHONPATH="", CYRENE_DB=str(unused), TMPDIR=tmp),
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertIn("B 先写：updated；A 迟到：conflict；重新打开：B 已复核", run.stdout)
            self.assertIn("重名：拒绝；指定 #3：乙；跨账号、已关闭：拒绝", run.stdout)
            self.assertFalse(unused.exists())
