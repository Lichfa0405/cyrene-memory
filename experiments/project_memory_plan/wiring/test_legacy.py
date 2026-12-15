"""Exercise the guarded old name via the synthetic host, never the plugin."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from experiments.project_memory_plan.schema.project_store import Actor, Session, Store
from experiments.project_memory_plan.wiring.adapter import (
    BIND, CREATE, LEGACY, RENAME, UNBIND, Wiring,
)
from experiments.project_memory_plan.wiring.legacy import LegacyService
from experiments.project_memory_plan.wiring.preflight import fixture_config, fixture_root, preflight


OWNER = Actor("chatui:fixture:workspace:bot", "private-marker")
QQ = Session(Actor("qq:fixture:workspace:bot", OWNER.account), "main")
PILOT, ORDINARY = Session(OWNER, "project"), Session(OWNER, "routine")
LABEL, TASK = "项目原名", "日常 A"
CHANGE = dict(title=TASK, summary="新进度", status="paused")


class LegacyTests(TestCase):
    def setUp(self):
        root = self.enterContext(fixture_root())
        paths = preflight(root, fixture_config(root))
        self.path = paths.ordinary_db
        self.store = Store(paths.pilot_db)
        self.legacy = LegacyService(self.store, OWNER, path=self.path)
        self.legacy.seed_ordinary(ORDINARY, TASK)
        paths.seal()
        self.events = []
        self.host = Wiring(self.store, OWNER, QQ, enabled=True, legacy=self.legacy, trace=self.events)
        self.pilot = self.host.verify(PILOT)
        self.ctx = self.host.verify(ORDINARY)
        self.pid = self.host.owner_action(self.pilot, CREATE, label=LABEL)
        self.assertEqual(self.host.owner_action(self.pilot, BIND, project_id=self.pid), "updated")

    def rows(self):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT id,title,summary,status FROM tasks ORDER BY id").fetchall()

    def check(self, ctx, decision="denied", **fields):
        result = self.host.dispatch(ctx, LEGACY, **fields)
        self.assertEqual(result, {"status": decision})
        handler = {"denied": "deny_legacy", "unavailable": "reject"}.get(decision, "update_legacy")
        self.assertEqual(self.events[-1], {"tool": LEGACY, "handler": handler, "decision": decision})

    def test_bound_or_previously_bound_never_reaches_ordinary_storage(self):
        with patch.object(self.legacy, "_update", side_effect=AssertionError("unexpected writer")):
            self.check(self.pilot, **CHANGE)
            self.assertEqual(self.host.owner_action(self.pilot, RENAME, label="项目新名"), "updated")
            for title in (LABEL, "项目新名", TASK, "不存在"):
                self.check(self.pilot, title=title, summary="拒绝")
            self.assertEqual(self.host.owner_action(self.ctx, BIND, project_id=self.pid), "updated")
            self.check(self.ctx, **CHANGE)
            self.assertEqual(self.host.owner_action(self.ctx, UNBIND), "updated")
            self.check(self.ctx, **CHANGE)
            self.check(self.host.verify(replace(ORDINARY, generation=2)), **CHANGE)

    def test_only_the_preapproved_private_route_and_row_can_update(self):
        before = self.rows()
        self.check(self.host.verify(Session(OWNER, "unclassified")), **CHANGE)
        for wrong in ({"title": LABEL}, {"title": self.pid}, {"title": "新建影子任务"},
                      {"scope": "ordinary"}, {"id": 1}, {"status": "archived"},
                      {"summary": None}, {"title": TASK + " "}, {"actor": OWNER}):
            self.check(self.ctx, **{**CHANGE, **wrong})
        self.assertEqual(self.rows(), before)
        self.check(self.ctx, "updated", **CHANGE)
        self.check(self.ctx, "unchanged", **CHANGE)
        self.assertEqual(self.rows(), [(1, TASK, "新进度", "paused")])
        self.host.set_enabled(False)
        self.check(self.host.verify(PILOT), **CHANGE)
        ordinary = self.host.verify(ORDINARY)
        self.check(ordinary, "updated", title=TASK, summary="完成", status="done")
        self.check(ordinary, **CHANGE)
        self.assertEqual(self.rows(), [(1, TASK, "完成", "done")])

    def test_ambiguous_or_archived_target_never_reopened(self):
        with closing(sqlite3.connect(self.path)) as db:
            for change in (
                "INSERT INTO tasks SELECT 2,title,summary,'archived' FROM tasks",
                "UPDATE tasks SET status='archived'",
                "UPDATE tasks SET title='临时改名'",
                "DELETE FROM approval",
            ):
                with db:
                    db.execute(change)
                before = self.rows()
                self.check(self.ctx, **CHANGE)
                self.assertEqual(self.rows(), before)
                with db:
                    db.execute("DELETE FROM tasks WHERE id=2")
                    db.execute("UPDATE tasks SET status='active', title=?", (TASK,))

    def test_current_label_collision_is_a_veto_even_on_approved_route(self):
        for label in (TASK, "日常ａ"):
            self.assertEqual(self.host.owner_action(self.pilot, RENAME, label=label), "updated")
            self.check(self.ctx, **CHANGE)
        self.assertEqual(self.rows(), [(1, TASK, "初始进度", "active")])

    def test_default_deny_wrong_target_and_unavailable_are_distinct(self):
        for path in (None, self.store.path, self.path.with_name("missing")):
            service = LegacyService(self.store, OWNER, path=path)
            host = Wiring(self.store, OWNER, QQ, legacy=service)
            self.assertEqual(host.dispatch(host.verify(ORDINARY), LEGACY, **CHANGE),
                             {"status": "denied"})
        with patch.object(self.legacy, "_update", side_effect=sqlite3.Error("hidden-marker")):
            self.check(self.ctx, "unavailable", **CHANGE)
        self.assertEqual(self.rows(), [(1, TASK, "初始进度", "active")])

    def test_wal_cannot_be_accepted_as_a_serialization_guard(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            self.check(self.ctx, **CHANGE)
        self.assertEqual(self.rows(), [(1, TASK, "初始进度", "active")])

    def test_pilot_guard_held_through_ordinary_commit(self):
        update = self.legacy._update

        def interleave(*args):
            result = update(*args)
            with closing(sqlite3.connect(self.store.path, timeout=0)) as peer:
                peer.execute("BEGIN IMMEDIATE")
                peer.execute("""INSERT INTO binding_events(namespace,account,session_id,project_key)
                                SELECT ?,?,?,project_key FROM projects""", ORDINARY.key)
                with self.assertRaises(sqlite3.OperationalError) as busy:
                    peer.commit()
                self.assertEqual(busy.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            return result

        with patch.object(self.legacy, "_update", side_effect=interleave):
            self.check(self.ctx, "updated", **CHANGE)
        self.assertEqual(self.host.owner_action(self.ctx, BIND, project_id=self.pid), "updated")
        self.check(self.ctx, title=TASK, summary="不可写")
        self.assertEqual(self.rows(), [(1, TASK, "新进度", "paused")])
