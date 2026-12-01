"""Stage 2: TgtoDrive (TTD v8.8+) OpenAPI integration & /playgy/{file_id} URL helpers.

Verified against live TgtoDrive OpenAPI 3.0 specification (`GET /api/openapi/spec`):
- Auth: `Authorization: Bearer <token>` (or Web `/api/login` + `/api/openapi/tokens` provisioning)
- Configured STRM sync: `POST /api/strm-sync/run` with `{"source": "光鸭云盘"}`
- Direct folder STRM sync: `POST /api/manual-strm-sync/run` with `{"provider": "guangya", "folder_id": "...", "strm_dir": "/app/strm"}`
- Sync status polling: `GET /api/manual-strm-groups?provider=guangya`
- Guangya token status / borrow: `GET /api/guangya/token/status` & `POST /api/guangya/openapi-token`
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse, urlunparse

import httpx

from avmedia.config import TgtoDriveConfig

logger = logging.getLogger(__name__)

def _json_object_response(response: httpx.Response) -> Dict[str, Any]:
    """Decode a TTD response without hiding empty, HTML, or non-object responses."""
    if not response.content:
        return {
            "_response_format": "empty",
            "_content_type": response.headers.get("content-type", ""),
        }
    try:
        payload = response.json()
    except ValueError:
        preview = response.text[:400]
        preview = re.sub(r"(?i)(bearer\\s+)[A-Za-z0-9._~+/-]+=*", r"\\1[REDACTED]", preview)
        return {
            "_response_format": "non_json",
            "_content_type": response.headers.get("content-type", ""),
            "_body_preview": preview,
        }
    if not isinstance(payload, dict):
        return {
            "_response_format": "unexpected_json_type",
            "_json_type": type(payload).__name__,
            "_content_type": response.headers.get("content-type", ""),
        }
    return payload


# Matches both `/playgy/{file_id}` and `/playgy/{file_id}/{gcid}/{size}/{filename}`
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
    """Extract Guangya Cloud `file_id` from TgtoDrive `/playgy/{file_id}/...` or query string."""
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
    """Client for TgtoDrive v8.8+ OpenAPI: token provisioning, Guangya status, and STRM sync."""

    def __init__(
        self,
        config: TgtoDriveConfig,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(timeout=20.0, follow_redirects=True)
        self._bearer_token: str = config.openapi_token.strip()
        self._logged_in_session: bool = False

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> "TgtoDriveClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @property
    def base_url(self) -> str:
        return self.config.base_url.rstrip("/")

    def check_health(self) -> Dict[str, Any]:
        """Check whether TgtoDrive Web/API port is reachable and inspect Guangya login state if authorized."""
        try:
            resp = self._http.get(f"{self.base_url}/login", timeout=5.0)
            info: Dict[str, Any] = {
                "reachable": resp.status_code < 500,
                "status_code": resp.status_code,
                "base_url": self.base_url,
            }
            if info["reachable"] and (self._bearer_token or self.config.web_password):
                gy_st = self.get_guangya_token_status()
                if gy_st.get("success") and isinstance(gy_st.get("status"), dict):
                    st = gy_st["status"]
                    info["guangya_logged_in"] = bool(
                        st.get("has_access_token") or st.get("has_refresh_token")
                    )
                    info["guangya_phone"] = st.get("phone_number", "")
            return info
        except Exception as exc:
            return {
                "reachable": False,
                "base_url": self.base_url,
                "error": str(exc),
            }

    def test_connection(self) -> Dict[str, Any]:
        """Verify actual read-only API access without creating new OpenAPI tokens."""
        headers = {"Accept": "application/json"}
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        elif self._login_web_session():
            headers["Origin"] = self.base_url
            headers["Referer"] = self.base_url + "/"
        else:
            return {"ok": False, "message": "TTD 登录失败，请检查账号密码或 OpenAPI Token"}
        try:
            response = self._http.get(f"{self.base_url}/api/guangya/token/status", headers=headers, timeout=10.0)
            data = response.json()
            if response.status_code != 200 or not isinstance(data, dict) or not data.get("success"):
                return {"ok": False, "message": f"TTD API 验证失败 (HTTP {response.status_code})"}
            status = data.get("status") or {}
            return {"ok": True, "message": "TTD API 验证成功", "guangya_logged_in": bool(status.get("has_access_token") or status.get("has_refresh_token"))}
        except Exception:
            return {"ok": False, "message": "TTD API 连接失败"}

    def _login_web_session(self) -> bool:
        """Authenticate session cookie via `POST /api/login` using configured Web credentials."""
        if self._logged_in_session:
            return True
        if not self.config.web_username or not self.config.web_password:
            return False
        try:
            resp = self._http.post(
                f"{self.base_url}/api/login",
                json={
                    "username": self.config.web_username,
                    "password": self.config.web_password,
                },
            )
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("success") is not False:
                self._logged_in_session = True
                return True
            logger.warning("TgtoDrive Web 登录失败 (HTTP %d)", resp.status_code)
        except Exception as exc:
            logger.warning("连接 TgtoDrive /api/login 异常: %s", type(exc).__name__)
        return False

    def ensure_bearer_token(self, token_name: str = "avmedia-nfo") -> str:
        """Return configured OpenAPI Bearer Token, or auto-provision one via Web credentials."""
        if self._bearer_token:
            return self._bearer_token
        if not self._login_web_session():
            return ""
        try:
            resp = self._http.post(
                f"{self.base_url}/api/openapi/tokens",
                headers={
                    "Origin": self.base_url,
                    "Referer": f"{self.base_url}/openapi",
                    "X-OpenAPI-Request": "1",
                },
                json={"name": token_name},
            )
            data = resp.json() if resp.content else {}
            token = str(data.get("token") or "").strip()
            if resp.status_code in {200, 201} and token:
                self._bearer_token = token
                self.config.openapi_token = token
                logger.info("已通过 TgtoDrive 自动签发 OpenAPI 访问令牌 (%s)", token_name)
                return token
            logger.debug("自动创建 TgtoDrive OpenAPI 令牌未成功 (HTTP %d)", resp.status_code)
        except Exception as exc:
            logger.debug("自动创建 TgtoDrive OpenAPI 令牌异常: %s", type(exc).__name__)
        return ""

    def _auth_headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        token = self.ensure_bearer_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        elif self._login_web_session():
            headers["Origin"] = self.base_url
            headers["Referer"] = f"{self.base_url}/"
        return headers

    def get_guangya_token_status(self) -> Dict[str, Any]:
        """Query `GET /api/guangya/token/status` on TgtoDrive."""
        headers = self._auth_headers()
        if "Authorization" not in headers and not self._logged_in_session:
            return {"success": False, "error": "未配置 TTD OpenAPI 令牌或 Web 密码"}
        try:
            resp = self._http.get(f"{self.base_url}/api/guangya/token/status", headers=headers)
            return resp.json()
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def fetch_guangya_token(self, *, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
        """Borrow live primary Guangya `access_token` & `device_id` via `POST /api/guangya/openapi-token`.

        Requires a valid TgtoDrive OpenAPI Bearer token (`ensure_bearer_token`).
        """
        token = self.ensure_bearer_token()
        if not token:
            return None
        try:
            resp = self._http.post(
                f"{self.base_url}/api/guangya/openapi-token",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"force_refresh": force_refresh},
            )
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("success") and data.get("access_token"):
                return data
        except Exception as exc:
            logger.debug("从 TgtoDrive 获取光鸭 Token 失败: %s", type(exc).__name__)
        return None

    def trigger_strm_sync(
        self,
        *,
        full: bool = False,
        folder_ids: Optional[List[str]] = None,
        wait: bool = False,
        timeout_sec: int = 300,
        progress=None,
    ) -> Dict[str, Any]:
        """Trigger TgtoDrive Guangya STRM generation.

        - If `folder_ids` are supplied (e.g. organized `有番号` and `无番号` folder IDs on Guangya),
          calls `POST /api/manual-strm-sync/run` directly for each folder so STRM files are written
          straight into `<container_strm_dir>/<folder_name>` without requiring pre-saved TTD config!
        - Otherwise calls `POST /api/strm-sync/run` with `{"source": "光鸭云盘"}`.
        """
        emit = progress or (lambda *args, **kwargs: None)
        emit('phase', phase='TTD STRM 生成', detail='连接 TgtoDrive')
        headers = self._auth_headers()
        if "Authorization" not in headers and not self._logged_in_session:
            msg = (
                "未配置 tgtodrive.openapi_token 或 web_password，跳过主动 API 触发；"
                "请在配置文件填入 TTD Web 密码或 OpenAPI 令牌。"
            )
            logger.info(msg)
            return {"triggered": False, "mode": "passive", "message": msg}

        if folder_ids:
            emit('total', total=len([fid for fid in folder_ids if fid]))
            results: List[Dict[str, Any]] = []
            for fid in folder_ids:
                if not fid:
                    continue
                emit('start', file=str(fid))
                logger.info('[TTD] 同步网盘目录 ID：%s', fid)
                res = self.trigger_manual_folder_sync(
                    fid,
                    strm_dir=self.config.container_strm_dir,
                    wait=wait,
                    timeout_sec=timeout_sec,
                    progress=emit,
                )
                results.append(res)
                final = res.get('task_final') or {}
                state = str(final.get('status') or final.get('state') or '').lower()
                confirmed = state in {'completed','success','succeeded','done','finished'} and final.get('success') is not False
                res['confirmed'] = confirmed
                failed = not res.get('triggered') or state in {'failed','error','cancelled','timeout'} or final.get('success') is False
                res['failed'] = failed
                emit('result', file=str(fid), status='error' if failed else 'success' if confirmed else 'skipped', action='STRM 同步', detail=state or ('已提交，未确认完成' if res.get('triggered') else '提交失败'))
            ok = all(r.get('triggered') and not r.get('failed') for r in results) if results else False
            return {
                "triggered": ok,
                "mode": "manual_folder_sync",
                "confirmed": bool(results) and all(r.get("confirmed") for r in results),
                "tasks": results,
            }

        url = f"{self.base_url}/api/strm-sync/run"
        payload = {"source": self.config.strm_source_name}
        try:
            resp = self._http.post(url, headers=headers, json=payload)
            data: Any
            try:
                data = resp.json()
            except Exception:
                data = resp.text[:500]
            ok = 200 <= resp.status_code < 300 and (
                not isinstance(data, dict) or data.get("success") is not False
            )
            if ok:
                emit("message", detail="TTD 已接受生成请求；未提供可确认的完成状态，请在 TTD 查看实际生成进度")
                logger.info("已触发 TgtoDrive [%s] STRM 同步", self.config.strm_source_name)
            else:
                logger.warning("TgtoDrive /api/strm-sync/run 返回 HTTP %s", resp.status_code)
            return {
                "triggered": ok,
                "status_code": resp.status_code,
                "mode": "full" if full else "configured_sync",
                "confirmed": False,
                "response": data,
            }
        except Exception as exc:
            logger.error("调用 TgtoDrive /api/strm-sync/run 失败: %s", type(exc).__name__)
            return {"triggered": False, "error": str(exc)}

    def trigger_manual_folder_sync(
        self,
        folder_id: str,
        *,
        strm_dir: Optional[str] = None,
        wait: bool = True,
        timeout_sec: int = 300,
        progress=None,
    ) -> Dict[str, Any]:
        """Directly sync a Guangya `folder_id` into `<strm_dir>/<folder_name>` via `POST /api/manual-strm-sync/run`."""
        headers = self._auth_headers()
        target_strm_dir = strm_dir or self.config.container_strm_dir
        url = f"{self.base_url}/api/manual-strm-sync/run"
        payload = {
            "provider": "guangya",
            "folder_id": str(folder_id),
            "strm_dir": target_strm_dir,
        }
        try:
            resp = self._http.post(url, headers=headers, json=payload)
            data = _json_object_response(resp)
            ok = (
                resp.status_code in {200, 202}
                and data.get("success") is True
                and bool(data.get("task_id"))
            )
            task_id = str(data.get("task_id") or "")
            if not ok:
                logger.warning(
                    "TgtoDrive 直接目录同步请求未成功 (folder_id=%s, HTTP %d, content-type=%s, response_format=%s)",
                    folder_id,
                    resp.status_code,
                    resp.headers.get("content-type", ""),
                    data.get("_response_format", "json_object"),
                )
                return {
                    "triggered": False,
                    "folder_id": str(folder_id),
                    "status_code": resp.status_code,
                    "response": data,
                    "error": (
                        "TTD 返回非 JSON 响应"
                        if data.get("_response_format") in {"empty", "non_json", "unexpected_json_type"}
                        else str(data.get("message") or data.get("error") or "TTD 未确认接受 STRM 同步任务")
                    ),
                }

            logger.info("已提交 TgtoDrive 目录增量 STRM 同步 (folder_id=%s, task_id=%s)", folder_id, task_id)
            out: Dict[str, Any] = {
                "triggered": True,
                "folder_id": str(folder_id),
                "task_id": task_id,
                "response": data,
            }
            if wait and task_id:
                out["task_final"] = self.wait_for_manual_task(task_id, timeout_sec=timeout_sec, progress=progress)
            return out
        except Exception as exc:
            logger.error("调用 TgtoDrive /api/manual-strm-sync/run 异常: %s", type(exc).__name__)
            return {
                "triggered": False,
                "folder_id": str(folder_id),
                "error": f"请求 TTD 同步接口失败：{type(exc).__name__}",
            }

    def wait_for_manual_task(
        self, task_id: str, *, timeout_sec: int = 300, progress=None
    ) -> Dict[str, Any]:
        """Poll TTD task state with a monotonic deadline and bounded transient retries."""
        emit = progress or (lambda *args, **kwargs: None)
        headers = self._auth_headers()
        deadline = monotonic() + max(1, int(timeout_sec))
        last_progress = None

        while monotonic() < deadline:
            try:
                resp = self._http.get(
                    f"{self.base_url}/api/manual-strm-groups",
                    params={"provider": "guangya"},
                    headers=headers,
                    timeout=10.0,
                )
                if resp.status_code in {408, 429} or resp.status_code >= 500:
                    logger.warning("TTD 任务状态暂时不可用 (HTTP %s)", resp.status_code)
                else:
                    resp.raise_for_status()
                    data = resp.json() if resp.content else {}
                    if not isinstance(data, dict):
                        raise RuntimeError("TTD 任务状态响应格式异常")
                    tasks = data.get("tasks") or {}
                    if not isinstance(tasks, dict):
                        raise RuntimeError("TTD tasks 字段格式异常")
                    task = tasks.get(str(task_id))
                    if isinstance(task, dict):
                        status = str(task.get("status") or task.get("state") or "").lower()
                        running = task.get("running")
                        current = (
                            status, running, task.get("progress"),
                            task.get("processed"), task.get("total"),
                        )
                        if current != last_progress:
                            logger.info(
                                "[TTD] 任务 %s 状态=%s，进度=%s，已处理=%s，总数=%s",
                                task_id, status or "未返回", current[2], current[3], current[4],
                            )
                            emit(
                                "phase",
                                phase="TTD STRM 生成",
                                detail=f"任务 {task_id} · {status or '处理中'} · {current[3] or 0}/{current[4] or '?'}",
                            )
                            last_progress = current
                        if running is False or status in {
                            "completed", "success", "succeeded", "done", "finished",
                            "failed", "error", "cancelled", "canceled",
                        }:
                            return task
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in {408, 429} and status_code < 500:
                    raise RuntimeError(f"TTD 任务状态查询被拒绝：HTTP {status_code}") from exc
                logger.warning("TTD 任务状态接口暂时异常：HTTP %s", status_code)
            except (httpx.RequestError, ValueError) as exc:
                logger.warning("TTD 任务状态轮询暂时失败：%s", type(exc).__name__)
            except RuntimeError:
                raise
            remaining = deadline - monotonic()
            if remaining > 0:
                sleep(min(2.0, remaining))

        return {"status": "timeout", "task_id": str(task_id)}
