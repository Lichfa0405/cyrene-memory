"""Optional, offline proof for the pinned public Memory #8 source files only.

Copies an allowlist of verified Python files, not the checkout or any databases.
The old async tool body is isolated from its decorator and host. A fake event is
not proof of an AstrBot permission check or of a deployed version.
"""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

PIN = "de2465b0d78bae9a95e93cebc5087e4477e62937"
FILES = {
    "main.py": "1e78e09976944f9592a2a1b2af05c4325ca6bac636e58741b4fab2460b1b33c7",
    "storage.py": "1b66d145ca570f4fc0e2c8adf1e6ee460422228636b3934bfad88750e503d72b",
    "experiments/task_lookup.py": "8328e6854cb4de95ded88b9e6ac6d660e8aed7a9b8fca29ca647f0fc73452bd0",
    "experiments/task_writeback.py": "faf48574dc9fca69ea070a284c9efce9ab169792aefff6e27e9567bb68a2b52c",
    "experiments/handoff_segments.py": "3fdb54ef0764215c0ad6780b6169b544ad8c3daf6e28a749973dac29319599da",
    "experiments/task_state_bridge.py": "12ec81e33f5bd249a50076840ef23b390b9c77c0c8eda424c6e743a7d6015a6c",
    "tests/test_task_state_bridge.py": "95739aa5ac8bb65a69a373d25a9cf374a193a4732a16caffc7a39661461476d1",
    "tests/test_task_writeback.py": "1684c8c2887e3787f98de21ebd0b4a957dfdecfb5bc41c1f054a880a12603afc",
    "tests/test_task_revisions.py": "25196ab36d6132eb8a2cb619758f3fd5624b14c9e4d8e11adbe5fa9121eaabb0",
}

SCENARIO = r'''
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from experiments.task_state_bridge import (
    TrustedActor, patch_task_state, review_task_state, reviewed_sections
)
from legacy_entry import cyrene_update_task
from storage import CyreneStorage


async def run():
    actor = TrustedActor("fixture-ui", "7")
    board = str(Path("synthetic.db").resolve())
    db = CyreneStorage(board)
    host = SimpleNamespace(storage=db)

    async def old(sender, text, title="task"):
        event = SimpleNamespace(get_sender_id=lambda: sender)
        return [m async for m in cyrene_update_task(host, event, title, text)]

    with closing(sqlite3.connect(board)) as c, c:
        c.executemany("INSERT INTO tasks(id,user_id,title,status,summary) VALUES(?,?,?,?,?)", [
            (1, actor.owner_id, "task", "active", "original  \r\n"),
            (2, actor.account, "old", "archived", "closed"),
        ])
    a = review_task_state(db, actor=actor, task_id=1)
    b = review_task_state(db, actor=actor, task_id=1)
    first = patch_task_state(db, b, actor=actor, changes={"进度": "B", "阻塞": "hold", "后续": "check"})
    again = CyreneStorage(board)
    late = patch_task_state(again, a, actor=actor, changes={"卡点": None})
    reviewed = review_task_state(again, actor=actor, task_id=1)
    scoped = reviewed_sections(reviewed) == {"进展": "B", "阻塞": "hold", "下一步": "check"}
    await old(actor.account, "split")
    raw = [r for r in db.get_all_tasks(actor.account) if r["title"] == "task"]
    unchanged = review_task_state(db, actor=actor, task_id=1) == reviewed
    await old(actor.account, "reopened", "old")
    revived = db.get_task_snapshot(actor.account, 2)
    # Synthetic key equality: not a claim that a platform returns a JSON sender.
    await old(actor.owner_id, "blind overwrite")
    overwritten = review_task_state(db, actor=actor, task_id=1)
    stale = patch_task_state(db, reviewed, actor=actor, changes={"进展": "late"})
    return {
        "b_updated_a_conflict": first["status"] == "updated" and late["status"] == "conflict" and scoped,
        "raw_key_parallel_row": unchanged and len(raw) == 1 and raw[0]["summary"] == "split",
        "raw_key_archived_reopened": revived["status"] == "active" and revived["summary"] == "reopened",
        "equal_key_legacy_overwrite": overwritten.summary == "blind overwrite" and not reviewed_sections(overwritten),
        "older_guarded_write_rejected": stale["status"] == "conflict",
    }


print(json.dumps(asyncio.run(run())))
'''


def verify(source: Path) -> dict:
    with TemporaryDirectory(prefix="memory8-") as tmp:
        base = Path(tmp)
        for rel, digest in FILES.items():
            raw = (source / rel).read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"wrong bytes for {rel}; require public {PIN} with LF line endings")
            if rel == "main.py":
                # Never import or initialize the plugin. Keep only the pinned method body.
                node, = (n for n in ast.walk(ast.parse(raw)) if isinstance(n, ast.AsyncFunctionDef)
                         and n.name == "cyrene_update_task")
                node.decorator_list = []
                code = "from __future__ import annotations\nimport logging\nlogger = logging.getLogger('fixture')\n"
                (base / "legacy_entry.py").write_text(code + ast.unparse(node), encoding="utf-8")
            else:
                dst = base / rel
                dst.parent.mkdir(exist_ok=True)
                dst.write_bytes(raw)
        (base / "case.py").write_text(SCENARIO, encoding="utf-8")
        sentinel = base / "must-not-open.db"
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
        env.update(CYRENE_DB=str(sentinel), TMPDIR=tmp, TMP=tmp, TEMP=tmp,
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")

        def run(*args):
            proc = subprocess.run(
                [sys.executable, "-B", "-S", *args], cwd=base, env=env,
                text=True, encoding="utf-8", capture_output=True, timeout=60, check=False,
            )
            if proc.returncode:
                raise RuntimeError(f"isolated probe failed: {args}: {proc.stderr[-1600:]}")
            return proc

        tests = run("-m", "unittest", "discover", "-s", "tests", "-p", "test_task*.py")
        demo = json.loads(run("-m", "experiments.task_state_bridge").stdout)
        cases = json.loads(run("case.py").stdout)
        if not ("Ran 33 tests" in tests.stderr and tests.stderr.rstrip().endswith("OK")
                and demo["ok"] and demo["legacy_writers_guarded"] is False
                and demo["first"] == "updated" and demo["late"] == "conflict"
                and len(demo["checks"]) == 10 and all(demo["checks"].values())
                and len(cases) == 5 and all(cases.values()) and not sentinel.exists()):
            raise RuntimeError("unexpected Memory #8 behavior or isolation failure")
        return {"pin": PIN, "ok": True, "host_started": False, "verified_files": len(FILES),
                "upstream_task_tests": 33, "bridge_checks": len(demo["checks"]),
                "legacy_writers_guarded": False, "observations_reproduced": cases}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="read-only root of clean public #8 source")
    print(json.dumps(verify(parser.parse_args().source), sort_keys=True))
