"""Independent R2.2-00 synthetic authority model (NOT a production adapter).

No import of Cyrene business code, no model calls, no actual memory DB access.
Only a trusted Memory-side caller supplies owner, mode, and observed time.
All authority transitions use one SQLite write transaction.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sqlite3
from contextlib import contextmanager, closing
import uuid


class LedgerError(RuntimeError):
    def __init__(self, code, *, persist_hold=False):
        super().__init__(code)
        self.code = code
        self.persist_hold = persist_hold


def fail(code):
    raise LedgerError(code)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def nonempty(value):
    return type(value) is str and bool(value.strip())


def positive_int(value):
    return type(value) is int and 0 < value <= 9223372036854775807


def ids_of(raw_ids):
    if not isinstance(raw_ids, (tuple, list)) or not raw_ids:
        fail("invalid_input")
    if not all(positive_int(i) for i in raw_ids) or len(set(raw_ids)) != len(raw_ids):
        fail("invalid_input")
    return sorted(raw_ids)


def valid_time(now):
    if type(now) not in (float, int) or not math.isfinite(now) or now < 0:
        fail("invalid_input")


def proposal_digest(proposal):
    if type(proposal) is not dict:
        fail("invalid_proposal")
    if (set(proposal) == {"kind", "value"} and proposal["kind"] == "experience"
            and nonempty(proposal["value"])):
        return digest(proposal)
    # Explicit trusted human disposition in the isolated experiment. Never
    # translate model no_change or a completed Thinker job into this approval.
    if (set(proposal) == {"kind", "reviewed"} and proposal["kind"] == "no_change"
            and proposal["reviewed"] is True):
        return digest(proposal)
    fail("invalid_proposal")


SCHEMA = (
    """CREATE TABLE prototype_meta(
        marker TEXT PRIMARY KEY CHECK(marker='R2.2-00-SYNTHETIC-v1'),
        database_id TEXT NOT NULL UNIQUE)""",
    """CREATE TABLE control(
        owner TEXT PRIMARY KEY, mode TEXT NOT NULL
            CHECK(mode IN ('off','legacy','thinker_review')), epoch INTEGER NOT NULL)""",
    """CREATE TABLE raw(
        owner TEXT NOT NULL, raw_id INTEGER NOT NULL, content TEXT NOT NULL,
        version INTEGER NOT NULL, event_id INTEGER, is_reflected INTEGER NOT NULL
            CHECK(is_reflected IN (0,1)),
        PRIMARY KEY(owner,raw_id))""",
    """CREATE TABLE batches(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, mode TEXT NOT NULL, epoch INTEGER NOT NULL,
        token TEXT NOT NULL UNIQUE, expires_at REAL NOT NULL, manifest TEXT NOT NULL,
        manifest_hash TEXT NOT NULL, raw_ids TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','held','committed')),
        hold_reason TEXT,
        PRIMARY KEY(owner,request_id))""",
    """CREATE TABLE occupancy(
        owner TEXT NOT NULL, raw_id INTEGER NOT NULL, request_id TEXT,
        state TEXT NOT NULL CHECK(state IN ('pending','held','consumed')),
        hold_reason TEXT,
        PRIMARY KEY(owner,raw_id),
        FOREIGN KEY(owner,raw_id) REFERENCES raw(owner,raw_id),
        FOREIGN KEY(owner,request_id) REFERENCES batches(owner,request_id))""",
    """CREATE TABLE effects(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY(owner,request_id),
        FOREIGN KEY(owner,request_id) REFERENCES batches(owner,request_id))""",
    """CREATE TABLE receipts(
        owner TEXT NOT NULL, request_id TEXT NOT NULL, receipt TEXT NOT NULL,
        proposal_hash TEXT NOT NULL, PRIMARY KEY(owner,request_id),
        FOREIGN KEY(owner,request_id) REFERENCES batches(owner,request_id))""",
)


class Ledger:
    MODES = {"off", "legacy", "thinker_review"}

    def __init__(self, path):
        self.path = Path(path)
        # Guard existing arbitrary non-prototype databases before even creating
        # a writable connection. New prototype paths must be explicitly chosen.
        if self.path.exists() and self.path.stat().st_size:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as probe:
                try:
                    marker = probe.execute("SELECT marker FROM prototype_meta").fetchone()
                except sqlite3.DatabaseError:
                    fail("not_prototype")
                if marker != ("R2.2-00-SYNTHETIC-v1",):
                    fail("not_prototype")
        with self._write() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                for ddl in SCHEMA:
                    conn.execute(ddl)
                conn.execute("INSERT INTO prototype_meta VALUES(?,?)",
                             ("R2.2-00-SYNTHETIC-v1", uuid.uuid4().hex))
            elif conn.execute("SELECT marker FROM prototype_meta").fetchone()[0] != "R2.2-00-SYNTHETIC-v1":
                fail("not_prototype")
            self.database_id = conn.execute("SELECT database_id FROM prototype_meta").fetchone()[0]

    def _conn(self):
        conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if hasattr(self, "database_id"):
            try:
                actual = conn.execute("SELECT database_id FROM prototype_meta").fetchone()
                if actual is None or actual[0] != self.database_id:
                    fail("not_prototype")
            except BaseException:
                conn.close()
                raise
        return conn

    @contextmanager
    def _write(self):
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except LedgerError as exc:
            # Only intentional monotonic pre-effect hold transitions can commit
            # while raising; all other rejections and all errors roll back.
            if exc.persist_hold:
                conn.commit()
            else:
                conn.rollback()
            raise
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _control(conn, owner):
        if not nonempty(owner):
            fail("invalid_input")
        conn.execute("INSERT OR IGNORE INTO control VALUES(?,'off',0)", (owner,))
        row = conn.execute("SELECT mode,epoch FROM control WHERE owner=?", (owner,)).fetchone()
        return row["mode"], row["epoch"]

    def _gate(self, conn, owner, mode, epoch):
        if type(epoch) is not int or epoch < 0 or type(mode) is not str or mode not in self.MODES:
            fail("invalid_input")
        if mode == "off" or self._control(conn, owner) != (mode, epoch):
            fail("mode_epoch")

    @staticmethod
    def _validate_raw(owner, raw_id, content, version, event_id):
        if not nonempty(owner) or not positive_int(raw_id) or type(content) is not str:
            fail("invalid_input")
        if not positive_int(version) or (event_id is not None and not positive_int(event_id)):
            fail("invalid_input")

    def add_raw(self, owner, raw_id, content, *, version=1, event_id=None,
                is_reflected=False):
        self._validate_raw(owner, raw_id, content, version, event_id)
        if type(is_reflected) is not bool:
            fail("invalid_input")
        with self._write() as conn:
            self._control(conn, owner)
            conn.execute("INSERT INTO raw VALUES(?,?,?,?,?,?)",
                         (owner, raw_id, content, version, event_id, int(is_reflected)))
            if is_reflected:
                conn.execute("INSERT INTO occupancy VALUES(?,?,NULL,'consumed','legacy_unverified')",
                             (owner, raw_id))

    def replace_raw(self, owner, raw_id, content, *, version, event_id=None):
        """Synthetic fixture-only replacement; production write path not implied."""
        self._validate_raw(owner, raw_id, content, version, event_id)
        with self._write() as conn:
            row = conn.execute("SELECT version FROM raw WHERE owner=? AND raw_id=?",
                               (owner, raw_id)).fetchone()
            if row is None:
                fail("not_found")
            if version <= row["version"]:
                fail("invalid_input")
            conn.execute("UPDATE raw SET content=?,version=?,event_id=? WHERE owner=? AND raw_id=?",
                         (content, version, event_id, owner, raw_id))

    @staticmethod
    def _hold_batch(conn, owner, request_id, reason):
        conn.execute(
            "UPDATE batches SET state='held',hold_reason=? WHERE owner=? AND request_id=? AND state='pending'",
            (reason, owner, request_id))
        conn.execute(
            "UPDATE occupancy SET state='held',hold_reason=? WHERE owner=? AND request_id=? AND state='pending'",
            (reason, owner, request_id))

    def switch_mode(self, owner, mode, expected_epoch):
        if type(mode) is not str or mode not in self.MODES or type(expected_epoch) is not int:
            fail("invalid_input")
        with self._write() as conn:
            old_mode, old_epoch = self._control(conn, owner)
            if old_epoch != expected_epoch:
                fail("mode_epoch")
            if old_mode == mode:
                return old_epoch
            if old_epoch == 9223372036854775807:
                fail("invalid_input")
            conn.execute("UPDATE control SET mode=?,epoch=? WHERE owner=?",
                         (mode, old_epoch + 1, owner))
            pending = conn.execute(
                "SELECT request_id FROM batches WHERE owner=? AND state='pending'", (owner,)).fetchall()
            for batch in pending:
                self._hold_batch(conn, owner, batch["request_id"], "mode_changed")
            return old_epoch + 1

    def quarantine(self, owner, raw_ids, reason):
        """Fence unresolved historical partial writes; no automatic release/replay."""
        raw_ids = ids_of(raw_ids)
        if not nonempty(reason):
            fail("invalid_input")
        with self._write() as conn:
            self._control(conn, owner)
            for rid in raw_ids:
                row = conn.execute("SELECT is_reflected FROM raw WHERE owner=? AND raw_id=?",
                                   (owner, rid)).fetchone()
                if row is None:
                    fail("not_found")
                occupied = conn.execute("SELECT * FROM occupancy WHERE owner=? AND raw_id=?",
                                        (owner, rid)).fetchone()
                if occupied is None:
                    conn.execute("INSERT INTO occupancy VALUES(?,?,NULL,'held',?)", (owner, rid, reason))
                elif occupied["state"] == "pending":
                    self._hold_batch(conn, owner, occupied["request_id"], reason)
                # Neither quarantine nor mode switch overwrites known consumption.

    def _actual_manifest(self, conn, owner, raw_ids):
        manifest = []
        for rid in raw_ids:
            row = conn.execute("SELECT * FROM raw WHERE owner=? AND raw_id=?", (owner, rid)).fetchone()
            if row is None:
                fail("not_found")
            entry = dict(row)
            entry.pop("is_reflected")
            # Content identity only; event_id is distinct annotation, never the authority key.
            manifest.append({"database_id": self.database_id, "owner": owner, "raw_id": rid,
                             "version": row["version"], "sha256": digest(entry)})
        return manifest

    def _materials(self, conn, owner, raw_ids):
        return [dict(conn.execute(
            "SELECT * FROM raw WHERE owner=? AND raw_id=?", (owner, rid)).fetchone())
            for rid in raw_ids]

    def observe(self, owner, raw_ids):
        """Return an advisory snapshot. Claim must revalidate it atomically."""
        raw_ids = ids_of(raw_ids)
        if not nonempty(owner):
            fail("invalid_input")
        conn = self._conn()
        try:
            conn.execute("BEGIN")
            return {"manifest": self._actual_manifest(conn, owner, raw_ids),
                    "materials": self._materials(conn, owner, raw_ids)}
        finally:
            conn.close()

    def _claim_result(self, conn, owner, request_id, token, raw_ids, manifest):
        # This is the authoritative material returned from inside the claim
        # transaction. A cached input must not be used in its place.
        return {"token": token, "raw_ids": raw_ids, "request_id": request_id,
                "manifest": manifest, "materials": self._materials(conn, owner, raw_ids)}

    def claim(self, owner, mode, epoch, request_id, raw_ids, *, now, ttl, expected_manifest=None):
        raw_ids = ids_of(raw_ids)
        valid_time(now)
        valid_time(ttl)
        if ttl <= 0 or not math.isfinite(now + ttl) or not nonempty(request_id):
            fail("invalid_input")
        with self._write() as conn:
            self._gate(conn, owner, mode, epoch)
            existing = conn.execute("SELECT * FROM batches WHERE owner=? AND request_id=?",
                                    (owner, request_id)).fetchone()
            if existing:
                if (existing["mode"], existing["epoch"], existing["raw_ids"]) != (mode, epoch, encode(raw_ids)):
                    fail("request_conflict")
                if existing["state"] != "pending":
                    fail("held")
                if now >= existing["expires_at"]:
                    self._hold_batch(conn, owner, request_id, "lease_expired")
                    raise LedgerError("stale", persist_hold=True)
                manifest = self._actual_manifest(conn, owner, raw_ids)
                if digest(manifest) != existing["manifest_hash"]:
                    self._hold_batch(conn, owner, request_id, "input_changed")
                    raise LedgerError("input_changed", persist_hold=True)
                if expected_manifest is not None and expected_manifest != manifest:
                    fail("input_changed")
                occupied = conn.execute(
                    "SELECT raw_id,state FROM occupancy WHERE owner=? AND request_id=? ORDER BY raw_id",
                    (owner, request_id)).fetchall()
                if [(r["raw_id"], r["state"]) for r in occupied] != [(rid, "pending") for rid in raw_ids]:
                    fail("held")
                if any(r["is_reflected"] for r in self._materials(conn, owner, raw_ids)):
                    self._hold_batch(conn, owner, request_id, "raw_already_reflected")
                    raise LedgerError("held", persist_hold=True)
                return self._claim_result(conn, owner, request_id, existing["token"], raw_ids, manifest)
            manifest = self._actual_manifest(conn, owner, raw_ids)
            if expected_manifest is not None and expected_manifest != manifest:
                fail("input_changed")
            for rid in raw_ids:
                occupied = conn.execute("SELECT state,request_id FROM occupancy WHERE owner=? AND raw_id=?",
                                        (owner, rid)).fetchone()
                if occupied:
                    if occupied["state"] == "pending":
                        old = conn.execute("SELECT expires_at FROM batches WHERE owner=? AND request_id=?",
                                           (owner, occupied["request_id"])).fetchone()
                        if old and now >= old["expires_at"]:
                            self._hold_batch(conn, owner, occupied["request_id"], "lease_expired")
                            raise LedgerError("held", persist_hold=True)
                    fail("held" if occupied["state"] == "held" else "overlap")
                row = conn.execute("SELECT is_reflected FROM raw WHERE owner=? AND raw_id=?",
                                   (owner, rid)).fetchone()
                if row["is_reflected"]:
                    fail("overlap")
            token = uuid.uuid4().hex
            conn.execute("INSERT INTO batches VALUES(?,?,?,?,?,?,?,?,?,'pending',NULL)",
                         (owner, request_id, mode, epoch, token, now + ttl, encode(manifest),
                          digest(manifest), encode(raw_ids)))
            conn.executemany("INSERT INTO occupancy VALUES(?,?,?,'pending',NULL)",
                             [(owner, rid, request_id) for rid in raw_ids])
            return self._claim_result(conn, owner, request_id, token, raw_ids, manifest)

    def apply(self, owner, mode, epoch, request_id, token, raw_ids, proposal, *, now,
              fail_after_effect=False, reviewed_no_change=False):
        raw_ids = ids_of(raw_ids)
        valid_time(now)
        if not all(nonempty(x) for x in (owner, request_id, token)):
            fail("invalid_input")
        if type(mode) is not str or mode not in self.MODES or type(epoch) is not int or epoch < 0:
            fail("invalid_input")
        proposal_digest(proposal)
        # Freeze trusted disposition payload before opening the transaction. A
        # shared mutable caller object cannot alter the effect after hashing.
        proposal = json.loads(encode(proposal))
        ph = proposal_digest(proposal)
        if proposal["kind"] == "no_change" and reviewed_no_change is not True:
            fail("invalid_proposal")
        with self._write() as conn:
            batch = conn.execute("SELECT * FROM batches WHERE owner=? AND request_id=?",
                                 (owner, request_id)).fetchone()
            if batch is None:
                fail("not_found")
            if batch["raw_ids"] != encode(raw_ids):
                fail("wrong_raw_ids")
            if (batch["mode"], batch["epoch"]) != (mode, epoch):
                fail("mode_epoch")
            if batch["token"] != token:
                fail("stale")
            if batch["state"] == "committed":
                # Receipt-only replay; no effect mutation, even if current mode changed.
                stored = conn.execute("SELECT receipt,proposal_hash FROM receipts WHERE owner=? AND request_id=?",
                                      (owner, request_id)).fetchone()
                if stored is None or stored["proposal_hash"] != ph:
                    fail("request_conflict")
                return json.loads(stored["receipt"])
            self._gate(conn, owner, mode, epoch)
            if batch["state"] != "pending":
                fail("held")
            if now >= batch["expires_at"]:
                self._hold_batch(conn, owner, request_id, "lease_expired")
                raise LedgerError("stale", persist_hold=True)
            if digest(self._actual_manifest(conn, owner, raw_ids)) != batch["manifest_hash"]:
                self._hold_batch(conn, owner, request_id, "input_changed")
                raise LedgerError("input_changed", persist_hold=True)
            occupied = conn.execute(
                "SELECT raw_id,state FROM occupancy WHERE owner=? AND request_id=? ORDER BY raw_id",
                (owner, request_id)).fetchall()
            if [(r["raw_id"], r["state"]) for r in occupied] != [(rid, "pending") for rid in raw_ids]:
                fail("held")
            for rid in raw_ids:
                if conn.execute("SELECT is_reflected FROM raw WHERE owner=? AND raw_id=?",
                                (owner, rid)).fetchone()[0]:
                    fail("held")
            effect_count = int(proposal["kind"] == "experience")
            if effect_count:
                conn.execute("INSERT INTO effects VALUES(?,?,?)", (owner, request_id, proposal["value"]))
            if fail_after_effect:
                raise RuntimeError("injected failure after effect, before consumption and receipt")
            for rid in raw_ids:
                cur = conn.execute(
                    "UPDATE raw SET is_reflected=1 WHERE owner=? AND raw_id=? AND is_reflected=0",
                    (owner, rid))
                if cur.rowcount != 1:
                    fail("held")
            if conn.execute(
                "UPDATE occupancy SET state='consumed' WHERE owner=? AND request_id=? AND state='pending'",
                (owner, request_id)).rowcount != len(raw_ids):
                fail("held")
            if conn.execute(
                "UPDATE batches SET state='committed' WHERE owner=? AND request_id=? AND state='pending'",
                (owner, request_id)).rowcount != 1:
                fail("held")
            receipt = {"database_id": self.database_id, "owner": owner, "request_id": request_id,
                       "raw_ids": raw_ids, "mode": mode, "epoch": epoch,
                       "token": token, "manifest_hash": batch["manifest_hash"],
                       "effect_count": effect_count, "proposal_hash": ph}
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?)", (owner, request_id, encode(receipt), ph))
            return receipt

    def snapshot(self, owner):
        if not nonempty(owner):
            fail("invalid_input")
        conn = self._conn()
        try:
            conn.execute("BEGIN")
            row = conn.execute("SELECT mode,epoch FROM control WHERE owner=?", (owner,)).fetchone()
            mode, epoch = tuple(row) if row else ("off", 0)
            result = {"database_id": self.database_id, "mode": mode, "epoch": epoch}
            for table, sort in (("raw", "raw_id"), ("batches", "request_id"),
                                ("occupancy", "raw_id"), ("effects", "request_id"),
                                ("receipts", "request_id")):
                result[table] = [
                    dict(r) for r in conn.execute(
                        f"SELECT * FROM {table} WHERE owner=? ORDER BY {sort}", (owner,))]
            return result
        finally:
            conn.close()

