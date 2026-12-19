"""Isolated English pilot bridge: fresh project DB + server-side legacy guard."""
from __future__ import annotations
import os, secrets, sqlite3, sys, time
from pathlib import Path
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from dataclasses import asdict
from experiments.project_memory_plan.schema.project_store import Actor, Session, Store
from experiments.project_memory_plan.wiring.adapter import (
    Wiring, CREATE, BIND, UNBIND, RENAME, READ, REVIEW, PATCH, LEGACY,
    PREVIEW, APPROVE, REVOKE, PROGRESS, CACHED,
)

class PilotBridge:
    def __init__(self):
        self.path = os.environ.get("PILOT_PROJECT_DB", "")
        if not self.path:
            raise RuntimeError("PILOT_PROJECT_DB missing")
        self.store = Store(self.path)
        self.owner = Actor("chatui:webchat:ws:bot", os.environ.get("PILOT_OWNER_ID", "pilot-owner"))
        qq_account = os.environ.get("PILOT_QQ_ACCOUNT", "pilot-user")
        qq_ns = os.environ.get("PILOT_QQ_NAMESPACE", "qq:pilot")
        qq_sid = os.environ.get("PILOT_QQ_SESSION_ID", "private-main")
        self.qq = Session(Actor(qq_ns, qq_account), qq_sid)
        self.qq_platform = os.environ.get("PILOT_QQ_PLATFORM", "pilot-qq")
        self.host = Wiring(self.store, self.owner, self.qq, enabled=True)
        self.ctx = {}
        self._previews = {}
        self._preview_seq = 0
        self._share_tickets = {}
        self._qq_context = None

    def _ctx(self, sid):
        if not sid or len(sid) > 96:
            return None
        c = self.ctx.get(sid)
        if c is None:
            c = self.host.verify(Session(self.owner, sid))
            if c is not None:
                self.ctx[sid] = c
        return c

    def _call(self, sid, fn):
        c = self._ctx(sid)
        if c is None:
            return {"status": "not_found"}
        try:
            return fn(c)
        except Exception:
            return {"status": "unavailable"}

    def create(self, sid, label):
        return self._call(sid, lambda c: {"project_id": self.host.owner_action(c, CREATE, label=label)})

    def bind(self, sid, project_id):
        return self._call(sid, lambda c: {"status": self.host.owner_action(c, BIND, project_id=project_id)})

    def unbind(self, sid):
        return self._call(sid, lambda c: {"status": self.host.owner_action(c, UNBIND)})

    def rename(self, sid, project_id, label):
        return self._call(sid, lambda c: {"status": self.host.owner_action(c, RENAME, label=label)})

    def read(self, sid):
        def f(c):
            v = self.host.dispatch(c, READ)
            if v is None:
                return {"status": "not_bound"}
            d = {"status": "ok"}
            for k in ("project_id", "label", "revision", "progress", "blocker", "next_step", "deadline"):
                d[k] = getattr(v, k)
            return d
        return self._call(sid, f)

    def patch(self, sid, project_id, revision, changes):
        def f(c):
            r = self.host.dispatch(c, REVIEW, project_id=project_id)
            if not isinstance(r, dict) or r.get("status") != "reviewed":
                return {"status": (r or {}).get("status", "not_found")}
            if r.get("revision") != revision:
                return {"status": "conflict", "current_revision": r.get("revision")}
            res = self.host.dispatch(c, PATCH, project_id=project_id, revision=revision,
                                     ticket=r["ticket"], changes=changes)
            return res if isinstance(res, dict) else {"status": "unavailable"}
        return self._call(sid, f)

    def legacy_denied(self, sid, title):
        c = self._ctx(sid)
        if c is None:
            return False
        try:
            if self.host.dispatch(c, READ) is not None:
                return True
            with sqlite3.connect(self.path) as db:
                row = db.execute("SELECT 1 FROM projects WHERE owner_namespace=? AND owner_account=? AND label=?",
                                 (self.owner.namespace, self.owner.account, title)).fetchone()
                return row is not None
        except Exception:
            return True   # fail closed

    # --- trusted owner control plane (HTTP owner endpoint, never an LLM tool) ---
    def owner_preview(self, sid, progress, ttl=300):
        def f(c):
            p = self.host.owner_action(c, PREVIEW, progress=progress, ttl=ttl)
            if p is None:
                return {"status": "denied"}
            self._preview_seq += 1
            token = f"pv-{self._preview_seq}"
            self._previews[token] = p
            return {"status": "ok", "preview_id": token}
        return self._call(sid, f)

    def owner_approve(self, sid, preview_id):
        p = self._previews.pop(preview_id, None)
        if p is None:
            return {"status": "not_found"}
        return self._call(sid, lambda c: {"status": self.host.owner_action(c, APPROVE, preview=p)})

    def owner_revoke(self, sid):
        return self._call(sid, lambda c: {"status": self.host.owner_action(c, REVOKE)})

    # --- designated QQ private route: read-only published progress ---
    def _qq_ctx(self, platform, sid):
        if platform != self.qq_platform or str(sid) != self.qq.session_id:
            return None
        if self._qq_context is None:
            self._qq_context = self.host.verify(self.qq)
        return self._qq_context

    def read_progress(self, platform, sid):
        c = self._qq_ctx(platform, sid)
        if c is None:
            return {"status": "denied"}
        try:
            # The body and its one-shot ticket leave this call together, so two
            # concurrent reads in the same private session cannot cross.
            token = self.host.begin(c)
            v = self.host.dispatch(c, PROGRESS)
            if not isinstance(v, dict) or not v.get("progress"):
                return {"status": "none"}
            if token is None:
                return {"status": "unavailable"}
            now = time.time()
            for tid, (_, expires) in list(self._share_tickets.items()):
                if expires <= now:
                    self._share_tickets.pop(tid, None)
            tid = secrets.token_urlsafe(24)
            self._share_tickets[tid] = (token, now + 300)
            return {"status": "ok", "progress": v["progress"], "share_ticket": tid}
        except Exception:
            return {"status": "unavailable"}

    def finish_gate(self, platform, sid, ticket):
        """Revalidate the exact pending shared reply before final send.

        A ticket is consumed even when the check fails, so a retry cannot
        bypass revocation or an unavailable authorization service.
        """
        c = self._qq_ctx(platform, sid)
        if c is None:
            return {"allow": False, "status": "denied"}
        if not isinstance(ticket, str) or not ticket:
            return {"allow": False, "status": "missing_ticket"}
        entry = self._share_tickets.pop(ticket, None)
        if entry is None:
            return {"allow": False, "status": "invalid"}
        token, expires = entry
        if time.time() >= expires:
            return {"allow": False, "status": "expired"}
        try:
            v = self.host.finish(c, token)
            if v is None:
                return {"allow": False, "status": "denied"}
            return {"allow": True, "status": "ok"}
        except Exception:
            return {"allow": False, "status": "unavailable"}

    def gate(self, platform, sid):
        c = self._qq_ctx(platform, sid)
        live = ""
        allow = False
        if c is not None:
            try:
                v = self.host.dispatch(c, PROGRESS)
                if isinstance(v, dict) and v.get("progress"):
                    allow = True
                    live = v["progress"]
            except Exception:
                allow = False
        blocked = []
        try:
            with sqlite3.connect(self.path) as db:
                blocked = [r[0] for r in db.execute(
                    "SELECT DISTINCT approved_progress FROM share_events WHERE action='publish' AND approved_progress IS NOT NULL"
                ).fetchall()]
        except Exception:
            pass
        return {"allow": allow, "live": live, "blocked": blocked}

def progress_bridge_response(event, reply_text):
    """Build one tool response carrying body and ticket from the same call."""
    state = None
    try:
        state = getattr(event, "_pilot_bridge_share", None)
    except Exception:
        state = None
    if not isinstance(state, dict):
        try:
            state = event.get_extra("_pilot_bridge_share", None)
        except Exception:
            state = None
    if not isinstance(state, dict):
        state = {}
    status = state.get("status")
    ticket = state.get("ticket")
    response = {"reply": reply_text, "share_status": status or "unavailable"}
    if isinstance(ticket, str) and ticket:
        response["share_ticket"] = ticket
    return response


def build_pilot():
    try:
        if os.environ.get("PILOT_PROJECT_DB") and os.environ.get("PILOT_ENABLED") == "1":
            return PilotBridge()
    except Exception:
        raise
    return None
