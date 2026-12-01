"""Durable, sanitized task lifecycle and bounded event history."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Iterator

_SECRET_KEYS = re.compile(
    r"(token|password|secret|api.?key|authorization|cookie|signed.?url|download.?url|play.?url|uri)",
    re.I,
)
_URL_VALUE = re.compile(r"https?://[^\s\"'<>]+", re.I)
_BEARER_VALUE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|api_key|signature|sign|auth)=)[^&#\s]+"
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _sanitize(value: Any, *, depth: int = 0) -> Any:
    """Redact sensitive keys and credentials before anything reaches SQLite."""
    if depth > 12:
        return "[嵌套过深]"
    if isinstance(value, dict):
        return {
            str(key): _sanitize(item, depth=depth + 1)
            for key, item in value.items()
            if not _SECRET_KEYS.search(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth=depth + 1) for item in value[:5000]]
    if isinstance(value, str):
        text = _BEARER_VALUE.sub("Bearer [已隐藏]", value)
        text = _QUERY_SECRET.sub(r"\1[已隐藏]", text)
        return _URL_VALUE.sub("[URL 已隐藏]", text)[:4000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:1000]


class TaskRunStore:
    """SQLite-backed task history with bounded, sanitized progress events."""

    TERMINAL = {"succeeded", "failed", "awaiting_confirmation", "interrupted", "cancelled"}

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._initialize()
        self.mark_interrupted()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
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
            conn.execute("PRAGMA synchronous=FULL")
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY(task_id) REFERENCES task_runs(task_id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_events_task "
                "ON task_events(task_id, event_id)"
            )

    def mark_interrupted(self) -> int:
        """Mark unfinished records as interrupted when this service starts."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE task_runs SET status='interrupted', finished_at=?,
                    error=CASE WHEN error='' THEN '服务重启时任务仍处于运行状态' ELSE error END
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
                (str(task_id), str(task_name)[:200], str(workspace)[:80], _now()),
            )

    def append_event(self, task_id: str, event_type: str, payload: Any = None) -> None:
        safe_payload = json.dumps(
            _sanitize(payload or {}), ensure_ascii=False, separators=(",", ":")
        )
        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM task_runs WHERE task_id=?", (str(task_id),)
            ).fetchone()
            if not exists:
                return
            conn.execute(
                """
                INSERT INTO task_events(task_id, created_at, event_type, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (str(task_id), _now(), str(event_type)[:80], safe_payload),
            )
            # Keep the newest 2,000 events per task; old events cannot grow forever.
            conn.execute(
                """
                DELETE FROM task_events
                WHERE task_id=? AND event_id NOT IN (
                    SELECT event_id FROM task_events
                    WHERE task_id=? ORDER BY event_id DESC LIMIT 2000
                )
                """,
                (str(task_id), str(task_id)),
            )

    def finish(
        self,
        task_id: str,
        status: str,
        *,
        result: Any = None,
        error: str = "",
    ) -> None:
        if status not in self.TERMINAL:
            raise ValueError(f"不支持的任务终态: {status}")
        safe_result = json.dumps(
            _sanitize(result if result is not None else {}),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        safe_error = str(_sanitize(error))[:2000]
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE task_runs
                SET status=?, finished_at=?, result_json=?, error=?
                WHERE task_id=? AND status='running'
                """,
                (status, _now(), safe_result, safe_error, str(task_id)),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"任务不存在或已结束，拒绝重复完成: {task_id}")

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
            if row is None:
                return None
            item = self._row(row, include_result=True)
            events = conn.execute(
                """
                SELECT event_id, created_at, event_type, payload_json
                FROM task_events WHERE task_id=? ORDER BY event_id DESC LIMIT 2000
                """,
                (str(task_id),),
            ).fetchall()
            item["events"] = []
            for event in reversed(events):
                try:
                    payload = json.loads(event["payload_json"])
                except (TypeError, ValueError):
                    payload = {}
                item["events"].append({
                    "id": event["event_id"],
                    "time": event["created_at"],
                    "type": event["event_type"],
                    "data": payload,
                })
            return item
