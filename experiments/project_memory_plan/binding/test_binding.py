"""Black-box checks for the simulated host, using only synthetic local data."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from experiments.project_memory_plan.binding.adapter import ChatUI
from experiments.project_memory_plan.binding.drill import run
from experiments.project_memory_plan.schema.project_store import Actor, Project, Session, Store


class BindingTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ticket-01.db"
        self.store = Store(self.path)
        self.owner = Actor("chatui:test:tenant:bot", "subject")
        self.session = Session(self.owner, "pane")
        self.ui = ChatUI(self.store, self.owner)
        self.h = self.ui.issue(self.session)
        self.p = self.ui.create(self.h, "英语")
        self.q = self.ui.create(self.h, "英语")
        self.source = "fixture:quiz:v2"

    def bind(self):
        self.assertEqual(self.ui.bind(self.h, self.p), "updated")

    def test_explicit_selection_only(self):
        self.assertNotEqual(self.p, self.q)
        for bad in ("英语", " " + self.p, self.p + " ", "", None, [], 1, Project(self.owner, self.p)):
            self.assertEqual(self.ui.bind(self.h, bad), "not_found")
            self.assertIsNone(self.ui.read(self.h))
        self.bind()
        self.assertEqual(self.ui.read(self.h).project_id, self.p)
        self.assertEqual(self.ui.bind(self.h, "absent"), "not_found")
        self.assertEqual(self.ui.read(self.h).project_id, self.p)
        self.assertEqual(self.ui.bind(self.h, self.q), "updated")
        self.assertEqual(self.ui.read(self.h).project_id, self.q)

    def test_unbound_and_group_cannot_read_or_change_project(self):
        self.bind()
        self.ui.set_source(self.p, self.source)
        new = self.ui.issue(Session(self.owner, "another"))
        self.assertIsNone(self.ui.issue(replace(self.session, private=False)))
        for handle in (new, None):
            self.assertIsNone(self.ui.read(handle))
            self.assertIsNone(self.ui.resolve(handle, "quiz"))
            self.assertEqual(self.ui.rename(handle, "越权"), "not_found")
            self.assertEqual(self.ui.register_ref(handle, "quiz", self.source), "not_found")
        self.assertEqual(self.ui.read(self.h).label, "英语")
        self.assertEqual(self.store.reference_ids(self.session), ())

    def test_reconstructed_session_and_foreign_handles_are_not_credentials(self):
        self.bind()
        other = ChatUI(self.store, self.owner)
        for fake in (other.issue(self.session), object(), self.session, self.session.key,
                     {"owner": self.owner, "private": True}, self.session.session_id):
            self.assertIsNone(self.ui.create(fake, "标题"))
            self.assertEqual(self.ui.bind(fake, self.p), "not_found")
            self.assertEqual(self.ui.unbind(fake), "not_found")
            self.assertIsNone(self.ui.read(fake))
        self.assertEqual(self.ui.read(self.h).project_id, self.p)

    def test_other_owner_or_workspace_cannot_bind_even_with_id_and_source(self):
        self.bind()
        for actor in (Actor(self.owner.namespace, "different"),
                      Actor("chatui:test:other:bot", self.owner.account),
                      Actor("qq:test:tenant:bot", self.owner.account)):
            session = replace(self.session, actor=actor)
            self.assertIsNone(self.ui.issue(session))
            foreign = ChatUI(self.store, actor)
            token = foreign.issue(session)
            foreign.set_source(self.p, self.source)
            self.assertEqual(foreign.bind(token, self.p), "not_found")
            self.assertIsNone(foreign.read(token))
            self.assertIsNone(foreign.resolve(token, "quiz"))

    def test_generation_rotation_and_old_handle_replay(self):
        self.bind()
        replacement = self.ui.issue(self.session)
        self.assertIsNone(self.ui.read(self.h))
        self.assertEqual(self.ui.read(replacement).project_id, self.p)
        fresh = self.ui.issue(replace(self.session, generation=2))
        self.assertIsNone(self.ui.issue(self.session))
        self.assertIsNone(self.ui.read(fresh))
        self.assertIsNone(self.ui.read(replacement))
        self.assertEqual(self.ui.bind(replacement, self.q), "not_found")
        self.assertEqual(self.ui.bind(fresh, self.q), "updated")
        self.assertEqual(self.ui.read(fresh).project_id, self.q)

    def test_unbind_durable_and_other_window_unaffected(self):
        self.bind()
        second = Session(self.owner, "second")
        b = self.ui.issue(second)
        self.assertEqual(self.ui.bind(b, self.p), "updated")
        self.assertEqual(self.ui.unbind(self.h), "updated")
        self.assertIsNone(self.ui.read(self.h))
        self.assertEqual(self.ui.read(b).project_id, self.p)
        cold = ChatUI(Store(self.path), self.owner)
        self.assertIsNone(cold.read(self.h))
        self.assertIsNone(cold.read(cold.issue(self.session)))
        self.assertEqual(cold.read(cold.issue(second)).project_id, self.p)

    def test_origin_permission_exact_project_exact_version_and_live(self):
        self.bind()
        self.ui.set_source(self.q, self.source)
        self.ui.set_source(self.p, "fixture:quiz:v1")
        self.assertEqual(self.ui.register_ref(self.h, "quiz", self.source), "not_found")
        self.ui.set_source(self.p, self.source)
        self.assertEqual(self.ui.register_ref(self.h, "quiz", self.source), "updated")
        self.assertEqual(self.ui.register_ref(self.h, "quiz", self.source), "unchanged")
        self.assertEqual(self.ui.register_ref(self.h, "quiz", "fixture:quiz:v1"), "conflict")
        self.assertEqual(self.ui.resolve(self.h, "quiz"), self.source)
        self.assertIsNone(self.ui.resolve(self.h, self.source))
        self.ui.set_source(self.p, self.source, allowed=False)
        self.assertIsNone(self.ui.resolve(self.h, "quiz"))
        self.assertEqual(self.ui.read(self.h).reference_ids, ())
        self.assertEqual(self.store.reference_ids(self.session), ("quiz",))
        self.ui.set_source(self.p, self.source)
        self.assertEqual(self.ui.resolve(self.h, "quiz"), self.source)

    def test_no_path_or_link_source(self):
        self.bind()
        for bad in ("../notes", "https://example.invalid", "notes.txt", "", None):
            with self.assertRaises(ValueError):
                self.ui.set_source(self.p, bad)
            self.assertEqual(self.ui.register_ref(self.h, "quiz", bad), "not_found")
            self.assertIsNone(self.ui.resolve(self.h, bad))
        self.assertEqual(self.store.reference_ids(self.session), ())

    def test_rebind_between_permission_check_and_registration_is_atomic(self):
        self.ui.set_source(self.p, self.source)
        other_store = Store(self.path)
        add = self.store.add_ref
        for target in (self.q, self.p):  # different project and same-project rotation
            self.bind()

            def rebind_then_write(*args, **kwargs):
                result = other_store.bind(self.session, Project(self.owner, target))
                self.assertEqual(result, "updated")
                return add(*args, **kwargs)

            with patch.object(self.store, "add_ref", side_effect=rebind_then_write):
                self.assertEqual(self.ui.register_ref(self.h, "quiz", self.source), "conflict")
            self.assertEqual(other_store.reference_ids(self.session), ())
            self.bind()
            self.assertEqual(other_store.reference_ids(self.session), ())

    def test_two_same_names_rename_and_real_interpreter_restart(self):
        result = run()
        self.assertIs(result["fresh_process"], True)
        self.assertEqual(result["recovered_windows"], 3)
