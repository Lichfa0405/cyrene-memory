"""写回保字段：整体覆盖不得抹掉未提交的段落。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from storage import CyreneStorage, merge_summary  # noqa: E402

USER = "demo-user"
OLD = (
    "作业要求：听力两套 + 写作一篇（约 150 词），截止下周三 22:00；"
    "资料：/tmp/cyrene-workspace/jobs/course/requirements.md；当前进度：听力第一套未做；"
    "下一步：听力第一套 15 分钟"
)


def test_merge_keeps_untouched_sections():
    # Qwen 那次的输入：只给进度 + 下一步
    new = "听力第一套已做完，错题集中在数字和日期；下一步：写作初稿"
    merged = merge_summary(OLD, new)
    assert "听力两套" in merged, merged
    assert "/tmp/cyrene-workspace/jobs/course/requirements.md" in merged, merged
    assert "写作初稿" in merged and "数字和日期" in merged, merged


def test_merge_overrides_submitted_section():
    merged = merge_summary(OLD, "当前进度：听力第一套已完成")
    assert "当前进度：听力第一套已完成" in merged
    assert "听力两套 + 写作一篇" in merged
    assert "下一步：听力第一套 15 分钟" in merged


def test_merge_empty_inputs():
    assert merge_summary("", "进度：新") == "进度：新"
    assert merge_summary(OLD, "") == OLD


def test_storage_write_back_keeps_requirements_and_path():
    tmp = tempfile.mkdtemp(prefix="merge-")
    st = CyreneStorage(os.path.join(tmp, "m.db"))
    st.upsert_task(USER, "英语作业", "active", OLD)
    st.upsert_task(USER, "英语作业", "active", "当前进度：听力第一套已做完")
    summary = [t for t in st.get_all_tasks(USER) if t["title"] == "英语作业"][0]["summary"]
    assert "听力两套 + 写作一篇" in summary, summary
    assert "资料：/tmp/cyrene-workspace/jobs/course/requirements.md" in summary, summary
    assert "听力第一套已做完" in summary, summary


def test_has_sections_detects_labels():
    from storage import has_sections
    assert has_sections(OLD)
    assert not has_sections("听力第一套做完了")


def test_unlabeled_write_is_rejected_and_record_intact(monkeypatch):
    """模型只发「听力第一套做完了」：写回被拒，原记录一字不动。"""
    from storage import has_sections as _hs
    tmp = tempfile.mkdtemp(prefix="reject-")
    st = CyreneStorage(os.path.join(tmp, "m.db"))
    st.upsert_task(USER, "英语作业", "active", OLD)

    existing = st.get_task_summary(USER, "英语作业")
    assert _hs(existing)
    # 模拟工具层守卫：无标签且已有分段 → 不写库
    incoming = "听力第一套做完了"
    if _hs(existing) and not _hs(incoming):
        pass
    else:
        st.upsert_task(USER, "英语作业", "active", incoming)

    after = st.get_task_summary(USER, "英语作业")
    assert after == OLD
    assert "听力两套" in after and "资料：" in after and "下一步：" in after


def test_write_back_updates_equivalent_section_labels(tmp_path):
    storage = CyreneStorage(str(tmp_path / "handoff.db"))
    title = "英语听力复习"
    storage.upsert_task(
        "fixture-owner", title, "active",
        "要求：做两套；资料：旧资料.md；进度：第一套未做；下一步：核对错题",
    )

    storage.upsert_task(
        "fixture-owner", title, "active",
        "当前进度：第一套已完成",
    )
    assert storage.get_task_summary("fixture-owner", title) == (
        "要求：做两套；资料：旧资料.md；进度：第一套已完成；下一步：核对错题"
    )

    storage.upsert_task(
        "fixture-owner", title, "active",
        "作业要求：整理两套错题；资料位置：新资料.md",
    )
    assert storage.get_task_summary("fixture-owner", title) == (
        "要求：整理两套错题；资料：新资料.md；进度：第一套已完成；下一步：核对错题"
    )
