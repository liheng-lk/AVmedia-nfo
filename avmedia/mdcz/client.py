"""MDCz automation API client.

MDCz owns all numbered-title metadata scraping. AVmedia only submits the
numbered STRM directory and waits for the external task to reach a terminal state.
"""
from __future__ import annotations

import logging
import time
from pathlib import PurePosixPath
from typing import Any

import httpx

from avmedia.config import MdcxConfig

logger = logging.getLogger(__name__)


class MdcxClient:
    TERMINAL = {"completed", "failed", "stopped", "interrupted"}

    def __init__(self, config: MdcxConfig, *, http_client: httpx.Client | None = None):
        self.config = config
        self._owns_client = http_client is None
        self.http = http_client or httpx.Client(
            timeout=20.0, follow_redirects=False,
            headers={"Authorization": f"Bearer {config.api_key.strip()}",
                     "Accept": "application/json"},
        )

    def close(self) -> None:
        if self._owns_client:
            self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @property
    def base_url(self) -> str:
        return self.config.base_url.rstrip("/")

    def check_connection(self) -> dict[str, Any]:
        if not self.config.api_key.strip():
            return {"ok": False, "message": "尚未配置 MDCz Automation API Key"}
        try:
            response = self.http.get(
                f"{self.base_url}/api/automation/library/recent",
                params={"limit": 1}, timeout=10.0,
            )
            if response.status_code != 200:
                return {"ok": False, "message": f"MDCz API 返回 HTTP {response.status_code}"}
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
                return {"ok": False, "message": "MDCz API 响应格式不正确"}
            return {"ok": True, "message": "MDCz Automation API 连接正常",
                    "recent_tasks": len(payload["tasks"])}
        except Exception as exc:
            logger.warning("MDCz connection test failed: %s", type(exc).__name__)
            return {"ok": False, "message": "MDCz 连接失败，请检查地址、API Key 和网络"}

    def start_directory(self, path: str) -> dict[str, Any]:
        if not self.config.api_key.strip():
            raise RuntimeError("未配置 MDCz Automation API Key")
        normalized = str(PurePosixPath(path))
        response = self.http.post(
            f"{self.base_url}/api/automation/scrape/start",
            json={"path": normalized}, timeout=30.0,
        )
        if response.status_code not in (200, 201, 202):
            raise RuntimeError(f"MDCz 提交刮削任务失败：HTTP {response.status_code} {response.text[:300]}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("MDCz 提交任务响应格式异常")
        if payload.get("duplicate"):
            return {"submitted": False, "duplicate": True, "confirmed": False,
                    "message": "MDCz 判定目录已在库中或已有任务，需检查 MDCz 任务记录"}
        task = payload.get("task")
        task_id = task.get("id") if isinstance(task, dict) else None
        if not task_id:
            raise RuntimeError("MDCz 未返回任务 ID，不能确认刮削状态")
        return {"submitted": True, "duplicate": False, "task_id": str(task_id),
                "status": str(task.get("status") or "queued"), "path": normalized}

    def wait_for_task(self, task_id: str, *, progress=None) -> dict[str, Any]:
        emit = progress or (lambda *args, **kwargs: None)
        deadline = time.monotonic() + max(1, int(self.config.timeout_sec))
        last_status = None

        while time.monotonic() < deadline:
            try:
                response = self.http.get(
                    f"{self.base_url}/api/automation/library/recent",
                    params={"limit": 100},
                    timeout=15.0,
                )
                if response.status_code in {408, 429} or response.status_code >= 500:
                    logger.warning("MDCz 任务状态接口暂时不可用 (HTTP %s)", response.status_code)
                else:
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
                        raise ValueError("MDCz 任务列表响应格式异常")
                    task = next(
                        (item for item in payload["tasks"]
                         if isinstance(item, dict) and str(item.get("taskId")) == str(task_id)),
                        None,
                    )
                    if task:
                        status = str(task.get("status") or "").lower()
                        if status != last_status:
                            emit("phase", phase="MDCz 有番号刮削", detail=f"任务 {task_id} · {status or '处理中'}")
                            last_status = status
                        if status in self.TERMINAL:
                            result = {
                                "task_id": task_id,
                                "status": status,
                                "confirmed": status == "completed",
                                "errors": task.get("errors") or [],
                                "summary": task.get("summary") or "",
                            }
                            if status != "completed":
                                raise RuntimeError("MDCz 刮削未成功结束：" + str(result))
                            return result
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in {408, 429} and status_code < 500:
                    raise RuntimeError(f"MDCz 任务状态查询被拒绝：HTTP {status_code}") from exc
                logger.warning("MDCz 任务状态轮询暂时异常：HTTP %s", status_code)
            except (httpx.RequestError, ValueError) as exc:
                logger.warning("MDCz 任务状态轮询暂时失败：%s", type(exc).__name__)

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.config.poll_interval_sec, remaining))

        raise TimeoutError(
            f"MDCz 刮削任务 {task_id} 在 {self.config.timeout_sec} 秒内未完成"
        )

    def scrape_directory(self, path: str, *, progress=None) -> dict[str, Any]:
        submitted = self.start_directory(path)
        if submitted["duplicate"]:
            # MDCz reports duplicate when every discovered STRM is already tracked or currently queued.
            # Do not claim a scrape completed; report an idempotent no-op and let MDCz own its existing task.
            return {**submitted, "status": "duplicate", "already_registered": True}
        return {**submitted, **self.wait_for_task(submitted["task_id"], progress=progress)}
