"""03: storage contract for the offline review/patch path, no plugin or legacy DB."""
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

if __package__:
    from .project_store import Actor, Project, Session, Store
else:
    from project_store import Actor, Project, Session, Store


class ReviewedPatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "synthetic.db"
        self.store = Store(self.path)
        owner = Actor("fixture:editor", "student")
        self.a, self.b = Session(owner, "A"), Session(owner, "B")
        self.project = Project(owner, "english")
        self.assertEqual(self.store.create(owner, self.project, "英语"), "updated")
        for route in (self.a, self.b):
            self.assertEqual(self.store.bind(route, self.project), "updated")

    def rows(self):
        # Reopen independently. Include every project, historical version and writer.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("""
                SELECT project_key, revision, writer_binding_id, progress, blocker, next_step, deadline
                FROM state_versions ORDER BY project_key, revision
            """).fetchall()

    def test_empty_slot_first_write_and_equal_revision_after_rebind(self):
        a, b = self.store.review(self.a), self.store.review(self.b)
        self.assertEqual((a.revision, b.revision, self.rows()), (0, 0, []))
        self.assertEqual(self.store.patch(self.b, b, {"progress": "B"}), "updated")
        winner = [(b._project_key, 1, b._binding_id, "B", None, None, None)]
        reopened = Store(self.path)
        # Both a stale disjoint patch and a stale would-be no-op must stop.
        for change in ({"next_step": "A"}, {"progress": "B"}):
            self.assertEqual(reopened.patch(self.a, a, change), "conflict")
        reviewed = reopened.review(self.a)
        twin = Project(self.a.actor, "english-other")
        self.assertEqual(self.store.create(self.a.actor, twin, "英语"), "updated")
        self.assertEqual(self.store.bind(self.a, twin), "updated")
        self.assertEqual(reopened.patch(self.a, reviewed, {"progress": "A"}), "not_found")
        self.assertEqual(self.store.bind(self.a, self.project), "updated")
        self.assertEqual(reopened.review(self.a).revision, reviewed.revision)
        self.assertEqual(reopened.patch(self.a, reviewed, {"progress": "A"}), "conflict")
        self.assertEqual(self.rows(), winner)

    def test_each_explicit_null_preserves_other_fields_and_prior_versions(self):
        fields = dict(progress="初稿", blocker="等批注", next_step="校对", deadline="2028-02-29")
        for field in fields:
            with self.subTest(clear=field):
                self.assertEqual(self.store.patch(self.b, self.store.review(self.b), fields), "updated")
                before = self.rows()
                seen = self.store.review(self.a)
                self.assertEqual(self.store.patch(self.a, seen, {field: None}), "updated")
                after = Store(self.path).review(self.a)
                self.assertEqual(self.store.patch(self.a, after, {field: None}), "unchanged")
                values = {**fields, field: None}
                self.assertEqual(self.rows(), before + [
                    (seen._project_key, seen.revision + 1, seen._binding_id, *values.values())
                ])

    def test_review_does_not_splice_new_metadata_onto_old_contents(self):
        # Let B commit between state and metadata queries without timing sleeps.
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        original = self.store._bound_details(self.a)
        other, b = self.store, self.b

        class InterleavedRead(Store):
            def _snapshot(self, db, session):
                state = super()._snapshot(db, session)
                other.patch(b, other.review(b), {"progress": "B"})
                other.rename(b, "英语新版")
                other.add_ref(b, "essay", "fixture:essay")
                return state

        reviewed = InterleavedRead(self.path)._bound_details(self.a)
        self.assertEqual(reviewed, original)
        pid, label, current, refs = other._bound_details(self.a)
        self.assertEqual((pid, label, current.revision, current.progress, refs),
                         ("english", "英语新版", 1, "B", (("essay", "fixture:essay"),)))
        self.assertEqual(other.patch(self.a, reviewed[2], {"deadline": None}), "conflict")

    def test_writer_reserved_before_recheck_and_failure_before_commit_rolls_back(self):
        reviewed = self.store.review(self.a)
        events = []
        case = self

        class FailBeforeCommit(Store):
            def _snapshot(self, db, session):
                with closing(sqlite3.connect(self.path, timeout=0)) as second:
                    with case.assertRaises(sqlite3.OperationalError) as error:
                        second.execute("BEGIN IMMEDIATE")
                    case.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                events.append("reserved")
                return super()._snapshot(db, session)

            @contextmanager
            def _tx(self, write=False):
                events.append("write" if write else "read")
                with super()._tx(write) as db:
                    yield db
                    row = db.execute("SELECT revision, progress FROM state_versions").fetchone()
                    case.assertEqual(tuple(row), (1, "A"))
                    events.append("inserted")
                    raise sqlite3.OperationalError("synthetic pre-commit failure")

        with self.assertRaisesRegex(sqlite3.OperationalError, "pre-commit failure"):
            FailBeforeCommit(self.path).patch(self.a, reviewed, {"progress": "A"})
        self.assertEqual(events, ["write", "reserved", "inserted"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(Store(self.path).review(self.a), reviewed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
