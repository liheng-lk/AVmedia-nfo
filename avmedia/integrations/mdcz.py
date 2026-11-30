"""Small, explicit HTTP adapter for the MDCz server automation API."""
from __future__ import annotations

import logging
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional

import httpx

from avmedia.config import MDCzConfig

logger = logging.getLogger(__name__)


class MDCzClient:
    TERMINAL = {"completed", "failed", "stopped", "interrupted"}

    def __init__(self, config: MDCzConfig, *, http_client: Optional[httpx.Client] = None) -> None:
        self.config = config
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=config.request_timeout_sec, follow_redirects=False)

    @property
    def base_url(self) -> str:
        return self.config.base_url.rstrip("/")

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> "MDCzClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _headers(self) -> Dict[str, str]:
        if not self.config.api_key.strip():
            raise RuntimeError("未配置 MDCz API Key")
        return {"Authorization": f"Bearer {self.config.api_key.strip()}",
                "Accept": "application/json", "Content-Type": "application/json"}

    def test_connection(self) -> Dict[str, Any]:
        if not self.config.enabled:
            return {"ok": False, "message": "MDCz 集成尚未启用"}
        try:
            response = self._http.get(f"{self.base_url}/api/automation/library/recent",
                                      params={"limit": 1}, headers=self._headers())
            if response.status_code == 200:
                data = response.json()
                ok = isinstance(data, dict) and isinstance(data.get("tasks", []), list)
                return {"ok": ok, "message": "MDCz API Key 验证成功" if ok else "MDCz 响应格式异常",
                        "recent_tasks": len(data.get("tasks", [])) if ok else 0}
            if response.status_code in {401, 403}:
                return {"ok": False, "message": f"MDCz API Key 无效或权限不足（HTTP {response.status_code}）"}
            return {"ok": False, "message": f"MDCz API 返回 HTTP {response.status_code}"}
        except Exception as exc:
            logger.warning("MDCz 连接测试失败：%s", exc)
            return {"ok": False, "message": f"MDCz 连接失败：{exc}"}

    def map_path(self, local_path: str | Path, local_root: str | Path) -> str:
        root, path = Path(local_root).resolve(), Path(local_path).resolve()
        try:
            relative = path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"待刮削目录不在本地媒体根目录内：{path}") from exc
        mdcz_root = PurePosixPath(self.config.media_root.replace("\\", "/"))
        if not mdcz_root.is_absolute():
            raise ValueError("MDCz 媒体根路径必须是容器内绝对路径")
        return str(mdcz_root.joinpath(*relative.parts))

    def start_scrape(self, path: str, *, library_id: str = "") -> Dict[str, Any]:
        payload: Dict[str, str] = {"path": path}
        selected_library = library_id or self.config.library_id
        if selected_library:
            payload["libraryId"] = selected_library
        response = self._http.post(f"{self.base_url}/api/automation/scrape/start",
                                   headers=self._headers(), json=payload)
        try:
            data = response.json()
        except Exception:
            data = {"body": response.text[:500]}
        if response.status_code not in {200, 201, 202}:
            raise RuntimeError(f"MDCz 刮削提交失败（HTTP {response.status_code}）：{data}")
        if not isinstance(data, dict):
            raise RuntimeError(f"MDCz 返回格式异常：{data}")
        return data

    def recent(self, limit: int = 20) -> list[Dict[str, Any]]:
        response = self._http.get(f"{self.base_url}/api/automation/library/recent",
                                  params={"limit": max(1, min(100, int(limit)))},
                                  headers=self._headers())
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("tasks", []), list):
            raise RuntimeError("MDCz 最近任务响应格式异常")
        return [item for item in data["tasks"] if isinstance(item, dict)]

    def wait_for_task(self, task_id: str, *, timeout_sec: Optional[int] = None,
                      progress=None, poll_interval_sec: float = 2.0) -> Dict[str, Any]:
        deadline = time.monotonic() + (timeout_sec or self.config.task_timeout_sec)
        last = None
        while time.monotonic() < deadline:
            matches = [item for item in self.recent(50) if str(item.get("taskId")) == task_id]
            if matches:
                current = matches[0]
                status = str(current.get("status") or "").lower()
                if current != last:
                    last = current
                    if progress:
                        progress("message", detail=f"MDCz 任务 {task_id}：{status or '处理中'}")
                if status in self.TERMINAL:
                    return current
            time.sleep(poll_interval_sec)
        return {"taskId": task_id, "status": "timeout", "errors": ["等待 MDCz 任务完成超时"]}
