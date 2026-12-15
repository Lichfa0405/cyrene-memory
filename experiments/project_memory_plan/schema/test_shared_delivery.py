"""Ticket 02: durable authorization fences in synthetic temporary fixtures only."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event

if __package__:
    from .project_store import Actor, Project, Session, Store
else:
    from project_store import Actor, Project, Session, Store


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.db"
        self.store = Store(self.path)
        self.other = Store(self.path)
        self.owner = Actor("fixture:chat:one", "7")
        self.project = Project(self.owner, "english")
        self.a, self.b = Session(self.owner, "a"), Session(self.owner, "b")
        self.qq = Session(Actor("fixture:qq:one", "7"), "main")
        self.text = "阅读完成。"
        self.seed(self.store, self.a, self.project)
        self.assertEqual(self.store.bind(self.b, self.project), "updated")

    def seed(self, db, source, project):
        self.assertEqual(db.create(self.owner, project, "英语"), "updated")
        self.assertEqual(db.bind(source, project), "updated")
        self.assertEqual(db.patch(source, db.review(source), {"progress": "内部草稿"}), "updated")

    def publish(self, source=None):
        route = source or self.a
        status, stamp = self.store._publish(route, self.store.review(route), self.qq, self.text)
        self.assertEqual(status, "updated")
        return stamp

    def deliver(self, stamp):
        return self.other._deliver_shared(self.qq, self.project, stamp, lambda text: text)

    def revoke(self):
        return self.other.revoke(self.b, self.qq, expected_project=self.project)

    def test_metadata_and_stale_delivery_read_no_body_or_private_state(self):
        columns = set()

        def trace(op, table, column, *_):
            if op == sqlite3.SQLITE_READ:
                columns.add((table, column))
            return sqlite3.SQLITE_OK

        class Probe(Store):
            @contextmanager
            def _tx(self, write=False):
                with super()._tx(write) as db:
                    db.set_authorizer(trace)
                    yield db

        old, current = self.publish(), self.publish()
        self.store.patch(self.b, self.store.review(self.b), {"progress": "未发布的更正"})
        probe = Probe(self.path)
        self.assertEqual(probe._prepare_shared(self.qq, self.project), current)
        self.assertIsNone(probe._deliver_shared(self.qq, self.project, old, self.fail))
        self.assertNotIn(("share_events", "approved_progress"), columns)
        self.assertEqual(probe._deliver_shared(self.qq, self.project, current, str), self.text)
        self.assertIn(("share_events", "approved_progress"), columns)
        self.assertFalse({"state_versions", "project_refs"} & {table for table, _ in columns})

    def test_identical_reissue_and_revoke_invalidate_pending_across_connections(self):
        first = self.publish()
        self.assertEqual(self.store.grant(self.a, self.store.review(self.a), self.qq, self.text),
                         "unchanged")  # legacy repeated grant is not an explicit reissue
        self.assertEqual(self.deliver(first), self.text)
        second = self.publish()
        self.assertNotEqual(first.event_id, second.event_id)
        self.assertIsNone(self.deliver(first))
        self.assertEqual(self.deliver(second), self.text)
        self.assertEqual(self.revoke(), "updated")
        self.assertIsNone(Store(self.path)._prepare_shared(self.qq, self.project))
        self.assertIsNone(self.deliver(second))
        third = self.publish()
        self.assertEqual(third.published_revision, 3)
        self.assertIsNone(self.deliver(second))
        self.assertEqual(self.deliver(third), self.text)

    def test_explicit_approval_checks_current_label_and_id_in_publication_transaction(self):
        preview = self.store.review(self.a)
        self.assertEqual(self.other.rename(self.b, "阅读练习"), "updated")
        for text in ("阅读练习已完成。", "English 已完成。"):
            self.assertEqual(self.store._publish(self.a, preview, self.qq, text), ("invalid", None))
        self.assertIsNone(self.other._prepare_shared(self.qq, self.project))
        # The old storage example still accepts its previous sample format.
        self.assertEqual(self.store.grant(self.a, preview, self.qq, "阅读练习已完成。"), "updated")

    def test_scoped_revoke_fences_preview_even_if_never_published_or_already_revoked(self):
        for revision in (1, 2):
            preview = self.store.review(self.a)
            self.assertEqual(self.revoke(), "updated")
            self.assertEqual(self.store._publish(self.a, preview, self.qq, self.text),
                             ("conflict", None))
            self.assertIsNone(self.store.shared_card(self.qq, self.project))
            self.assertEqual(self.publish().published_revision, revision)
            self.assertEqual(self.revoke(), "updated")
            self.assertEqual(self.store.revoke(self.a, self.qq), "unchanged")

    def test_revoke_after_owner_switch_cannot_follow_window_into_another_project(self):
        first = self.publish()
        second = Project(self.owner, "other")
        self.seed(self.store, self.b, second)
        other = self.publish(self.b)
        self.assertEqual(self.revoke(), "not_found")
        self.assertEqual(self.deliver(first), self.text)
        self.assertEqual(self.other._prepare_shared(self.qq, second), other)
        self.assertIsNone(self.deliver(other))
        self.assertIsNone(self.other._deliver_shared(self.qq, second, first, self.fail))

    def test_route_and_binding_aba_never_resurrect_a_pending_read(self):
        stamp = self.publish()
        for wrong in (replace(self.qq, private=False), replace(self.qq, generation=2),
                      replace(self.qq, actor=Actor("fixture:qq:two", "7")), self.a, None):
            self.assertIsNone(self.other._prepare_shared(wrong, self.project))
            self.assertIsNone(self.other._deliver_shared(wrong, self.project, stamp, self.fail))
        self.assertIsNone(self.other._deliver_shared(self.qq, None, stamp, self.fail))
        self.assertEqual(self.other.bind(self.a, self.project), "updated")
        self.assertIsNone(self.deliver(stamp))
        stamp = self.publish()
        other = Project(self.qq.actor, "another")
        self.other.create(self.qq.actor, other, "英语")
        self.other.bind(self.qq, other)
        self.other.unbind(self.qq)
        self.assertIsNone(self.deliver(stamp))
        self.assertIsNone(self.store._prepare_shared(self.qq, self.project))

    def test_equal_event_number_and_project_id_in_different_files_are_not_the_same_stamp(self):
        stamp = self.publish()
        copy = Store(self.path.with_name("second.db"))
        self.seed(copy, self.a, self.project)
        _, foreign = copy._publish(self.a, copy.review(self.a), self.qq, self.text)
        self.assertEqual(stamp.event_id, foreign.event_id)
        self.assertIsNone(self.deliver(foreign))

    def test_confirmation_racing_first_revoke_cannot_leave_a_live_grant(self):
        preview = self.store.review(self.a)
        start = Barrier(2)

        def confirm():
            start.wait(timeout=5)
            return self.store._publish(self.a, preview, self.qq, self.text)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(confirm)
            start.wait(timeout=5)
            self.assertEqual(self.revoke(), "updated")
            status, stamp = worker.result(timeout=5)
        self.assertIn(status, ("updated", "conflict"))
        self.assertEqual(stamp is not None, status == "updated")
        self.assertIsNone(self.deliver(stamp))
        self.assertIsNone(Store(self.path)._prepare_shared(self.qq, self.project))

    def test_failed_withdrawal_rolls_back_and_does_not_report_success(self):
        class FailingStore(Store):
            @staticmethod
            def _append_share(*args):
                Store._append_share(*args)
                raise sqlite3.OperationalError("simulated failure before commit")

        stamp = self.publish()
        with self.assertRaises(sqlite3.OperationalError):
            FailingStore(self.path).revoke(self.b, self.qq, expected_project=self.project)
        self.assertEqual(self.deliver(stamp), self.text)
        self.assertEqual(self.revoke(), "updated")
        self.assertIsNone(self.deliver(stamp))

    def test_handoff_holds_writer_slot_until_callback_finishes(self):
        entered, attempted = Event(), Event()
        order = []

        def withdraw():
            self.assertTrue(entered.wait(5))
            try:
                # Probe a real second connection without relying on scheduling sleeps.
                with closing(sqlite3.connect(self.path, timeout=0)) as raw:
                    with self.assertRaises(sqlite3.OperationalError) as failure:
                        raw.execute("BEGIN IMMEDIATE")
                    self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            finally:
                attempted.set()
            order.append(self.revoke())

        def handoff(text):
            entered.set()
            self.assertTrue(attempted.wait(5))
            order.append(text)

        stamp = self.publish()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(withdraw)
            self.store._deliver_shared(self.qq, self.project, stamp, handoff)
            future.result(timeout=5)
        self.assertEqual(order, [self.text, "updated"])
        self.assertIsNone(self.store._deliver_shared(self.qq, self.project, stamp, self.fail))


if __name__ == "__main__":
    unittest.main(verbosity=2)
