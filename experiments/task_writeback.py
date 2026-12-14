"""临时 SQLite 实验：精确选任务，看过哪个版本就只允许按那个版本写回。"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from storage import CyreneStorage

from .task_lookup import find_open_task


@dataclass(frozen=True, slots=True)
class ReviewedTask:
    """宿主保留的快照，不从模型或客户端提交的字段重建，也不充当授权凭据。"""

    task_id: int
    title: str = field(repr=False)
    status: str
    summary: str | None = field(repr=False)
    revision: str = field(repr=False)
    _owner_id: str = field(repr=False)
    _board: Path = field(repr=False)


def review_task(
    storage: CyreneStorage,
    *,
    owner_id: str,
    task_id: int | None = None,
    title: str | None = None,
) -> ReviewedTask | None:
    """owner_id 必须是宿主已核准的看板键。按编号或完整标题二选一。"""
    board = Path(storage.db_path).resolve()
    with closing(sqlite3.connect(f"{board.as_uri()}?mode=ro", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        # sqlite3 默认不会为两个 SELECT 自动打开同一个读事务。
        conn.execute("BEGIN")
        ref = find_open_task(conn, owner_id=owner_id, task_id=task_id, title=title)
        if ref is None:
            return None
        # #3 的公开 get_task_snapshot 会另开连接，不能用于这个读事务。
        row = storage._task_snapshot(conn, owner_id, ref.task_id)
        if row is None or (row["title"], row["status"]) != (ref.title, ref.status):
            return None
        return ReviewedTask(
            task_id=row["id"],
            title=row["title"],
            status=row["status"],
            summary=row["summary"],
            revision=row["revision"],
            _owner_id=owner_id,
            _board=board,
        )


def write_reviewed_task(
    storage: CyreneStorage,
    reviewed: ReviewedTask,
    *,
    owner_id: str,
    summary: str | None = None,
    status: str | None = None,
) -> dict:
    """再次传入可信身份；只按原编号和修订号提交一次，不重选、不刷新版本。"""
    if not isinstance(reviewed, ReviewedTask):
        return {"status": "invalid"}
    if reviewed._owner_id != owner_id or reviewed._board != Path(storage.db_path).resolve():
        return {"status": "not_found"}
    return storage.update_task_if_current(
        owner_id, reviewed.task_id, reviewed.revision, summary=summary, status=status
    )


def _demo() -> None:
    owner = "fixture-a/7"
    with TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "demo.db")
        db = CyreneStorage(path)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks(id, user_id, title, status, summary) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, owner, "复核", "active", "待复核"),
                    (2, owner, "同名", "active", "甲"),
                    (3, owner, "同名", "paused", "乙"),
                    (4, owner, "已关闭", "done", "完成"),
                ],
            )
        a = review_task(db, owner_id=owner, title="复核")
        b = review_task(db, owner_id=owner, task_id=1)
        if a is None or a != b:
            raise SystemExit("A/B 未取得相同快照")
        first = write_reviewed_task(db, b, owner_id=owner, summary="B 已复核")
        late = write_reviewed_task(db, a, owner_id=owner, summary="A 待复核")
        latest = review_task(CyreneStorage(path), owner_id=owner, task_id=1)
        if (
            first["status"] != "updated"
            or late != {"status": "conflict"}
            or latest is None
            or latest.summary != "B 已复核"
            or latest.revision != first["task"]["revision"]
        ):
            raise SystemExit("版本冲突检查失败")
        print(f"B 先写：{first['status']}；A 迟到：{late['status']}；重新打开：{latest.summary}")

        exact = review_task(db, owner_id=owner, task_id=3)
        if exact is None or exact.summary != "乙":
            raise SystemExit("指定编号选错同名任务")
        foreign = write_reviewed_task(db, exact, owner_id="fixture-b/7", summary="越权")
        if (
            review_task(db, owner_id=owner, title="同名") is not None
            or foreign != {"status": "not_found"}
            or review_task(db, owner_id=owner, task_id=4) is not None
        ):
            raise SystemExit("选择或隔离检查失败")
        print(f"重名：拒绝；指定 #{exact.task_id}：{exact.summary}；跨账号、已关闭：拒绝")


if __name__ == "__main__":
    _demo()
