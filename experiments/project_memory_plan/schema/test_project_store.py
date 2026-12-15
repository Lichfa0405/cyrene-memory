"""Portable black-box drills using only temporary SQLite fixture files."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

if __package__:
    from .project_store import Actor, Session, Project, Store
else:
    from project_store import Actor, Session, Project, Store


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.db"
        self.db = Store(self.path)
        self.owner = Actor("fixture:editor:tenant-a", "7")
        self.project = Project(self.owner, "english")
        self.a = Session(self.owner, "window-a")
        self.b = Session(self.owner, "window-b")
        self.qq = Session(Actor("fixture:qq:tenant-a", "7"), "main")
        self.approved = "英语：已完成 3/5。"
        self.assertEqual(self.db.create(self.owner, self.project, "英语"), "updated")
        self.assertEqual(self.db.bind(self.a, self.project), "updated")
        self.assertEqual(self.db.bind(self.b, self.project), "updated")

    def seed(self):
        changes = dict(progress="内部草稿 A", blocker="等待批注", next_step="核对原文",
                       deadline="2030-04-01")
        self.assertEqual(self.db.patch(self.a, self.db.review(self.a), changes), "updated")

    def publish(self):
        self.seed()
        draft = self.db.review(self.a)
        self.assertEqual(self.db.grant(self.a, draft, self.qq, self.approved), "updated")
        return draft

    def test_unbound_same_owner_no_implicit_binding_by_project_label(self):
        session = Session(self.owner, "英语")
        self.assertIsNone(self.db.review(session))
        self.assertIsNone(self.db.history(session))
        self.assertEqual(self.db.add_ref(session, "notes", "fixture:english"), "not_found")
        self.assertEqual(self.db.bind(session, Project(self.owner, "英语")), "not_found")
        self.assertEqual(self.db.create(self.owner, self.project, "English"), "conflict")

    def test_same_account_foreign_namespace_and_same_title_are_separate(self):
        self.seed()
        for foreign in (Actor(self.owner.namespace, "8"), Actor("fixture:editor:tenant-b", "7")):
            route = Session(foreign, self.a.session_id)
            other = Project(foreign, self.project.project_id)
            self.assertEqual(self.db.create(foreign, self.project, "英语"), "not_found")
            self.assertEqual(self.db.bind(route, self.project), "not_found")
            self.assertEqual(self.db.create(foreign, other, "英语"), "updated")
            self.assertEqual(self.db.bind(route, other), "updated")
            self.assertEqual(self.db.review(route).revision, 0)
            self.assertEqual(self.db.patch(route, self.db.review(self.a),
                                           {"progress": "覆盖"}), "not_found")
        self.assertEqual(self.db.review(self.a).progress, "内部草稿 A")

    def test_keys_do_not_collapse_at_slashes(self):
        left = Actor("x/y", "z")
        right = Actor("x", "y/z")
        p = Project(left, "p")
        self.assertEqual(self.db.create(left, p, "英语"), "updated")
        self.assertEqual(self.db.bind(Session(right, "a"), p), "not_found")

    def test_stable_document_refs_not_session_or_state(self):
        self.assertEqual(self.db.add_ref(self.a, "unit-1", "fixture:notes:v1"), "updated")
        self.assertEqual(self.db.add_ref(self.b, "unit-1", "fixture:notes:v1"), "unchanged")
        self.assertEqual(self.db.add_ref(self.a, "unit-1", "fixture:other"), "conflict")
        self.assertEqual(self.db.add_ref(self.a, "unit-2", "fixture:notes:v1"), "conflict")
        self.assertEqual(self.db.add_ref(self.b, "unit-2", "fixture:essay:v1"), "updated")
        self.assertEqual(self.db.ref_count(self.a), 2)
        self.assertEqual(self.db.history(self.b), [])
        self.assertIsNone(self.db.ref_count(self.qq))
        self.assertEqual(self.db.add_ref(self.a, "bad", "https://example.invalid/doc"), "invalid")
        self.assertEqual(self.db.add_ref(self.a, "bad", "../notes"), "invalid")

    def test_two_windows_reopen_and_late_even_if_apparent_noop(self):
        self.seed()
        first, second = self.db.review(self.a), self.db.review(self.b)
        self.assertEqual(self.db.patch(self.b, second, {"progress": "内部草稿 B"}), "updated")
        db = Store(self.path)
        self.assertEqual(db.patch(self.a, first, {"progress": "内部草稿 A"}), "conflict")
        self.assertEqual(db.patch(self.a, first, {"blocker": None}), "conflict")
        latest = db.review(self.a)
        self.assertEqual((latest.progress, latest.blocker, latest.next_step, latest.deadline),
                         ("内部草稿 B", "等待批注", "核对原文", "2030-04-01"))
        self.assertEqual(db.patch(self.a, latest, {"blocker": None}), "updated")
        self.assertEqual([v["revision"] for v in db.history(self.a)], [1, 2, 3])
        self.assertEqual(db.history(self.a)[0]["blocker"], "等待批注")
        self.assertIsNone(db.review(self.b).blocker)

    def test_two_genuinely_concurrent_writers_one_wins(self):
        self.seed()
        gate = Barrier(2)
        def step(route):
            db = Store(self.path)
            draft = db.review(route)
            gate.wait(timeout=5)
            return db.patch(route, draft, {"next_step": route.session_id})
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(step, [self.a, self.b]), ["updated", "conflict"])
        self.assertEqual(len(self.db.history(self.a)), 2)

    def test_aba_content_revert_still_invalidates_obsolete_snapshot(self):
        self.seed()
        old = self.db.review(self.a)
        for value in ("内部草稿 B", old.progress):
            self.db.patch(self.b, self.db.review(self.b), {"progress": value})
        self.assertEqual(self.db.patch(self.a, old, {"next_step": "旧操作"}), "conflict")
        self.assertEqual(self.db.review(self.b).revision, 3)

    def test_binding_rotation_wrong_window_and_cross_file(self):
        self.seed()
        old = self.db.review(self.a)
        self.assertEqual(self.db.patch(self.b, old, {"progress": "不应写入"}), "conflict")
        self.assertEqual(self.db.unbind(self.a), "updated")
        self.assertIsNone(self.db.review(self.a))
        self.assertEqual(self.db.patch(self.a, old, {"progress": "失效"}), "not_found")
        self.db.bind(self.a, self.project)
        self.assertEqual(self.db.patch(self.a, old, {"progress": "复活"}), "conflict")
        second = Store(self.path.with_name("second.db"))
        second.create(self.owner, self.project, "英语")
        second.bind(self.a, self.project)
        self.assertEqual(second.patch(self.a, old, {"progress": "串库"}), "not_found")

    def test_validation_atomic_and_noop_adds_no_history(self):
        self.seed()
        snapshot = self.db.review(self.a)
        for bad in ({"deadline": "2030-02-29"}, {"deadline": "明天"},
                    {"progress": "好", "unknown": None}, {"blocker": " "}, {},
                    {"next_step": True}, {"progress": "a\nb"}):
            self.assertEqual(self.db.patch(self.a, snapshot, bad), "invalid")
        self.assertEqual(self.db.patch(self.a, snapshot, {"deadline": "2030-04-01"}), "unchanged")
        self.assertEqual(self.db.patch(self.a, replace(snapshot, progress="伪稿"),
                                       {"blocker": None}), "conflict")
        self.assertEqual(len(self.db.history(self.a)), 1)

    def test_only_approved_card_no_private_read_or_write_binding(self):
        self.db.add_ref(self.a, "note-x", "fixture:english:notes:v1")
        draft = self.publish()
        db = Store(self.path)
        self.assertIsNone(db.review(self.qq))
        self.assertIsNone(db.history(self.qq))
        self.assertIsNone(db.ref_count(self.qq))
        self.assertEqual(db.patch(self.qq, draft, {"progress": "不应写入"}), "not_found")
        self.assertEqual(db.add_ref(self.qq, "note-y", "fixture:other"), "not_found")
        self.assertEqual(db.revoke(self.qq, self.qq), "not_found")
        card = db.shared_card(self.qq)
        self.assertEqual(set(card), {"label", "published_revision", "published_at", "progress"})
        self.assertEqual((card["label"], card["published_revision"], card["progress"]),
                         ("已发布进度", 1, self.approved))
        self.assertTrue(card["published_at"].endswith("Z"))
        self.assertEqual(db.read_shared(self.qq), self.approved)
        with closing(sqlite3.connect(self.path)) as raw:
            self.assertEqual(raw.execute("SELECT count(*) FROM binding_events").fetchone()[0], 2)

    def test_share_exact_target_only(self):
        self.publish()
        for route in (replace(self.qq, session_id="secondary"), replace(self.qq, private=False),
                      replace(self.qq, generation=2),
                      replace(self.qq, actor=Actor(self.qq.actor.namespace, "other")),
                      replace(self.qq, actor=Actor("fixture:qq:tenant-b", "7"))):
            self.assertIsNone(self.db.shared_card(route))
        self.assertIsNone(self.db.review(replace(self.a, private=False)))
        self.assertIsNone(self.db.review(replace(self.a, generation=2)))
        self.assertEqual(self.db.grant(self.a, self.db.review(self.a),
                                       replace(self.qq, private=False), self.approved), "not_found")

    def test_private_edits_do_not_signal_or_publish_source_revision(self):
        self.publish()
        card = self.db.shared_card(self.qq)
        stale = self.db.review(self.a)
        for value in ("内部二稿", "内部三稿"):
            self.db.patch(self.b, self.db.review(self.b), {"progress": value})
        self.assertEqual(self.db.shared_card(self.qq), card)
        self.assertEqual(self.db.grant(self.a, stale, self.qq, "英语：已完成 4/5。"), "conflict")
        current = self.db.review(self.b)
        self.assertEqual(current.revision, 3)
        self.assertEqual(self.db.grant(self.b, current, self.qq, "英语：已完成 4/5。"), "updated")
        self.assertEqual(self.db.shared_card(self.qq)["published_revision"], 2)
        self.assertEqual(self.db.read_shared(self.qq), "英语：已完成 4/5。")

    def test_revoke_survives_reopening_and_rejects_old_publish_replay(self):
        original = self.publish()
        self.assertEqual(self.db.revoke(self.b, self.qq), "updated")
        db = Store(self.path)
        self.assertIsNone(db.read_shared(self.qq))
        self.assertEqual(db.grant(self.a, original, self.qq, self.approved), "conflict")
        self.assertIsNone(db.read_shared(self.qq))
        self.assertEqual(db.revoke(self.a, self.qq), "unchanged")
        self.assertEqual(db.review(self.a).revision, 1)
        self.assertEqual(db.grant(self.a, db.review(self.a), self.qq, self.approved), "updated")
        self.assertEqual(db.shared_card(self.qq)["published_revision"], 2)

    def test_recipient_rebound_never_resurrects_old_grant(self):
        self.publish()
        other = Project(self.qq.actor, "another")
        self.db.create(self.qq.actor, other, "其他项目")
        old = self.db.review(self.a)
        self.db.bind(self.qq, other)
        self.assertIsNone(self.db.read_shared(self.qq))
        self.assertEqual(self.db.grant(self.a, old, self.qq, self.approved), "conflict")
        self.db.unbind(self.qq)
        self.assertIsNone(self.db.read_shared(self.qq))
        self.assertEqual(self.db.grant(self.a, old, self.qq, self.approved), "conflict")

    def test_multiple_projects_no_implicit_winner_no_cross_project_revoke(self):
        self.publish()
        other = Project(self.owner, "math")
        self.db.create(self.owner, other, "数学")
        self.db.bind(self.b, other)
        self.db.patch(self.b, self.db.review(self.b), {"progress": "另一个私稿"})
        self.db.grant(self.b, self.db.review(self.b), self.qq, "数学：已复习。")
        self.assertIsNone(self.db.read_shared(self.qq))
        self.assertEqual(self.db.read_shared(self.qq, self.project), self.approved)
        self.assertEqual(self.db.read_shared(self.qq, other), "数学：已复习。")
        self.db.revoke(self.b, self.qq)
        self.assertEqual(self.db.read_shared(self.qq), self.approved)
        self.assertIsNone(self.db.read_shared(self.qq, other))

    def test_ref_and_private_copy_are_not_valid_approved_text(self):
        self.seed()
        self.db.add_ref(self.a, "note-x", "fixture:notes:v1")
        draft = self.db.review(self.a)
        for text in ("", "链接 https://example.invalid", "note-x", "fixture:notes:v1",
                     draft.progress, draft.blocker, draft.next_step, draft.deadline,
                     "第一行\n第二行", "长" * 121):
            self.assertEqual(self.db.grant(self.a, draft, self.qq, text), "invalid")
        self.assertIsNone(self.db.shared_card(self.qq))

    def test_append_only_guards_and_relationships(self):
        self.publish()
        self.db.add_ref(self.a, "unit-1", "fixture:notes:v1")
        with closing(sqlite3.connect(self.path)) as raw:
            self.assertEqual(raw.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
            for table in ("projects", "binding_events", "project_refs", "state_versions", "share_events"):
                with self.assertRaises(sqlite3.IntegrityError):
                    raw.execute(f"DELETE FROM {table}")
                raw.rollback()
                with self.assertRaises(sqlite3.IntegrityError):
                    raw.execute(f"UPDATE {table} SET project_key=project_key")
                raw.rollback()

    def test_rename_preserves_identity_history_references_and_approved_card(self):
        self.db.add_ref(self.a, "unit-b", "fixture:notes:v1")
        self.db.add_ref(self.b, "unit-a", "fixture:essay:v1")
        self.publish()
        original, previous = self.db.review(self.b), self.db.shared_card(self.qq)
        self.assertEqual(self.db.rename(self.a, "英语·阅读"), "updated")
        self.assertEqual(self.db.rename(self.b, "英语·阅读"), "unchanged")
        db = Store(self.path)
        self.assertEqual(db.label(self.b), "英语·阅读")
        self.assertEqual(db.review(self.b), original)
        self.assertEqual(db.reference_ids(self.b), ("unit-a", "unit-b"))
        self.assertEqual(db.shared_card(self.qq), previous)
        self.assertEqual(db.rename(self.qq, "越权修改"), "not_found")
        self.assertIsNone(db.label(self.qq))
        self.assertIsNone(db.reference_ids(self.qq))
        self.assertEqual(db.patch(self.b, original, {"next_step": "继续核查"}), "updated")
        self.assertEqual(len(db.history(self.a)), 2)

    def test_owner_two_projects_exact_same_ref_id_different_source(self):
        other = Project(self.owner, "english-2")
        self.db.create(self.owner, other, "英语")
        self.db.bind(self.b, other)
        self.assertEqual(self.db.add_ref(self.a, "notes", "fixture:first"), "updated")
        self.assertEqual(self.db.add_ref(self.b, "notes", "fixture:second"), "updated")
        self.assertEqual(self.db.add_ref(self.b, "extra", "fixture:another"), "updated")
        self.assertEqual(self.db.reference_ids(self.a), ("notes",))
        self.assertEqual(self.db.reference_ids(self.b), ("extra", "notes"))
        self.assertEqual(self.db.add_ref(self.a, "notes", "fixture:second"), "conflict")

    def test_unrelated_sqlite_rejected_unchanged(self):
        other = self.path.with_name("unrelated.db")
        with closing(sqlite3.connect(other)) as raw:
            raw.execute("CREATE TABLE unrelated(a TEXT)")
        before = other.read_bytes()
        with self.assertRaises(ValueError):
            Store(other)
        self.assertEqual(other.read_bytes(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
