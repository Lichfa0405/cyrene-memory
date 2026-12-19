"""Synthetic host checks. Only disposable SQLite fixtures, no real QQ route."""

import sqlite3
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from experiments.project_memory_plan.binding.adapter import ChatUI
from experiments.project_memory_plan.schema.project_store import Actor, Project, Session, Store
from experiments.project_memory_plan.sharing.gateway import Gateway


class GatewayTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sharing.db"
        self.db = Store(self.path)
        self.owner = Actor("chatui:test:alpha:bot", "owner")
        self.main = Session(Actor("qq:test:alpha:bot", "owner"), "primary")
        self.a, self.b = Session(self.owner, "A"), Session(self.owner, "B")
        self.ui = ChatUI(self.db, self.owner)
        self.h, self.second = self.ui.issue(self.a), self.ui.issue(self.b)
        self.project = self.ui.create(self.h, "英语项目")
        for handle in (self.h, self.second):
            self.assertEqual(self.ui.bind(handle, self.project), "updated")
        self.ui.set_source(self.project, "fixture:reading:v1")
        self.assertEqual(self.ui.register_ref(self.h, "notes", "fixture:reading:v1"), "updated")
        self.edit("私人记录甲")
        self.now = 100
        self.gw = Gateway(self.ui, self.main, enabled=True, clock=lambda: self.now)
        self.q = self.gw.issue(self.main)
        self.text = "已复习首篇阅读。"
        self.card = {"progress": self.text}

    def edit(self, text):
        changes = dict(progress=text, blocker="私人批注", next_step="核对答案", deadline="2030-04-01")
        self.assertEqual(self.db.patch(self.b, self.db.review(self.b), changes), "updated")

    def publish(self):
        view = self.gw.preview(self.h, self.text)
        self.assertEqual(self.gw.approve(self.h, view), "updated")

    def other(self, enabled=True):
        ui = ChatUI(Store(self.path), self.owner)
        return Gateway(ui, self.main, enabled=enabled), ui.issue(self.b)

    def test_off_and_bad_configuration_never_enable_a_route(self):
        off = Gateway(self.ui, self.main)
        self.assertIsNone(off.issue(self.main))
        self.assertIsNone(off.preview(self.h, self.text))
        self.assertIsNone(off.read(None))
        for route in (self.a, None, replace(self.main, private=False),
                      Session(Actor("qq", "owner"), "primary")):
            with self.assertRaises(ValueError):
                Gateway(self.ui, route, enabled=True)
        with self.assertRaises(ValueError):
            Gateway(self.ui, self.main, enabled=1)
        with self.assertRaises(ValueError):
            Gateway(ChatUI(self.db, self.main.actor), self.main, enabled=True)

    def test_issue_is_exact_and_raw_route_is_not_an_issued_handle(self):
        self.publish()
        for alternate in (self.a, replace(self.main, private=False), replace(self.main, generation=2),
                          replace(self.main, session_id="secondary"),
                          replace(self.main, actor=Actor("qq:test:beta:bot", "owner")),
                          replace(self.main, actor=Actor("qq:test:alpha:bot", "other")),
                          replace(self.main, actor=Actor("other:test:alpha:bot", "owner"))):
            self.assertIsNone(self.gw.issue(alternate))
        other, foreign = self.other()
        for bad in (None, self.a, self.main, self.main.key, self.owner.account, "英语项目",
                    self.project, self.h, foreign, other.issue(self.main), {}, []):
            self.assertIsNone(self.gw.read(bad))
            self.assertIsNone(self.gw.begin(bad))
        for bad in (self.q, self.a, foreign, self.ui.issue(Session(self.owner, "unbound"))):
            self.assertIsNone(self.gw.preview(bad, self.text))
            self.assertEqual(self.gw.revoke(bad), "not_found")
        self.assertEqual(self.gw.read(self.q), self.card)

    def test_preview_exact_revision_original_handle_and_single_confirmation(self):
        view = self.gw.preview(self.h, self.text)
        self.assertEqual((view.project_id, view.revision, view.progress, view.recipient),
                         (self.project, 1, self.text, self.main))
        self.assertIsNone(self.gw.read(self.q))
        self.assertEqual(self.gw.approve(self.second, view), "conflict")
        for bad in (None, view._replace(), view._replace(progress="另一条。")):
            self.assertEqual(self.gw.approve(self.h, bad), "conflict")
        self.edit("私人记录乙")
        self.assertEqual(self.gw.approve(self.h, view), "conflict")
        self.assertIsNone(self.gw.read(self.q))
        fresh = self.gw.preview(self.h, self.text)
        self.assertEqual(fresh.revision, 2)
        self.assertEqual(self.gw.approve(self.h, fresh), "updated")
        self.assertEqual(self.gw.approve(self.h, fresh), "conflict")

    def test_bad_text_or_raw_private_fields_are_not_published(self):
        for text in ("", "https://invalid.test", "fixture:reading:v1", "截止明天", "资料链接", self.project,
                     "英语项目已核对。", "私人记录甲", "附带私人批注", "核对答案", "字" * 121, None):
            view = self.gw.preview(self.h, text)
            self.assertNotEqual(self.gw.approve(self.h, view), "updated")
        self.assertIsNone(self.gw.read(self.q))

    def test_one_public_field_no_read_through_to_private_draft_or_refs(self):
        self.publish()
        self.assertIsNone(self.gw.cached(self.q))
        token = self.gw.begin(self.q)
        self.assertIs(type(token), object)
        self.assertIs(type(self.gw._pending[token]), int)
        self.edit("私人记录乙")
        self.assertEqual(self.ui.read(self.h).revision, 2)
        with patch.object(self.db, "_bound_details", side_effect=AssertionError("private route")), \
                patch.object(self.db, "shared_card", side_effect=AssertionError("legacy route")):
            card = self.gw.read(self.q)
            self.assertEqual(card, self.card)
            self.assertIs(type(self.gw._cache), int)
            card.update(progress="changed", private=True)
            self.assertEqual(self.gw.cached(self.q), self.card)
            self.assertEqual(self.gw.finish(self.q, token), self.card)
            self.assertIsNone(self.gw.finish(self.q, token))
            for ref in ("notes", "fixture:reading:v1", self.project, self.gw._cache, None, []):
                self.assertIsNone(self.gw.read(self.q, ref_id=ref))
            self.assertIsNone(self.gw.read(self.q, inject=True))
        self.assertIsNone(self.db.review(self.main))
        self.assertIsNone(self.ui.resolve(self.q, "notes"))

    def test_same_title_different_project_cannot_replace_or_revoke(self):
        self.publish()
        other_id = self.ui.create(self.second, "英语项目")
        self.assertEqual(self.ui.bind(self.second, other_id), "updated")
        self.edit("另一项目")
        self.assertIsNone(self.gw.preview(self.second, self.text))
        self.assertEqual(self.gw.revoke(self.second), "not_found")
        self.assertEqual(self.gw.read(self.q), self.card)
        self.assertEqual(self.ui.bind(self.second, self.project), "updated")
        self.assertEqual(self.gw.revoke(self.second), "updated")
        self.assertIsNone(self.gw.read(self.q))

    def test_revoke_cannot_follow_a_late_switch_to_the_same_title(self):
        self.publish()
        alternate = Project(self.owner, self.ui.create(self.h, "英语项目"))
        other = Store(self.path)
        revoke = self.db.revoke

        def switch_then_revoke(*args, **kwargs):
            self.assertEqual(other.bind(self.b, alternate), "updated")
            return revoke(*args, **kwargs)

        with patch.object(self.db, "revoke", side_effect=switch_then_revoke):
            self.assertEqual(self.gw.revoke(self.second), "not_found")
        self.assertEqual(self.gw.read(self.q), self.card)

    def test_revoke_before_first_publish_fences_preview_locally_and_on_disk(self):
        other, h = self.other()
        for gw, handle in ((self.gw, self.second), (other, h)):
            view = self.gw.preview(self.h, self.text)
            self.assertEqual(gw.revoke(handle), "updated")
            self.assertEqual(self.gw.approve(self.h, view), "conflict")
            self.assertIsNone(self.gw.read(self.q))
        self.publish()

    def test_other_connection_revoke_and_same_text_reissue_invalidate_every_old_path(self):
        self.publish()
        self.assertEqual(self.gw.read(self.q), self.card)
        queued = self.gw.begin(self.q)
        later = self.gw.begin(self.q)
        other, h = self.other()
        fresh_q = other.issue(self.main)
        self.assertIsNone(other.read(fresh_q))
        self.assertIsNone(other.finish(fresh_q, queued))
        self.assertEqual(other.revoke(h), "updated")
        self.assertIsNone(self.gw.read(self.q))
        self.assertIsNone(self.gw.cached(self.q))
        self.assertIsNone(self.gw.begin(self.q))
        self.assertIsNone(self.gw.finish(self.q, queued))
        self.assertEqual(other.approve(h, other.preview(h, self.text)), "updated")
        self.assertEqual(other.read(fresh_q), self.card)
        self.assertIsNone(self.gw.finish(self.q, later))
        self.assertIsNone(self.gw.cached(self.q))
        self.assertIsNone(self.gw.read(self.q))
        self.publish()
        self.assertEqual(self.gw.read(self.q), self.card)
        self.assertIsNone(other.read(fresh_q))

    def test_unbind_rebind_and_owner_handle_rotation_never_restore_grant(self):
        self.publish()
        for change in ("unbind", "reissue"):
            token = self.gw.begin(self.q)
            self.assertEqual(self.gw.read(self.q), self.card)
            if change == "unbind":
                self.assertEqual(self.ui.unbind(self.h), "updated")
                self.assertEqual(self.ui.bind(self.h, self.project), "updated")
            else:
                self.h = self.ui.issue(self.a)
            self.assertIsNone(self.gw.read(self.q))
            self.assertIsNone(self.gw.cached(self.q))
            self.assertIsNone(self.gw.finish(self.q, token))
            self.publish()

    def test_disable_and_route_generation_invalidate_preview_grant_and_requests(self):
        for transition in ("disable", "rotate"):
            self.publish()
            token = self.gw.begin(self.q)
            view = self.gw.preview(self.second, self.text)
            old = self.q
            if transition == "disable":
                self.gw.set_enabled(False)
                self.assertIsNone(self.gw.issue(self.main))
                self.gw.set_enabled(True)
            else:
                newer = replace(self.main, generation=2)
                self.assertTrue(self.gw.rotate(newer))
                self.assertFalse(self.gw.rotate(self.main))
                self.assertIsNone(self.gw.issue(self.main))
                self.main = newer
            self.q = self.gw.issue(self.main)
            self.assertIsNone(self.gw.read(self.q))
            self.assertEqual(self.gw.approve(self.second, view), "conflict")
            self.publish()
            self.assertEqual(self.gw.read(self.q), self.card)
            self.assertIsNone(self.gw.read(old))
            self.assertIsNone(self.gw.finish(self.q, token))

    def test_reissuing_qq_handle_retires_queued_requests_not_same_route_publication(self):
        self.publish()
        token = self.gw.begin(self.q)
        view = self.gw.preview(self.h, self.text)
        fresh = self.gw.issue(self.main)
        self.assertIsNone(self.gw.read(self.q))
        self.assertIsNone(self.gw.finish(fresh, token))
        self.assertEqual(self.gw.approve(self.h, view), "conflict")
        self.assertEqual(self.gw.read(fresh), self.card)

    def test_expiry_checked_at_final_handoff_not_only_at_entry(self):
        view = self.gw.preview(self.h, self.text, ttl=1)
        self.now += 1
        self.assertEqual(self.gw.approve(self.h, view), "conflict")
        self.publish()
        self.assertEqual(self.gw.read(self.q), self.card)
        token = self.gw.begin(self.q)
        with patch.object(self.gw, "_clock", side_effect=(self.now, self.now + 300)):
            self.assertIsNone(self.gw.finish(self.q, token))
        self.assertIsNone(self.gw.finish(self.q, token))
        self.now += 300
        self.assertIsNone(self.gw.read(self.q))
        self.assertIsNone(self.gw.cached(self.q))
        self.assertIsNone(self.gw.begin(self.q))

    def test_foreign_handle_cannot_consume_the_live_callers_pending_request(self):
        self.publish()
        token = self.gw.begin(self.q)
        for bad in (self.main, self.h, object(), None):
            self.assertIsNone(self.gw.finish(bad, token))
        self.assertEqual(self.gw.finish(self.q, token), self.card)
        self.assertIsNone(self.gw.finish(self.q, token))

    def test_outage_cannot_fall_back_to_cache_and_failed_finish_stays_consumed(self):
        self.publish()
        self.assertEqual(self.gw.read(self.q), self.card)
        token = self.gw.begin(self.q)
        with patch.object(self.db, "_deliver_shared", side_effect=sqlite3.OperationalError):
            self.assertIsNone(self.gw.read(self.q))
            self.assertIsNone(self.gw.cached(self.q))
            self.assertIsNone(self.gw.finish(self.q, token))
        self.assertIsNone(self.gw.finish(self.q, token))
        self.assertEqual(self.gw.read(self.q), self.card)

    def test_reopened_disabled_host_can_revoke_but_cannot_inherit_grant(self):
        self.publish()
        key = Project(self.owner, self.project)
        stamp = self.db._prepare_shared(self.main, key)
        self.assertIsNotNone(stamp)
        other, h = self.other(enabled=False)
        self.assertIsNone(other.issue(self.main))
        self.assertEqual(other.revoke(h), "updated")
        self.assertIsNone(self.db._prepare_shared(self.main, key))
        self.assertIsNone(self.gw.read(self.q))
