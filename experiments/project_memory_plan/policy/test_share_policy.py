"""Synthetic contract tests. Run: python3 -B -m unittest discover -s policy -v"""
import unittest
from dataclasses import replace
from itertools import product

from share_policy import (
    Actor, Approval, Binding, Link, Session, State, begin, bound, emit, publish, revoke,
)


OWNER = "principal-1"
A = Session(Actor("chatui", "ui-account", "studio", "u-7"), "A")
B = replace(A, session_key="B")
QQ = Session(Actor("qq", "qq-bot", "realm", "u-38"), "main")
BA = Binding(A, "project-01", "bind-a", OWNER, 5)
BB = Binding(B, "project-01", "bind-b", OWNER, 5)
BASE = State(A.actor, OWNER, BA.project_id, (Link(A.actor, OWNER, 5), Link(QQ.actor, OWNER, 8)),
             (BA, BB), enabled=True)
TEXT = "资料已整理，正在核对。"
REF = f"pub_{BASE.epoch}_" + "1" * 32
APPROVAL = Approval(BA, QQ, 8, OWNER, 7, TEXT, REF, BASE.epoch, 200)
ACTIVE = publish(BASE, A, APPROVAL, 7, 100)
AUTO = publish(BASE, A, replace(APPROVAL, auto_inject=True), 7, 100)
ROUTES = (("search", "资料"), ("by_id", REF), ("tool", None), ("inject", None))


def read(state, receiver, route, selector=None, now=120):
    return emit(state, receiver, begin(state, receiver, route, now, selector), now)


class TestSharePolicy(unittest.TestCase):
    def denied(self, state, receiver=QQ, now=120):
        for route, selector in ROUTES:
            with self.subTest(route=route, reader=receiver):
                self.assertIsNone(begin(state, receiver, route, now, selector))
                self.assertIsNone(read(state, receiver, route, selector, now))

    def test_default_off_and_no_implicit_grant(self):
        off = replace(BASE, enabled=False)
        self.assertFalse(State(A.actor, OWNER, BA.project_id, (), ()).enabled)
        self.assertIsNone(publish(off, A, APPROVAL, 7, 100))
        self.denied(BASE)
        self.denied(replace(AUTO, enabled=False))

    def test_two_bound_windows_not_a_third_and_not_qq(self):
        self.assertEqual(bound(ACTIVE, A), BA)
        self.assertEqual(bound(ACTIVE, B), BB)
        for session in (replace(A, session_key="C"), QQ, replace(A, generation=9)):
            self.assertIsNone(bound(ACTIVE, session))
        self.assertIsNone(publish(BASE, QQ, APPROVAL, 7, 100))
        self.assertIsNone(revoke(ACTIVE, QQ))
        self.assertIsNone(publish(BASE, B, APPROVAL, 7, 100))  # A's confirmation

    def test_same_display_name_never_substitutes_for_the_project_or_binding(self):
        names = {"project-01": "周报", "project-02": "周报"}
        self.assertEqual(len(set(names.values())), 1)
        self.denied(replace(AUTO, project_id="project-02"))
        self.denied(replace(AUTO, bindings=(replace(BA, project_id="project-02"), BB)))
        self.denied(replace(AUTO, bindings=(replace(BA, binding_id="new"), BB)))
        self.denied(replace(AUTO, bindings=(BA, BA, BB)))
        self.denied(replace(AUTO, bindings=(BB,)))

    def test_raw_equal_id_wrong_account_workspace_provider_actor_or_session(self):
        for field in ("provider", "account", "workspace", "subject_id"):
            for value in ("different", ""):
                self.denied(AUTO, replace(QQ, actor=replace(QQ.actor, **{field: value})))
        for wrong in (replace(QQ, session_key="elsewhere"), replace(QQ, session_key=""),
                      replace(QQ, private=False), replace(QQ, generation=2), A, B):
            self.denied(AUTO, wrong)
        same_id = replace(QQ, actor=replace(QQ.actor, subject_id=A.actor.subject_id))
        self.assertIsNone(publish(BASE, A, replace(APPROVAL, recipient=same_id), 7, 100))

        # 128 audience variants x four routes x active/revoked.
        closed = revoke(AUTO, A)
        checked = allowed = 0
        variants = product(("qq", "chatui"), ("qq-bot", "other"), ("realm", "another"),
                           ("u-38", "u-7"), ("main", "other"), (1, 2), (True, False))
        for provider, account, workspace, subject, key, generation, private in variants:
            actor = Actor(provider, account, workspace, subject)
            receiver = Session(actor, key, generation, private)
            for route, selector in ROUTES:
                for snapshot in (AUTO, closed):
                    result = read(snapshot, receiver, route, selector)
                    expected = {"progress": TEXT} if snapshot is AUTO and receiver == QQ else None
                    self.assertEqual(result, expected, (route, receiver))
                    checked += 1
                    allowed += int(result is not None)
        self.assertEqual((checked, allowed), (1024, 4))

    def test_issuer_mapping_ambiguity_rotation_and_private_target(self):
        ui, qq = BASE.links
        for links in ((ui,), (qq,), (ui, qq, qq), (ui, replace(qq, principal_id="other")),
                      (ui, replace(qq, generation=9)), (replace(ui, generation=6), qq)):
            self.denied(replace(AUTO, links=links))
        for bad in (replace(APPROVAL, issuer="stranger"), replace(APPROVAL, recipient=B),
                    replace(APPROVAL, recipient=replace(QQ, private=False)),
                    replace(APPROVAL, recipient_link_generation=9)):
            self.assertIsNone(publish(BASE, A, bad, 7, 100))

    def test_only_approved_progress_for_every_route(self):
        for route, selector in ROUTES:
            with self.subTest(route=route):
                self.assertEqual(read(AUTO, QQ, route, selector), {"progress": TEXT})
        self.assertIsNone(read(ACTIVE, QQ, "inject"))
        self.assertIsNone(read(AUTO, QQ, "unknown"))
        self.assertIsNone(read(AUTO, QQ, "tool", "source_link"))
        self.assertIsNone(read(AUTO, QQ, "search", "私有阻塞"))
        self.assertIsNone(read(AUTO, QQ, "search", ""))
        self.assertIsNone(read(AUTO, QQ, "search", None))

    def test_nested_urls_source_ids_dates_and_non_text_fail_closed(self):
        for extra in ("https://private.invalid/x", "[资料](chatui://source/7)", "来源编号七",
                      "ref_001", "１２３", "\nsecret", "明天", "三月二日", "\u200b", "／"):
            bad = replace(APPROVAL, approved_progress=TEXT + extra)
            self.assertIsNone(publish(BASE, A, bad, 7, 100))
            self.denied(replace(AUTO, grant=replace(bad, auto_inject=True)))
        for text in ("", "  ", "好" * 121, {"progress": TEXT, "url": "x"}, [TEXT], None):
            self.assertIsNone(publish(BASE, A, replace(APPROVAL, approved_progress=text), 7, 100))

    def test_no_source_id_or_alias_even_when_active_and_after_revoke(self):
        for state in (AUTO, revoke(AUTO, A)):
            for value in ("raw-7", "alias-7", "chatui://source/7", BA.project_id, BA.binding_id,
                          "周报", REF.upper(), " " + REF, REF[:12], ""):
                self.assertIsNone(read(state, QQ, "by_id", value))
                self.assertIsNone(read(state, QQ, "tool", value))

    def test_new_private_draft_is_not_a_publication_or_a_revocation(self):
        # A later private draft is intentionally outside the policy's read model.
        draft = {"revision": 8, "progress": "私有草稿", "source_link": "chatui://source/7"}
        self.assertIsNone(publish(BASE, A, APPROVAL, draft["revision"], 100))
        self.assertEqual(read(ACTIVE, QQ, "tool"), {"progress": TEXT})
        self.assertIsNone(read(ACTIVE, QQ, "search", draft["progress"]))
        updated = replace(APPROVAL, expected_epoch=ACTIVE.epoch, publication_id=f"pub_{ACTIVE.epoch}_" + "2" * 32,
                          published_revision=8, approved_progress="核对已完成。")
        next_state = publish(ACTIVE, A, updated, 8, 125)
        self.assertEqual(read(next_state, QQ, "tool", now=130), {"progress": "核对已完成。"})
        self.assertIsNone(read(next_state, QQ, "by_id", REF, 130))
        self.assertIsNone(publish(next_state, A, updated, 8, 131))

    def test_revoke_blocks_new_and_inflight_reads_even_after_regrant(self):
        closed = revoke(AUTO, B)  # same verified owner, different bound window
        self.denied(closed)
        self.assertIsNone(publish(closed, A, APPROVAL, 7, 130))
        fresh = replace(AUTO.grant, expected_epoch=closed.epoch, publication_id=f"pub_{closed.epoch}_" + "3" * 32)
        reopened = publish(closed, A, fresh, 7, 130)
        self.assertEqual(read(reopened, QQ, "by_id", fresh.publication_id, 140), {"progress": TEXT})
        self.assertIsNone(read(reopened, QQ, "by_id", REF, 140))
        for route, selector in ROUTES:
            ticket = begin(AUTO, QQ, route, 120, selector)
            self.assertIsNotNone(ticket)
            self.assertNotIn(TEXT, repr(ticket))
            for snapshot in (closed, reopened, replace(AUTO, links=BASE.links[:1]),
                             replace(AUTO, bindings=(BB,)), replace(AUTO, enabled=False)):
                self.assertIsNone(emit(snapshot, QQ, ticket, 140))
            self.assertIsNone(emit(AUTO, replace(QQ, generation=2), ticket, 140))
            self.assertIsNone(emit(AUTO, replace(QQ, session_key="other"), ticket, 140))

    def test_missing_authority_cannot_fallback_to_cached_payload(self):
        self.denied(None)
        self.denied(AUTO, receiver=None)
        ticket = begin(AUTO, QQ, "tool", 120)
        self.assertIsNone(emit(None, QQ, ticket, 130))
        self.assertIsNone(emit(AUTO, QQ, {"progress": TEXT}, 130))

    def test_reusing_the_retired_handle_for_a_fresh_grant_is_rejected(self):
        closed = revoke(ACTIVE, A)
        replay = replace(APPROVAL, expected_epoch=closed.epoch)
        self.assertIsNone(publish(closed, A, replay, 7, 130))

    def test_expiry_rechecked_at_handoff(self):
        self.denied(AUTO, now=200)
        for route, selector in ROUTES:
            ticket = begin(AUTO, QQ, route, 199, selector)
            self.assertEqual(emit(AUTO, QQ, ticket, 199), {"progress": TEXT})
            self.assertIsNone(emit(AUTO, QQ, ticket, 200))


if __name__ == "__main__":
    unittest.main()
