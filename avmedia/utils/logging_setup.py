"""Logging setup with in-memory ring buffer for Web UI live log inspection."""

from __future__ import annotations

import logging
import sys
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Deque, Dict, List


class RingBufferHandler(logging.Handler):
    """Thread-safe in-memory log handler storing recent log records for Web UI."""

    def __init__(self, capacity: int = 500) -> None:
        super().__init__()
        self._buffer: Deque[Dict[str, str]] = deque(maxlen=capacity)
        self._lock = Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "timestamp": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "message": self.format(record),
            }
            with self._lock:
                self._buffer.append(entry)
        except Exception:
            self.handleError(record)

    def get_entries(self, limit: int = 200) -> List[Dict[str, str]]:
        with self._lock:
            items = list(self._buffer)
        return items[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


RING_LOG_HANDLER = RingBufferHandler(capacity=800)


def setup_logging(level: str = "INFO", log_file: str | Path | None = None) -> None:
    """Configure root logger with console, optional rotating file, and Web ring buffer."""
    root = logging.getLogger()
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root.setLevel(numeric_level)

    # Avoid duplicate handlers on reload
    for handler in list(root.handlers):
        root.removeHandler(handler)

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    msg_only_fmt = logging.Formatter("%(message)s")

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(numeric_level)
    console.setFormatter(fmt)
    root.addHandler(console)

    RING_LOG_HANDLER.setLevel(numeric_level)
    RING_LOG_HANDLER.setFormatter(msg_only_fmt)
    root.addHandler(RING_LOG_HANDLER)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)

    # Quiet noisy HTTP libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
