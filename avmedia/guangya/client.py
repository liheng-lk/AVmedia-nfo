"""Guangya Cloud filesystem service built on official APIs and guangyaclient."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from time import sleep, time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from guangyaclient import GuangyaClient

from avmedia.config import GuangyaConfig
from avmedia.guangya.auth import GuangyaAuthenticator

logger = logging.getLogger(__name__)


@dataclass
class GuangyaFileEntry:
    """Normalized file or directory node on Guangya Cloud."""

    file_id: str
    name: str
    parent_id: str
    size: int
    is_dir: bool
    file_type: int = 0
    raw: Optional[Dict[str, Any]] = None


def _extract_list_items(payload: Any) -> List[Dict[str, Any]]:
    """Extract list of file dicts from Guangya get_file_list response across API versions."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []

    # Unwrap outer {"data": ...} if present
    candidates = [payload]
    if isinstance(payload.get("data"), dict):
        candidates.insert(0, payload["data"])
    elif isinstance(payload.get("data"), list):
        return [x for x in payload["data"] if isinstance(x, dict)]

    for node in candidates:
        for key in ("list", "fileList", "files", "items", "records", "dataSource"):
            arr = node.get(key)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
    return []


def _normalize_entry(item: Dict[str, Any], default_parent_id: str = "") -> Optional[GuangyaFileEntry]:
    fid = str(
        item.get("fileId")
        or item.get("dirId")
        or item.get("id")
        or ""
    ).strip()
    name = str(
        item.get("fileName")
        or item.get("name")
        or item.get("dirName")
        or item.get("folderName")
        or ""
    ).strip()
    if not fid or not name:
        return None

    parent_id = str(item.get("parentId") if item.get("parentId") is not None else default_parent_id)
    size_raw = item.get("fileSize") if item.get("fileSize") is not None else item.get("size", 0)
    try:
        size = int(size_raw or 0)
    except (TypeError, ValueError):
        size = 0

    res_type = item.get("resType")
    file_type_raw = item.get("fileType") if item.get("fileType") is not None else item.get("type", 0)
    try:
        file_type = int(file_type_raw or 0)
    except (TypeError, ValueError):
        file_type = 0

    is_dir = bool(
        item.get("isDir") is True
        or item.get("isFolder") is True
        or res_type == 2
        or str(item.get("kind", "")).lower() in {"dir", "folder", "drive#folder"}
        or (file_type == 0 and size == 0 and res_type not in (1,) and "." not in name)
    )
    return GuangyaFileEntry(
        file_id=fid,
        name=name,
        parent_id=parent_id,
        size=size,
        is_dir=is_dir,
        file_type=file_type,
        raw=item,
    )


def _extract_dir_id_from_create(payload: Any) -> str:
    """Extract newly created directory ID from create_dir response."""
    if not isinstance(payload, dict):
        return ""
    nodes = [payload]
    if isinstance(payload.get("data"), dict):
        nodes.insert(0, payload["data"])
    for node in nodes:
        for key in ("fileId", "dirId", "folderId", "id"):
            val = node.get(key)
            if val not in (None, "", 0, False, True):
                return str(val).strip()
    return ""


def _extract_download_url(payload: Any) -> str:
    """Extract signed download URL from get_res_download_url response."""
    if not isinstance(payload, dict):
        return ""
    nodes = [payload]
    if isinstance(payload.get("data"), dict):
        nodes.insert(0, payload["data"])
    for node in nodes:
        for key in ("signedURL", "signedUrl", "downloadUrl", "download_url", "url"):
            val = node.get(key)
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                return val
    return ""


class GuangyaCloudService:
    """High-level wrapper over official GuangyaClient with pagination, path resolution, and rate limiting."""

    def __init__(
        self,
        config: GuangyaConfig,
        *,
        authenticator: Optional[GuangyaAuthenticator] = None,
        sdk_client: Optional[GuangyaClient] = None,
    ) -> None:
        self.config = config
        self.auth = authenticator or GuangyaAuthenticator(config)
        self._owns_auth = authenticator is None
        token = self.auth.ensure_valid_token() if self.auth.creds.is_configured else ""
        self.sdk = sdk_client or GuangyaClient(
            access_token=token,
            refresh_token=self.auth.creds.refresh_token or None,
            device_id=self.auth.creds.device_id or None,
        )
        self._owns_sdk = sdk_client is None
        self._last_req_ts = 0.0
        self._dir_cache: Dict[Tuple[str, str], str] = {}

    def close(self) -> None:
        if self._owns_sdk:
            self.sdk.close()
        if self._owns_auth:
            self.auth.close()

    def __enter__(self) -> "GuangyaCloudService":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _throttle_and_sync_token(self) -> None:
        if self.auth.creds.is_configured:
            fresh_token = self.auth.ensure_valid_token()
            if fresh_token and self.sdk.token != fresh_token:
                self.sdk.token = fresh_token
                self.sdk._client.headers["authorization"] = f"Bearer {fresh_token}"
            if self.auth.creds.refresh_token:
                self.sdk.refresh_token_value = self.auth.creds.refresh_token

        interval = self.config.request_interval_sec
        if interval > 0:
            elapsed = time() - self._last_req_ts
            if elapsed < interval:
                sleep(interval - elapsed)
        self._last_req_ts = time()

    def _call_with_retry(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        last_exc: Optional[Exception] = None
        attempts = max(1, self.config.max_retries + 1)
        for attempt in range(attempts):
            try:
                self._throttle_and_sync_token()
                result = fn(*args, **kwargs)
                # Sync refreshed token back to auth file if guangyaclient auto-refreshed on 401
                if self.sdk.token and self.sdk.token != self.auth.creds.access_token:
                    self.auth.creds.access_token = self.sdk.token
                    if self.sdk.refresh_token_value:
                        self.auth.creds.refresh_token = self.sdk.refresh_token_value
                    self.auth.save_credentials()
                return result
            except Exception as exc:
                last_exc = exc
                if attempt + 1 >= attempts:
                    break
                backoff = min(8.0, 0.6 * (2**attempt))
                logger.warning(
                    "Guangya API 调用异常 (%s/%s): %s，%.1fs 后重试...",
                    attempt + 1,
                    attempts,
                    type(exc).__name__,
                    backoff,
                )
                sleep(backoff)
        assert last_exc is not None
        raise last_exc

    def list_dir(self, parent_id: str = "", page_size: int = 100, *, strict: bool = False) -> List[GuangyaFileEntry]:
        """List all entries (folders + files) inside `parent_id` across all pages."""
        entries: List[GuangyaFileEntry] = []
        seen_ids: set[str] = set()
        page = 0
        pid_arg: Optional[str] = parent_id if parent_id else None

        while True:
            resp = self._call_with_retry(
                self.sdk.fs_files,
                parent_id=pid_arg,
                page=page,
                page_size=page_size,
            )
            if strict:
                candidates = [resp] + ([resp.get('data')] if isinstance(resp, dict) else [])
                valid = any(isinstance(node, list) or (isinstance(node, dict) and any(isinstance(node.get(key), list) for key in ('list','fileList','files','items','records','dataSource'))) for node in candidates)
                if not valid or (isinstance(resp, dict) and (resp.get('success') is False or resp.get('error'))):
                    raise RuntimeError('目录响应异常，拒绝清理')
            raw_items = _extract_list_items(resp)
            if strict and any(_normalize_entry(item, default_parent_id=parent_id) is None for item in raw_items):
                raise RuntimeError('目录条目异常，拒绝清理')
            if not raw_items:
                break

            new_count = 0
            for raw in raw_items:
                entry = _normalize_entry(raw, default_parent_id=parent_id)
                if entry and entry.file_id not in seen_ids:
                    seen_ids.add(entry.file_id)
                    entries.append(entry)
                    if entry.is_dir:
                        self._dir_cache[(parent_id, entry.name)] = entry.file_id
                    new_count += 1

            if strict and raw_items and new_count == 0:
                raise RuntimeError('目录分页重复，无法确认完整性')
            if len(raw_items) < page_size or new_count == 0:
                break
            page += 1

        return entries

    def walk_files(
        self,
        root_dir_id: str,
        *,
        skip_dir_ids: Optional[set[str]] = None,
        rel_prefix: str = "",
        on_dir=None,
    ) -> Iterator[Tuple[str, GuangyaFileEntry]]:
        """Recursively yield `(relative_dir_path, file_entry)` for all files under `root_dir_id`."""
        skip = skip_dir_ids or set()
        if root_dir_id and root_dir_id in skip:
            return

        children = self.list_dir(root_dir_id)
        subdirs: List[GuangyaFileEntry] = []
        for item in children:
            if item.is_dir:
                if item.file_id not in skip:
                    subdirs.append(item)
            else:
                yield (rel_prefix, item)

        for sub in subdirs:
            sub_rel = f"{rel_prefix}/{sub.name}".strip("/")
            if on_dir:
                on_dir(sub, sub_rel)
            yield from self.walk_files(sub.file_id, skip_dir_ids=skip, rel_prefix=sub_rel, on_dir=on_dir)

    @staticmethod
    def looks_like_dir_id(path_or_id: str) -> bool:
        s = path_or_id.strip()
        if not s or s.startswith("/"):
            return False
        return s.isdigit() and len(s) >= 6

    def resolve_dir_id(self, path_or_id: str, *, create_if_missing: bool = False) -> str:
        """Resolve either a numeric `fileId` or a slash path like `/待整理/子目录` to a `dir_id`."""
        spec = path_or_id.strip()
        if spec in {"", "/"}:
            return ""
        if self.looks_like_dir_id(spec):
            return spec

        segments = [seg.strip() for seg in spec.split("/") if seg.strip()]
        return self.ensure_dir_path(segments, root_parent_id="", create_if_missing=create_if_missing)

    def ensure_dir_path(
        self,
        segments: List[str],
        *,
        root_parent_id: str = "",
        create_if_missing: bool = True,
    ) -> str:
        """Resolve or create nested directories (`mkdir -p`) starting from `root_parent_id`."""
        current_id = root_parent_id
        for raw_seg in segments:
            seg = raw_seg.strip()
            if not seg:
                continue
            cache_key = (current_id, seg)
            if cache_key in self._dir_cache:
                current_id = self._dir_cache[cache_key]
                continue

            # Populate cache by listing current_id
            for entry in self.list_dir(current_id):
                if entry.is_dir:
                    self._dir_cache[(current_id, entry.name)] = entry.file_id

            if cache_key in self._dir_cache:
                current_id = self._dir_cache[cache_key]
                continue

            if not create_if_missing:
                raise FileNotFoundError(
                    f"光鸭云盘目录不存在: '{seg}' (parent_id={current_id or '根目录'})"
                )

            resp = self._call_with_retry(
                self.sdk.fs_create_dir,
                dir_name=seg,
                parent_id=current_id if current_id else None,
                fail_if_name_exist=True,
            )
            created_id = _extract_dir_id_from_create(resp)
            if not created_id:
                # Re-list in case directory already existed or response omitted ID
                for entry in self.list_dir(current_id):
                    if entry.is_dir and entry.name == seg:
                        created_id = entry.file_id
                        break
            if not created_id:
                raise RuntimeError(f"创建光鸭云盘目录失败: {seg}")

            self._dir_cache[cache_key] = created_id
            current_id = created_id

        return current_id

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """Rename a file on Guangya Cloud."""
        return self._call_with_retry(self.sdk.fs_rename, file_id=str(file_id), new_name=new_name)

    def _wait_task_if_needed(self, resp: Any, timeout_sec: float = 15.0) -> None:
        """If Guangya returns an async `data.taskId`, poll `get_task_status` until status >= 2."""
        if not isinstance(resp, dict) or not hasattr(self.sdk, "get_task_status"):
            return
        data = resp.get("data")
        task_id = str(data.get("taskId") or "").strip() if isinstance(data, dict) else ""
        if not task_id:
            return

        deadline = time() + timeout_sec
        while time() < deadline:
            sleep(0.4)
            try:
                st_resp = self._call_with_retry(self.sdk.get_task_status, task_id)
                st_data = st_resp.get("data") if isinstance(st_resp, dict) else None
                status = st_data.get("status") if isinstance(st_data, dict) else None
                if status in (2, "2", "completed", "success"):
                    return
                if status in (3, 4, "3", "4", "failed", "error"):
                    raise RuntimeError(f"光鸭后台文件操作任务失败 (taskId={task_id})")
            except RuntimeError:
                raise
            except Exception as exc:
                logger.debug("轮询光鸭任务状态异常 (taskId=%s): %s", task_id, type(exc).__name__)
        raise TimeoutError(f"光鸭文件操作未确认完成 (taskId={task_id})")

    def move_files(self, file_ids: List[str], target_parent_id: str) -> Dict[str, Any]:
        """Move one or more files into `target_parent_id` and wait for async completion."""
        resp = self._call_with_retry(
            self.sdk.fs_move,
            file_ids=[str(fid) for fid in file_ids],
            parent_id=target_parent_id if target_parent_id else None,
        )
        self._wait_task_if_needed(resp)
        return resp

    def delete_files(self, file_ids: List[str]) -> Dict[str, Any]:
        """Move one or more files into Guangya Cloud recycle bin."""
        resp = self._call_with_retry(
            self.sdk.fs_delete,
            file_ids=[str(fid) for fid in file_ids],
        )
        self._wait_task_if_needed(resp)
        return resp

    def get_download_url(self, file_id: str) -> str:
        """Obtain temporary signed direct download URL for a Guangya Cloud `file_id`."""
        resp = self._call_with_retry(self.sdk.download_url, file_id=str(file_id))
        url = _extract_download_url(resp)
        if not url:
            raise RuntimeError(f"未能获取到光鸭文件 {file_id} 的下载直链")
        return url
