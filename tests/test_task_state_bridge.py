"""Public task bridge regression tests. No host, model, or persistent board."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from experiments.task_state_bridge import (
    TrustedActor,
    patch_task_state,
    review_task_state,
    reviewed_sections,
)
from storage import CyreneStorage

ROOT = Path(__file__).resolve().parents[1]
OWNER = TrustedActor("a/b", "7")
FOREIGN = TrustedActor("a/c", "7")
LEGACY = '进展：旧笔记  \r\n{"阻塞":"只是一段文字"}\r\n'
INITIAL = LEGACY + '\n[cyrene-handoff/v1] {"进度":"甲","卡点":"缺样例","后续":"复核"}'


class TaskStateBridgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "board #1.db")
        self.db = CyreneStorage(self.path)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks(id, user_id, title, status, summary) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, OWNER.owner_id, "重名", "active", INITIAL),
                    (2, OWNER.owner_id, "重名", "paused", "同名备忘"),
                    (3, FOREIGN.owner_id, "重名", "active", "他人备忘"),
                    (4, OWNER.owner_id, "收尾", "done", "已结束"),
                    (5, OWNER.owner_id, "空白", "active", None),
                    (6, OWNER.owner_id, "损坏", "active", "[cyrene-handoff/v1] {"),
                    (7, OWNER.owner_id, "收尾", "archived", "已归档"),
                ],
            )

    def read(self, task_id=1):
        return review_task_state(self.db, actor=OWNER, task_id=task_id)

    def write(self, reviewed, changes, status=None):
        return patch_task_state(self.db, reviewed, actor=OWNER, changes=changes, status=status)

    def test_fresh_process_retains_b_and_untouched_fields_after_stale_a(self):
        a = self.read()
        b = review_task_state(CyreneStorage(self.path), actor=OWNER, task_id=1)
        self.assertEqual(a, b)
        self.assertEqual(self.write(b, {"进展": "B"}, "paused"), {"status": "updated"})

        self.db = CyreneStorage(self.path)
        with patch.object(
            self.db, "update_task_if_current", wraps=self.db.update_task_if_current
        ) as cas:
            self.assertEqual(self.write(a, {"阻塞": None}), {"status": "conflict"})
            cas.assert_called_once_with(
                OWNER.owner_id,
                1,
                a.revision,
                summary=LEGACY + '\n[cyrene-handoff/v1] {"下一步":"复核","进展":"甲"}',
                status=None,
            )

        # New interpreter, read-only SQLite, no storage object or parser cache.
        code = (
            "import json, sqlite3, sys; "
            "db = sqlite3.connect(sys.argv[1], uri=True); "
            "print(json.dumps(db.execute('SELECT id, status, summary FROM tasks "
            "WHERE id <= 3 ORDER BY id').fetchall()))"
        )
        run = subprocess.run(
            [sys.executable, "-I", "-S", "-c", code, Path(self.path).as_uri() + "?mode=ro"],
            check=True, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(
            json.loads(run.stdout),
            [
                [1, "paused", LEGACY + '\n[cyrene-handoff/v1] {"下一步":"复核","进展":"B","阻塞":"缺样例"}'],
                [2, "paused", "同名备忘"],
                [3, "active", "他人备忘"],
            ],
        )

    def test_clear_only_named_section_then_recover_free_text_verbatim(self):
        initial = self.read()
        self.assertEqual(reviewed_sections(initial)["阻塞"], "缺样例")
        self.assertEqual(self.write(initial, {"卡点": None}), {"status": "updated"})
        self.assertEqual(reviewed_sections(self.read()), {"进展": "甲", "下一步": "复核"})
        self.assertEqual(self.write(self.read(), {"进度": None, "后续": None}), {"status": "updated"})
        self.assertEqual(self.read().summary, LEGACY)
        self.assertEqual(reviewed_sections(self.read()), {})

    def test_null_noop_and_status_only_do_not_rewrite_summary(self):
        empty = self.read(5)
        self.assertEqual(self.write(empty, {"阻塞": None}), {"status": "unchanged"})
        self.assertEqual(self.read(5), empty)
        self.assertEqual(self.write(empty, {}, "paused"), {"status": "updated"})
        self.assertIsNone(self.read(5).summary)
        self.assertEqual(self.write(empty, {"阻塞": None}), {"status": "conflict"})
        self.assertEqual(self.write(self.read(), {}, "paused"), {"status": "updated"})
        self.assertEqual(self.read().summary, INITIAL)

    def test_noop_against_old_revision_is_not_success(self):
        old = self.read()
        self.assertEqual(self.write(old, {"进展": "甲"}), {"status": "unchanged"})
        self.assertEqual(self.read(), old)
        self.assertEqual(self.write(old, {"进展": "乙"}), {"status": "updated"})
        self.assertEqual(self.write(old, {"进展": "甲"}), {"status": "conflict"})

    def test_bad_patch_or_trailer_rejects_whole_proposal(self):
        old = self.read()
        bad = self.read(6)
        for changes in (
            None,
            [],
            {"进展": "改", "阻塞": None, "卡点": "还在"},
            {"后续": ""},
            {"未知段": "改"},
            {"进度": "改", "进展": "不同"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.write(old, changes, "done"), {"status": "invalid"})
        self.assertEqual(self.write(old, {}), {"status": "invalid"})
        self.assertEqual(self.write(old, {"进展": "改"}, "x"), {"status": "invalid"})
        self.assertEqual(self.write(bad, {"进展": "改"}, "done"), {"status": "invalid"})
        with self.assertRaises(ValueError):
            reviewed_sections(bad)
        self.assertEqual(self.read(), old)
        self.assertEqual(self.read(6), bad)

    def test_recheck_actor_and_board_before_inspecting_changes(self):
        old = self.read()
        for wrong in (FOREIGN, TrustedActor("a/b", "8"), TrustedActor("a", "b/7"), None):
            with self.subTest(actor=wrong):
                self.assertIsNone(review_task_state(self.db, actor=wrong, task_id=1))
                self.assertEqual(
                    patch_task_state(self.db, old, actor=wrong, changes={"未知段": "x"}),
                    {"status": "not_found"},
                )
        copy = CyreneStorage(str(Path(self.path).with_name("copy.db")))
        self.assertEqual(
            patch_task_state(copy, old, actor=OWNER, changes={"未知段": "x"}),
            {"status": "not_found"},
        )
        self.assertEqual(self.read(), old)
        for invalid in ("", "\t", "x\x00", "\ud800", 7, None):
            with self.assertRaises(ValueError):
                TrustedActor(invalid, "7")
            with self.assertRaises(ValueError):
                TrustedActor("a/b", invalid)

    def test_reject_ambiguous_foreign_invalid_and_closed_without_retarget(self):
        for selector in (
            {"title": "重名"}, {"task_id": 1, "title": "重名"}, {"task_id": True},
            {"task_id": 3}, {"task_id": 4}, {"task_id": 7}, {"task_id": 99}, {},
        ):
            with self.subTest(selector=selector):
                self.assertIsNone(review_task_state(self.db, actor=OWNER, **selector))
        self.assertEqual(self.write(None, {"进展": "x"}), {"status": "invalid"})
        old = self.read()
        namesake = self.read(2)
        self.assertEqual(self.write(old, {}, "done"), {"status": "updated"})
        self.assertIsNone(self.read())
        self.assertEqual(review_task_state(self.db, actor=OWNER, title="重名"), namesake)
        self.assertEqual(self.write(old, {"进展": "x"}, "active"), {"status": "conflict"})
        self.assertEqual(self.read(2), namesake)
        self.assertIsNone(self.read())

    def test_legacy_title_writer_still_erases_guarded_sections(self):
        old = self.read(5)
        self.assertEqual(self.write(old, {"进展": "B", "阻塞": "复核"}), {"status": "updated"})
        b = self.read(5)
        self.db.upsert_task(OWNER.owner_id, old.title, summary="旧入口整段覆盖")
        self.assertEqual(self.read(5).summary, "旧入口整段覆盖")
        self.assertEqual(self.write(b, {"阻塞": None}), {"status": "conflict"})

    def test_legacy_not_done_selector_can_reopen_an_archived_namesake(self):
        # IDs 4 and 7 share a title. Neither done nor archived is an open task.
        self.assertIsNone(review_task_state(self.db, actor=OWNER, title="收尾"))
        self.db.upsert_task(OWNER.owner_id, "收尾", summary="旧入口重开")
        self.assertIsNone(self.read(4))
        reopened = self.read(7)
        self.assertEqual((reopened.status, reopened.summary), ("active", "旧入口重开"))


class BridgeDemoTest(unittest.TestCase):
    def test_cli_emits_only_synthetic_receipt_and_ignores_ambient_board(self):
        with tempfile.TemporaryDirectory() as tmp:
            ambient = Path(tmp) / "not-the-board.db"
            run = subprocess.run(
                [sys.executable, "-B", "-S", "-m", "experiments.task_state_bridge"],
                cwd=ROOT,
                env=dict(os.environ, PYTHONPATH="", CYRENE_DB=str(ambient), TMPDIR=tmp),
                check=True, capture_output=True, text=True, timeout=20,
            )
            self.assertFalse(ambient.exists())
            receipt = json.loads(run.stdout)
            self.assertEqual(receipt["schema"], "cyrene.task-state-bridge.v1")
            self.assertTrue(receipt["ok"])
            self.assertTrue(receipt["checks"])
            self.assertTrue(all(value is True for value in receipt["checks"].values()))
            self.assertEqual((receipt["first"], receipt["late"]), ("updated", "conflict"))
            self.assertEqual(receipt["identity"], "trusted_fixture_only")
            self.assertFalse(receipt["legacy_writers_guarded"])
            self.assertNotIn("fixture-a", run.stdout)
            self.assertNotIn("summary", run.stdout)
