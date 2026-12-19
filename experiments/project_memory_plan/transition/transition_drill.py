"""Temporary-only rehearsal. No database CLI arguments, host, config or network.

The scratch ledger is NOT the project's target schema. Only pinned, synthetic
assignment proofs and correction receipts are treated as authoritative inputs.
"""

import argparse
import hashlib
import json
import sqlite3
import tempfile
import uuid
import zipfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path

OWNER = ("fixture-ui", "7")
MAIN = "fixture:english"
OTHER = "fixture:other"
REF = "fixture:review"
SCOPE = (OWNER, MAIN, REF)
MARKER = "[cyrene-handoff/v1] "
PREFIX = "进展：只是自由文本  \r\n"
INITIAL = {"progress": "已派发", "blocker": "等回执", "next_step": "复核"}
NAMES = {"进展": "progress", "进度": "progress", "阻塞": "blocker",
         "卡点": "blocker", "下一步": "next_step", "后续": "next_step"}
FIELDS = set(NAMES.values()) | {"deadline"}
OLD_FIX = "fixture:correction:old"
WRITE_B = "fixture:event:b"
NEW_FIX = "fixture:correction:new"
SIDE_FILES = ("raw.zip", "proofs.json", "corrections.json")
OPEN = ("active", "paused")


def pack(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def legacy_revision(row):
    # The exact #3 opaque comparison token, not an authorization proof.
    task = {k: row[k] for k in ("id", "title", "status", "summary", "updated_at")}
    return digest(json.dumps([row["user_id"], task], sort_keys=True).encode())


def connect(path, mode="ro"):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def clone(src, target):
    require(not target.exists(), "never restore over an existing file")
    with closing(connect(src)) as a, closing(connect(target, "rwc")) as b:
        a.backup(b)
        require(b.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "backup failed")
        require(not b.execute("PRAGMA foreign_key_check").fetchall(), "broken references")
        require(list(a.iterdump()) == list(b.iterdump()), "different logical backup")


def manifest(folder):
    with closing(connect(folder / "legacy.db")) as db:
        sql = digest("\n".join(db.iterdump()).encode())
    return {name: digest((folder / name).read_bytes()) for name in SIDE_FILES} | {"sql": sql}


def fixture(folder):
    """Only synthetic rows. A correction sidecar is simulated, not native to #8."""
    trailer = MARKER + pack({"进度": "已派发", "卡点": "等回执", "后续": "复核"})
    raw = [{"id": 41, "user_id": "7", "role": "user", "content": "合成原文  \r\n",
            "created_at": 1.0, "expires_at": None, "is_reflected": 1}]
    with zipfile.ZipFile(folder / "raw.zip", "x") as z:
        z.writestr("raw_logs.jsonl", pack(raw[0]))
    summaries = [PREFIX + "\n" + trailer, "仅裸号", None, "已结项", "另一个平台",
                 "键看似有命名空间", "映射冲突", "缺项目", trailer, MARKER + "{",
                 "审批后原文被改", "已归档"]
    with closing(connect(folder / "legacy.db", "rwc")) as db, db:
        db.executescript("""
        CREATE TABLE tasks(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id TEXT NOT NULL,
            title TEXT NOT NULL,status TEXT DEFAULT 'active',summary TEXT,
            created_at REAL,updated_at REAL);
        CREATE TABLE archive_batches(archive_id TEXT PRIMARY KEY,user_id TEXT,source_kind TEXT,
            source_ids TEXT,payload_sha256 TEXT,zip_path TEXT,state TEXT,created_at REAL,committed_at REAL);
        """)
        db.execute("INSERT INTO archive_batches VALUES('fixture:raw:1','7','raw_logs','41',?,"
                   "'raw.zip','committed',1,2)", (digest(pack(raw).encode()),))
        for i, summary in enumerate(summaries, 1):
            key = json.dumps(OWNER, separators=(",", ":")) if i == 6 else "7"
            status = {3: "paused", 4: "done", 12: "archived"}.get(i, "active")
            db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?)",
                       (i, key, "同名复核", status, summary, 1.0, None if i == 3 else 2.0))
        rows = [dict(r) for r in db.execute("SELECT * FROM tasks ORDER BY id")]
    proofs = []
    for row in rows:
        i = row["id"]
        if i in (2, 6):
            continue
        proofs.append({
            "id": i, "owner": None if i == 5 else OWNER,
            "project_id": {3: OTHER, 8: None}.get(i, MAIN),
            "ref_id": REF if i in (1, 3) else f"fixture:item:{i}",
            "row_sha": "0" * 64 if i == 11 else digest(pack(row).encode()),
            "format": "v1" if i in (1, 10) else "plain",
            "proof_ref": f"fixture:approval:{i}",
            "raw_ref": "fixture:raw:1" if i == 1 else None,
            "raw_payload": digest(pack(raw).encode()) if i == 1 else None,
        })
        if i == 7:
            proofs.append(proofs[-1] | {"project_id": OTHER, "proof_ref": "fixture:ambiguous"})
    (folder / "proofs.json").write_text(pack(proofs), encoding="utf-8")
    correction = {"task_id": 1, "scope": SCOPE, "base": legacy_revision(rows[0]),
                  "changes": {"next_step": "按人工意见复核", "deadline": "2030-04-12"},
                  "source_ref": OLD_FIX, "reason": "合成旧修正", "recorded_at": 3}
    (folder / "corrections.json").write_text(pack([correction]), encoding="utf-8")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate keys")
    return obj


def validate(fields, allow_clear=True):
    require(isinstance(fields, dict) and fields.keys() <= FIELDS, "unknown field")
    for name, value in fields.items():
        if allow_clear and value is None:
            continue
        require(isinstance(value, str) and value.strip() and "\0" not in value, "invalid text")
        value.encode("utf-8")
        if name == "deadline":
            require(date.fromisoformat(value).isoformat() == value, "invalid date")


def sections(summary, fmt):
    text = summary or ""
    if fmt == "plain":
        require("[cyrene-handoff/" not in text, "format_unverified")
        return {}
    prefix, _, tail = text.rpartition("\n")
    require(fmt == "v1" and "[cyrene-handoff/" not in prefix and tail.startswith(MARKER)
            and "\r" not in tail, "bad marker")
    pairs = json.loads(tail[len(MARKER):], object_pairs_hook=unique)
    require(isinstance(pairs, dict) and pairs.keys() <= NAMES.keys(), "invalid field")
    result = unique([(NAMES[k], v) for k, v in pairs.items()])
    validate(result, allow_clear=False)
    return result


def classify(row, proofs):
    matched = [p for p in proofs if p["id"] == row["id"]]
    if len(matched) != 1:
        return "ambiguous" if matched else "unbound"
    p, = matched
    if p["row_sha"] != digest(pack(row).encode()):
        return "source_drift"
    if p["owner"] != list(OWNER):
        return "owner_unknown"
    if p["project_id"] not in (MAIN, OTHER) or not p["ref_id"] or not p["proof_ref"]:
        return "project_unknown"
    if row["status"] not in OPEN + ("done", "archived"):
        return "status_unknown"
    try:
        fields = sections(row["summary"], p["format"])
    except (ValueError, RecursionError) as err:
        return "format_unverified" if str(err) == "format_unverified" else "bad_trailer"
    return p, fields


# Independent staging file: no ALTER, UPDATE or DELETE on the source.
STAGE = """
CREATE TABLE run(epoch TEXT PRIMARY KEY, stamp TEXT NOT NULL, sealed INTEGER NOT NULL);
CREATE TABLE pending(task_id INTEGER PRIMARY KEY, reason TEXT, row_sha TEXT);
CREATE TABLE item(task_id INTEGER PRIMARY KEY, scope TEXT UNIQUE, old_revision TEXT,
    row_sha TEXT, proof_ref TEXT, raw_ref TEXT);
CREATE TABLE history(task_id INTEGER REFERENCES item, revision INTEGER, parent INTEGER,
    status TEXT, fields TEXT, source_ref TEXT UNIQUE NOT NULL, kind TEXT,
    actor TEXT, reason TEXT, recorded_at INTEGER, PRIMARY KEY(task_id,revision));
CREATE TRIGGER no_update BEFORE UPDATE ON history BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER no_delete BEFORE DELETE ON history BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE VIEW head AS SELECT item.scope, h.* FROM item JOIN history h USING(task_id)
    WHERE revision=(SELECT max(revision) FROM history prior WHERE prior.task_id=h.task_id);
"""


@dataclass(frozen=True)
class Review:
    epoch: str
    scope: tuple
    revision: int
    status: str
    fields: str


def append(db, row, changes, status, source_ref, kind, reason, recorded_at):
    validate(changes)
    fields = json.loads(row["fields"])
    updated = fields.copy()
    for key, value in changes.items():
        if value is None:
            updated.pop(key, None)
        else:
            updated[key] = value
    if fields == updated and status == row["status"]:
        return "unchanged"
    db.execute("INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?)",
               (row["task_id"], row["revision"] + 1, row["revision"], status, pack(updated),
                source_ref, kind, pack(OWNER), reason, recorded_at))
    return "updated"


class Rehearsal:
    """No caller-supplied path. The local epoch and owner values simulate trusted inputs."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="transition-")
        self.root = Path(self.tmp.name)
        self.src = self.root / "source"
        self.src.mkdir()
        fixture(self.src)
        self.stamp = manifest(self.src)
        self.backup = self.root / "backup"
        self.copy_bundle(self.src, self.backup)
        self.stage = self.root / "stage.db"
        with closing(connect(self.stage, "rwc")) as db:
            db.executescript(STAGE)

    def copy_bundle(self, original, dest):
        dest.mkdir()
        clone(original / "legacy.db", dest / "legacy.db")
        for name in SIDE_FILES:
            (dest / name).write_bytes((original / name).read_bytes())
        require(manifest(dest) == self.stamp, "bundle mismatch")

    def inputs(self):
        require(manifest(self.src) == self.stamp, "source changed")
        with closing(connect(self.src / "legacy.db")) as old:
            rows = [dict(r) for r in old.execute("SELECT * FROM tasks ORDER BY id")]
            batch, = old.execute("SELECT * FROM archive_batches")
        with zipfile.ZipFile(self.src / "raw.zip") as z:
            require(z.namelist() == ["raw_logs.jsonl"] and z.testzip() is None, "bad ZIP")
            raw = [json.loads(line) for line in z.read("raw_logs.jsonl").splitlines()]
        require(batch["state"] == "committed" and batch["source_kind"] == "raw_logs"
                and digest(pack(raw).encode()) == batch["payload_sha256"]
                and ",".join(map(str, sorted(r["id"] for r in raw))) == batch["source_ids"]
                and all(r["user_id"] == batch["user_id"] for r in raw), "unverified archive")
        proofs, fixes = [json.loads((self.src / name).read_bytes(), object_pairs_hook=unique)
                         for name in SIDE_FILES[1:]]
        decisions = [(row, classify(row, proofs)) for row in rows]
        return decisions, fixes, batch

    @staticmethod
    def reconcile(db, decisions):
        """A repeated import may not silently accept an incomplete staging ledger."""
        staged = {r["task_id"]: r for r in db.execute("SELECT * FROM item")}
        pending = {r["task_id"]: r for r in db.execute("SELECT * FROM pending")}
        require(len(staged) + len(pending) == len(decisions), "count mismatch")
        for row, result in decisions:
            i = row["id"]
            checksum = digest(pack(row).encode())
            if isinstance(result, str):
                require(i in pending and pending[i]["reason"] == result
                        and pending[i]["row_sha"] == checksum, "quarantine mismatch")
                continue
            p, fields = result
            item = staged.get(i)
            scope = pack([p["owner"], p["project_id"], p["ref_id"]])
            require(item and item["scope"] == scope and item["old_revision"] == legacy_revision(row)
                    and item["row_sha"] == checksum and item["proof_ref"] == p["proof_ref"]
                    and item["raw_ref"] == p["raw_ref"], "mapping mismatch")
            history = db.execute("SELECT * FROM history WHERE task_id=? ORDER BY revision", (i,)).fetchall()
            require(history and history[0]["fields"] == pack(fields) and history[0]["status"] == row["status"]
                    and history[0]["kind"] == "import", "missing baseline")
            for j, event in enumerate(history):
                require(event["revision"] == j + 1 and event["parent"] == (j or None), "broken chain")

    def migrate(self, *, fail_midway=False):
        decisions, fixes, batch = self.inputs()
        with closing(connect(self.stage, "rw")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            run = db.execute("SELECT * FROM run").fetchone()
            if run:
                require(not run["sealed"] and run["stamp"] == pack(self.stamp), "frozen or different")
                self.reconcile(db, decisions)
                return "unchanged"
            db.execute("INSERT INTO run VALUES(?,?,0)", (uuid.uuid4().hex, pack(self.stamp)))
            for row, result in decisions:
                i = row["id"]
                if isinstance(result, str):
                    db.execute("INSERT INTO pending VALUES(?,?,?)", (i, result, digest(pack(row).encode())))
                    continue
                p, fields = result
                scope = pack([p["owner"], p["project_id"], p["ref_id"]])
                if p["raw_ref"] is not None:
                    require(p["raw_ref"] == batch["archive_id"] and row["user_id"] == batch["user_id"]
                            and p["raw_payload"] == batch["payload_sha256"], "unbound archive")
                db.execute("INSERT INTO item VALUES(?,?,?,?,?,?)",
                           (i, scope, legacy_revision(row), p["row_sha"], p["proof_ref"], p["raw_ref"]))
                db.execute("INSERT INTO history VALUES(?,1,NULL,?,?,?,'import',NULL,NULL,NULL)",
                           (i, row["status"], pack(fields), f"fixture:task:{i}"))
            if fail_midway:
                raise RuntimeError("injected import failure")
            for fix in fixes:
                old = db.execute("SELECT h.*, item.old_revision FROM head h JOIN item USING(task_id)"
                                 " WHERE h.task_id=? AND h.scope=?",
                                 (fix["task_id"], pack(fix["scope"]))).fetchone()
                require(old and old["old_revision"] == fix["base"] and old["revision"] == 1
                        and old["status"] in OPEN and fix["source_ref"] == OLD_FIX, "unbound correction")
                require(append(db, old, fix["changes"], old["status"], OLD_FIX, "correction",
                               fix["reason"], fix["recorded_at"]) == "updated", "missing correction")
            self.reconcile(db, decisions)
            return "imported"

    def review(self, scope=SCOPE):
        if scope[0] != OWNER:
            return None
        with closing(connect(self.stage)) as db:
            r = db.execute("SELECT * FROM run,head WHERE sealed=0 AND scope=? "
                           "AND status IN ('active','paused')", (pack(scope),)).fetchone()
            return Review(r["epoch"], scope, r["revision"], r["status"], r["fields"]) if r else None

    def patch(self, review, changes, *, scope=SCOPE, source_ref=WRITE_B, status=None,
              fail_after_append=False):
        # Fixed synthetic host grants. No actor, project or source is taken from the patch.
        if not isinstance(review, Review) or scope != SCOPE or scope != review.scope:
            return "not_found"
        if source_ref not in (WRITE_B, NEW_FIX) or status not in (None, *OPEN, "done"):
            return "invalid"
        try:
            validate(changes)
            require(changes or status is not None, "no change requested")
        except (ValueError, TypeError):
            return "invalid"
        with closing(connect(self.stage, "rw")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM run,head WHERE sealed=0 AND epoch=? AND scope=?",
                             (review.epoch, pack(scope))).fetchone()
            if not row:
                return "not_found"
            if (row["revision"], row["fields"], row["status"]) != (
                    review.revision, review.fields, review.status):
                return "conflict"
            if row["status"] not in OPEN:
                return "closed"
            if db.execute("SELECT 1 FROM history WHERE source_ref=?", (source_ref,)).fetchone():
                return "replayed"
            meta = ("correction", "合成复核更正", 5) if source_ref == NEW_FIX else ("patch", None, 4)
            outcome = append(db, row, changes, status or row["status"], source_ref, *meta)
            if fail_after_append:
                raise RuntimeError("injected patch failure")
            return outcome

    def rollback(self):
        # Freeze writes first. Keep post-cutover revisions in a separate verified
        # rescue ledger. The old database stays offline, never writable by title.
        with closing(connect(self.stage, "rw")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require(db.execute("UPDATE run SET sealed=1 WHERE sealed=0").rowcount == 1, "no open run")
        rescue = self.root / "rescue.db"
        clone(self.stage, rescue)
        restored = self.root / "restored"
        self.copy_bundle(self.backup, restored)
        require(manifest(self.src) == self.stamp, "source drift: keep frozen")
        with closing(connect(rescue)) as db:
            versions = [dict(r) for r in db.execute("SELECT * FROM history WHERE task_id=1 ORDER BY revision")]
            return {"source_unchanged": True, "restored_bundle_matches": manifest(restored) == self.stamp,
                    "versions_rescued": len(versions),
                    "manual_corrections_rescued": sum(r["kind"] == "correction" for r in versions),
                    "new_events_to_reconcile": sum(r["source_ref"] in (WRITE_B, NEW_FIX) for r in versions),
                    "writes_sealed": bool(db.execute("SELECT sealed FROM run").fetchone()[0])}


def run_demo():
    lab = Rehearsal()
    try:
        decisions, _, _ = lab.inputs()
        pending = Counter(d for _, d in decisions if isinstance(d, str))
        require(lab.migrate() == "imported", "first run failed")
        with closing(connect(lab.stage)) as db:
            mapped = db.execute("SELECT count(*) FROM item").fetchone()[0]
            unbound = db.execute("SELECT count(*) FROM pending").fetchone()[0]
            opened = db.execute("SELECT count(*) FROM head WHERE status IN ('active','paused')").fetchone()[0]
        require((len(decisions), mapped, unbound, opened) == (12, 4, 8, 2), "wrong classification")
        a, b = lab.review(), lab.review()
        require(a == b and b.revision == 2, "missing prior correction")
        first = lab.patch(b, {"progress": "B 已复核"}, status="paused")
        late = lab.patch(a, {"blocker": None})
        current = lab.review()
        corrected = lab.patch(current, {"deadline": "2030-04-14"}, source_ref=NEW_FIX)
        last = lab.review()
        expected = {"progress": "B 已复核", "blocker": "等回执", "next_step": "按人工意见复核",
                    "deadline": "2030-04-14"}
        require((first, late, corrected) == ("updated", "conflict", "updated"), "write ordering failed")
        require(json.loads(last.fields) == expected and last.status == "paused", "fields lost")
        require(lab.migrate() == "unchanged" and lab.review() == last, "reimport lost changes")
        rollback = lab.rollback()
        require(rollback == {"source_unchanged": True, "restored_bundle_matches": True,
                             "versions_rescued": 4, "manual_corrections_rescued": 2,
                             "new_events_to_reconcile": 2, "writes_sealed": True}, "rollback failed")
        require(lab.review() is None and lab.patch(last, {"blocker": None}) == "not_found", "still open")
        return {"ok": True, "synthetic_only": True, "legacy": len(decisions), "mapped": mapped,
                "open": opened, "history_only": mapped - opened, "pending": unbound,
                "pending_reasons": dict(pending), "first": first, "late": late,
                "unsubmitted_fields_preserved": True, "rerun": "unchanged", "rollback": rollback}
    finally:
        lab.tmp.cleanup()


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(pack(run_demo()))
