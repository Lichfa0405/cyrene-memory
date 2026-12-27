"""Local bridge receipts. This module records an already completed tool hook only."""

import hashlib
import json
import os
import re
import time
from contextlib import closing
from uuid import uuid4


def _write_output(directory, text):
    # No user-controlled path components. Never overwrite another invocation.
    path = os.path.join(directory, f"{uuid4().hex}.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(path)
        raise
    return path


def record(plugin, event, receipt_id, name, arguments, output):
    """Called in a worker thread after bridge authentication. One event per ID."""
    if not re.fullmatch(r"[0-9a-f]{32}", receipt_id) or not name.strip():
        raise ValueError("invalid tool receipt")
    if not plugin.inject_enabled or not plugin._is_private_chat(event) or plugin._is_cron_event(event):
        raise PermissionError("tool recording disabled")
    owner = event.get_sender_id()
    session = event.unified_msg_origin
    binding = [owner, event.get_platform_id(), event.get_session_id(), name, arguments, output]
    digest = hashlib.sha256(json.dumps(binding, ensure_ascii=False).encode()).hexdigest()
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", name)[:40] or "tool"
    head = output.strip().replace("\n", " ")[:80]
    args = json.dumps(arguments, ensure_ascii=False)[:300] if arguments else ""
    summary = f"[工具] {safe_name} 参数={args} 输出={len(output)}字 首行={head}"
    summary_hash = hashlib.sha256(summary.encode()).hexdigest()
    with closing(plugin.storage._conn()) as db, db:
        db.execute("PRAGMA busy_timeout=500")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS tool_bridge_receipts(
            receipt_id TEXT PRIMARY KEY, payload_hash TEXT NOT NULL,
            event_id INTEGER NOT NULL UNIQUE)""")
        prior = db.execute("""SELECT payload_hash,event_id FROM tool_bridge_receipts
                             WHERE receipt_id=?""", (receipt_id,)).fetchone()
        if prior:
            if prior[0] != digest:
                raise ValueError("tool receipt conflict")
            event_id = prior[1]
            if not db.execute("""SELECT 1 FROM event_stream WHERE id=? AND user_id=?
                AND session=? AND role='tool' AND kind='tool' AND content=? AND sha256=?""",
                              (event_id, owner, session, summary, summary_hash)).fetchone():
                raise ValueError("tool receipt event missing")
        else:
            ref = _write_output(plugin._tool_evidence_dir(), output) if output else ""
            try:
                event_id = db.execute("""INSERT INTO event_stream
                    (session,user_id,kind,role,content,sha256,ref,source,created_at)
                    VALUES (?,?,'tool','tool',?,?,?,'live',?)""",
                    (session, owner, summary, summary_hash, ref, time.time())).lastrowid
                db.execute("INSERT INTO tool_bridge_receipts VALUES(?,?,?)",
                           (receipt_id, digest, event_id))
            except Exception:
                if ref:
                    os.unlink(ref)
                raise
    return {"ok": True, "receipt_id": receipt_id, "event_id": event_id,
            "duplicate": prior is not None}
