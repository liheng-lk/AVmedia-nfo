"""Durable, sanitized task lifecycle and bounded event history."""
from __future__ import annotations

import json
import os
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


def sanitize_task_data(value: Any) -> Any:
    """Return a JSON-safe, secret-redacted copy suitable for UI and persistence."""
    return _sanitize(value)


def sanitize_task_text(value: Any) -> str:
    """Redact secrets from exception text before exposing it to the UI."""
    return str(_sanitize(str(value)))


class TaskAlreadyRunning(RuntimeError):
    """Raised when another worker already owns the global media-task slot."""


class TaskRunStore:
    """SQLite-backed task history with bounded, sanitized progress events."""

    TERMINAL = {"succeeded", "failed", "awaiting_confirmation", "interrupted", "cancelled"}
    MAX_TASK_HISTORY = 500
    MAX_EVENTS_PER_TASK = 2000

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
        conn.execute("PRAGMA foreign_keys=ON")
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
                    error TEXT DEFAULT '',
                    owner_pid INTEGER NOT NULL DEFAULT 0,
                    task_type TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_runs_started "
                "ON task_runs(started_at DESC)"
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_runs)").fetchall()}
            if "owner_pid" not in columns:
                conn.execute("ALTER TABLE task_runs ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0")
            if "task_type" not in columns:
                conn.execute("ALTER TABLE task_runs ADD COLUMN task_type TEXT NOT NULL DEFAULT ''")
            if "payload_json" not in columns:
                conn.execute("ALTER TABLE task_runs ADD COLUMN payload_json TEXT NOT NULL DEFAULT '{}'")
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_steps (
                    step_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    step_key TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT DEFAULT '',
                    finished_at TEXT DEFAULT '',
                    input_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    attempt INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(task_id, step_key),
                    FOREIGN KEY(task_id) REFERENCES task_runs(task_id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_steps_task "
                "ON task_steps(task_id, step_id)"
            )

    def mark_interrupted(self, *, force: bool = False) -> int:
        """Mark tasks from dead worker processes as interrupted.

        Live worker processes are left untouched, so a second ASGI worker
        cannot accidentally terminate another worker's active task record.
        """
        with self._lock, self._connect() as conn:
            if force:
                cursor = conn.execute(
                    """
                    UPDATE task_runs SET status='interrupted', finished_at=?,
                        error=CASE WHEN error='' THEN '服务重启时任务仍处于运行状态' ELSE error END
                    WHERE status='running'
                    """,
                    (_now(),),
                )
                conn.execute(
                    """
                    UPDATE task_steps SET status='interrupted', finished_at=?,
                        error=CASE WHEN error='' THEN '服务重启时步骤仍在运行' ELSE error END
                    WHERE status='running'
                    """,
                    (_now(),),
                )
                return int(cursor.rowcount)

            rows = conn.execute(
                "SELECT task_id, owner_pid FROM task_runs WHERE status='running'"
            ).fetchall()
            stale_ids = []
            for row in rows:
                pid = int(row["owner_pid"] or 0)
                alive = False
                if pid > 0:
                    try:
                        os.kill(pid, 0)
                        alive = True
                    except ProcessLookupError:
                        alive = False
                    except PermissionError:
                        alive = True
                    except OSError:
                        alive = False
                if not alive:
                    stale_ids.append(str(row["task_id"]))
            if not stale_ids:
                return 0
            placeholders = ",".join("?" for _ in stale_ids)
            cursor = conn.execute(
                f"""
                UPDATE task_runs SET status='interrupted', finished_at=?,
                    error=CASE WHEN error='' THEN '任务所属进程已退出' ELSE error END
                WHERE status='running' AND task_id IN ({placeholders})
                """,
                [_now(), *stale_ids],
            )
            conn.execute(
                f"""
                UPDATE task_steps SET status='interrupted', finished_at=?,
                    error=CASE WHEN error='' THEN '所属任务进程已退出' ELSE error END
                WHERE status='running' AND task_id IN ({placeholders})
                """,
                [_now(), *stale_ids],
            )
            return int(cursor.rowcount)

    def create(self, task_id: str, task_name: str, workspace: str = "", *, task_type: str = "", payload: Any = None) -> None:
        with self._lock, self._connect() as conn:
            # The DB lock serializes claims across multiple Uvicorn workers.
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT task_id, task_name FROM task_runs WHERE status='running' LIMIT 1"
            ).fetchone()
            if active:
                raise TaskAlreadyRunning(
                    f"已有任务正在运行: {active['task_name']} ({active['task_id']})"
                )
            conn.execute(
                """
                INSERT INTO task_runs
                    (task_id, task_name, workspace, status, started_at, owner_pid, task_type, payload_json)
                VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (str(task_id), str(task_name)[:200], str(workspace)[:80], _now(), os.getpid(), str(task_type)[:80], json.dumps(_sanitize(payload or {}), ensure_ascii=False)),
            )
            # Bound database growth while retaining the newest task records.
            conn.execute(
                """
                DELETE FROM task_events
                WHERE task_id IN (
                    SELECT task_id FROM task_runs
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (self.MAX_TASK_HISTORY,),
            )
            conn.execute(
                """
                DELETE FROM task_runs
                WHERE task_id IN (
                    SELECT task_id FROM task_runs
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (self.MAX_TASK_HISTORY,),
            )

    def copy_resumable_steps(self, source_task_id: str, target_task_id: str) -> int:
        """Copy checkpoints to a new run; never copy an in-flight external submission."""
        with self._lock, self._connect() as conn:
            source = conn.execute("SELECT status FROM task_runs WHERE task_id=?", (str(source_task_id),)).fetchone()
            target = conn.execute("SELECT status FROM task_runs WHERE task_id=?", (str(target_task_id),)).fetchone()
            if source is None or target is None:
                raise KeyError("原任务或新任务不存在")
            rows = conn.execute("SELECT * FROM task_steps WHERE task_id=? ORDER BY step_id", (str(source_task_id),)).fetchall()
            if any(row["status"] == "awaiting_confirmation" for row in rows):
                raise ValueError("存在尚未核验的外部任务，禁止恢复以免重复提交")
            if source["status"] not in {"failed", "interrupted"}:
                raise ValueError("只有失败或中断任务允许恢复")
            if target["status"] != "running":
                raise ValueError("恢复目标任务不在运行状态")
            copied = 0
            for row in rows:
                status = "interrupted" if row["status"] == "running" else row["status"]
                conn.execute(
                    """INSERT INTO task_steps
                    (task_id, step_key, step_name, status, started_at, finished_at,
                     input_json, result_json, error, attempt)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(target_task_id), row["step_key"], row["step_name"], status,
                     row["started_at"], row["finished_at"], row["input_json"],
                     row["result_json"], row["error"], row["attempt"]),
                )
                copied += 1
            return copied

    def plan_step(
        self, task_id: str, step_key: str, step_name: str, *, inputs: Any = None
    ) -> dict[str, Any]:
        """Create a durable step record without changing an already completed step."""
        safe_inputs = json.dumps(
            _sanitize(inputs if inputs is not None else {}),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._lock, self._connect() as conn:
            task = conn.execute(
                "SELECT status FROM task_runs WHERE task_id=?", (str(task_id),)
            ).fetchone()
            if task is None:
                raise KeyError(f"任务不存在: {task_id}")
            if task["status"] != "running":
                raise ValueError(f"任务不在运行状态，不能新增步骤: {task_id}")
            conn.execute(
                """
                INSERT INTO task_steps(task_id, step_key, step_name, status, input_json)
                VALUES (?, ?, ?, 'pending', ?)
                ON CONFLICT(task_id, step_key) DO NOTHING
                """,
                (str(task_id), str(step_key)[:160], str(step_name)[:200], safe_inputs),
            )
            row = conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? AND step_key=?",
                (str(task_id), str(step_key)),
            ).fetchone()
            if row is None:
                raise RuntimeError("创建任务步骤记录失败")
            if row["input_json"] != safe_inputs:
                raise ValueError(f"步骤输入与首次执行不一致，拒绝复用: {step_key}")
            return self._step_row(row)

    def start_step(self, task_id: str, step_key: str) -> dict[str, Any]:
        """Claim a pending/failed/interrupted step; succeeded steps are immutable."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE task_steps
                SET status='running', started_at=?, finished_at='', error='',
                    attempt=attempt+1
                WHERE task_id=? AND step_key=? AND status IN ('pending','failed','interrupted')
                """,
                (_now(), str(task_id), str(step_key)),
            )
            if cursor.rowcount != 1:
                row = conn.execute(
                    "SELECT status FROM task_steps WHERE task_id=? AND step_key=?",
                    (str(task_id), str(step_key)),
                ).fetchone()
                if row is None:
                    raise KeyError(f"任务步骤不存在: {step_key}")
                raise ValueError(f"步骤当前状态不可启动: {row['status']}")
            row = conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? AND step_key=?",
                (str(task_id), str(step_key)),
            ).fetchone()
            return self._step_row(row)

    def finish_step(
        self, task_id: str, step_key: str, status: str, *,
        result: Any = None, error: str = "",
    ) -> None:
        if status not in {"succeeded", "failed", "skipped", "interrupted", "awaiting_confirmation"}:
            raise ValueError(f"不支持的步骤终态: {status}")
        safe_result = json.dumps(
            _sanitize(result if result is not None else {}),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        safe_error = str(_sanitize(error))[:2000]
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE task_steps
                SET status=?, finished_at=?, result_json=?, error=?
                WHERE task_id=? AND step_key=? AND status='running'
                """,
                (status, _now(), safe_result, safe_error, str(task_id), str(step_key)),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"步骤不存在或不处于运行状态: {step_key}")

    @staticmethod
    def _step_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            inputs = json.loads(row["input_json"] or "{}")
        except (TypeError, ValueError):
            inputs = {}
        try:
            result = json.loads(row["result_json"] or "{}")
        except (TypeError, ValueError):
            result = {}
        return {
            "step_key": row["step_key"],
            "step_name": row["step_name"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "inputs": inputs,
            "result": result,
            "error": row["error"],
            "attempt": row["attempt"],
        }

    def list_steps(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? ORDER BY step_id",
                (str(task_id),),
            ).fetchall()
            return [self._step_row(row) for row in rows]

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
                    WHERE task_id=? ORDER BY event_id DESC LIMIT ?
                )
                """,
                (str(task_id), str(task_id), self.MAX_EVENTS_PER_TASK),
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
            "task_type": row["task_type"] if "task_type" in row.keys() else "",
            "can_resume": (
                row["status"] in {"failed", "interrupted"}
                and bool(row["task_type"] if "task_type" in row.keys() else "")
                and not bool(row["has_pending_external"] if "has_pending_external" in row.keys() else False)
            ),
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
                       finished_at, error, result_json, task_type, payload_json,
                       EXISTS(
                           SELECT 1 FROM task_steps
                           WHERE task_steps.task_id=task_runs.task_id
                             AND task_steps.status='awaiting_confirmation'
                       ) AS has_pending_external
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
            try:
                item["payload"] = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                item["payload"] = {}
            item["steps"] = self.list_steps(task_id)
            return item
