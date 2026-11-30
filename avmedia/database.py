"""SQLite persistence store for manifest mapping, incremental STRM state, and pending unknowns."""

from __future__ import annotations

import json
import sqlite3
from uuid import uuid4
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Iterator, List, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class StateDatabase:
    """Thread-safe SQLite database tracking Cloud->STRM manifest and local scrape progress."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS organize_manifest (
                    file_id TEXT PRIMARY KEY,
                    original_name TEXT NOT NULL,
                    new_name TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    target_rel_dir TEXT NOT NULL,
                    code TEXT DEFAULT '',
                    has_chinese_sub INTEGER DEFAULT 0,
                    size_bytes INTEGER DEFAULT 0,
                    organized_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_manifest_folder ON organize_manifest(folder_name);

                CREATE TABLE IF NOT EXISTS strm_records (
                    strm_path TEXT PRIMARY KEY,
                    strm_mtime REAL NOT NULL,
                    strm_url TEXT NOT NULL,
                    file_id TEXT DEFAULT '',
                    code TEXT DEFAULT '',
                    is_coded INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    nfo_path TEXT DEFAULT '',
                    poster_path TEXT DEFAULT '',
                    fanart_path TEXT DEFAULT '',
                    error_msg TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_unknowns (
                    strm_path TEXT PRIMARY KEY,
                    folder_path TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    original_title TEXT NOT NULL,
                    strm_url TEXT NOT NULL,
                    file_id TEXT DEFAULT '',
                    poster_path TEXT DEFAULT '',
                    nfo_path TEXT DEFAULT '',
                    status TEXT DEFAULT 'pending',
                    resolved_code TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_seq (
                    date_str TEXT PRIMARY KEY,
                    last_seq INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT DEFAULT '',
                    summary_json TEXT DEFAULT '{}',
                    error TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_runs_started ON workflow_runs(started_at DESC);

                CREATE TABLE IF NOT EXISTS workflow_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    event TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_workflow_events_run ON workflow_events(run_id, id);
                """
            )

    def create_workflow_run(self, kind: str) -> str:
        run_id = uuid4().hex
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO workflow_runs (run_id, kind, status, started_at) VALUES (?, ?, 'running', ?)",
                (run_id, kind, _now_iso()),
            )
        return run_id

    def finish_workflow_run(self, run_id: str, *, status: str, summary: Optional[Dict[str, Any]] = None,
                            error: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE workflow_runs SET status=?, finished_at=?, summary_json=?, error=?
                   WHERE run_id=?""",
                (status, _now_iso(), json.dumps(summary or {}, ensure_ascii=False), error, run_id),
            )

    def append_workflow_event(self, run_id: str, event: str, payload: Dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO workflow_events (run_id, created_at, event, payload_json) VALUES (?, ?, ?, ?)",
                (_now_iso(), _now_iso(), event, json.dumps(payload, ensure_ascii=False, default=str)),
            )

    def list_workflow_runs(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_runs ORDER BY started_at DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            result.append(item)
        return result

    def list_workflow_events(self, run_id: str, limit: int = 500) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_events WHERE run_id=? ORDER BY id DESC LIMIT ?",
                (run_id, max(1, min(1000, int(limit)))),
            ).fetchall()
        result = []
        for row in reversed(rows):
            item = dict(row)
            try:
                item["payload"] = json.loads(item.pop("payload_json"))
            except json.JSONDecodeError:
                item["payload"] = {}
            result.append(item)
        return result

    def next_unknown_seq(self, date_str: str) -> int:
        """Atomically allocate next sequential number (1, 2, ...) for 未知-YYYYMMDD-NNN."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_seq FROM daily_seq WHERE date_str = ?", (date_str,)
            ).fetchone()
            nxt = (int(row["last_seq"]) + 1) if row else 1
            conn.execute(
                """
                INSERT INTO daily_seq (date_str, last_seq) VALUES (?, ?)
                ON CONFLICT(date_str) DO UPDATE SET last_seq = excluded.last_seq
                """,
                (date_str, nxt),
            )
            return nxt

    def save_manifest_entry(
        self,
        *,
        file_id: str,
        original_name: str,
        new_name: str,
        folder_name: str,
        target_rel_dir: str,
        code: str = "",
        has_chinese_sub: bool = False,
        size_bytes: int = 0,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO organize_manifest (
                    file_id, original_name, new_name, folder_name, target_rel_dir,
                    code, has_chinese_sub, size_bytes, organized_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    original_name = excluded.original_name,
                    new_name = excluded.new_name,
                    folder_name = excluded.folder_name,
                    target_rel_dir = excluded.target_rel_dir,
                    code = excluded.code,
                    has_chinese_sub = excluded.has_chinese_sub,
                    size_bytes = excluded.size_bytes,
                    organized_at = excluded.organized_at
                """,
                (
                    str(file_id),
                    original_name,
                    new_name,
                    folder_name,
                    target_rel_dir,
                    code,
                    1 if has_chinese_sub else 0,
                    size_bytes,
                    _now_iso(),
                ),
            )

    def lookup_manifest(
        self, *, file_id: str = "", folder_name: str = ""
    ) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            if file_id:
                row = conn.execute(
                    "SELECT * FROM organize_manifest WHERE file_id = ?", (str(file_id),)
                ).fetchone()
                if row:
                    return dict(row)
            if folder_name:
                row = conn.execute(
                    "SELECT * FROM organize_manifest WHERE folder_name = ? ORDER BY organized_at DESC LIMIT 1",
                    (folder_name,),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def get_strm_record(self, strm_path: str | Path) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM strm_records WHERE strm_path = ?", (str(strm_path),)
            ).fetchone()
            return dict(row) if row else None

    def upsert_strm_record(
        self,
        *,
        strm_path: str | Path,
        strm_mtime: float,
        strm_url: str,
        file_id: str = "",
        code: str = "",
        is_coded: bool,
        status: str,
        title: str = "",
        nfo_path: str = "",
        poster_path: str = "",
        fanart_path: str = "",
        error_msg: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO strm_records (
                    strm_path, strm_mtime, strm_url, file_id, code, is_coded,
                    status, title, nfo_path, poster_path, fanart_path, error_msg, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strm_path) DO UPDATE SET
                    strm_mtime = excluded.strm_mtime,
                    strm_url = excluded.strm_url,
                    file_id = excluded.file_id,
                    code = excluded.code,
                    is_coded = excluded.is_coded,
                    status = excluded.status,
                    title = excluded.title,
                    nfo_path = excluded.nfo_path,
                    poster_path = excluded.poster_path,
                    fanart_path = excluded.fanart_path,
                    error_msg = excluded.error_msg,
                    updated_at = excluded.updated_at
                """,
                (
                    str(strm_path),
                    strm_mtime,
                    strm_url,
                    file_id,
                    code,
                    1 if is_coded else 0,
                    status,
                    title,
                    nfo_path,
                    poster_path,
                    fanart_path,
                    error_msg,
                    _now_iso(),
                ),
            )

    def remove_strm_record(self, strm_path: str | Path) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM strm_records WHERE strm_path = ?", (str(strm_path),))

    def upsert_pending_unknown(
        self,
        *,
        strm_path: str | Path,
        folder_path: str | Path,
        folder_name: str,
        original_title: str,
        strm_url: str,
        file_id: str = "",
        poster_path: str = "",
        nfo_path: str = "",
        status: str = "pending",
        resolved_code: str = "",
    ) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pending_unknowns (
                    strm_path, folder_path, folder_name, original_title, strm_url,
                    file_id, poster_path, nfo_path, status, resolved_code, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(strm_path) DO UPDATE SET
                    folder_path = excluded.folder_path,
                    folder_name = excluded.folder_name,
                    original_title = excluded.original_title,
                    strm_url = excluded.strm_url,
                    file_id = excluded.file_id,
                    poster_path = excluded.poster_path,
                    nfo_path = excluded.nfo_path,
                    status = excluded.status,
                    resolved_code = excluded.resolved_code,
                    updated_at = excluded.updated_at
                """,
                (
                    str(strm_path),
                    str(folder_path),
                    folder_name,
                    original_title,
                    strm_url,
                    file_id,
                    poster_path,
                    nfo_path,
                    status,
                    resolved_code,
                    now,
                    now,
                ),
            )

    def list_pending_unknowns(self, status: Optional[str] = "pending") -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM pending_unknowns WHERE status = ? ORDER BY updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pending_unknowns ORDER BY updated_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_unknown_resolved(self, strm_path: str | Path, resolved_code: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pending_unknowns
                SET status = 'resolved', resolved_code = ?, updated_at = ?
                WHERE strm_path = ?
                """,
                (resolved_code, _now_iso(), str(strm_path)),
            )

    def stats(self) -> Dict[str, int]:
        with self._connect() as conn:
            manifest_total = conn.execute("SELECT COUNT(*) FROM organize_manifest").fetchone()[0]
            coded_total = conn.execute(
                "SELECT COUNT(*) FROM strm_records WHERE is_coded = 1 AND status = 'ok'"
            ).fetchone()[0]
            uncoded_total = conn.execute(
                "SELECT COUNT(*) FROM strm_records WHERE is_coded = 0 AND status = 'ok'"
            ).fetchone()[0]
            failed_total = conn.execute(
                "SELECT COUNT(*) FROM strm_records WHERE status = 'error'"
            ).fetchone()[0]
            pending_total = conn.execute(
                "SELECT COUNT(*) FROM pending_unknowns WHERE status = 'pending'"
            ).fetchone()[0]
        return {
            "cloud_organized": int(manifest_total),
            "strm_coded_ok": int(coded_total),
            "strm_uncoded_ok": int(uncoded_total),
            "strm_failed": int(failed_total),
            "pending_manual": int(pending_total),
        }
