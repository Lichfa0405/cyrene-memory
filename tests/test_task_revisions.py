"""只在临时 SQLite 数据库中检查任务快照、并发更新和旧接口兼容性。"""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from storage import CyreneStorage


class TaskRevisionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "memory.db")
        self.db = CyreneStorage(self.path)
        self.db.upsert_task("owner-a", "demo", summary="A")
        self.task_id = self.db.get_all_tasks("owner-a")[0]["id"]
        self.initial = self.snapshot()

    def snapshot(self):
        return self.db.get_task_snapshot("owner-a", self.task_id)

    def update(self, snapshot, **patch):
        return self.db.update_task_if_current(
            "owner-a", self.task_id, snapshot["revision"], **patch
        )

    def test_legacy_shapes_unchanged_and_revision_survives_reopen(self):
        self.assertEqual(
            self.db.get_active_tasks("owner-a"),
            [{"title": "demo", "status": "active", "summary": "A"}],
        )
        row, = self.db.get_all_tasks("owner-a")
        self.assertEqual(set(row), {"id", "title", "status", "summary", "updated_at"})
        self.assertEqual(self.initial, {**row, "revision": self.initial["revision"]})
        self.assertEqual(CyreneStorage(self.path).get_task_snapshot("owner-a", self.task_id), self.initial)
        self.assertIsNone(self.db.upsert_task("owner-a", "demo", "paused", "B"))
        self.assertEqual(self.snapshot()["id"], self.task_id)

    def test_partial_change_explicit_clear_and_noop(self):
        paused = self.update(self.initial, status="paused")
        self.assertEqual(paused, {"status": "updated", "task": self.snapshot()})
        self.assertEqual(paused["task"]["summary"], "A")
        cleared = self.update(paused["task"], summary="")["task"]
        self.assertEqual((cleared["summary"], cleared["status"]), ("", "paused"))
        self.assertEqual(self.update(cleared, summary=""), {"status": "unchanged", "task": cleared})
        self.assertEqual(self.snapshot(), cleared)

    def test_legacy_writes_invalidate_snapshot_even_on_clock_rollback_and_aba(self):
        with patch("storage.time.time", return_value=self.initial["updated_at"]) as clock:
            self.db.upsert_task("owner-a", "demo", summary="B")
            middle = self.snapshot()
            clock.return_value -= 10
            self.db.upsert_task("owner-a", "demo", summary="A")
            latest = self.snapshot()
        self.assertLess(self.initial["updated_at"], middle["updated_at"])
        self.assertLess(middle["updated_at"], latest["updated_at"])
        self.assertEqual(self.update(self.initial, summary="stale"), {"status": "conflict"})
        self.assertEqual(self.snapshot(), latest)

    def test_cas_clock_collision_does_not_revalidate_old_snapshot(self):
        with patch("storage.time.time", return_value=self.initial["updated_at"]):
            middle = self.update(self.initial, summary="B")["task"]
            latest = self.update(middle, summary="A")["task"]
        self.assertGreater(latest["updated_at"], middle["updated_at"])
        self.assertEqual(self.update(self.initial, status="done"), {"status": "conflict"})
        self.assertEqual(self.snapshot(), latest)

    def test_racing_connections_have_one_winner(self):
        barrier = Barrier(2, timeout=10)

        def write(value):
            barrier.wait()
            return self.update(self.initial, summary=value)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(write, ("B", "C")))
        self.assertCountEqual(results, [{"status": "updated", "task": self.snapshot()},
                                        {"status": "conflict"}])
        self.assertIn(self.snapshot()["summary"], ("B", "C"))

    def test_closed_task_never_redirects_to_new_task_of_same_title(self):
        closed = self.update(self.initial, status="done")["task"]
        self.db.upsert_task("owner-a", "demo", summary="second")
        before = self.db.get_all_tasks("owner-a")
        self.assertEqual(len(before), 2)
        self.assertEqual(self.update(self.initial, summary="stale"), {"status": "conflict"})
        self.assertEqual(self.update(closed, status="active"), {"status": "closed"})
        self.assertEqual(self.db.get_all_tasks("owner-a"), before)

    def test_wrong_owner_indistinguishable_from_missing_task(self):
        self.db.upsert_task("owner-b", "demo", summary="other")
        for task_id in (self.task_id, self.task_id + 100):
            self.assertIsNone(self.db.get_task_snapshot("owner-b", task_id))
            result = self.db.update_task_if_current(
                "owner-b", task_id, self.initial["revision"], summary="rejected"
            )
            self.assertEqual(result, {"status": "not_found"})
        self.assertEqual(self.snapshot(), self.initial)
        self.assertEqual(self.db.get_active_tasks("owner-b")[0]["summary"], "other")

    def test_bad_inputs_do_not_write(self):
        for owner, task_id in (("", 1), (" ", 1), ("owner-a", True), ("owner-a", "1"),
                               ("owner-a", 0), ("owner-a", 2**63)):
            self.assertIsNone(self.db.get_task_snapshot(owner, task_id))
            result = self.db.update_task_if_current(owner, task_id, self.initial["revision"], summary="bad")
            self.assertEqual(result, {"status": "invalid"})
        for fields in ({}, {"status": "unknown"}, {"summary": 123}):
            self.assertEqual(self.update(self.initial, **fields), {"status": "invalid"})
        for revision in (None, "", 123):
            self.assertEqual(self.update({"revision": revision}, summary="B"), {"status": "invalid"})
        self.assertEqual(self.snapshot(), self.initial)

    def test_invalid_text_fails_closed_but_unicode_is_supported(self):
        for bad in ("\ud800", "\udfff", "\x00", b"\xff"):
            self.assertIsNone(self.db.get_task_snapshot(bad, self.task_id))
            result = self.db.update_task_if_current(bad, self.task_id, self.initial["revision"], summary="B")
            self.assertEqual(result, {"status": "invalid"})
            self.assertEqual(self.update(self.initial, summary=bad), {"status": "invalid"})
            self.assertEqual(self.update({"revision": bad}, status="done"), {"status": "invalid"})
        self.assertEqual(self.snapshot(), self.initial)
        result = self.update(self.initial, summary="任务进展 ✅")
        self.assertEqual(result["task"]["summary"], "任务进展 ✅")

    def test_identical_legacy_rows_still_have_distinct_revisions(self):
        with closing(self.db._conn()) as conn, conn:
            other_id = conn.execute(
                "INSERT INTO tasks (user_id, title, status, summary, created_at, updated_at) "
                "SELECT user_id, title, status, summary, created_at, updated_at FROM tasks WHERE id = ?",
                (self.task_id,),
            ).lastrowid
        other = self.db.get_task_snapshot("owner-a", other_id)
        result = self.db.update_task_if_current("owner-a", other_id, self.initial["revision"], summary="B")
        self.assertEqual(result, {"status": "conflict"})
        self.assertEqual(self.update(self.initial, summary="B")["status"], "updated")
        self.assertEqual(self.db.get_task_snapshot("owner-a", other_id), other)

    def test_old_nullable_fields_work_without_schema_change(self):
        with closing(self.db._conn()) as conn, conn:
            schema = conn.execute("PRAGMA schema_version").fetchone()[0]
            conn.execute("UPDATE tasks SET summary = NULL, updated_at = NULL WHERE id = ?", (self.task_id,))
        old = self.snapshot()
        updated = self.update(old, status="paused")["task"]
        self.assertIsNone(updated["summary"])
        self.assertIsNotNone(updated["updated_at"])
        with closing(self.db._conn()) as conn:
            self.assertEqual(conn.execute("PRAGMA schema_version").fetchone()[0], schema)

    def test_external_content_edit_without_timestamp_still_conflicts(self):
        with closing(self.db._conn()) as conn, conn:
            conn.execute("UPDATE tasks SET summary = 'outside' WHERE id = ?", (self.task_id,))
        self.assertEqual(self.update(self.initial, status="done"), {"status": "conflict"})
        self.assertEqual(self.snapshot()["summary"], "outside")


if __name__ == "__main__":
    unittest.main()
