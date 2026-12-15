"""No host, model, environment database or network required."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

if __package__:
    from . import transition_drill as demo
else:
    import transition_drill as demo


def rows(path, sql):
    with closing(demo.connect(path)) as db:
        return [dict(r) for r in db.execute(sql)]


class TransitionTest(unittest.TestCase):
    def setUp(self):
        self.lab = demo.Rehearsal()
        self.addCleanup(self.lab.tmp.cleanup)
        self.stage = self.lab.stage

    def history(self):
        return rows(self.stage, "SELECT * FROM history WHERE task_id=1 ORDER BY revision")

    def assert_empty(self):
        with closing(demo.connect(self.stage)) as db:
            for table in ("run", "item", "pending", "history"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_no_guessing_and_dry_run(self):
        decisions, _, _ = self.lab.inputs()
        self.assert_empty()
        expected = {2: "unbound", 5: "owner_unknown", 6: "unbound", 7: "ambiguous",
                    8: "project_unknown", 9: "format_unverified", 10: "bad_trailer", 11: "source_drift"}
        self.assertEqual({r["id"]: d for r, d in decisions if isinstance(d, str)}, expected)
        self.lab.migrate()
        pending = rows(self.stage, "SELECT * FROM pending")
        self.assertEqual({r["task_id"]: r["reason"] for r in pending}, expected)
        self.assertTrue(all(set(r) == {"task_id", "row_sha", "reason"} for r in pending))
        self.assertEqual([r["task_id"] for r in rows(self.stage, "SELECT * FROM head ORDER BY task_id")],
                         [1, 3, 4, 12])
        self.assertEqual(demo.manifest(self.lab.src), self.lab.stamp)

    def test_archive_and_existing_correction_are_distinct(self):
        self.lab.migrate()
        source = rows(self.lab.src / "legacy.db", "SELECT * FROM tasks WHERE id=1")[0]
        item = rows(self.stage, "SELECT * FROM item WHERE task_id=1")[0]
        old, current = self.history()
        self.assertEqual(item["old_revision"], demo.legacy_revision(source))
        self.assertEqual(item["row_sha"], demo.digest(demo.pack(source).encode()))
        self.assertEqual(item["raw_ref"], "fixture:raw:1")
        self.assertTrue(source["summary"].startswith(demo.PREFIX + "\n"))
        self.assertIsNone(old["actor"])  # do not invent the original author
        self.assertEqual(json.loads(old["fields"]), demo.INITIAL)
        self.assertEqual((current["parent"], current["source_ref"], current["kind"]),
                         (1, demo.OLD_FIX, "correction"))
        self.assertEqual(json.loads(current["fields"])["deadline"], "2030-04-12")
        self.assertIsNone(rows(self.lab.src / "legacy.db", "SELECT * FROM tasks WHERE id=3")[0]["summary"])

    def test_archive_or_approval_drift_stops_import(self):
        for filename in demo.SIDE_FILES:
            path = self.lab.src / filename
            original = path.read_bytes()
            path.write_bytes(original + b"x")
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.lab.migrate()
            self.assert_empty()
            path.write_bytes(original)

    def test_candidate_archive_cannot_support_attribution(self):
        proofs = self.lab.src / "proofs.json"
        original = proofs.read_bytes()
        changed = json.loads(original)
        changed[0]["raw_payload"] = "wrong"
        proofs.write_text(demo.pack(changed), encoding="utf-8")
        self.lab.stamp = demo.manifest(self.lab.src)
        with self.assertRaisesRegex(ValueError, "unbound archive"):
            self.lab.migrate()
        self.assert_empty()
        proofs.write_bytes(original)
        with closing(demo.connect(self.lab.src / "legacy.db", "rw")) as db, db:
            db.execute("UPDATE archive_batches SET state='candidate'")
        self.lab.stamp = demo.manifest(self.lab.src)  # consistent snapshot, incomplete archive
        with self.assertRaisesRegex(ValueError, "unverified archive"):
            self.lab.migrate()
        self.assert_empty()

    def test_bad_correction_anchor_rolls_back_import(self):
        path = self.lab.src / "corrections.json"
        fixes = json.loads(path.read_bytes())
        fixes[0]["base"] = "wrong"
        path.write_text(demo.pack(fixes), encoding="utf-8")
        self.lab.stamp = demo.manifest(self.lab.src)
        with self.assertRaisesRegex(ValueError, "unbound correction"):
            self.lab.migrate()
        self.assert_empty()

    def test_injected_import_failure_then_safe_rerun(self):
        with self.assertRaisesRegex(RuntimeError, "import failure"):
            self.lab.migrate(fail_midway=True)
        self.assert_empty()
        self.assertEqual(self.lab.migrate(), "imported")
        self.assertEqual(self.lab.migrate(), "unchanged")
        self.assertEqual(len(self.history()), 2)
        with closing(demo.connect(self.stage, "rw")) as db, db:
            db.execute("UPDATE item SET proof_ref='wrong' WHERE task_id=1")
        with self.assertRaisesRegex(ValueError, "mapping mismatch"):
            self.lab.migrate()

    def test_exact_scope_and_closed_items(self):
        self.lab.migrate()
        snap = self.lab.review()
        other = (demo.OWNER, demo.OTHER, demo.REF)
        self.assertEqual(json.loads(self.lab.review(other).fields), {})
        self.assertEqual(self.lab.patch(snap, {"progress": "x"}, scope=other), "not_found")
        for scope in [(("fixture-qq", "7"), demo.MAIN, demo.REF),
                      (("fixture-ui", "8"), demo.MAIN, demo.REF),
                      (demo.OWNER, demo.MAIN, "fixture:item:4"),
                      (demo.OWNER, demo.MAIN, "fixture:item:12"),
                      (demo.OWNER, demo.MAIN, "同名复核")]:
            self.assertIsNone(self.lab.review(scope))
            self.assertEqual(self.lab.patch(snap, {"progress": "x"}, scope=scope), "not_found")
        self.assertEqual(self.lab.patch(replace(snap, epoch="wrong"), {"progress": "x"}), "not_found")
        self.assertEqual(self.lab.patch(replace(snap, fields="{}"), {"progress": "x"}), "conflict")
        self.assertEqual(self.lab.review(), snap)

    def test_reopen_old_noop_conflict_and_untouched_fields(self):
        self.lab.migrate()
        a, b = self.lab.review(), self.lab.review()
        self.assertEqual(self.lab.patch(a, {"progress": "已派发"}), "unchanged")
        self.assertEqual(self.lab.patch(b, {"progress": "B"}, status="paused"), "updated")
        self.assertEqual(self.lab.patch(a, {"progress": "已派发"}), "conflict")
        self.assertEqual(self.lab.patch(a, {"blocker": None}), "conflict")
        current = self.lab.review()
        self.assertEqual(json.loads(current.fields), json.loads(a.fields) | {"progress": "B"})
        self.assertEqual(current.status, "paused")
        self.assertEqual(self.lab.migrate(), "unchanged")
        self.assertEqual(self.lab.review(), current)

    def test_status_only_then_clear_named_field(self):
        self.lab.migrate()
        old = self.lab.review()
        self.assertEqual(self.lab.patch(old, {}, status="paused"), "updated")
        current = self.lab.review()
        self.assertEqual(old.fields, current.fields)
        self.assertEqual(self.lab.patch(current, {"blocker": None}, source_ref=demo.NEW_FIX), "updated")
        expected = json.loads(old.fields)
        del expected["blocker"]
        self.assertEqual(json.loads(self.lab.review().fields), expected)
        self.assertEqual(self.lab.patch(self.lab.review(), {"blocker": "replay"}), "replayed")

    def test_malformed_proposal_never_partially_writes(self):
        self.lab.migrate()
        old = self.lab.review()
        for changes in ({"x": "1"}, {"progress": "ok", "blocker": ""},
                        {"deadline": "2030-02-30"}, {"progress": "\x00"}, {"progress": "\ud800"},
                        {"summary": "replace"}, {"owner": "7"}, {"source_ref": "guess"}):
            self.assertEqual(self.lab.patch(old, changes, status="done"), "invalid")
        self.assertEqual(self.lab.patch(old, {"progress": "ok"}, source_ref="unbound"), "invalid")
        self.assertEqual(self.lab.patch(old, {}, status="archived"), "invalid")
        for trailer in ['{"进展":"a","进展":"a"}', '{"进度":"a","进展":"a"}', '{"阻塞":null}', '[]']:
            with self.assertRaises(ValueError):
                demo.sections(demo.MARKER + trailer, "v1")
        self.assertEqual(self.lab.review(), old)

    def test_atomic_patch_and_append_only_history(self):
        self.lab.migrate()
        before = self.history()
        with self.assertRaisesRegex(RuntimeError, "patch failure"):
            self.lab.patch(self.lab.review(), {"progress": "x"}, fail_after_append=True)
        with closing(demo.connect(self.stage, "rw")) as db:
            for stmt in ("DELETE FROM history", "UPDATE history SET fields='{}'"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    db.execute(stmt)
        self.assertEqual(self.history(), before)

    def test_independent_writers_only_one_wins(self):
        self.lab.migrate()
        snapshot = self.lab.review()
        barrier = Barrier(2, timeout=5)

        def submit(source_ref):
            barrier.wait()
            return self.lab.patch(snapshot, {"progress": source_ref}, source_ref=source_ref)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, [demo.WRITE_B, demo.NEW_FIX]))
        self.assertCountEqual(results, ["updated", "conflict"])
        self.assertEqual(len(self.history()), 3)

    def test_close_not_reopened(self):
        self.lab.migrate()
        snap = self.lab.review()
        self.assertEqual(self.lab.patch(snap, {}, status="done"), "updated")
        self.assertIsNone(self.lab.review())
        self.assertEqual(self.lab.patch(snap, {}, status="active"), "conflict")
        self.assertEqual(self.history()[-1]["status"], "done")

    def test_rollback_restores_archive_and_keeps_both_corrections(self):
        self.lab.migrate()
        self.lab.patch(self.lab.review(), {"progress": "B"})
        self.lab.patch(self.lab.review(), {"deadline": "2030-04-14"}, source_ref=demo.NEW_FIX)
        last = self.lab.review()
        before = self.history()
        result = self.lab.rollback()
        self.assertEqual(result["new_events_to_reconcile"], 2)
        self.assertEqual([r["parent"] for r in before], [None, 1, 2, 3])
        self.assertEqual([r["kind"] for r in before], ["import", "correction", "patch", "correction"])
        self.assertEqual(demo.manifest(self.lab.root / "restored"), self.lab.stamp)
        self.assertEqual(rows(self.lab.root / "rescue.db", "SELECT * FROM history WHERE task_id=1 ORDER BY revision"),
                         before)
        self.assertEqual(self.lab.patch(last, {"progress": "late"}), "not_found")
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.lab.migrate()

    def test_broken_backup_cannot_reopen_writes(self):
        self.lab.migrate()
        last = self.lab.review()
        (self.lab.backup / "raw.zip").write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "bundle mismatch"):
            self.lab.rollback()
        self.assertIsNone(self.lab.review())
        self.assertEqual(self.lab.patch(last, {"progress": "x"}), "not_found")
        self.assertEqual(len(rows(self.lab.root / "rescue.db", "SELECT * FROM history WHERE task_id=1")), 2)


class EntryPointTest(unittest.TestCase):
    def test_cli_no_path_or_ambient_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "no.db"
            env = dict(os.environ, CYRENE_DB=str(sentinel), TMPDIR=tmp)
            cmd = [sys.executable, "-B", "-S", "-I", str(Path(demo.__file__).resolve())]
            result = subprocess.run(cmd, capture_output=True, check=True, text=True, env=env, timeout=20)
            report = json.loads(result.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual((report["legacy"], report["mapped"], report["pending"]), (12, 4, 8))
            self.assertEqual((report["first"], report["late"]), ("updated", "conflict"))
            self.assertNotIn("fixture:", result.stdout)
            invalid = subprocess.run(cmd + ["--db", str(sentinel)], capture_output=True, env=env, timeout=20)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertFalse(sentinel.exists())


if __name__ == "__main__":
    unittest.main()
