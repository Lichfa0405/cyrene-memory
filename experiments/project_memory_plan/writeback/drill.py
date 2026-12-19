"""Ticket 03: separate stale-patch and direct old-tool dispatch experiments."""

from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing, contextmanager
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

from ..binding.adapter import ChatUI, OwnerView
from ..schema.project_store import Actor, Session, Store
from .service import LEGACY, PATCH, REVIEW, WriteService

OWNER = Actor("chatui:fixture:workspace:bot", "fixture-owner")
A, B = Session(OWNER, "window-one"), Session(OWNER, "window-two")
TITLE, RENAMED = "英语阅读练习", "英语阅读与复习"
EXTRA = {"blocker": "待核对难句", "next_step": "复习错题", "deadline": "2027-01-19"}
INITIAL = {"progress": "首篇阅读完成", **EXTRA}
PROGRESS_B = "第二篇阅读完成"
OLD_SUMMARY = "旧窗口的整段摘要"
OLD_ROWS = (
    (1, OWNER.account, TITLE, "active", "保留原文及空格  ", 10.0, 11.0),
    (2, OWNER.account, TITLE, "archived", "已归档的原文", 20.0, 21.0),
)


def _require(ok, step):
    if not ok:
        raise AssertionError(f"ticket-03 failed: {step}")


class _ObservedStore(Store):
    """Count write transaction requests, without replacing any storage operation."""

    write_requests = 0

    def _tx(self, write=False):
        if write:
            self.write_requests += 1
        return super()._tx(write)


def _seed_canaries(path):
    # Test-only sentinel table, not part of Store's schema or a migration.
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("""CREATE TABLE tasks (
            id INTEGER PRIMARY KEY, user_id TEXT, title TEXT, status TEXT,
            summary TEXT, created_at REAL, updated_at REAL)""")
        db.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?)", OLD_ROWS)


def _observer(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


def _rows(db):
    # The complete tables include binding IDs and timestamps, not only current state.
    tables = ("projects", "binding_events", "state_versions", "project_refs", "share_events", "tasks")
    names = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    _require({row[0] for row in names} == set(tables), "fixture table inventory")
    return {name: tuple(db.execute(f"SELECT * FROM {name} ORDER BY rowid")) for name in tables}


def _verify(rows, project_id, title, revision):
    projects = rows["projects"]
    _require(len(projects) == 1 and projects[0][1:] == (
        OWNER.namespace, OWNER.account, project_id, title), "one project, exact ID and label")
    key = projects[0][0]
    bindings = rows["binding_events"]
    _require([row[1:-1] for row in bindings] == [(*s.key, key) for s in (A, B)],
             "two exact owner bindings")
    writer = bindings[1][0]  # B seeded version 1 and committed version 2.
    expected = [(key, n, writer, progress, EXTRA["blocker"], EXTRA["next_step"], EXTRA["deadline"])
                for n, progress in enumerate((INITIAL["progress"], PROGRESS_B), 1)]
    versions = rows["state_versions"]
    _require([row[:-1] for row in versions] == expected[:revision], "history, writer and fields")
    _require(rows["tasks"] == OLD_ROWS, "original active and archived rows")
    _require(not rows["share_events"] and not rows["project_refs"], "no unrelated writes")


def _epoch(db):
    return db.execute("PRAGMA data_version").fetchone()[0]


@contextmanager
def _unchanged(db):
    # Keep ONE independent reader open. Even two commits restoring identical
    # business rows must not be mistaken for a refusal before business writes.
    version, before = _epoch(db), _rows(db)
    yield
    _require(_rows(db) == before, "business rows changed on refusal")
    _require(_epoch(db) == version, "unexpected SQLite commit on refusal")


def _review(service, handle, project_id, revision):
    result = service.dispatch(handle, REVIEW, project_id=project_id)
    fields = (dict.fromkeys(INITIAL), INITIAL, {"progress": PROGRESS_B, **EXTRA})[revision]
    ticket = result.get("ticket")
    _require(type(ticket) is object and type(result.get("revision")) is int and result == {
        "status": "reviewed", "project_id": project_id, "revision": revision,
        "ticket": ticket, **fields}, "exact service review")
    return {key: result[key] for key in ("project_id", "revision", "ticket")}


def _open(store):
    ui = ChatUI(store, OWNER)
    a, b = ui.issue(A), ui.issue(B)
    _require(a is not None and b is not None and a is not b, "distinct private windows")
    return ui, a, b


def _seed(path):
    _require(not path.exists(), "new temporary fixture only")
    store = _ObservedStore(path)
    _seed_canaries(path)
    ui, a, b = _open(store)
    project_id = ui.create(b, TITLE)
    _require(project_id and ui.bind(a, project_id) == "updated"
             and ui.bind(b, project_id) == "updated", "explicitly bind both windows")
    # No direct storage shortcut, even for setup. A has never attempted a write.
    setup = WriteService(ui, enabled=True, trace=[])
    initial = _review(setup, b, project_id, 0)
    _require(setup.dispatch(b, PATCH, **initial, changes=INITIAL.copy()) == {"status": "updated"},
             "seed initial review")
    return store, ui, a, b, project_id


def _cold(path, project_id, title):
    # No create, rebind, seed, cached ticket or parent result.
    _require(path.is_file(), "existing fixture at restart")
    ui, a, b = _open(Store(path))
    service = WriteService(ui, enabled=True, trace=[])
    for handle in (a, b):
        _review(service, handle, project_id, 2)
        _require(ui.read(handle) == OwnerView(project_id, title, 2, PROGRESS_B, **EXTRA,
                                               reference_ids=()), "cold owner view")
    with _observer(path) as db:
        rows = _rows(db)
        _verify(rows, project_id, title, 2)
    return os.getpid(), rows


def _restart(path, project_id, title, expected):
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        pid, rows = pool.submit(_cold, path, project_id, title).result(timeout=15)
    _require(pid != os.getpid() and rows == expected, "fresh process exact readback")
    return {"fresh_process": True, "both_windows": "B", "projects": len(rows["projects"]),
            "history": [row[1] for row in rows["state_versions"]],
            "old_rows": len(rows["tasks"]), "retained": list(EXTRA)}


def _refusal(db, store, service, events, handle, *, stale=None):
    start, writes = len(events), store.write_requests
    with _unchanged(db):
        if stale is None:
            reply = service.dispatch(handle, LEGACY, title=TITLE, summary=OLD_SUMMARY, status="active")
            decision = "denied"
            _require(store.write_requests == writes, "legacy entered a write transaction")
        else:
            reply = service.dispatch(handle, PATCH, **stale, changes={"next_step": None})
            decision = "conflict"
            _require(store.write_requests == writes + 1, "one storage version check")
    _require(reply == {"status": decision} and len(events) == start + 1, "service refusal")
    return {"event": len(events), "status": reply["status"],
            "store_write_requests": store.write_requests - writes,
            "rows_unchanged": True, "sqlite_commit_observed": False}


def _checked_trace(events, legacy):
    # Verify the entire list before printing it. Never echo unexpected fields.
    expected = [(REVIEW, "review", "reviewed"), (REVIEW, "review", "reviewed"),
                (PATCH, "patch", "updated")]
    if legacy:
        expected.extend([(LEGACY, "deny_legacy", "denied")] * 2)
    else:
        expected.append((PATCH, "patch", "conflict"))
    _require(events == [{"tool": t, "handler": h, "decision": d} for t, h, d in expected],
             "exact dispatch and handler sequence")
    return events


def _case(path, *, legacy):
    store, ui, a, b, project_id = _seed(path)
    events = []
    service = WriteService(ui, enabled=True, trace=events)
    with _observer(path) as db:
        initial = _rows(db)
        _verify(initial, project_id, TITLE, 1)
        first = _review(service, a, project_id, 1)
        second = _review(service, b, project_id, 1)
        _require(first["ticket"] is not second["ticket"], "independent review receipts")
        writes, epoch = store.write_requests, _epoch(db)
        result = service.dispatch(b, PATCH, **second, changes={"progress": PROGRESS_B})
        _require(result == {"status": "updated"} and store.write_requests > writes
                 and _epoch(db) != epoch, "observer sees B's commit")
        _require(len(events) == 3, "three measured calls through B's commit")
        current = _rows(db)
        _verify(current, project_id, TITLE, 2)
        _require(current == {**initial, "state_versions": (
            *initial["state_versions"], current["state_versions"][-1])}, "B appended only")
        report = {"same_project": first["project_id"] == second["project_id"],
                  "read_revisions": [first["revision"], second["revision"]],
                  "B_commit": {"event": len(events), "status": result["status"]}}
        title = TITLE
        if legacy:
            # In this fixture A goes straight from a successful review to the old tool.
            report["A_direct"] = _refusal(db, store, service, events, a)
            _require(ui.rename(b, RENAMED) == "updated", "rename by B")
            title = RENAMED
            renamed = _rows(db)
            _require(renamed == {**current, "projects": ((*current["projects"][0][:-1], title),)},
                     "rename changed only the label")
            current = renamed
            report["A_old_title"] = _refusal(db, store, service, events, a)
        else:
            report["A_stale"] = _refusal(db, store, service, events, a, stale=first)
    report["service_trace"] = _checked_trace(events, legacy)  # event numbers start at 1
    report["restart"] = _restart(path, project_id, title, current)
    return report


def run():
    with TemporaryDirectory(prefix="cyrene-writeback-03-") as tmp:
        base = Path(tmp).resolve()
        versioned = _case(base / "versioned.db", legacy=False)
        legacy = _case(base / "legacy.db", legacy=True)
        _require(not (base / "versioned.db").samefile(base / "legacy.db"), "separate fixture files")
        return {"mode": "SYNTHETIC_CHATUI_SQLITE", "separate_databases": True,
                "entry": f"{WriteService.__module__}.{WriteService.__qualname__}.dispatch",
                "versioned": versioned, "legacy": legacy}
