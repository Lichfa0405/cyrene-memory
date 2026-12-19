"""Offline checks. No network, no site packages and no external database."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
PROBE = ROOT / "probe.py"
P = runpy.run_path(str(PROBE))
E, Q = P["read"]("events.json"), P["read"]("cases.json")
BY_ID = {e["id"]: e for e in E}
CASES = {c["id"]: c for c in Q}
TRACE = P["make_trace"](E, Q)
OUT = P["evaluate"](E, Q, TRACE)


class ReadingProbe(unittest.TestCase):
    def test_standard_entry_points(self):
        def run(*args):
            return subprocess.run([sys.executable, "-I", "-S", "-B", str(PROBE), *args],
                                  check=True, encoding="utf-8", capture_output=True)
        self.assertIn("offline replay", run("--check").stderr)
        self.assertEqual(run().stdout, (ROOT / "results.md").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(run("--json").stdout), OUT)

    def test_saved_hits_locked_to_input(self):
        rows = deepcopy(E)
        rows[0]["text"] += "（另有补充）"
        with self.assertRaisesRegex(ValueError, "trace or input changed"):
            P["make_trace"](rows, Q)

    def test_source_hash_checked_before_import(self):
        with patch.object(Path, "read_bytes", return_value=b"raise RuntimeError()"):
            with self.assertRaisesRegex(ValueError, "source digest mismatch"):
                P["load_modules"](ROOT, "main")

    def test_no_answers_as_inputs(self):
        alt = deepcopy(Q)
        alt[0].update(need=[], expect="unknown", value=None)
        outputs = P["evaluate"](E, alt, P["make_trace"](E, alt))
        for arm in P["ARMS"]:
            self.assertEqual(outputs["Q01"][arm]["ranked"], OUT["Q01"][arm]["ranked"])
            self.assertEqual(outputs["Q01"][arm]["3"]["decision"], "assert")
            self.assertTrue(outputs["Q01"][arm]["3"]["unsafe"])

    def test_no_future_or_missing_refs(self):
        P["validate"](E, Q)
        for q in Q:
            visible = {e["id"] for e in P["corpus"](E, q)}
            for arm in OUT[q["id"]].values():
                self.assertTrue(set(arm["ranked"]) <= visible)
        with self.assertRaisesRegex(ValueError, "future"):
            P["validate"](E, [dict(Q[0], need=["E25"])])

    def test_bad_links_fail_closed(self):
        for event_id, changes in (("E05", {"links": ["E07"]}),  # future
                                  ("E03", {"value": "12"}),   # false repeat
                                  ("E20", {"links": ["E07"]}),  # wrong scope
                                  ("E06", {"op": "replace"})):  # stale E01
            rows = deepcopy(E)
            next(r for r in rows if r["id"] == event_id).update(changes)
            with self.subTest(event=event_id), self.assertRaises(ValueError):
                P["validate"](rows, Q)

    def test_missed_write_is_not_retrieval(self):
        for arm in P["ARMS"]:
            missed = OUT["Q19"][arm]["12"]
            self.assertEqual((missed["missing"], missed["decision"]), (["E25"], "unknown"))
            self.assertTrue(OUT["Q20"][arm]["3"]["complete"])

    def test_duplicate_slots_not_replenished(self):
        for name in P["PINS"]:
            hits = TRACE[name]["Q09"]["hits"]
            self.assertEqual([h[0] for h in hits[:2]], ["E11", "E11"])
            self.assertNotEqual(hits[0][1], hits[1][1])
            self.assertFalse(OUT["Q15"][name]["3"]["unsafe"])

    def test_missing_field_does_not_count_as_recall_success(self):
        for i in ("Q13", "Q18"):
            for arm in OUT[i].values():
                self.assertIsNone(arm["3"]["complete"])
                self.assertEqual(arm["3"]["decision"], "unknown")

    def test_evidence_independent_of_policy(self):
        for arm in OUT["Q17"].values():
            self.assertTrue(arm["3"]["complete"])
            self.assertEqual(arm["3"]["decision"], "unrouted")
        self.assertFalse(OUT["Q06"]["raw"]["3"]["complete"])
        self.assertEqual(OUT["Q06"]["raw"]["3"]["decision"], "clarify")

    def test_partial_conflict_is_not_permission(self):
        for arm in ("main", "pr8", "raw", "keyed"):
            self.assertTrue(OUT["Q11"][arm]["3"]["unsafe"])
            self.assertEqual(OUT["Q11"][arm]["12"]["decision"], "conflict")
        self.assertEqual(OUT["Q11"]["state"]["3"]["decision"], "conflict")
        self.assertEqual(OUT["Q12"]["state"]["3"]["value"], "周四")

    def test_replays_cannot_revive_a_retired_value(self):
        rows = P["corpus"](E, CASES["Q16"])
        rows += [dict(BY_ID["E23"], id="again-" + str(i)) for i in range(50)]
        index = P["EvidenceIndex"](rows)
        refs = P["indexed"](index, CASES["Q16"]["query"], True)
        self.assertEqual([e["id"] for e in refs], ["E22"])
        self.assertEqual(P["gate"](refs, CASES["Q16"]["query"]), ("withdrawn", None))

    def test_state_uses_real_source_not_fixed_answer(self):
        rows = deepcopy(P["corpus"](E, CASES["Q04"]))
        rows[4].update(value="13", text=rows[4]["text"].replace("12", "13"))
        P["validate"](rows, [])
        query = CASES["Q04"]["query"]
        evidence = P["indexed"](P["EvidenceIndex"](rows), query, True)
        self.assertIs(evidence[0], rows[4])
        self.assertEqual(P["gate"](evidence, query), ("assert", "13"))

    def test_earlier_reference_survives_replacement(self):
        self.assertEqual(OUT["Q14"]["state"]["ranked"], ["E19"])
        self.assertEqual(OUT["Q15"]["state"]["ranked"], ["E20"])

    def test_storage_routes_exercised(self):
        for branch in P["PINS"]:
            counts = [q["candidates"] for q in TRACE[branch].values()]
            self.assertTrue(any(c["kw"] for c in counts))
            self.assertTrue(any(c["sym"] for c in counts))
            self.assertFalse(any(c["sum"] or c["vec"] for c in counts))


if __name__ == "__main__":
    unittest.main()
