"""Frozen safety invariants against public ad5d0af legacy storage.

No network, actual CyreneStorage, synthetic temporary SQLite DB only.
A baseline failure is evidence of the historical defect, not a test infrastructure failure.
Run with PYTHONPATH=<pinned repo> python -B -m unittest -v <this path>.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from storage import CyreneStorage

OWNER = "synthetic-A"
OTHER = "synthetic-B"


class LegacyBatchIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "synthetic.db"
        self.s = CyreneStorage(str(self.db))

    def rows(self, owner=OWNER, count=5):
        for i in range(count):
            self.s.append_raw_log(owner, "user", f"synthetic {owner} material {i}")
        return self.s.get_unreflected_l1(owner, count)

    @staticmethod
    def ids(rows):
        return [r["id"] for r in rows]

    def claim(self, rows, owner=OWNER):
        bid, status = self.s.claim_reflection(owner, rows)
        self.assertEqual(status, "claimed")
        self.assertTrue(bid)
        return bid

    def snapshot(self):
        with self.s._conn() as db:
            rows = db.execute("SELECT id,user_id,content,is_reflected FROM raw_logs ORDER BY id").fetchall()
            batches = db.execute("SELECT user_id,raw_ids,state FROM reflection_batches ORDER BY created_at,batch_id").fetchall()
            return {"raw": [list(r) for r in rows], "batch": [list(r) for r in batches]}

    def out(self, label, **kw):
        print(label + " " + json.dumps(kw, ensure_ascii=False, sort_keys=True), flush=True)

    def attempt(self, bid, ids, owner=OWNER):
        try:
            return self.s.commit_reflection(bid, ids, owner)
        except (ValueError, RuntimeError):
            return False

    def test_F01_cached_partial_overlap_never_reclaimed(self):
        cached = self.rows()
        rows_a, rows_b = cached[:3], cached[2:]
        self.assertEqual(len(set(self.ids(rows_a)) & set(self.ids(rows_b))), 1)
        a = self.claim(rows_a)
        self.assertTrue(self.s.commit_reflection(a, self.ids(rows_a), OWNER))
        b, status = self.s.claim_reflection(OWNER, rows_b)
        applied = self.attempt(b, self.ids(rows_b)) if b else False
        after = self.snapshot()
        self.out("F01", status=status, second_commit=applied, overlap=[cached[2]["id"]], after=after)
        self.assertNotEqual(status, "claimed", "stale partially overlapping input was claimed as a whole")

    def test_F02_expired_same_manifest_lease_rejected_after_reopen(self):
        rows = self.rows(count=3)
        expired = self.claim(rows)
        with self.s._conn() as db:
            db.execute("UPDATE reflection_batches SET updated_at=? WHERE batch_id=?",
                       (time.time()-self.s.REFLECTION_STALE_SECONDS-1, expired))
        self.s = CyreneStorage(str(self.db))
        new = self.claim(rows)
        self.assertNotEqual(expired, new)
        with self.s._conn() as db:
            old_exists = bool(db.execute("SELECT 1 FROM reflection_batches WHERE batch_id=?", (expired,)).fetchone())
        before = self.snapshot()
        accepted = self.attempt(expired, self.ids(rows))
        after = self.snapshot()
        self.out("F02", old_exists=old_exists, accepted=accepted, before=before, after=after)
        self.assertEqual((accepted, after), (False, before), "old lease can consume replacement lease's input")

    def test_F03_claim_rejects_replaced_input(self):
        rows = self.rows(count=3)
        with self.s._conn() as db:
            db.execute("UPDATE raw_logs SET content=? WHERE id=?", ("replacement before claim", rows[1]["id"]))
        bid, status = self.s.claim_reflection(OWNER, rows)
        accepted = self.attempt(bid, self.ids(rows)) if bid else False
        self.out("F03", status=status, accepted=accepted, after=self.snapshot())
        self.assertNotEqual(status, "claimed", "cached content/version was not revalidated before claim")

    def test_F04_commit_rejects_replaced_input(self):
        rows = self.rows(count=3)
        bid = self.claim(rows)
        with self.s._conn() as db:
            db.execute("UPDATE raw_logs SET content=? WHERE id=?", ("replacement after claim", rows[1]["id"]))
        before = self.snapshot()
        accepted = self.attempt(bid, self.ids(rows))
        after = self.snapshot()
        self.out("F04", accepted=accepted, before=before, after=after)
        self.assertEqual((accepted, after), (False, before), "commit accepted changed bytes under same ID")

    def test_F05_wrong_raw_id_same_owner_rejected(self):
        rows = self.rows(count=4)
        bid = self.claim(rows[:2])
        wrong_ids = self.ids(rows[2:])
        before = self.snapshot()
        accepted = self.attempt(bid, wrong_ids)
        after = self.snapshot()
        self.out("F05", claimed=self.ids(rows[:2]), supplied=wrong_ids, accepted=accepted, before=before, after=after)
        self.assertEqual((accepted, after), (False, before), "different same-owner raw_ids committed under batch")

    def test_F06_batch_owner_cannot_be_replaced(self):
        a, b = self.rows(count=2), self.rows(OTHER,count=2)
        bid = self.claim(a)
        before = self.snapshot()
        accepted = self.attempt(bid, self.ids(b), OTHER)
        after = self.snapshot()
        self.out("F06", accepted=accepted, claimed_owner=OWNER, supplied_owner=OTHER, before=before, after=after)
        self.assertEqual((accepted, after), (False, before), "batch owner and explicit commit owner not bound")

    def test_F07_nonexistent_batch_rejected(self):
        rows = self.rows(count=2)
        # create reflection_batches through real API but leave this owner's material unclaimed.
        self.claim(self.rows(OTHER,count=1), OTHER)
        before = self.snapshot()
        accepted = self.attempt("synthetic-nonexistent-batch", self.ids(rows))
        after = self.snapshot()
        self.out("F07", accepted=accepted, before=before, after=after)
        self.assertEqual((accepted, after), (False, before), "nonexistent batch marked raw consumed")

    def test_C01_valid_commit_and_same_hash_duplicate(self):
        rows = self.rows(count=2)
        bid = self.claim(rows)
        self.assertTrue(self.s.commit_reflection(bid,self.ids(rows),OWNER))
        _, status = self.s.claim_reflection(OWNER, rows)
        after = self.snapshot()
        self.out("C01", duplicate=status, after=after)
        self.assertEqual(status, "duplicate")
        self.assertFalse(self.s.get_unreflected_l1(OWNER))

    def test_C02_wrong_owner_rows_roll_back(self):
        a, b = self.rows(count=2), self.rows(OTHER,count=2)
        bid = self.claim(a)
        before = self.snapshot()
        accepted = self.attempt(bid, [a[0]["id"], b[0]["id"]], OWNER)
        after = self.snapshot()
        self.out("C02", accepted=accepted, before=before, after=after)
        self.assertEqual((accepted,after),(False,before))

    def test_C03_same_owner_pending_blocks_other_claim(self):
        rows = self.rows(count=4)
        self.claim(rows[:2])
        before = self.snapshot()
        _, status = self.s.claim_reflection(OWNER, rows[2:])
        after = self.snapshot()
        self.out("C03", status=status)
        self.assertEqual((status,after),("busy",before))


if __name__ == "__main__":
    unittest.main(verbosity=2)
