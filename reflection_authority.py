"""Memory-owned reflection authority (R2.2-02).

Only trusted host code constructs requests. This is not an externally exposed
API; no model output is permitted to supply identities, clocks, or callbacks.
All consumption and legacy effects share one business SQLite transaction.
Review completion is a metadata-only disposition, not formal consumption.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import re
from pathlib import Path
import sqlite3
import time
from typing import Callable
import uuid


class ReflectionAuthorityError(ValueError):
    def __init__(self, code: str, *, persist: bool = False):
        super().__init__(code)
        self.code = code
        self.persist = persist


def _fail(code, *, persist=False):
    raise ReflectionAuthorityError(code, persist=persist)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _name(value):
    return type(value) is str and bool(value.strip())


def _ids(values):
    if not isinstance(values, (tuple, list)) or not values:
        _fail("invalid_ids")
    if any(type(i) is not int or not 0 < i <= 9223372036854775807 for i in values):
        _fail("invalid_ids")
    if len(values) != len(set(values)):
        _fail("invalid_ids")
    return list(values)


MODES = frozenset(("off", "legacy", "thinker_review"))
SCHEMA_VERSION = 1  # supplemental schema version, not storage.SCHEMA_VERSION
_RAW_FIELDS = "id,user_id,role,content,created_at,expires_at,is_reflected"
_DDL = (
    """CREATE TABLE IF NOT EXISTS reflection_authority_meta(
        schema_version INTEGER NOT NULL, database_id TEXT NOT NULL UNIQUE,
        singleton INTEGER PRIMARY KEY CHECK(singleton=1)
    )""",
    """CREATE TABLE IF NOT EXISTS reflection_control(
        owner TEXT PRIMARY KEY, mode TEXT NOT NULL
          CHECK(mode IN ('off','legacy','thinker_review')),
        epoch INTEGER NOT NULL CHECK(epoch>=0), last_now REAL NOT NULL DEFAULT 0,
        migration_error TEXT, configured INTEGER NOT NULL DEFAULT 0 CHECK(configured IN (0,1))
    )""",
    """CREATE TABLE IF NOT EXISTS reflection_work(
        owner TEXT NOT NULL, request_id TEXT NOT NULL,
        mode TEXT NOT NULL, epoch INTEGER NOT NULL,
        token TEXT UNIQUE NOT NULL, expires_at REAL NOT NULL,
        manifest TEXT NOT NULL, raw_ids TEXT NOT NULL, event_ids TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('reserved','dispatched','hold','reviewed','consumed')),
        hold_reason TEXT, PRIMARY KEY(owner,request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS reflection_source_items(
        raw_id INTEGER PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT,
        state TEXT NOT NULL CHECK(state IN ('reserved','hold','reviewed','consumed','legacy_unknown')),
        hold_reason TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS reflection_source_request
        ON reflection_source_items(owner,request_id)""",
    """CREATE TABLE IF NOT EXISTS reflection_apply_receipts(
        owner TEXT NOT NULL, request_id TEXT NOT NULL,
        result_digest TEXT NOT NULL, disposition TEXT NOT NULL, receipt TEXT NOT NULL,
        PRIMARY KEY(owner,request_id)
    )""",
)


class ReflectionAuthority:
    """Authority for one initialized Memory database; no independent DB files.

    Passing an explicit initialized Memory DB is mandatory. The optional clock
    is solely a deterministic injection for isolated tests; production defaults
    to wall time, sampled after acquiring the SQLite write lock.
    """
    def __init__(self, db_path: str, *, clock: Callable[[], float] = time.time):
        if not db_path or str(db_path) == ":memory:":
            _fail("invalid_database")
        self.db_path = str(Path(db_path).resolve())
        self._clock = clock
        with self._write() as conn:
            # Never create a new arbitrary file or silently upgrade an unknown
            # future version. Host initializes the base Memory DB first.
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"raw_logs", "event_stream"}.issubset(tables):
                _fail("not_memory_database")
            if "reflection_authority_meta" in tables:
                required = {"reflection_control", "reflection_work", "reflection_source_items",
                            "reflection_apply_receipts"}
                if not required.issubset(tables):
                    _fail("authority_schema_mismatch")
                row = conn.execute(
                    "SELECT schema_version,database_id FROM reflection_authority_meta WHERE singleton=1"
                ).fetchone()
                if row is None or row["schema_version"] != SCHEMA_VERSION:
                    _fail("authority_schema_mismatch")
            for ddl in _DDL:
                conn.execute(ddl)
            conn.execute(
                "INSERT OR IGNORE INTO reflection_authority_meta VALUES(?,?,1)",
                (SCHEMA_VERSION, uuid.uuid4().hex),
            )
            self.database_id = conn.execute(
                "SELECT database_id FROM reflection_authority_meta WHERE singleton=1"
            ).fetchone()[0]
            # Eagerly pin unresolved historical raw material, including owners
            # whose host has not yet selected a mode. Those placeholder control
            # rows remain unconfigured until explicit initialization.
            if "reflection_batches" in tables:
                for old in conn.execute("SELECT DISTINCT user_id FROM reflection_batches").fetchall():
                    owner = old[0]
                    if not _name(owner):
                        _fail("invalid_legacy_owner")
                    conn.execute("INSERT OR IGNORE INTO reflection_control(owner,mode,epoch) "
                                 "VALUES(?,'off',0)", (owner,))
                    self._quarantine_history(conn, owner)

    def _conn(self, readonly=False):
        mode = "ro" if readonly else "rw"
        conn = sqlite3.connect(Path(self.db_path).as_uri() + f"?mode={mode}",
                               uri=True, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if readonly:
            conn.execute("PRAGMA query_only=ON")
        return conn

    @contextmanager
    def _write(self):
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except ReflectionAuthorityError as exc:
            if exc.persist:  # ONLY intentional pre-effect HOLD transitions
                conn.commit()
            else:
                conn.rollback()
            raise
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _read(self):
        conn = self._conn(readonly=True)
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _owner(owner):
        if not _name(owner):
            _fail("invalid_owner")

    @staticmethod
    def _current(conn, owner):
        return conn.execute("SELECT * FROM reflection_control WHERE owner=?", (owner,)).fetchone()

    def get_mode(self, owner):
        self._owner(owner)
        with self._read() as conn:
            row = self._current(conn, owner)
            return (row["mode"], row["epoch"]) if row else ("off", 0)

    def _quarantine_history(self, conn, owner):
        """Old partial writes have no atomic receipts; never replay them.

        Only actual raw IDs are used. Malformed historical manifests fail
        closed for their owner rather than assuming empty/harmless history.
        """
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reflection_batches'"
        ).fetchone()
        if not exists:
            return
        for row in conn.execute(
            "SELECT raw_ids,state FROM reflection_batches WHERE user_id=?", (owner,)
        ).fetchall():
            try:
                raw_manifest = row["raw_ids"]
                if type(raw_manifest) is not str or not re.fullmatch(r"[1-9][0-9]*(,[1-9][0-9]*)*", raw_manifest):
                    raise ValueError("noncanonical old manifest")
                ids = _ids([int(x) for x in raw_manifest.split(",")])
            except (AttributeError, ValueError, TypeError):
                conn.execute("UPDATE reflection_control SET migration_error='invalid_legacy_manifest' "
                             "WHERE owner=?", (owner,))
                continue
            for raw_id in ids:
                raw = conn.execute("SELECT user_id,is_reflected FROM raw_logs WHERE id=?", (raw_id,)).fetchone()
                if raw is None:
                    continue  # deleted historical material cannot be reclaimed
                if raw["user_id"] != owner:
                    conn.execute("UPDATE reflection_control SET migration_error='legacy_owner_mismatch' "
                                 "WHERE owner=?", (owner,))
                    continue
                state = "consumed" if row["state"] == "committed" and raw["is_reflected"] == 1 else "legacy_unknown"
                conn.execute(
                    "INSERT INTO reflection_source_items(raw_id,owner,request_id,state,hold_reason) "
                    "VALUES(?,?,NULL,?,?) ON CONFLICT(raw_id) DO UPDATE SET "
                    "state='legacy_unknown',hold_reason='legacy_unknown' "
                    "WHERE reflection_source_items.request_id IS NULL AND excluded.state='legacy_unknown'",
                    (raw_id, owner, state, "legacy_unverified" if state == "consumed" else "legacy_unknown")
                )

    def initialize_mode(self, owner, mode):
        """Initialize once from trusted configuration; never silently switch."""
        self._owner(owner)
        if type(mode) is not str or mode not in MODES:
            _fail("invalid_mode")
        with self._write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO reflection_control(owner,mode,epoch) VALUES(?,'off',0)",
                (owner,)
            )
            self._quarantine_history(conn, owner)
            conn.execute("UPDATE reflection_control SET mode=?,epoch=?,configured=1 "
                         "WHERE owner=? AND configured=0", (mode,int(mode != "off"),owner))
            row = self._current(conn, owner)
            return row["mode"], row["epoch"]

    @staticmethod
    def _hold_request(conn, owner, request_id, reason):
        conn.execute(
            "UPDATE reflection_work SET state='hold',hold_reason=? "
            "WHERE owner=? AND request_id=? AND state IN ('reserved','dispatched')",
            (reason, owner, request_id)
        )
        conn.execute(
            "UPDATE reflection_source_items SET state='hold',hold_reason=? "
            "WHERE owner=? AND request_id=? AND state='reserved'",
            (reason, owner, request_id)
        )

    def _hold_all(self, conn, owner, reason):
        for row in conn.execute(
            "SELECT request_id FROM reflection_work WHERE owner=? AND state IN ('reserved','dispatched')",
            (owner,)
        ).fetchall():
            self._hold_request(conn, owner, row["request_id"], reason)

    def switch_mode(self, owner, mode, expected_epoch):
        """Explicit trusted control CAS; no active request may cross epochs."""
        self._owner(owner)
        if type(mode) is not str or mode not in MODES or type(expected_epoch) is not int:
            _fail("invalid_mode")
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO reflection_control(owner,mode,epoch) VALUES(?,'off',0)", (owner,))
            self._quarantine_history(conn, owner)
            row = self._current(conn, owner)
            if row["epoch"] != expected_epoch:
                _fail("mode_epoch")
            if row["mode"] == mode:
                conn.execute("UPDATE reflection_control SET configured=1 WHERE owner=?", (owner,))
                return expected_epoch
            if expected_epoch >= 9223372036854775807:
                _fail("epoch_exhausted")
            self._hold_all(conn, owner, "mode_changed")
            conn.execute("UPDATE reflection_control SET mode=?,epoch=?,configured=1 WHERE owner=?",
                         (mode, expected_epoch + 1, owner))
            return expected_epoch + 1

    def _gate(self, conn, owner, mode, epoch):
        self._owner(owner)
        if type(epoch) is not int or epoch < 0 or type(mode) is not str or mode not in MODES:
            _fail("invalid_mode")
        row = self._current(conn, owner)
        if row is None or mode == "off" or (row["mode"], row["epoch"]) != (mode, epoch):
            _fail("mode_epoch")
        if row["migration_error"]:
            _fail("legacy_history_unknown")
        now = self._clock()
        if type(now) not in (float, int) or not math.isfinite(now) or now < 0:
            _fail("invalid_clock")
        if now < row["last_now"]:
            self._hold_all(conn, owner, "clock_rollback")
            _fail("clock_rollback", persist=True)
        # Persist observed time for later processes. A valid request cannot
        # intentionally move the high-water mark backwards.
        conn.execute("UPDATE reflection_control SET last_now=? WHERE owner=?", (now, owner))
        # Expiry conservatively holds, never releases unknown work.
        for r in conn.execute(
            "SELECT request_id FROM reflection_work WHERE owner=? "
            "AND state IN ('reserved','dispatched') AND expires_at<=?", (owner, now)
        ).fetchall():
            self._hold_request(conn, owner, r["request_id"], "lease_expired")
        return now

    @staticmethod
    def _raw(conn, owner, raw_id):
        row = conn.execute(f"SELECT {_RAW_FIELDS} FROM raw_logs WHERE user_id=? AND id=?", (owner, raw_id)).fetchone()
        if row is None:
            _fail("raw_not_found")
        return dict(row)

    def _snapshot(self, conn, owner, raw_ids, event_ids=None):
        self._owner(owner)
        raw_ids = _ids(raw_ids)
        event_ids = [] if event_ids is None else _ids(event_ids)
        event_map = {}
        event_rows = []
        if event_ids:
            try:
                try:
                    from .storage import resolve_reflection_raw_ids
                except ImportError:
                    from storage import resolve_reflection_raw_ids
                linked = list(resolve_reflection_raw_ids(conn, owner, event_ids))
            except (ValueError, LookupError, sqlite3.Error) as exc:
                raise ReflectionAuthorityError("untrusted_event_link") from exc
            if sorted(linked) != sorted(raw_ids) or len(linked) != len(event_ids):
                _fail("untrusted_event_link")
            for event_id, raw_id in zip(event_ids, linked):
                event = conn.execute("SELECT * FROM event_stream WHERE id=? AND user_id=?", (event_id, owner)).fetchone()
                if event is None:
                    _fail("untrusted_event_link")
                event = dict(event)
                event_rows.append(event)
                event_map[raw_id] = event
        materials = []
        manifest = []
        for raw_id in sorted(raw_ids):
            raw = self._raw(conn, owner, raw_id)
            material = dict(raw)
            # State is checked separately; the immutable content fingerprint
            # includes role, owner and original timestamps, not event equality.
            identity = {k: v for k, v in raw.items() if k != "is_reflected"}
            item = {"database_id": self.database_id, "owner": owner,
                    "raw_id": raw_id, "sha256": _digest(identity)}
            if raw_id in event_map:
                event = event_map[raw_id]
                item.update(event_id=event["id"], event_sha256=_digest(event))
            materials.append(material)
            manifest.append(item)
        return {"raw_ids": sorted(raw_ids), "manifest": manifest, "materials": materials,
                "event_ids": event_ids, "event_rows": event_rows}

    def observe_raw(self, owner, raw_ids):
        with self._read() as conn:
            return self._snapshot(conn, owner, raw_ids)

    def resolve_events(self, owner, event_ids):
        """Read both trusted source identity and event bytes in ONE snapshot."""
        event_ids = _ids(event_ids)
        with self._read() as conn:
            try:
                try:
                    from .storage import resolve_reflection_raw_ids
                except ImportError:
                    from storage import resolve_reflection_raw_ids
                raw_ids = list(resolve_reflection_raw_ids(conn, owner, event_ids))
            except (ValueError, LookupError, sqlite3.Error) as exc:
                raise ReflectionAuthorityError("untrusted_event_link") from exc
            return self._snapshot(conn, owner, raw_ids, event_ids)

    def select_legacy(self, owner, limit=20):
        self._owner(owner)
        if type(limit) is not int or not 1 <= limit <= 1000:
            _fail("invalid_limit")
        with self._read() as conn:
            row = self._current(conn, owner)
            if row is None or row["mode"] != "legacy" or row["migration_error"]:
                return {"raw_ids": [], "manifest": [], "materials": []}
            ids = [r[0] for r in conn.execute(
                "SELECT r.id FROM raw_logs r LEFT JOIN reflection_source_items s ON r.id=s.raw_id "
                "WHERE r.user_id=? AND r.is_reflected=0 AND s.raw_id IS NULL ORDER BY r.id LIMIT ?",
                (owner, limit)
            )]
            return self._snapshot(conn, owner, ids) if ids else {
                "raw_ids": [], "manifest": [], "materials": []
            }

    @staticmethod
    def _request(conn, owner, request_id):
        return conn.execute("SELECT * FROM reflection_work WHERE owner=? AND request_id=?",
                            (owner, request_id)).fetchone()

    def _claim_result(self, row, snap):
        return {**snap, "owner": row["owner"], "mode": row["mode"], "epoch": row["epoch"],
                "request_id": row["request_id"], "token": row["token"], "expires_at": row["expires_at"]}

    def claim(self, owner, mode, epoch, request_id, raw_ids, *,
              expected_manifest=None, ttl=600, event_ids=None):
        self._owner(owner)
        raw_ids = sorted(_ids(raw_ids))
        event_ids = [] if event_ids is None else _ids(event_ids)
        if not _name(request_id) or type(ttl) not in (float, int) or not math.isfinite(ttl) or not 0 < ttl <= 86400:
            _fail("invalid_request")
        if mode == "thinker_review" and not event_ids:
            _fail("untrusted_event_link")
        if mode == "legacy" and event_ids:
            _fail("unexpected_event_link")
        with self._write() as conn:
            self._quarantine_history(conn, owner)
            now = self._gate(conn, owner, mode, epoch)
            existing = self._request(conn, owner, request_id)
            if existing is not None:
                if (existing["mode"], existing["epoch"], existing["raw_ids"], existing["event_ids"]) != (
                    mode, epoch, _json(raw_ids), _json(event_ids)
                ):
                    _fail("request_conflict", persist=True)
                if existing["state"] != "reserved":
                    _fail("already_dispatched" if existing["state"] == "dispatched" else "held_or_terminal",
                          persist=True)
                snap = self._revalidate(conn, existing)
                if expected_manifest is not None and expected_manifest != snap["manifest"]:
                    _fail("input_changed", persist=True)
                return self._claim_result(existing, snap)
            if mode == "legacy" and conn.execute(
                "SELECT 1 FROM reflection_work WHERE owner=? AND mode='legacy' "
                "AND state IN ('reserved','dispatched')", (owner,)
            ).fetchone():
                _fail("legacy_busy", persist=True)
            snap = self._snapshot(conn, owner, raw_ids, event_ids or None)
            if expected_manifest is not None and expected_manifest != snap["manifest"]:
                _fail("input_changed", persist=True)
            for row in snap["materials"]:
                if row["is_reflected"] != 0 or conn.execute(
                    "SELECT 1 FROM reflection_source_items WHERE raw_id=?", (row["id"],)
                ).fetchone():
                    _fail("overlap", persist=True)
            conn.execute(
                "INSERT INTO reflection_work(owner,request_id,mode,epoch,token,expires_at,manifest,raw_ids,event_ids,state) "
                "VALUES(?,?,?,?,?,?,?,?,?,'reserved')",
                (owner, request_id, mode, epoch, uuid.uuid4().hex, now + ttl,
                 _json(snap["manifest"]), _json(raw_ids), _json(event_ids))
            )
            conn.executemany(
                "INSERT INTO reflection_source_items(raw_id,owner,request_id,state) VALUES(?,?,?,'reserved')",
                [(raw_id, owner, request_id) for raw_id in raw_ids]
            )
            return self._claim_result(self._request(conn, owner, request_id), snap)

    def _match_claim(self, conn, claim):
        if not isinstance(claim, dict):
            _fail("invalid_claim")
        owner = claim.get("owner")
        request_id = claim.get("request_id")
        self._owner(owner)
        if not _name(request_id):
            _fail("invalid_claim")
        row = self._request(conn, owner, request_id)
        if row is None:
            _fail("unknown_request")
        if (claim.get("token"), claim.get("mode"), claim.get("epoch"), claim.get("raw_ids"),
            claim.get("event_ids"), claim.get("manifest")) != (
            row["token"], row["mode"], row["epoch"], json.loads(row["raw_ids"]),
            json.loads(row["event_ids"]), json.loads(row["manifest"])
        ):
            _fail("claim_mismatch")
        return row

    def _revalidate(self, conn, row):
        if row["state"] not in ("reserved", "dispatched"):
            _fail("held_or_terminal", persist=True)
        owner, request_id = row["owner"], row["request_id"]
        raw_ids = json.loads(row["raw_ids"])
        try:
            snap = self._snapshot(conn, owner, raw_ids, json.loads(row["event_ids"]) or None)
        except ReflectionAuthorityError:
            self._hold_request(conn, owner, request_id, "input_changed")
            _fail("input_changed", persist=True)
        occupied = conn.execute(
            "SELECT raw_id,state FROM reflection_source_items WHERE owner=? AND request_id=? ORDER BY raw_id",
            (owner, request_id)
        ).fetchall()
        if (snap["manifest"] != json.loads(row["manifest"])
                or any(r["is_reflected"] != 0 for r in snap["materials"])
                or [(r["raw_id"], r["state"]) for r in occupied] != [(i, "reserved") for i in raw_ids]):
            self._hold_request(conn, owner, request_id, "input_changed")
            _fail("input_changed", persist=True)
        return snap

    def _live(self, conn, row):
        self._gate(conn, row["owner"], row["mode"], row["epoch"])
        row = self._request(conn, row["owner"], row["request_id"])
        return row, self._revalidate(conn, row)

    def get_claim(self, owner, request_id, token=None):
        """Trusted worker only. Never expose the returned token in a response."""
        self._owner(owner)
        with self._write() as conn:
            row = self._request(conn, owner, request_id)
            if row is None or (token is not None and row["token"] != token):
                _fail("unknown_request")
            row, snap = self._live(conn, row)
            return self._claim_result(row, snap)

    def check(self, claim):
        with self._write() as conn:
            row, snap = self._live(conn, self._match_claim(conn, claim))
            self._match_materials(claim, snap)
            return self._claim_result(row, snap)

    @staticmethod
    def _match_materials(claim, snap):
        if claim.get("materials") != snap["materials"] or claim.get("event_rows") != snap["event_rows"]:
            _fail("claim_material_mismatch")

    def mark_dispatched(self, claim):
        """One durable handoff attempt; crash/unknown after marker is HOLD."""
        with self._write() as conn:
            row, snap = self._live(conn, self._match_claim(conn, claim))
            self._match_materials(claim, snap)
            if row["state"] != "reserved":
                _fail("already_dispatched", persist=True)
            changed = conn.execute(
                "UPDATE reflection_work SET state='dispatched' WHERE owner=? AND request_id=? AND state='reserved'",
                (row["owner"], row["request_id"])
            ).rowcount
            if changed != 1:
                _fail("already_dispatched")
            return self._claim_result(row, snap)

    def hold(self, claim, reason):
        if not _name(reason):
            _fail("invalid_reason")
        with self._write() as conn:
            row = self._match_claim(conn, claim)
            self._hold_request(conn, row["owner"], row["request_id"], reason[:200])
            return True

    def lookup_receipt(self, owner, request_id):
        self._owner(owner)
        with self._read() as conn:
            row = conn.execute(
                "SELECT receipt FROM reflection_apply_receipts WHERE owner=? AND request_id=?",
                (owner, request_id)
            ).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _callback(conn, apply_effects):
        """Prevent accidental nested commits or non-reflection table writes.

        Caller is trusted internal code. This is not a Python sandbox.
        """
        if apply_effects is None:
            return None
        def authorize(action, arg1, arg2, db, source):
            if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT,
                          sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA):
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                if arg1 not in ("l0_profile", "l1_working", "l2_events", "embeddings", "sqlite_sequence"):
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        try:
            return apply_effects(conn)
        finally:
            conn.set_authorizer(None)

    def _complete(self, claim, *, result_digest, mode, disposition, apply_effects=None):
        if not _name(result_digest) or not _name(disposition):
            _fail("invalid_result")
        with self._write() as conn:
            row = self._match_claim(conn, claim)
            owner, request_id = row["owner"], row["request_id"]
            if row["mode"] != mode:
                _fail("wrong_mode")
            prior = conn.execute(
                "SELECT result_digest,disposition,receipt FROM reflection_apply_receipts WHERE owner=? AND request_id=?",
                (owner, request_id)
            ).fetchone()
            if prior:
                if (prior["result_digest"], prior["disposition"]) != (result_digest, disposition):
                    _fail("request_conflict")
                return json.loads(prior["receipt"])
            row, snap = self._live(conn, row)
            self._match_materials(claim, snap)
            if row["state"] != "dispatched":
                _fail("not_dispatched", persist=True)
            raw_ids = json.loads(row["raw_ids"])
            terminal = "consumed" if mode == "legacy" else (
                "hold" if disposition in ("unknown", "hold") else "reviewed"
            )
            # All validation preceding callback. Callback errors (including a
            # custom AuthorityError) MUST roll back rather than persist HOLD.
            callback_result = None
            if mode == "legacy":
                try:
                    callback_result = self._callback(conn, apply_effects)
                except ReflectionAuthorityError as exc:
                    raise RuntimeError("legacy_effect_rollback") from exc
                for raw_id in raw_ids:
                    if conn.execute("UPDATE raw_logs SET is_reflected=1 "
                                    "WHERE id=? AND user_id=? AND is_reflected=0",
                                    (raw_id, owner)).rowcount != 1:
                        _fail("input_changed")
            if conn.execute(
                "UPDATE reflection_source_items SET state=? WHERE owner=? AND request_id=? AND state='reserved'",
                (terminal, owner, request_id)
            ).rowcount != len(raw_ids):
                _fail("occupancy_integrity")
            if conn.execute(
                "UPDATE reflection_work SET state=? WHERE owner=? AND request_id=? AND state='dispatched'",
                (terminal, owner, request_id)
            ).rowcount != 1:
                _fail("occupancy_integrity")
            receipt = {"database_id": self.database_id, "owner": owner, "request_id": request_id,
                       "mode": mode, "epoch": row["epoch"], "raw_ids": raw_ids,
                       "manifest_hash": _digest(json.loads(row["manifest"])),
                       "result_digest": result_digest, "disposition": disposition,
                       "state": terminal, "effects": callback_result}
            # Serializing before transaction commit prevents malformed result
            # metadata from corrupting atomicity.
            conn.execute("INSERT INTO reflection_apply_receipts VALUES(?,?,?,?,?)",
                         (owner, request_id, result_digest, disposition, _json(receipt)))
            return json.loads(_json(receipt))

    def commit_legacy(self, claim, *, apply_effects=None, result_digest):
        return self._complete(claim, result_digest=result_digest, mode="legacy",
                              disposition="legacy_applied", apply_effects=apply_effects)

    def finish_review(self, claim, *, result_digest, status):
        # 'no_change' is an unconsumed candidate disposition, never a formal
        # claim that the model correctly interpreted the evidence.
        if status not in ("proposed", "no_change", "unknown", "hold", "pending"):
            _fail("invalid_review_result")
        return self._complete(claim, result_digest=result_digest, mode="thinker_review", disposition=status)
