"""Run the synthetic flow; all temporary data is deleted after the demo."""
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from prototype import Local, Remote


def count(path, table):
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def main():
    with TemporaryDirectory(prefix="r2302-synthetic-") as name:
        d = Path(name)
        clock = lambda: 100.0
        remote = Remote(d / "remote.db", clock)
        local = Local(d / "local.db", clock)
        remote.grant("qq-fixture", "synthetic-actor", "synthetic-owner", "synthetic-project")
        remote.put_fact("synthetic-owner", "synthetic-project", "color", "blue", offline_safe=True)
        local.sync(remote, "qq-fixture", "synthetic-actor")
        local.disconnect()
        before = local.recall("qq-fixture", "synthetic-actor")
        key = local.stage("qq-fixture", "synthetic-actor", "new synthetic event", offline_safe=True)
        remote.put_fact("synthetic-owner", "synthetic-project", "color", "green", offline_safe=True)
        local.connect()
        try:
            local.reconcile_one(remote, key, lose_ack=True)
        except ConnectionError:
            pass
        local = Local(local.path, clock)
        receipt = local.reconcile_one(remote, key)
        local.sync(remote, "qq-fixture", "synthetic-actor")
        local.disconnect()
        after = local.recall("qq-fixture", "synthetic-actor")
        print(json.dumps(dict(before_snapshot=before, after_snapshot=after,
                              duplicate_after_ack_loss=receipt["duplicate"],
                              same_event_id=receipt["id"] == key,
                              remote_events=count(remote.path, "events"),
                              remote_receipts=count(remote.path, "receipts"),
                              formal_fixture_facts=count(remote.path, "facts"),
                              tool_execution_count=0), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
