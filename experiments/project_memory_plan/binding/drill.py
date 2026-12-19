"""A repeatable ticket-01 drill. Only the temporary #9 store survives restart."""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

from ..schema.project_store import Actor, Session, Store
from .adapter import ChatUI, OwnerView

OWNER = Actor("chatui:fixture:workspace-a:bot", "owner")
A, B, CONTROL = (Session(OWNER, name) for name in ("window-a", "window-b", "control"))
TITLE = "英语项目"
RENAMED = "英语项目·阅读"
REF = "notes"
SOURCE = "fixture:reading:v1"
OTHER_SOURCE = "fixture:listening:v1"


def _require(ok, step):
    if not ok:
        raise AssertionError(f"ticket-01 failed: {step}")


def _seed(store, ui, handle, session, project_id, source, progress):
    _require(ui.bind(handle, project_id) == "updated", "explicit fixture selection")
    ui.set_source(project_id, source)
    _require(ui.register_ref(handle, REF, source) == "updated", "register approved source")
    # Setup only: #9 writes the synthetic progress, not a new write tool.
    state = store.review(session)
    _require(store.patch(session, state, {"progress": progress}) == "updated", "seed state")
    expected = OwnerView(project_id, TITLE, 1, progress, None, None, None, (REF,))
    _require(ui.read(handle) == expected and ui.resolve(handle, REF) == source, "seed readback")
    return expected


def _reopen(path, first_id, second_id):
    # Spawn a clean interpreter. No create/bind/register/patch and no expected
    # progress passed in: recover bindings, labels, state and references from disk.
    ui = ChatUI(Store(path), OWNER)
    windows = [ui.issue(s) for s in (A, B, CONTROL)]
    before = ui.read(windows[0])
    _require(before is not None and not before.reference_ids
             and ui.resolve(windows[0], REF) is None, "no inherited source permission")
    ui.set_source(first_id, SOURCE)
    ui.set_source(second_id, OTHER_SOURCE)
    return os.getpid(), [(ui.read(h), ui.resolve(h, REF)) for h in windows]


def run():
    with TemporaryDirectory(prefix="cyrene-english-01-") as tmp:
        path = Path(tmp) / "pilot.db"
        store = Store(path)
        ui = ChatUI(store, OWNER)
        a, b, control = (ui.issue(s) for s in (A, B, CONTROL))
        first, second = ui.create(a, TITLE), ui.create(a, TITLE)
        _require(first and second and first != second and ui.read(a) is None,
                 "two distinct IDs, creation does not bind")
        original = _seed(store, ui, a, A, first, SOURCE, "阅读：完成第一篇")
        other = _seed(store, ui, control, CONTROL, second, OTHER_SOURCE, "听力：精听第二段")
        _require(ui.bind(b, TITLE) == "not_found" and ui.read(b) is None
                 and ui.resolve(b, REF) is None, "no title or window fallback")
        for actor in (Actor(OWNER.namespace, "stranger"), Actor("chatui:fixture:other:bot", "owner")):
            outsider = ChatUI(store, actor)
            forged = outsider.issue(Session(actor, A.session_id))
            _require(outsider.bind(forged, first) == "not_found" and outsider.read(forged) is None
                     and outsider.resolve(forged, REF) is None, "foreign route cannot claim ID")
        _require(ui.bind(b, first) == "updated" and ui.read(b) == original
                 and ui.resolve(b, REF) == SOURCE, "explicit selection in B")
        _require(ui.rename(b, RENAMED) == "updated", "rename through B")
        selected = replace(original, label=RENAMED)
        handles = (a, b, control)
        expected = [(selected, SOURCE), (selected, SOURCE), (other, OTHER_SOURCE)]
        _require([(ui.read(h), ui.resolve(h, REF)) for h in handles] == expected,
                 "same ID and source after rename; duplicate unaffected")
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as worker:
            pid, actual = worker.submit(_reopen, path, first, second).result(timeout=15)
        _require(pid != os.getpid() and actual == expected, "cold restart exact readback")
        return {
            "mode": "SYNTHETIC_CHATUI_SQLITE",
            "distinct_ids_same_title": 2,
            "unbound_or_title": "denied",
            "other_account_or_workspace": "denied",
            "rename_and_restart": "same_id_progress_revision_and_source",
            "same_name_control": "unchanged",
            "source_without_reapproval": "denied",
            "fresh_process": pid != os.getpid(),
            "recovered_windows": len(actual),
            "revision": actual[0][0].revision,
        }
