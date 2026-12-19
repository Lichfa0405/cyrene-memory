"""项目交接的相对路径消歧（现场复验 Q5/Q11 的回归用例）。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recall import recall_tasks  # noqa: E402
from storage import CyreneStorage  # noqa: E402

USER = "u1"
BASE = "/tmp/cyrene-workspace/jobs"


@pytest.fixture()
def storage(tmp_path):
    st = CyreneStorage(str(tmp_path / "m.db"))
    st.upsert_task(USER, "C 语言复习", "active", f"下一步：字符串库函数；资料：{BASE}/CPP备考/复习日志.md")
    st.upsert_task(USER, "C++ 复习", "active", f"下一步：模板特化；资料：{BASE}/C++备考/复习日志.md")
    st.upsert_task(USER, "英语复习", "active", f"下一步：作文模板；资料：{BASE}/英语/复习日志.md")
    st.upsert_task(USER, "物理复习", "active", f"下一步：实验报告；资料：{BASE}/英语/复习日志.md.bak")
    return st


def titles(hits):
    return [t["title"] for t in hits]


def test_relative_directory_prefix_picks_right_project(storage):
    assert titles(recall_tasks(storage, USER, "CPP备考/复习日志.md 在哪")) == ["C 语言复习"]
    assert titles(recall_tasks(storage, USER, "C++备考/复习日志.md 在哪")) == ["C++ 复习"]


def test_absolute_path_still_wins(storage):
    assert titles(recall_tasks(storage, USER, f"{BASE}/英语/复习日志.md 在哪")) == ["英语复习"]


def test_bare_basename_returns_candidates_not_wrong_single(storage):
    got = titles(recall_tasks(storage, USER, "复习日志.md 在哪"))
    assert "C 语言复习" in got and "C++ 复习" in got
    assert "物理复习" not in got  # .bak 不是 .md 的同一份


def test_bak_file_does_not_hit_md_record(storage):
    assert recall_tasks(storage, USER, "复习日志.md 在哪") != []
    assert titles(recall_tasks(storage, USER, "别的目录/复习日志.md.bak 在哪")) == []


def test_unknown_project_is_empty(storage):
    assert recall_tasks(storage, USER, "化学复习下一步") == []
    assert titles(recall_tasks(storage, USER, "化学/复习日志.md 在哪")) == []


def test_exact_path_beats_archived_suffix(tmp_path):
    """完整路径相等优先于后缀匹配：归档里的同名文件不得抢走当前项目。"""
    st = CyreneStorage(str(tmp_path / "m2.db"))
    cur = f"{BASE}/CPP备考/复习日志.md"
    old = f"{BASE}/archive/CPP备考/复习日志.md"
    st.upsert_task(USER, "C 语言复习", "active", f"下一步：字符串库函数；资料：{cur}")
    st.upsert_task(USER, "C 语言复习（归档）", "done", f"旧交接：选择题；资料：{old}")

    assert titles(recall_tasks(st, USER, f"{cur} 在哪")) == ["C 语言复习"]

    both = titles(recall_tasks(st, USER, "CPP备考/复习日志.md 在哪"))
    assert set(both) == {"C 语言复习", "C 语言复习（归档）"}
