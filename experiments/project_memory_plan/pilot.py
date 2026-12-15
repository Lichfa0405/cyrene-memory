"""One English-project scenario, using synthetic session/context objects only."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .schema.project_store import Actor, Project, Session, Store


def run() -> dict[str, object]:
    owner = Actor("sandbox-chatui", "owner-fixture")
    stranger = Actor("sandbox-qq", "owner-fixture")
    a = Session(owner, "web-first")
    b = Session(owner, "web-follow-up")
    qq = Session(Actor("sandbox-qq", "verified-target-fixture"), "main")
    other_qq = Session(qq.actor, "another-thread")
    mismatch = Session(stranger, "main")
    p = Project(owner, "project-english-fixture")
    same_name = Project(owner, "project-other-fixture")

    with TemporaryDirectory(prefix="cyrene-project-pilot-") as tmp:
        path = Path(tmp) / "pilot.sqlite3"
        store = Store(path)
        store.create(owner, p, "英语项目")
        store.create(owner, same_name, "英语项目")
        store.bind(a, p)
        store.add_ref(a, "fixture-reference-a", "fixture:english:notes:v1")
        assert store.review(b) is None
        store.bind(b, p)
        assert store.reference_ids(b) == ("fixture-reference-a",)
        assert store.rename(b, "英语项目·改名") == "updated"
        assert store.label(a) == "英语项目·改名"
        assert store.reference_ids(a) == ("fixture-reference-a",)
        assert store.review(qq) is None and store.read_shared(qq, p) is None

        current = store.review(a)
        assert current is not None
        assert store.patch(
            a,
            current,
            {
                "progress": "私人版：完成首篇阅读",
                "next_step": "私人版：复看错题",
                "deadline": "2027-01-19",
            },
        ) == "updated"
        publish_from = store.review(a)
        assert publish_from is not None
        assert store.grant(a, publish_from, qq, "已完成首篇阅读") == "updated"
        approved = store.shared_card(qq, p)
        assert approved is not None
        assert approved["progress"] == "已完成首篇阅读"
        assert set(approved) == {"label", "published_revision", "published_at", "progress"}
        qq_result = {"progress": approved["progress"]}  # guarded fixture output, not a host tool
        assert store.read_shared(other_qq, p) is None
        assert store.read_shared(mismatch, p) is None
        assert store.read_shared(qq, same_name) is None
        assert store.review(qq) is None
        private = store.review(b)
        assert private is not None
        assert store.patch(b, private, {"progress": "私人版：第二篇待复查"}) == "updated"
        assert store.shared_card(qq, p) == approved  # no leak of draft/version changes
        assert store.revoke(b, qq) == "updated"
        assert store.shared_card(qq, p) is None

        older = store.review(a)
        newest = store.review(b)
        assert older is not None and newest is not None
        b_write = store.patch(b, newest, {"progress": "私人版：完成两篇阅读"})
        reopened = Store(path)
        a_write = reopened.patch(a, older, {"next_step": None})
        after = reopened.review(b)
        assert after is not None and after.progress == "私人版：完成两篇阅读"
        assert after.next_step == "私人版：复看错题" and after.deadline == "2027-01-19"
        assert b_write == "updated" and a_write == "conflict"
        assert reopened.reference_ids(b) == ("fixture-reference-a",)
        assert reopened.label(b) == "英语项目·改名"
        assert reopened.shared_card(qq, p) is None

    return {
        "scenario": "english-study-project",
        "runtime": "SYNTHETIC_SQLITE_NOT_ASTRBOT",
        "explicit_new_session": "same_project_and_reference_after_rename",
        "target_only_shared_fields": sorted(qq_result),
        "revocation": "denied_after_reopen",
        "unpublished_edit": "approved_card_unchanged",
        "b": b_write,
        "a_stale": a_write,
        "second_session_after_reopen": "B_current_with_untouched_sections_and_reference",
    }


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True))
