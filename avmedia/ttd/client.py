"""Stage 2: TgtoDrive (TTD) STRM integration & /playgy/{file_id} URL helpers."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse, urlunparse

import httpx

from avmedia.config import TgtoDriveConfig

logger = logging.getLogger(__name__)

_PLAYGY_RE = re.compile(r"/playgy/([A-Za-z0-9_-]{6,})")


def read_strm_url(strm_path: str | Path) -> str:
    """Read the first non-empty, non-comment URL/path line from a .strm file."""
    content = Path(strm_path).read_text(encoding="utf-8", errors="replace")
    for line in content.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def extract_guangya_file_id(strm_url: str) -> str:
    """Extract Guangya Cloud `file_id` from TgtoDrive `/playgy/{file_id}` or query string."""
    if not strm_url:
        return ""
    m = _PLAYGY_RE.search(strm_url)
    if m:
        return m.group(1)

    parsed = urlparse(strm_url)
    qs = parse_qs(parsed.query)
    for key in ("file_id", "fileId", "fid", "id"):
        vals = qs.get(key)
        if vals and vals[0]:
            return vals[0].strip()
    return ""


def rewrite_strm_play_url(strm_url: str, host_rewrite: str = "") -> str:
    """Optionally replace scheme://netloc of a STRM URL for internal container access."""
    if not host_rewrite or not strm_url.startswith(("http://", "https://")):
        return strm_url
    target = urlparse(host_rewrite.strip())
    if not target.scheme or not target.netloc:
        return strm_url
    orig = urlparse(strm_url)
    return urlunparse(
        (target.scheme, target.netloc, orig.path, orig.params, orig.query, orig.fragment)
    )


class TgtoDriveClient:
    """Client for checking TgtoDrive status and triggering Guangya STRM full/incremental sync."""

    def __init__(
        self,
        config: TgtoDriveConfig,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=20.0, follow_redirects=True)

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> "TgtoDriveClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def check_health(self) -> Dict[str, Any]:
        """Check whether TgtoDrive Web/API port is reachable."""
        base = self.config.base_url.rstrip("/")
        try:
            resp = self._http.get(base, timeout=5.0)
            return {
                "reachable": resp.status_code < 500,
                "status_code": resp.status_code,
                "base_url": base,
            }
        except Exception as exc:
            return {
                "reachable": False,
                "base_url": base,
                "error": str(exc),
            }

    def trigger_strm_sync(self, *, full: bool = False) -> Dict[str, Any]:
        """Trigger TgtoDrive STRM synchronization via configured OpenAPI endpoint.

        If `openapi_token` is not configured, returns an informative skipped status
        since TgtoDrive can also run its own scheduled/post-organize STRM sync into
        `strm_output_dir`.
        """
        base = self.config.base_url.rstrip("/")
        if not self.config.openapi_token:
            msg = (
                "未配置 tgtodrive.openapi_token，跳过主动 API 触发；"
                "请确保已在 TgtoDrive Web 界面开启光鸭云盘 STRM 自动/定时同步，或填入 OpenAPI 令牌。"
            )
            logger.info(msg)
            return {"triggered": False, "mode": "passive", "message": msg}

        endpoint = "/" + self.config.sync_endpoint.lstrip("/")
        url = f"{base}{endpoint}"
        headers = {
            "Authorization": f"Bearer {self.config.openapi_token}",
            "X-API-Key": self.config.openapi_token,
            "Content-Type": "application/json",
        }
        payload = {
            "drive": "guangya",
            "mode": "full" if full else "incremental",
            "full": full,
        }
        try:
            resp = self._http.post(url, headers=headers, json=payload)
            data: Any
            try:
                data = resp.json()
            except Exception:
                data = resp.text[:500]
            ok = 200 <= resp.status_code < 300
            if ok:
                logger.info("已触发 TgtoDrive STRM %s同步: %s", "全量" if full else "增量", data)
            else:
                logger.warning("TgtoDrive STRM 同步接口返回 HTTP %s: %s", resp.status_code, data)
            return {
                "triggered": ok,
                "status_code": resp.status_code,
                "mode": "full" if full else "incremental",
                "response": data,
            }
        except Exception as exc:
            logger.error("调用 TgtoDrive OpenAPI (%s) 失败: %s", url, exc)
            return {"triggered": False, "error": str(exc)}
