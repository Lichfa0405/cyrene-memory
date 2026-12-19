"""End-to-end checks for the actual ticket-02 CLI and synthetic host."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from experiments.project_memory_plan.sharing import drill


class SharingDrillTests(TestCase):
    def _cli(self, *command):
        return subprocess.run(
            [sys.executable, "-B", "-S", *command],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True, text=True, timeout=30,
        )

    def test_published_only_and_revoke_through_cli(self):
        result = self._cli("-m", "experiments.project_memory_plan.sharing")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["entry"], "experiments.project_memory_plan.sharing.gateway.Gateway")
        self.assertEqual(report["Gateway.read"], {
            "unpublished": "denied", "published_A": "A", "private_B": "A", "published_B": "B",
        })
        self.assertEqual(report["denied_while_published"], dict.fromkeys(
            ["other_window", "other_account", "other_platform_same_account", "group", "ref_id",
             "source_ref", "project_id", "injection"], "denied"))
        self.assertEqual(report["warm"], {"finish": "B", "cached": "B"})
        self.assertEqual(report["Gateway.revoke_in_peer_process"], "updated")
        self.assertEqual(report["after_revoke"], dict.fromkeys(
            ["cached", "pending", "replay", "read", "begin", "reissued"], "denied"))
        for phase, stamp, count in (("before", "exact_B", 1), ("after", "absent", 0)):
            self.assertEqual(report[f"restart_{phase}_revoke"], {
                "fresh_process": True, "owner_draft_and_reference": "unchanged",
                "store_stamp": stamp, "store_handoffs_with_B_stamp": count,
                "Gateway.read": "denied",
            })
        for marker in (drill.DRAFT_A, drill.DRAFT_B, drill.REF, drill.SOURCE,
                       *drill.EXTRA.values(), *drill.PUBLIC.values()):
            self.assertNotIn(marker, result.stdout + result.stderr)

    def test_inconsistent_fixture_fails_even_with_optimization(self):
        # Spawn imports the original fixture, not this process's changed source.
        result = self._cli("-O", "-c", "from experiments.project_memory_plan.sharing import drill; "
                           "drill.SOURCE='fixture:reading:v2'; drill.run()")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ticket-02 failed: cold owner readback", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_same_text_reapproval_does_not_revive_held_token(self):
        with TemporaryDirectory() as tmp:
            store, ui, gateway, owner, reader = drill._open(Path(tmp) / "test.db")
            project_id = ui.create(owner, drill.TITLE)
            self.assertEqual(ui.bind(owner, project_id), "updated")
            self.assertEqual(store.patch(drill.WEB, store.review(drill.WEB),
                                         {"progress": drill.DRAFT_A}), "updated")
            text = drill.PUBLIC["A"]
            first = gateway.preview(owner, text)
            self.assertEqual(gateway.approve(owner, first), "updated")
            held = gateway.begin(reader)
            self.assertIsNotNone(held)
            self.assertEqual(gateway.revoke(owner), "updated")
            second = gateway.preview(owner, text)
            self.assertEqual(gateway.approve(owner, second), "updated")
            self.assertIsNone(gateway.finish(reader, held))
            self.assertEqual(gateway.read(reader), {"progress": text})
