"""End-to-end offline fixture, including cold interpreters and separate groups."""

import unittest
from experiments.project_memory_plan.wiring.drill import run


class WiringSmoke(unittest.TestCase):
    def test_readiness_receipt_is_offline_only(self):
        receipt = run()
        self.assertEqual(receipt["mode"], "synthetic")
        self.assertEqual(receipt["real_host"], "NOT_RUN")
        self.assertEqual(receipt["versioned"]["A_refusal"]["decision"], "conflict")
        self.assertEqual(receipt["legacy"]["A_refusal"]["handler"], "deny_legacy")
        self.assertIn("separate DB", receipt["legacy"]["ordinary_control"])


if __name__ == "__main__":
    unittest.main()
