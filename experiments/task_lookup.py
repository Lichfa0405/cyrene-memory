"""Read-only exact lookup for an already authorized owner of a task board."""

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class TaskReference:
    task_id: int
    title: str
    status: str


_BY_ID = """
    SELECT id, title, status FROM tasks
    WHERE user_id COLLATE BINARY = ?
      AND status COLLATE BINARY IN ('active', 'paused')
      AND id = ?
    LIMIT 2
"""
_BY_TITLE = """
    SELECT id, title, status FROM tasks
    WHERE user_id COLLATE BINARY = ?
      AND status COLLATE BINARY IN ('active', 'paused')
      AND title COLLATE BINARY = ?
    LIMIT 2
"""


def _is_selector_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def find_open_task(
    connection: sqlite3.Connection,
    *,
    owner_id: str,
    task_id: int | None = None,
    title: str | None = None,
) -> TaskReference | None:
    """Select a unique open task by exactly one explicit selector.

    The caller supplies an authorized, namespace-appropriate owner, never a
    chat-supplied identity. Returning a reference does not authorize a write.
    Invalid, unavailable, and ambiguous selections all return None.
    Database errors propagate so a failure is not mistaken for an empty board.
    """
    if not _is_selector_text(owner_id) or (task_id is None) == (title is None):
        return None
    if task_id is not None:
        if type(task_id) is not int or not 1 <= task_id <= (2**63 - 1):
            return None
        rows = connection.execute(_BY_ID, (owner_id, task_id)).fetchall()
    else:
        if not _is_selector_text(title):
            return None
        rows = connection.execute(_BY_TITLE, (owner_id, title)).fetchall()
    if len(rows) != 1:
        return None
    row_id, row_title, status = rows[0]
    if row_id < 1 or not _is_selector_text(row_title):
        return None
    return TaskReference(row_id, row_title, status)
