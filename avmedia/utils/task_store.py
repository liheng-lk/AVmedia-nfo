"""Durable task history for the AVmedia web workflow.

Only sanitized task summaries are persisted. Credentials, signed URLs and raw
provider payloads must never be written to the task history database.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any


_SECRET_KEYS = re.compile(r"(token|password|secret|api.?key|authorization|cookie|url|uri)", re.I)
_URL_VALUE = re.compile(r"https?://[^\s\"']+", re.I)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _sanitize(item)
            for key, item in value.items()
            if not _SECRET_KEYS.search(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _URL_VALUE.sub("[URL 已隐藏]", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)


class TaskRunStore:
    """SQLite-backed task lifecycle and result index."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()
        self.mark_interrupted()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_runs (
                    task_id TEXT PRIMARY KEY,
                    task_name TEXT NOT NULL,
                    workspace TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT DEFAULT '',
                    result_json TEXT DEFAULT '{}',
                    error TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_runs_started "
                "ON task_runs(started_at DESC)"
            )

    def mark_interrupted(self) -> int:
        """Mark tasks left running by a previous process as interrupted."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE task_runs SET status='interrupted', finished_at=?
                WHERE status='running'
                """,
                (_now(),),
            )
            return int(cursor.rowcount)

    def create(self, task_id: str, task_name: str, workspace: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO task_runs
                    (task_id, task_name, workspace, status, started_at)
                VALUES (?, ?, ?, 'running', ?)
                """,
                (str(task_id), str(task_name), str(workspace), _now()),
            )

    def finish(
        self,
        task_id: str,
        status: str,
        *,
        result: Any = None,
        error: str = "",
    ) -> None:
        safe_result = json.dumps(_sanitize(result or {}), ensure_ascii=False, separators=(",", ":"))
        safe_error = str(_sanitize(error))[:2000]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE task_runs
                SET status=?, finished_at=?, result_json=?, error=?
                WHERE task_id=?
                """,
                (str(status), _now(), safe_result, safe_error, str(task_id)),
            )

    @staticmethod
    def _row(row: sqlite3.Row, *, include_result: bool = False) -> dict[str, Any]:
        item = {
            "task_id": row["task_id"],
            "task": row["task_name"],
            "workspace": row["workspace"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error": row["error"],
        }
        if include_result:
            try:
                item["result"] = json.loads(row["result_json"] or "{}")
            except (TypeError, ValueError):
                item["result"] = {}
        return item

    def list(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task_id, task_name, workspace, status, started_at,
                       finished_at, error, result_json
                FROM task_runs ORDER BY started_at DESC LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            return [self._row(row) for row in rows]

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_runs WHERE task_id=?", (str(task_id),)
            ).fetchone()
            return self._row(row, include_result=True) if row else None
