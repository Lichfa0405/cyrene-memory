"""03: simulated ChatUI tool dispatch. No host, network or old task writer.

Only the verified host creates a service, issues handles and observes the
in-memory trace. A request cannot supply an actor, a binding or a Snapshot.
Inputs are already-decoded Python fields, not a JSON transport.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass

from ..binding.adapter import ChatUI
from ..schema.project_store import Session, Snapshot, _valid
from ..sharing.gateway import _provider

REVIEW = "cyrene_review_project"
PATCH = "cyrene_patch_project"
LEGACY = "cyrene_update_task"


@dataclass(frozen=True, repr=False)
class _Review:
    ticket: object
    project_id: str
    snapshot: Snapshot


class WriteService:
    """One process, one trusted ChatUI. Only PATCH may change private state."""

    def __init__(self, ui: ChatUI, *, trace: list[dict[str, str]], enabled=False):
        # A trusted local list, not a callback that could fail after commit.
        if (type(ui) is not ChatUI or not _provider(ui._owner.namespace, "chatui")
                or type(enabled) is not bool or type(trace) is not list):
            raise ValueError("expected a ChatUI fixture, boolean switch and local trace list")
        self._ui, self._store = ui, ui._store
        self._trace, self._enabled = trace, enabled
        self._pid = os.getpid()
        self._reviews: dict[object, _Review] = {}

    def dispatch(self, handle: object, tool: str, /, **fields) -> dict:
        """The only simulated request boundary. Never echo arbitrary tool names."""
        if self._pid != os.getpid() or type(self._trace) is not list:
            return {"status": "unavailable"}
        name = tool if type(tool) is str and tool in (REVIEW, PATCH, LEGACY) else "unknown"
        with self._ui._lock:
            event = {"tool": name, "handler": "reject", "decision": "unavailable"}
            try:
                self._trace.append(event)  # reserve evidence before entering any writer
            except MemoryError:
                return {"status": "unavailable"}
            try:
                result = self._route(handle, name, fields, event)
            except (sqlite3.Error, OSError, ValueError):
                return {"status": "unavailable"}  # no exception text, fallback or retry
            event["decision"] = result["status"]
            return result

    def _route(self, handle, name, fields, event):
        session = self._ui._session(handle)
        if not session:
            return {"status": "not_found"}
        if name == LEGACY:
            # Check the bound caller without reading a draft or using the title.
            with self._store._tx() as db:
                if not self._store._owner(db, session):
                    return {"status": "not_found"}
            return self._deny_legacy(event)
        if name == "unknown" or any(type(k) is not str for k in fields):
            return {"status": "invalid"}
        if not self._enabled:
            return {"status": "disabled"}
        if name == REVIEW:
            event["handler"] = "review"
            return self._review(handle, session, fields)
        event["handler"] = "patch"
        return self._patch(handle, session, fields)

    @staticmethod
    def _deny_legacy(event):
        # Nothing from the old request crosses this boundary. This is independent
        # of the new-write switch, not a missing-tool or bad-argument response.
        event["handler"] = "deny_legacy"
        return {"status": "denied"}

    def _review(self, handle: object, session: Session, fields: dict) -> dict:
        self._reviews.pop(handle, None)
        if fields.keys() != {"project_id"} or not _valid(fields["project_id"], 96):
            return {"status": "invalid"}
        details = self._store._bound_details(session)
        if not details or details[0] != fields["project_id"]:
            return {"status": "not_found"}
        project_id, _, state, _ = details
        # Keep at most one review per handle; drop retired routes and bound the
        # cache. Eviction can only force another review, never grant access.
        for old in tuple(self._reviews):
            if self._ui._session(old) is None:
                del self._reviews[old]
        if len(self._reviews) >= 256:
            del self._reviews[next(iter(self._reviews))]
        ticket = object()
        self._reviews[handle] = _Review(ticket, project_id, state)
        return {"status": "reviewed", "project_id": project_id, "revision": state.revision,
                "ticket": ticket, "progress": state.progress, "blocker": state.blocker,
                "next_step": state.next_step, "deadline": state.deadline}

    def _patch(self, handle: object, session: Session, fields: dict) -> dict:
        pending = self._reviews.get(handle)
        if pending and fields.get("ticket") is pending.ticket:
            del self._reviews[handle]  # consume even if validation or storage later fails
        else:
            return {"status": "conflict" if "ticket" in fields else "invalid"}
        if fields.keys() != {"project_id", "revision", "ticket", "changes"}:
            return {"status": "invalid"}
        revision, changes = fields["revision"], fields["changes"]
        if (not _valid(fields["project_id"], 96) or type(revision) is not int
                or not 0 <= revision < 2**63 or type(changes) is not dict):
            return {"status": "invalid"}
        if fields["project_id"] != pending.project_id:
            return {"status": "not_found"}
        if revision != pending.snapshot.revision:
            return {"status": "conflict"}
        # Own the dictionary across validation and SQLite lock waits. #9 checks
        # the four canonical fields, their values and the original snapshot in
        # Store.patch; it compares even apparent no-ops before appending.
        changes = changes.copy()
        if any(type(key) is not str for key in changes):
            return {"status": "invalid"}
        status = self._store.patch(session, pending.snapshot, changes)
        # A future store error message is not a status code or audit material.
        if type(status) is not str or status not in (
                "updated", "unchanged", "conflict", "not_found", "invalid"):
            return {"status": "unavailable"}
        return {"status": status}
