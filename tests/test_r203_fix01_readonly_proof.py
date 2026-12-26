"""F11 synthetic end-to-end real thinker isolation test."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from r203_fix01_readonly_proof import prove


def test_f11_sqlite_snapshot_and_os_mount_isolation():
    bwrap = shutil.which("bwrap")
    if sys.platform != "linux" or not bwrap:
        pytest.skip("F11 mount proof needs Linux and bubblewrap; standalone proof fails closed")
    # Probe only platform capability. If the real fixture fails after this,
    # don't downgrade its failure to a skip.
    check = subprocess.run(
        [bwrap, "--unshare-pid", "--unshare-ipc", "--ro-bind", "/usr", "/usr",
         "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64", "--", "/usr/bin/true"],
        capture_output=True, timeout=10,
    )
    if check.returncode:
        pytest.skip("F11 mount namespace unavailable; standalone proof must pass on acceptance host")
    with TemporaryDirectory(prefix="r203-fix01-readonly-") as folder:
        report = prove(Path(folder))
    assert report["status"] == "completed"
    assert report["snapshot_before"] == report["snapshot_after"]
    assert report["archive_completed_rows"] == 1
    assert report["live_source_advanced_after_snapshot"] is True
    assert report["paid_api_calls"] == 0
    assert {x["probe"]: x.get("error", x.get("errno")) for x in report["negative_probes"]} == {
        "sqlite-mode-ro-update-query-only-off": "SQLITE_READONLY",
        "os-open-write": "EROFS",
        "live-source": "SQLITE_CANTOPEN",
        "other-db": "SQLITE_CANTOPEN",
    }
    actual = [x for x in report["database_opens"] if x["phase"] == "thinker"]
    assert {x["target"] for x in actual} == {"/data/cyrene_memory.db", "/data/thinker.db"}
    assert all(x["mode"] == "ro" and x["query_only_enabled"]
               for x in actual if x["target"] == "/data/cyrene_memory.db")
    assert [x for x in report["sql_write_attempts"] if x["target"] == "/data/cyrene_memory.db"] == [
        {"target": "/data/cyrene_memory.db", "operation": "SQLITE_UPDATE",
         "phase": "explicit-negative-probes", "database": "main"}
    ]
