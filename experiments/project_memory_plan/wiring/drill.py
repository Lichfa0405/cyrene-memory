"""Integrated receipt using the mock host and two isolated, synthetic SQLite stores."""

from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
import os
import sqlite3

from ..schema.project_store import Actor, Project, Session, Store
from .adapter import (
    APPROVE, BIND, CACHED, CREATE, LEGACY, PATCH, PREVIEW, PROGRESS, READ,
    REGISTER_REF, RENAME, RESOLVE_REF, REVIEW, REVOKE, Wiring,
)
from .preflight import IsolationError, fixture_config, fixture_root, preflight

OWNER = Actor("chatui:fixture:workspace:bot", "synthetic")
A = Session(OWNER, "window-A")
B = Session(OWNER, "window-B")
ORDINARY = Session(OWNER, "ordinary-window")
QQ = Session(Actor("qq:fixture:workspace:bot", "synthetic"), "private-main")
TITLE, RENAMED = "英语试点", "英语试点改名"
REF, SOURCE = "article", "fixture:article:v1"
INITIAL = {
    "progress": "私稿甲", "blocker": "未提交字段", "next_step": "复习", "deadline": "2027-01-19",
}
PROGRESS_B = "私稿乙"
PUBLIC_A, PUBLIC_B = {"progress": "首篇已读"}, {"progress": "两篇已读"}


def require(condition, step):
    if not condition:
        raise AssertionError("wiring rehearsal: " + step)


def _patch(host, ctx, rev, changes):
    return host.dispatch(ctx, PATCH, **rev, changes=changes)


def _review(host, ctx, pid, revision):
    r = host.dispatch(ctx, REVIEW, project_id=pid)
    require(isinstance(r, dict) and r.get("status") == "reviewed"
            and r.get("revision") == revision and r.get("project_id") == pid, "review")
    return {k: r[k] for k in ("project_id", "revision", "ticket")}


def _project_snapshot(host, ctx, pid, label):
    view = host.dispatch(ctx, READ)
    require(view is not None and (
        view.project_id, view.label, view.revision, view.progress, view.blocker,
        view.next_step, view.deadline, view.reference_ids,
    ) == (pid, label, 2, PROGRESS_B, INITIAL["blocker"], INITIAL["next_step"],
          INITIAL["deadline"], (REF,)), "exact owner readback")
    require(host.dispatch(ctx, RESOLVE_REF, ref_id=REF) == SOURCE, "versioned fixture ref")


def _rows(db):
    tables = ("projects", "binding_events", "state_versions", "project_refs", "share_events")
    return {t: db.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables}


def _fresh_host(root, config, seal, pid, label, stamp):
    ready = preflight(Path(root), config, restart=seal)
    store = Store(ready.pilot_db)
    host = Wiring(store, OWNER, QQ, enabled=True)
    if stamp is None:
        with closing(sqlite3.connect(ready.ordinary_db.as_uri() + "?mode=ro", uri=True)) as ordinary:
            require(ordinary.execute("SELECT title, summary, status FROM tasks").fetchall()
                    == [("普通任务", "正控已更新", "active")], "cold ordinary control")
    host.set_source(pid, SOURCE)
    for session in (A, B):
        _project_snapshot(host, host.verify(session), pid, label)
    # Separate storage check: the new host's empty approval cache alone
    # cannot demonstrate that a revocation was persisted across restart.
    if stamp is not None:
        p = Project(OWNER, pid)
        require(host.dispatch(host.verify(QQ), PROGRESS) is None, "fresh host has no live grant")
        require(store._prepare_shared(QQ, p) is None, "no live publication after revoke")
        emitted = []
        store._deliver_shared(QQ, p, stamp, emitted.append)
        require(not emitted, "old publication stamp does not emit")
    return os.getpid()


def _peer_revoke(root, config, seal):
    ready = preflight(Path(root), config, restart=seal)
    host = Wiring(Store(ready.pilot_db), OWNER, QQ, enabled=True)
    require(host.owner_action(host.verify(B), REVOKE) == "updated", "peer revoke")
    return os.getpid()


def _independent_process(fn, *args):
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
        pid = pool.submit(fn, *args).result(timeout=20)
        require(pid != os.getpid(), "fresh interpreter")


def _project(host, *, same_name):
    a, b = host.verify(A), host.verify(B)
    require(a is not None and b is not None, "verified private routes")
    pid = host.owner_action(b, CREATE, label=TITLE)
    require(type(pid) is str and host.dispatch(b, CREATE, label=TITLE) is None,
            "create belongs to explicit owner action, not model dispatch")
    if same_name:
        other = host.owner_action(b, CREATE, label=TITLE)
        require(other is not None and other != pid, "same-name distinct IDs")
        require(host.owner_action(a, BIND, project_id=other) == "updated", "select other project")
        other_view = host.dispatch(a, READ)
        require(other_view.project_id == other and other_view.progress is None, "other project state")
    else:
        require(host.dispatch(a, READ) is None, "unbound cannot read")
    require(host.owner_action(a, BIND, project_id=pid) == "updated"
            and host.owner_action(b, BIND, project_id=pid) == "updated", "explicit exact bindings")
    host.set_source(pid, SOURCE)
    require(host.owner_action(a, REGISTER_REF, ref_id=REF, source_ref=SOURCE) == "updated", "fixture ref")
    require(_patch(host, b, _review(host, b, pid, 0), INITIAL) == {"status": "updated"},
            "seed state through new service")
    return a, b, pid


def _sharing(host, a, b, q, pid, root, config, seal, store):
    require(q is not None and host.dispatch(q, PROGRESS) is None, "default no publication")
    require(host.owner_action(a, APPROVE,
                          preview=host.owner_action(a, PREVIEW, **PUBLIC_A)) == "updated",
            "confirmed publication A")
    require(host.dispatch(q, PROGRESS) == PUBLIC_A, "public A only")
    a_rev, b_rev = _review(host, a, pid, 1), _review(host, b, pid, 1)
    require(_patch(host, b, b_rev, {"progress": PROGRESS_B}) == {"status": "updated"},
            "B updates privately")
    require(host.dispatch(q, PROGRESS) == PUBLIC_A, "private B cannot publish")
    preview = host.owner_action(b, PREVIEW, **PUBLIC_B)
    require(preview is not None and host.dispatch(b, APPROVE, preview=preview) is None
            and host.dispatch(q, PROGRESS) == PUBLIC_A, "preview or tool call cannot publish")
    require(host.owner_action(b, APPROVE, preview=preview) == "updated", "explicit B publication")
    for wrong in (replace(QQ, private=False), replace(QQ, session_id="other"),
                  replace(QQ, actor=Actor("other:fixture:workspace:bot", QQ.actor.account))):
        require(host.verify(wrong) is None, "wrong recipient")
    require(host.dispatch(q, RESOLVE_REF, ref_id=REF) is None
            and host.dispatch(q, READ) is None
            and host.dispatch(q, PROGRESS, inject=True) is None, "no alternate read")
    consumed = host.begin(q)
    require(consumed is not None and host.finish(q, consumed) == PUBLIC_B
            and host.dispatch(q, CACHED) == PUBLIC_B, "warm real gateway")
    pending = host.begin(q)
    stamp = store._prepare_shared(QQ, Project(OWNER, pid))
    require(pending is not None and stamp is not None, "on hold before local handoff")
    _independent_process(_peer_revoke, root, config, seal)
    require(all(value is None for value in (
        host.dispatch(q, CACHED), host.finish(q, pending), host.finish(q, consumed),
        host.dispatch(q, PROGRESS), host.begin(q))), "peer revoke wins at local handoff")
    return a_rev, stamp, {
        "public_sequence": ["A", "A", "B"],
        "revoke": "independent interpreter committed before pending local completion",
        "after_revoke": ["cache denied", "pending denied", "old token denied", "fresh read denied"],
        "wrong_scope_and_no_ref_or_inject": True,
    }


def _negative_gate(root, cfg):
    # Use a file still inside the temporary fixture for an explicit negative.
    # No probing of, or writes to, any real or external paths.
    bad = dict(cfg)
    bad["livingmemory_compat"] = {"enabled": True, "db_path": ""}
    try:
        preflight(root, bad)
    except IsolationError:
        require(not list(root.iterdir()), "isolation denial happened before files were created")
    else:
        raise AssertionError("wiring rehearsal: enabled unused reader failed to block preflight")


def _legacy_service(store, ready):
    from .legacy import LegacyService
    return LegacyService(store, OWNER, path=ready.ordinary_db)


def _run_case(legacy_case):
    with fixture_root() as root:
        cfg = fixture_config(root)
        _negative_gate(root, cfg)
        ready = preflight(root, cfg)
        store = Store(ready.pilot_db)
        legacy = _legacy_service(store, ready)
        legacy.seed_ordinary(ORDINARY, "普通任务", summary="尚未更新")
        seal = ready.seal()
        events = []
        host = Wiring(store, OWNER, QQ, trace=events, legacy=legacy)
        require(host.owner_action(host.verify(A), CREATE, label=TITLE) is None,
                "default-off host refuses create")
        host.set_enabled(True)
        a, b, pid = _project(host, same_name=not legacy_case)
        stamp = None
        report = {}
        if legacy_case:
            # A has a verified binding, but does not even call the new review tool.
            require(_patch(host, b, _review(host, b, pid, 1),
                           {"progress": PROGRESS_B}) == {"status": "updated"}, "B commits")
            step = lambda: host.dispatch(a, LEGACY, title=TITLE, summary="不应被写回", status="active")
            expected = "denied"
        else:
            a_rev, stamp, share = _sharing(host, a, b, host.verify(QQ), pid, root, cfg, seal, store)
            report["sharing"] = share
            step = lambda: _patch(host, a, a_rev, {"next_step": None})
            expected = "conflict"

        with closing(sqlite3.connect(ready.pilot_db.as_uri() + "?mode=ro", uri=True)) as db:
            with closing(sqlite3.connect(ready.ordinary_db.as_uri() + "?mode=ro", uri=True)) as ordinary:
                start, epoch = _rows(db), db.execute("PRAGMA data_version").fetchone()[0]
                require(len(start["projects"]) == (1 if legacy_case else 2)
                        and [r[1] for r in start["state_versions"]] == [1, 2],
                        "one initial version and one B version, no extra history")
                ctl_epoch = ordinary.execute("PRAGMA data_version").fetchone()[0]
                denial = step()
                require(denial == {"status": expected}, "exact reply from write route")
                require(db.execute("PRAGMA data_version").fetchone()[0] == epoch
                        and _rows(db) == start, "no pilot commit/extra project or history")
                require(ordinary.execute("PRAGMA data_version").fetchone()[0] == ctl_epoch,
                        "no ordinary DB commit from protected attempt")
                report["A_refusal"] = events[-1].copy()
                require(report["A_refusal"]["decision"] == expected, "service-side trace")
                if legacy_case:
                    require(report["A_refusal"]["tool"] == LEGACY
                            and report["A_refusal"]["handler"] == "deny_legacy", "old service branch")
                    require(host.dispatch(host.verify(ORDINARY), LEGACY, title="普通任务",
                                          summary="正控已更新", status="active") == {"status": "updated"},
                            "ordinary existing fixture still writable")
                    require(ordinary.execute("PRAGMA data_version").fetchone()[0] != ctl_epoch
                            and _rows(db) == start
                            and ordinary.execute("SELECT title, summary, status FROM tasks").fetchall()
                            == [("普通任务", "正控已更新", "active")], "positive ordinary-only commit")
                    report["ordinary_control"] = "updated in separate DB; pilot tables unchanged"
        require(host.owner_action(b, RENAME, label=RENAMED) == "updated", "rename preserves project ID")
        _project_snapshot(host, a, pid, RENAMED)
        if legacy_case:
            with closing(sqlite3.connect(ready.pilot_db.as_uri() + "?mode=ro", uri=True)) as db:
                after_rename = _rows(db)
                require(host.dispatch(a, LEGACY, title=TITLE, summary="不应被写回",
                                      status="active") == {"status": "denied"}
                        and _rows(db) == after_rename, "old title denied after rename")
                report["old_title_after_rename"] = events[-1].copy()
        _independent_process(_fresh_host, root, cfg, seal, pid, RENAMED, stamp)
        host.set_enabled(False)
        require(host.dispatch(a, READ) is None and host.dispatch(host.verify(QQ), PROGRESS) is None,
                "disabled handles cannot read or deliver")
        if legacy_case:
            fresh_a = host.verify(A)
            require(fresh_a is not None and
                    host.dispatch(fresh_a, LEGACY, title=TITLE, summary="不应被写回")
                    == {"status": "denied"}, "closed pilot cannot fall back to old writer")
        report.update({
            "cold_reopen": "persisted binding, same project ID, only B and original ref/fields",
            "initially_off_and_disable": True,
            "safety_gate": ready.receipt(),
        })
        return report


def run():
    return {
        "mode": "synthetic",
        "real_host": "NOT_RUN",
        "versioned": _run_case(False),
        "legacy": _run_case(True),
    }
