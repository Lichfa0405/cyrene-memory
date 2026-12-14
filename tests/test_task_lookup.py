import sqlite3
import tempfile
import unittest
from pathlib import Path

from experiments.task_lookup import TaskReference, find_open_task
from storage import CyreneStorage


class TestExactOpenTask(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "task-fixture.sqlite3"
        CyreneStorage(str(path))
        writer = sqlite3.connect(path)
        self.addCleanup(writer.close)
        writer.executemany(
            "INSERT INTO tasks(id, user_id, title, status, summary) VALUES (?, ?, ?, ?, ?)",
            [
                (-1, "example-a", "Malformed board row", "active", ""),
                (1, "example-a", "Reconcile", "active", "summary-only clue"),
                (2, "example-a", "Draft", "done", ""),
                (3, "example-a", "Draft", "paused", ""),
                (4, "example-b", "Reconcile", "paused", ""),
                (5, "example-b", "Other owner's task", "active", ""),
                (6, "example-a", "1", "active", ""),
                (7, "example-a", "Label_'%  ", "active", ""),
                (8, "example-a", "Duplicate", "active", ""),
                (9, "example-a", "Duplicate", "paused", ""),
                (10, "example-a", "Draft", None, ""),
                (11, "example-a", "Draft", "archived", ""),
                (12, "example-a", "Draft", "ACTIVE", ""),
                (13, "EXAMPLE-A", "Reconcile", "active", ""),
                (14, "1", "Numeric owner", "active", ""),
            ],
        )
        writer.commit()
        self.reader = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        self.reader.row_factory = sqlite3.Row
        self.addCleanup(self.reader.close)

    def lookup(self, **kwargs):
        return find_open_task(self.reader, owner_id="example-a", **kwargs)

    def test_id_and_title_project_only_a_reference(self):
        expected = TaskReference(1, "Reconcile", "active")
        self.assertEqual(self.lookup(task_id=1), expected)
        self.assertEqual(self.lookup(title="Reconcile"), expected)
        self.assertEqual(self.lookup(title="1"), TaskReference(6, "1", "active"))

    def test_owner_isolation_before_matching_and_counting(self):
        self.assertEqual(
            find_open_task(self.reader, owner_id="example-b", title="Reconcile"),
            TaskReference(4, "Reconcile", "paused"),
        )
        self.assertIsNone(self.lookup(task_id=5))
        self.assertIsNone(self.lookup(task_id=13))
        self.assertIsNone(self.lookup(title="Other owner's task"))
        self.assertIsNone(find_open_task(self.reader, owner_id="example-a ", task_id=1))

    def test_closed_and_unknown_status_do_not_redirect_or_conflict(self):
        for rejected_id in (2, 10, 11, 12, 999):
            with self.subTest(task_id=rejected_id):
                self.assertIsNone(self.lookup(task_id=rejected_id))
        self.assertEqual(self.lookup(title="Draft"), TaskReference(3, "Draft", "paused"))

    def test_duplicate_is_not_resolved_by_row_order(self):
        self.assertIsNone(self.lookup(title="Duplicate"))
        self.assertEqual(self.lookup(task_id=8), TaskReference(8, "Duplicate", "active"))
        self.assertEqual(self.lookup(task_id=9), TaskReference(9, "Duplicate", "paused"))

    def test_malformed_legacy_id_cannot_be_resolved_by_title(self):
        self.assertIsNone(self.lookup(title="Malformed board row"))
        self.assertIsNone(self.lookup(task_id=-1))

    def test_title_is_literal_no_fuzzy_or_summary_fallback(self):
        self.assertEqual(self.lookup(title="Label_'%  ").task_id, 7)
        for title in ("reconcile", "Recon", " Reconcile", "Label_'% ", "%", "summary-only clue"):
            with self.subTest(title=title):
                self.assertIsNone(self.lookup(title=title))

    def test_invalid_selectors_do_not_touch_database(self):
        statements = []
        self.reader.set_trace_callback(statements.append)
        self.assertIsNone(self.lookup())
        self.assertIsNone(self.lookup(task_id=1, title="Reconcile"))
        self.assertIsNone(self.lookup(task_id=1, title=""))
        for invalid_id in (True, 1.0, "1", 0, -1, 2**63):
            with self.subTest(task_id=invalid_id):
                self.assertIsNone(self.lookup(task_id=invalid_id))
        for value in ("", "   ", "\x00", "\ud800", b"bytes"):
            with self.subTest(value=value):
                self.assertIsNone(self.lookup(title=value))
                self.assertIsNone(find_open_task(self.reader, owner_id=value, task_id=1))
        for value in (True, 1, 1.0):
            self.assertIsNone(find_open_task(self.reader, owner_id=value, task_id=14))
        self.assertEqual(statements, [])

    def test_read_only_connection_single_statement_per_lookup(self):
        before = self.reader.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        statements = []
        self.reader.set_trace_callback(statements.append)
        self.lookup(task_id=1)
        self.lookup(title="Duplicate")
        self.lookup(title="missing")
        self.reader.set_trace_callback(None)
        self.assertEqual(len(statements), 3)
        self.assertTrue(all(statement.lstrip().startswith("SELECT ") for statement in statements))
        self.assertFalse(self.reader.in_transaction)
        self.assertEqual(self.reader.execute("SELECT * FROM tasks ORDER BY id").fetchall(), before)

    def test_storage_error_is_not_a_miss(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        with self.assertRaises(sqlite3.OperationalError):
            find_open_task(connection, owner_id="example-a", task_id=1)
