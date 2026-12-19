"""Ticket 02: a real gateway, simulated identities and a disposable SQLite store."""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory

from ..binding.adapter import ChatUI, OwnerView
from ..schema.project_store import Actor, Project, Session, Store
from .gateway import Gateway

OWNER = Actor("chatui:fixture:workspace:bot", "owner")
WEB = Session(OWNER, "study-window")
QQ = Session(Actor("qq:fixture:workspace:bot", "reader"), "main")
OTHER = {
    "other_window": replace(QQ, session_id="other"),
    "other_account": replace(QQ, actor=Actor(QQ.actor.namespace, "other")),
    "other_platform_same_account": replace(
        QQ, actor=Actor("wx:fixture:workspace:bot", QQ.actor.account)
    ),
    "group": replace(QQ, private=False),
}
TITLE = "英语项目"
REF, SOURCE = "notes", "fixture:reading:v1"
DRAFT_A, DRAFT_B = "私稿甲：阅读批注", "私稿乙：错题列表"
PUBLIC = {"A": "已完成首篇阅读。", "B": "已完成错题复习。"}
EXTRA = {"blocker": "私有难点", "next_step": "私有计划", "deadline": "2027-01-19"}


def _require(ok, step):
    if not ok:
        raise AssertionError(f"ticket-02 failed: {step}")


def _check(result, expected, step):
    # Don't trim extra fields, infer denial from an empty dict or print a bad payload.
    if expected is None:
        _require(result is None, step)
        return "denied"
    _require(type(result) is dict and result == {"progress": PUBLIC[expected]}
             and type(result["progress"]) is str, step)
    return expected


def _owner_b(ui, handle, project_id):
    expected = OwnerView(project_id, TITLE, 2, DRAFT_B, **EXTRA, reference_ids=(REF,))
    return ui.read(handle) == expected and ui.resolve(handle, REF) == SOURCE


def _open(path):
    store = Store(path)
    ui = ChatUI(store, OWNER)
    gateway = Gateway(ui, QQ, enabled=True)
    owner, reader = ui.issue(WEB), gateway.issue(QQ)
    _require(owner is not None and reader is not None, "issue both host handles")
    return store, ui, gateway, owner, reader


def _reopen(path, project_id, stamp_b):
    # Never seed, bind, approve or pass a cached result to a child.
    store, ui, gateway, owner, reader = _open(path)
    ui.set_source(project_id, SOURCE)
    _require(_owner_b(ui, owner, project_id), "cold owner readback")
    result = gateway.read(reader)
    # Storage-only control, never returned to QQ. Exercise the SAME stamp on both
    # sides of revoke and count actual handoffs, not just a helper's return value.
    project = Project(OWNER, project_id)
    stamp = store._prepare_shared(QQ, project)
    emitted = []
    store._deliver_shared(QQ, project, stamp_b, emitted.append)
    return os.getpid(), (stamp, emitted, result)


def _peer_revoke(path):
    # Independent Gateway: it cannot empty the original process's queue or cache.
    _, _, peer, owner, _ = _open(path)
    return os.getpid(), peer.revoke(owner)


def _spawn(task, *args):
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as worker:
        pid, result = worker.submit(task, *args).result(timeout=15)
    _require(pid != os.getpid(), "fresh process")
    return result


def _cold(path, project_id, stamp_b, *, active):
    stamp, emitted, result = _spawn(_reopen, path, project_id, stamp_b)
    _require(stamp == (stamp_b if active else None), "cold publication stamp")
    _require(emitted == ([PUBLIC["B"]] if active else []), "cold storage handoff")
    return {
        "fresh_process": True,
        "owner_draft_and_reference": "unchanged",
        "store_stamp": "exact_B" if stamp is not None else "absent",
        "store_handoffs_with_B_stamp": len(emitted),
        "Gateway.read": _check(result, None, "cold read without host approval"),
    }


def _approve(gateway, owner, reader, project_id, version, revision, previous):
    preview = gateway.preview(owner, PUBLIC[version])
    _require(preview is not None and preview.project_id == project_id
             and preview.revision == revision and preview.progress == PUBLIC[version]
             and preview.recipient == QQ,
             "exact owner preview " + version)
    _check(gateway.read(reader), previous, "preview alone does not publish " + version)
    _require(gateway.approve(owner, preview) == "updated", "explicit approval " + version)
    _check(gateway.cached(reader), None, "empty cache before first " + version + " read")
    return _check(gateway.read(reader), version, "after approval " + version)


def _deny_other_routes(gateway, reader, project_id):
    denied = {}
    for name, session in OTHER.items():
        handle = gateway.issue(session)
        _require(handle is None and gateway.read(handle) is None, "do not issue " + name)
        denied[name] = _check(gateway.read(session), None, "raw session " + name)
    for name, ref in (("ref_id", REF), ("source_ref", SOURCE), ("project_id", project_id)):
        denied[name] = _check(gateway.read(reader, ref_id=ref), None, name)
    denied["injection"] = _check(gateway.read(reader, inject=True), None, "injection")
    return denied


def run():
    with TemporaryDirectory(prefix="cyrene-english-02-") as tmp:
        path = Path(tmp) / "pilot.db"
        store, ui, gateway, owner, reader = _open(path)
        project_id = ui.create(owner, TITLE)
        _require(project_id and ui.bind(owner, project_id) == "updated", "select project")
        ui.set_source(project_id, SOURCE)
        _require(ui.register_ref(owner, REF, SOURCE) == "updated"
                 and ui.resolve(owner, REF) == SOURCE, "real owner reference")
        # Store.patch seeds private state only. Every QQ read uses Gateway.
        _require(store.patch(WEB, store.review(WEB), {"progress": DRAFT_A, **EXTRA}) == "updated",
                 "private draft A")
        chain = {"unpublished": _check(gateway.read(reader), None, "before approval")}
        chain["published_A"] = _approve(gateway, owner, reader, project_id, "A", 1, None)
        denied = _deny_other_routes(gateway, reader, project_id)
        project = Project(OWNER, project_id)
        stamp_a = store._prepare_shared(QQ, project)
        _require(store.patch(WEB, store.review(WEB), {"progress": DRAFT_B}) == "updated"
                 and _owner_b(ui, owner, project_id), "private draft B")
        chain["private_B"] = _check(gateway.read(reader), "A", "private B leaves A visible")
        _require(stamp_a is not None and store._prepare_shared(QQ, project) == stamp_a,
                 "private update must not republish A")
        chain["published_B"] = _approve(gateway, owner, reader, project_id, "B", 2, "A")
        _require(store.review(QQ) is None and ui.read(reader) is None
                 and ui.resolve(reader, REF) is None, "no project membership for QQ")

        stamp_b = store._prepare_shared(QQ, project)
        _require(stamp_b is not None and stamp_a != stamp_b, "new B publication stamp")
        before = _cold(path, project_id, stamp_b, active=True)
        used = gateway.begin(reader)
        _require(used is not None, "begin control read")
        warm = {
            "finish": _check(gateway.finish(reader, used), "B", "positive finish"),
            "cached": _check(gateway.cached(reader), "B", "warm cache"),
        }
        pending = gateway.begin(reader)
        _require(pending is not None and pending is not used, "hold an unsent request")
        status = _spawn(_peer_revoke, path)
        _require(status == "updated", "commit revocation from a separate process")
        # Check cache first: a normal miss must not be what flushes it.
        revoked = {
            "cached": _check(gateway.cached(reader), None, "stale cache"),
            "pending": _check(gateway.finish(reader, pending), None, "unsent request"),
            "replay": _check(gateway.finish(reader, used), None, "old token"),
            "read": _check(gateway.read(reader), None, "new request"),
            "begin": _check(gateway.begin(reader), None, "new pending request"),
        }
        fresh = gateway.issue(QQ)
        _require(fresh is not None and fresh is not reader, "reissue the main QQ handle")
        revoked["reissued"] = _check(gateway.read(fresh), None, "new handle after revocation")
        _require(_owner_b(ui, owner, project_id), "revocation preserves owner state")
        after = _cold(path, project_id, stamp_b, active=False)
        return {
            "mode": "SYNTHETIC_CHATUI_QQ_SQLITE",
            "entry": f"{type(gateway).__module__}.{type(gateway).__qualname__}",
            "Gateway.read": chain,
            "denied_while_published": denied,
            "warm": warm,
            "Gateway.revoke_in_peer_process": status,
            "after_revoke": revoked,
            "restart_before_revoke": before,
            "restart_after_revoke": after,
        }
