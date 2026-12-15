"""Defensive tests of the simulated 03 tool boundary; no application imports."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from experiments.project_memory_plan.binding.adapter import ChatUI
from experiments.project_memory_plan.schema.project_store import Actor, Session, Store
from experiments.project_memory_plan.sharing.gateway import Gateway
from experiments.project_memory_plan.writeback.service import LEGACY, PATCH, REVIEW, WriteService


class ServiceTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "synthetic.db"
        self.store = Store(self.path)
        self.owner = Actor("chatui:test:alpha:bot", "owner-marker")
        self.a, self.b = Session(self.owner, "A"), Session(self.owner, "B")
        self.ui = ChatUI(self.store, self.owner)
        self.h, self.other = self.ui.issue(self.a), self.ui.issue(self.b)
        self.label = "英语项目"
        self.project = self.ui.create(self.h, self.label)
        self.twin = self.ui.create(self.h, self.label)
        for handle in (self.h, self.other):
            self.assertEqual(self.ui.bind(handle, self.project), "updated")
        self.events = []
        self.svc = WriteService(self.ui, enabled=True, trace=self.events)
        self.initial = dict(progress="私稿甲", blocker="待核对", next_step="重读", deadline="2030-04-01")

    def review(self, handle):
        result = self.svc.dispatch(handle, REVIEW, project_id=self.project)
        self.assertEqual(result["status"], "reviewed")
        return result

    @staticmethod
    def request(view, changes):
        return dict(project_id=view["project_id"], revision=view["revision"],
                    ticket=view["ticket"], changes=changes)

    def edit(self, handle, view, changes, expected):
        result = self.svc.dispatch(handle, PATCH, **self.request(view, changes))
        self.assertEqual(result, {"status": expected})

    def seed(self):
        view = self.review(self.h)
        self.assertEqual(view["revision"], 0)
        self.edit(self.h, view, self.initial, "updated")

    def test_default_off_still_explicitly_denies_legacy_on_verified_route(self):
        svc = WriteService(self.ui, trace=self.events)
        self.assertEqual(svc.dispatch(self.h, REVIEW, project_id=self.project), {"status": "disabled"})
        self.assertEqual(svc.dispatch(self.h, PATCH), {"status": "disabled"})
        self.assertEqual(svc.dispatch(self.h, "cyrene_update_task", title=self.label,
                                      summary="旧摘要", status="active"), {"status": "denied"})
        self.assertEqual(self.events[-1], {"tool": "cyrene_update_task", "handler": "deny_legacy",
                                           "decision": "denied"})
        self.assertEqual(self.store.history(self.a), [])

    def test_legacy_reaches_dedicated_handler_only_for_bound_owner(self):
        self.seed()
        before = self.store.history(self.a)
        stale = self.ui.issue(Session(self.owner, "old"))
        self.assertEqual(self.ui.bind(stale, self.project), "updated")
        self.ui.issue(Session(self.owner, "old", generation=2))
        unbound = self.ui.issue(Session(self.owner, "new"))
        qq = Session(Actor("qq:test:alpha:bot", self.owner.account), "A")
        foreign = ChatUI(self.store, self.owner).issue(self.a)
        for session in (qq, replace(self.a, private=False)):
            self.assertIsNone(self.ui.issue(session))
        with (patch.object(self.svc, "_deny_legacy", wraps=self.svc._deny_legacy) as deny,
              patch.object(self.store, "patch", side_effect=AssertionError("unexpected writer"))):
            for bad in (None, stale, unbound, foreign, qq, self.a, self.owner.account, {}, []):
                self.assertEqual(self.svc.dispatch(bad, LEGACY, title=self.label),
                                 {"status": "not_found"})
                self.assertEqual(self.events[-1]["handler"], "reject")
            self.assertEqual(self.svc.dispatch(self.h, LEGACY + " "), {"status": "invalid"})
            deny.assert_not_called()
            for handle in (self.h, self.other):
                result = self.svc.dispatch(handle, LEGACY, title=self.label, summary="错误内容",
                                           status="active")
                self.assertEqual(result, {"status": "denied"})
                self.assertEqual(self.events[-1]["handler"], "deny_legacy")
            self.assertEqual(deny.call_count, 2)
        self.assertEqual(self.store.history(self.a), before)

    def test_switch_provider_and_observer_must_be_trusted(self):
        with self.assertRaises(TypeError):
            WriteService(self.ui, enabled=True)
        for bad in (None, 1, (), self.events.append, type("Observer", (list,), {})()):
            with self.assertRaises(ValueError):
                WriteService(self.ui, enabled=True, trace=bad)
        with self.assertRaises(ValueError):
            WriteService(self.ui, enabled=1, trace=self.events)
        for ns in ("chatui", "qq:test:alpha:bot", "chatui::alpha:bot"):
            with self.assertRaises(ValueError):
                WriteService(ChatUI(self.store, Actor(ns, "owner")), trace=self.events)
        view = self.review(self.h)
        with patch.object(self.svc, "_trace", None):
            self.edit(self.h, view, self.initial, "unavailable")
        self.assertEqual(self.store.history(self.a), [])

    def test_no_lookup_or_creation_by_title_no_client_identity(self):
        for kwargs in ({}, {"title": self.label}, {"project_id": self.project, "actor": self.owner},
                       {"project_id": self.project, "handle": self.other},
                       {"project_id": self.project, "tool": LEGACY}, {"project_id": None}):
            self.assertEqual(self.svc.dispatch(self.h, REVIEW, **kwargs), {"status": "invalid"})
        for pid in (self.twin, self.label, "missing"):
            self.assertEqual(self.svc.dispatch(self.h, REVIEW, project_id=pid), {"status": "not_found"})
        self.assertEqual(self.store.history(self.a), [])
        self.assertEqual(self.ui.read(self.h).project_id, self.project)

    def test_replay_swapped_ticket_and_reissued_handle_cannot_write(self):
        view = self.review(self.h)
        other = self.review(self.other)
        self.edit(self.other, view, self.initial, "conflict")
        self.edit(self.h, other, self.initial, "conflict")
        self.edit(self.h, dict(view, ticket=object()), self.initial, "conflict")
        fresh = self.review(self.h)
        self.edit(self.h, view, self.initial, "conflict")
        self.edit(self.h, fresh, self.initial, "updated")
        self.edit(self.h, fresh, {"progress": "重复"}, "conflict")
        old = self.review(self.h)
        new = self.ui.issue(self.a)
        self.edit(self.h, old, {"progress": "重复"}, "not_found")
        self.edit(new, old, {"progress": "重复"}, "conflict")
        self.assertEqual(len(self.store.history(self.a)), 1)

    def test_snapshot_is_process_and_service_local(self):
        view = self.review(self.h)
        second = WriteService(self.ui, trace=[], enabled=True)
        args = self.request(view, self.initial)
        self.assertEqual(second.dispatch(self.h, PATCH, **args), {"status": "conflict"})
        with patch.object(self.svc, "_pid", -1):
            self.edit(self.h, view, self.initial, "unavailable")
        self.assertEqual(self.store.history(self.a), [])

    def test_missing_fields_wrong_revision_and_whole_replacement_are_rejected(self):
        for missing in ("ticket", "revision", "project_id", "changes"):
            request = self.request(self.review(self.h), self.initial)
            del request[missing]
            self.assertEqual(self.svc.dispatch(self.h, PATCH, **request), {"status": "invalid"})
        for bad in (False, 0.0, "0", -1, 2**63, None):
            view = self.review(self.h)
            self.edit(self.h, dict(view, revision=bad), self.initial, "invalid")
        self.edit(self.h, dict(self.review(self.h), revision=1), self.initial, "conflict")
        self.edit(self.h, dict(self.review(self.h), project_id=self.twin), self.initial, "not_found")
        for extra in ("title", "summary", "status", "actor", "snapshot", "trace", "enabled"):
            request = self.request(self.review(self.h), self.initial)
            request[extra] = "不可覆盖"
            self.assertEqual(self.svc.dispatch(self.h, PATCH, **request), {"status": "invalid"})
        self.assertEqual(self.store.history(self.a), [])

    def test_four_canonical_fields_only_and_no_partial_invalid_write(self):
        self.seed()
        before = self.store.history(self.a)
        subclass = type("Key", (str,), {})
        for changes in ({}, None, [], {"progress": ""}, {"blocker": " "}, {"next_step": 0},
                        {"deadline": "2030-02-29"}, {"summary": None}, {"progress": "B", "extra": 1},
                        {"进展": "B"}, {subclass("progress"): "B"}, type("Map", (dict,), {})(self.initial)):
            view = self.review(self.h)
            self.edit(self.h, view, changes, "invalid")
            self.edit(self.h, view, {"progress": "B"}, "conflict")
        self.assertEqual(self.store.history(self.a), before)

    def test_clear_only_explicit_null_and_leave_omissions_untouched(self):
        self.seed()
        self.edit(self.other, self.review(self.other), {"blocker": None}, "updated")
        self.edit(self.h, self.review(self.h), {"blocker": None}, "unchanged")
        latest = self.review(self.h)
        self.assertEqual(set(latest), {"status", "project_id", "revision", "ticket", *self.initial})
        self.assertEqual(latest["revision"], 2)
        self.assertEqual({k: latest[k] for k in self.initial}, dict(self.initial, blocker=None))
        self.assertEqual(len(self.store.history(self.a)), 2)

    def test_b_wins_a_conflicts_even_for_noop_or_disjoint_change(self):
        self.seed()
        old = self.review(self.h)
        c = self.ui.issue(Session(self.owner, "C"))
        self.assertEqual(self.ui.bind(c, self.project), "updated")
        same = self.review(c)
        self.edit(self.other, self.review(self.other), {"progress": "私稿乙"}, "updated")
        before = Store(self.path).history(self.b)
        self.edit(self.h, old, {"blocker": None}, "conflict")
        self.edit(c, same, {"progress": "私稿甲"}, "conflict")
        self.assertEqual(Store(self.path).history(self.a), before)
        self.assertEqual({k: before[-1][k] for k in self.initial}, dict(self.initial, progress="私稿乙"))

    def test_substituting_new_revision_does_not_refresh_a_stale_ticket(self):
        self.seed()
        old = self.review(self.h)
        self.edit(self.other, self.review(self.other), {"progress": "私稿乙"}, "updated")
        old["revision"] = self.ui.read(self.other).revision
        self.edit(self.h, old, {"blocker": None}, "conflict")
        current = self.ui.read(self.h)
        self.assertEqual((current.revision, current.progress, current.blocker), (2, "私稿乙", "待核对"))

    def test_rebind_after_review_even_back_to_same_project_invalidates_ticket(self):
        self.seed()
        view = self.review(self.h)
        self.assertEqual(self.ui.bind(self.h, self.twin), "updated")
        self.assertEqual(self.ui.bind(self.h, self.project), "updated")
        self.edit(self.h, view, {"progress": "错误"}, "conflict")
        view = self.review(self.h)
        self.assertEqual(self.ui.unbind(self.h), "updated")
        self.edit(self.h, view, {"progress": "错误"}, "not_found")
        self.assertEqual(len(self.store.history(self.b)), 1)

    def test_client_cannot_mutate_retained_snapshot_or_pending_change(self):
        self.seed()
        view = self.review(self.h)
        view["blocker"] = None
        changes = {"progress": "乙"}
        commit = self.store.patch

        def pending(session, snapshot, owned):
            self.assertIsNot(owned, changes)
            self.assertEqual(self.events[-1]["handler"], "patch")
            changes["progress"], changes["deadline"] = "错误", None
            return commit(session, snapshot, owned)

        with patch.object(self.store, "patch", side_effect=pending):
            self.edit(self.h, view, changes, "updated")
        latest = self.review(self.other)
        self.assertEqual({k: latest[k] for k in self.initial}, dict(self.initial, progress="乙"))

    def test_trace_and_errors_never_echo_unknown_names_bodies_or_tickets(self):
        self.seed()
        view = self.review(self.h)
        with patch.object(self.store, "patch", side_effect=sqlite3.Error("hidden-db-marker")):
            self.edit(self.h, view, {"progress": "乙"}, "unavailable")
        self.edit(self.h, view, {"progress": "乙"}, "conflict")
        with patch.object(self.store, "patch", return_value="hidden-storage-message"):
            self.edit(self.h, self.review(self.h), {"progress": "乙"}, "unavailable")
        with patch.object(self.store, "_owner", side_effect=sqlite3.Error("hidden-db-marker")):
            self.assertEqual(self.svc.dispatch(self.h, LEGACY), {"status": "unavailable"})
            self.assertEqual(self.events[-1]["handler"], "reject")
        self.assertEqual(self.svc.dispatch(self.h, "hidden-name-marker"), {"status": "invalid"})
        self.assertEqual(self.events[-1], {"tool": "unknown", "handler": "reject", "decision": "invalid"})
        result = self.svc.dispatch(self.h, LEGACY, title=self.label, summary="hidden-summary-marker")
        self.assertEqual(result, {"status": "denied"})
        for event in self.events:
            self.assertEqual(set(event), {"tool", "handler", "decision"})
        encoded = json.dumps(self.events, ensure_ascii=False)
        for marker in ("hidden", self.label, self.owner.account, self.project, *self.initial.values()):
            self.assertNotIn(marker, encoded)
        self.assertEqual(len(self.store.history(self.b)), 1)

    def test_private_edit_neither_takes_qq_handle_nor_republishes(self):
        self.seed()
        qq = Session(Actor("qq:test:alpha:bot", self.owner.account), "target")
        gateway = Gateway(self.ui, qq, enabled=True)
        q = gateway.issue(qq)
        text = "已完成首篇阅读。"
        self.assertEqual(gateway.approve(self.h, gateway.preview(self.h, text)), "updated")
        view = self.review(self.h)
        self.assertEqual(self.svc.dispatch(q, REVIEW, project_id=self.project), {"status": "not_found"})
        self.assertEqual(self.svc.dispatch(q, LEGACY, title=self.label), {"status": "not_found"})
        self.edit(q, view, {"progress": "私稿乙"}, "not_found")
        self.edit(self.h, view, {"progress": "私稿乙"}, "updated")
        self.assertEqual(gateway.read(q), {"progress": text})
