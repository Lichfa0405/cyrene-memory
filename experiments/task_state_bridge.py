"""Synthetic task-board bridge. Actor and reviewed object are trusted host inputs."""

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from storage import CyreneStorage

from .handoff_segments import _check_text, _read, merge_handoff_sections
from .task_writeback import ReviewedTask, review_task, write_reviewed_task


@dataclass(frozen=True, slots=True)
class TrustedActor:
    """Fixture for a host-authorized principal, NOT proof of identity."""

    namespace: str = field(repr=False)
    account: str = field(repr=False)

    def __post_init__(self) -> None:
        for part in (self.namespace, self.account):
            _check_text(part)
            if not part.strip():
                raise ValueError("missing actor component")

    @property
    def owner_id(self) -> str:
        # Encode an exact pair; joining strings with '/' would allow collisions.
        return json.dumps([self.namespace, self.account], separators=(",", ":"))


def review_task_state(
    db: CyreneStorage,
    *,
    actor: TrustedActor,
    task_id: int | None = None,
    title: str | None = None,
) -> ReviewedTask | None:
    """Resolve once. Caller retains the original snapshot for subsequent patching."""
    if not isinstance(actor, TrustedActor):
        return None
    return review_task(db, owner_id=actor.owner_id, task_id=task_id, title=title)


def reviewed_sections(reviewed: ReviewedTask) -> dict[str, str | None]:
    """Read only the reviewed trailer; never infer fields from old free text."""
    summary = "" if reviewed.summary is None else reviewed.summary
    _check_text(summary)
    _, sections = _read(summary)
    return sections


def patch_task_state(
    db: CyreneStorage,
    reviewed: ReviewedTask,
    *,
    actor: TrustedActor,
    changes: Mapping[str, str | None],
    status: str | None = None,
) -> dict[str, str]:
    """Patch one reviewed task, never refreshing its revision or retrying by title."""
    if not isinstance(reviewed, ReviewedTask):
        return {"status": "invalid"}
    if (
        not isinstance(actor, TrustedActor)
        or actor.owner_id != reviewed._owner_id
        or Path(db.db_path).resolve() != reviewed._board
    ):
        return {"status": "not_found"}
    if not isinstance(changes, Mapping) or (not changes and status is None):
        return {"status": "invalid"}
    current = "" if reviewed.summary is None else reviewed.summary
    try:
        candidate = merge_handoff_sections(current, changes)
    except ValueError:
        return {"status": "invalid"}

    # Preserve SQL NULL. Even an apparent no-op must check the original revision:
    # another worker may have changed the task while this proposal was pending.
    summary = candidate if candidate != current else None
    if summary is None and status is None:
        status = reviewed.status
    result = write_reviewed_task(
        db, reviewed, owner_id=actor.owner_id, summary=summary, status=status
    )
    return {"status": result["status"]}


def run_demo() -> dict:
    """Run a deterministic two-worker scenario on a disposable SQLite board."""
    actor = TrustedActor("fixture-a", "7")
    other = TrustedActor("fixture-b", "7")
    legacy = "进展：旧行不可拆  \r\n"
    initial = merge_handoff_sections(
        legacy, {"进展": "已派发", "阻塞": "待回执", "下一步": "人工复核"}
    )
    with TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "fixture.db")
        db = CyreneStorage(path)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks(id, user_id, title, status, summary) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, actor.owner_id, "复核", "active", initial),
                    (2, actor.owner_id, "复核", "paused", "同名任务"),
                    (3, actor.owner_id, "收尾", "done", "已结束"),
                    (4, other.owner_id, "复核", "active", "另一看板"),
                ],
            )

        a = review_task_state(db, actor=actor, task_id=1)
        b = review_task_state(CyreneStorage(path), actor=actor, task_id=1)
        if a is None or b is None:
            raise RuntimeError("fixture review failed")
        before = db.get_all_tasks(actor.owner_id) + db.get_all_tasks(other.owner_id)
        wrong = patch_task_state(db, b, actor=other, changes={"进展": "错误主体"})
        first = patch_task_state(
            db, b, actor=actor, changes={"进度": "B 已交回执"}, status="paused"
        )
        reopened = CyreneStorage(path)
        late = patch_task_state(reopened, a, actor=actor, changes={"卡点": None})
        latest = review_task_state(CyreneStorage(path), actor=actor, task_id=1)
        if latest is None:
            raise RuntimeError("fixture disappeared")
        after = reopened.get_all_tasks(actor.owner_id) + reopened.get_all_tasks(other.owner_id)
        checks = {
            "same_review": a == b,
            "b_updated": first == {"status": "updated"},
            "a_conflict_after_reopen": late == {"status": "conflict"},
            "b_retained": latest.status == "paused" and latest.revision != a.revision,
            "sections_preserved": reviewed_sections(latest)
            == {"进展": "B 已交回执", "阻塞": "待回执", "下一步": "人工复核"},
            "free_text_preserved": merge_handoff_sections(
                latest.summary, {"进展": None, "阻塞": None, "下一步": None}
            )
            == legacy,
            "ambiguous_rejected": review_task_state(db, actor=actor, title="复核") is None,
            "closed_rejected": review_task_state(db, actor=actor, task_id=3) is None,
            "foreign_rejected": review_task_state(db, actor=actor, task_id=4) is None
            and wrong == {"status": "not_found"},
            "only_target_changed": {t["id"]: t for t in before if t["id"] != 1}
            == {t["id"]: t for t in after if t["id"] != 1},
        }
        return {
            "schema": "cyrene.task-state-bridge.v1",
            "ok": all(checks.values()),
            "checks": checks,
            "first": first["status"],
            "late": late["status"],
            "identity": "trusted_fixture_only",
            "legacy_writers_guarded": False,
        }


if __name__ == "__main__":
    receipt = run_demo()
    print(json.dumps(receipt, sort_keys=True))
    raise SystemExit(0 if receipt["ok"] else 1)
