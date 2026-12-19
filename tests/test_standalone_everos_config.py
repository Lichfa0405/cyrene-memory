"""Load EverOS adapter through the real standalone LocalChat entry."""

import asyncio
import importlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import standalone  # noqa: E402

standalone_app = importlib.import_module(standalone.__package__ + ".standalone_app")


class FakeUploadClient:
    def __init__(self):
        self.calls = []

    def request(self, method, path, payload=None, multipart=None):
        self.calls.append((method, path))
        if method == "POST" and path == "/api/v2/knowledge/documents":
            return 201, {"data": {"doc_id": "d_standalone"}}
        return 404, {}


def test_standalone_loads_custom_everos_paths(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_db = tmp_path / "custom" / "chosen.db"
    custom_map = tmp_path / "custom" / "chosen_map.json"
    custom_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(custom_db)
    conn.execute(
        "create table tasks ("
        "id integer primary key, user_id text, title text, status text, "
        "summary text, updated_at real)"
    )
    conn.execute(
        "insert into tasks(id,user_id,title,status,summary,updated_at) "
        "values (1,'synthetic-actor','合成任务','active','来自指定数据库的记录',0)"
    )
    conn.commit()
    conn.close()

    settings = {
        "owner_user_id": "synthetic-actor",
        "subject_id": "synthetic-subject",
        "memory": {
            "livingmemory_compat": {"enabled": False},
            "memory_injection": {"enabled": False},
            "embedding": {"enabled": False},
            "reflection": {"enabled": False},
        },
        "everos_adapter": {
            "enabled": True,
            "writes_enabled": True,
            "base_url": "http://unused",
            "task_id": 1,
            "cyrene_db": str(custom_db),
            "source_map_path": str(custom_map),
            "query_timeout_seconds": 0.5,
        },
    }
    chat = standalone_app.LocalChat(data_dir, settings)
    try:
        adapter = chat.everos_adapter
        assert adapter is not None
        assert adapter.config.cyrene_db == str(custom_db)
        assert adapter.config.source_map_path == str(custom_map)
        assert adapter.config.cyrene_db != str(data_dir / "cyrene_memory.db")

        # The adapter reads the explicitly configured database.
        context, refs, meta = adapter._task_context()
        assert "合成任务" in context
        assert "来自指定数据库的记录" in context
        assert refs == ["cyrene://tasks/1"]

        # The mapping lands in the explicitly configured map file.
        adapter.client = FakeUploadClient()
        doc = tmp_path / "00_要求.txt"
        doc.write_text("合成要求", encoding="utf-8")
        result = adapter.ensure_document(
            "course_requirement", "req-1", doc, "00_要求", "course_requirement"
        )
        assert result["action"] == "uploaded"
        assert custom_map.is_file()
        saved = json.loads(custom_map.read_text(encoding="utf-8"))
        assert saved["docs"]["course_requirement:course-req:req-1"]["everos_id"] == "d_standalone"
        assert not (data_dir / "everos_source_map.json").exists()
    finally:
        try:
            asyncio.run(chat.plugin.terminate())
        except Exception:
            pass
