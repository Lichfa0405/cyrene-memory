"""Author checks for the measured ticket-03 CLI, not independent acceptance."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from experiments.project_memory_plan.writeback import drill

MODULE = "experiments.project_memory_plan.writeback"


class WritebackDrillTests(TestCase):
    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-S", *args], cwd=Path(__file__).resolve().parents[3],
            capture_output=True, text=True, timeout=30,
        )

    def test_two_distinct_service_sequences_and_cold_reopens(self):
        result = self._cli("-m", MODULE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["entry"], MODULE + ".service.WriteService.dispatch")
        self.assertTrue(report["separate_databases"])
        review = {"tool": "cyrene_review_project", "handler": "review", "decision": "reviewed"}
        commit = {"tool": "cyrene_patch_project", "handler": "patch", "decision": "updated"}
        deny = {"tool": "cyrene_update_task", "handler": "deny_legacy", "decision": "denied"}
        for name, final in (("versioned", [{**commit, "decision": "conflict"}]),
                            ("legacy", [deny, deny])):
            case = report[name]
            self.assertTrue(case["same_project"])
            self.assertEqual(case["read_revisions"], [1, 1])
            self.assertEqual(case["B_commit"], {"event": 3, "status": "updated"})
            self.assertEqual(case["service_trace"], [review, review, commit, *final])
            self.assertEqual(case["restart"], {
                "fresh_process": True, "both_windows": "B", "projects": 1, "history": [1, 2],
                "old_rows": 2, "retained": ["blocker", "next_step", "deadline"],
            })
        self.assertNotIn("A_stale", report["legacy"])
        for case, action, n, status, writes in (
            ("versioned", "A_stale", 4, "conflict", 1),
            ("legacy", "A_direct", 4, "denied", 0),
            ("legacy", "A_old_title", 5, "denied", 0),
        ):
            self.assertEqual(report[case][action], {
                "event": n, "status": status, "store_write_requests": writes,
                "rows_unchanged": True, "sqlite_commit_observed": False,
            })
        for marker in (drill.TITLE, drill.RENAMED, drill.OLD_SUMMARY, drill.OWNER.namespace,
                       drill.OWNER.account, drill.A.session_id, drill.B.session_id,
                       drill.PROGRESS_B, *drill.INITIAL.values(), "ticket",
                       *(row[4] for row in drill.OLD_ROWS)):
            self.assertNotIn(marker, result.stdout)
        self.assertNotRegex(result.stdout, r"[a-f0-9]{32}")

    def test_restoring_identical_rows_does_not_fool_observer(self):
        # Only legitimate label edits, no old writer and no edits to canary rows.
        with TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "control.db"
            _, ui, _, b, _ = drill._seed(path)
            with drill._observer(path) as db:
                with self.assertRaisesRegex(AssertionError, "unexpected SQLite commit"):
                    with drill._unchanged(db):
                        self.assertEqual(ui.rename(b, drill.RENAMED), "updated")
                        self.assertEqual(ui.rename(b, drill.TITLE), "updated")

    def test_cold_mismatch_is_fatal_even_under_optimization(self):
        # Only the parent uses a different synthetic B. A new interpreter must notice.
        result = self._cli("-O", "-c", f"from {MODULE} import drill; "
                           "drill.PROGRESS_B = 'parent-only-control'; drill.run()")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ticket-03 failed: exact service review", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_cli_does_not_accept_a_database(self):
        result = self._cli("-m", MODULE, "unused-sentinel.db")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.strip(), "ticket-03 accepts no arguments")
        self.assertEqual(result.stdout, "")
