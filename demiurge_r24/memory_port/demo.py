"""Run the same consumer against a fake and a temporary SQLite fixture.

From components/demiurge: python -m memory_port.demo
No production path, model or environment configuration is accepted.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .contracts import MemoryPort
from .sqlite_port import SqliteMemoryPort
from .synthetic_port import FixtureRecord, SyntheticMemoryPort


def consume(port: MemoryPort) -> dict:
    """A tiny source-agnostic consumer; no path, owner or SQL argument."""
    first = port.query({"sources": ["l2"]}, limit=1, max_chars=500)
    refs = [row["ref"] for row in first]
    availability = port.link_availability(refs, max_items=2, max_chars=500, exclude_refs=refs)
    later = []
    for ref, available in availability.items():
        if available:
            later.extend(port.query({"from_ref": ref}, limit=2, max_chars=500, exclude_refs=refs))
    return {"first": first, "availability": availability, "later": later}


def main() -> None:
    owner = "fixture-owner"
    scope = {
        "sources": ["event", "l2"],
        "since": 0,
        "until": 30,
        "projects": {"fixture-project": ["event:1", "l2:2"]},
        "links": {"l2:2": ["event:1"]},
    }
    fixtures = (
        FixtureRecord(owner, "event:1", 10.0, "user: choice blue", ("user", "choice blue")),
        FixtureRecord(owner, "l2:2", 20.0, "A decision summary"),
    )
    fake = SyntheticMemoryPort(owner, scope, fixtures)
    fake_result = consume(fake)
    with tempfile.TemporaryDirectory(prefix="memory-port-demo-") as directory:
        path = Path(directory) / "synthetic.sqlite"
        with closing(sqlite3.connect(path)) as conn:
            # These are fixture definitions and inserts, not a retrieval query
            # or production database schema change.
            conn.executescript("""
                CREATE TABLE event_stream(id INTEGER,user_id TEXT,role TEXT,
                                          content TEXT,created_at REAL);
                CREATE TABLE l2_events(id INTEGER,user_id TEXT,event_time REAL,
                                       created_at REAL,content TEXT);
            """)
            conn.execute(
                "INSERT INTO event_stream VALUES (1, ?, 'user', 'choice blue', 10.0)", (owner,),
            )
            conn.execute(
                "INSERT INTO l2_events VALUES (2, ?, 20.0, 21.0, 'A decision summary')", (owner,),
            )
            conn.commit()
        before = path.read_bytes()
        actual = consume(SqliteMemoryPort(path, owner, scope))
        unchanged = path.read_bytes() == before
    if actual != fake_result or not unchanged or len(actual["later"]) != 1:
        raise SystemExit("MemoryPort demonstration failed")
    print(json.dumps({
        "parity": True,
        "database_unchanged": unchanged,
        "initial_refs": [row["ref"] for row in actual["first"]],
        "availability": actual["availability"],
        "followback_refs": [row["ref"] for row in actual["later"]],
    }, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
