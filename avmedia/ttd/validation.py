"""Validate that TTD-generated STRM files match the organizer's cloud-file manifest."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from avmedia.database import StateDatabase
from avmedia.ttd.client import extract_guangya_file_id, read_strm_url


def validate_strm_manifest(
    root: str | Path,
    db: StateDatabase,
    *,
    coded_dir: str = "有番号",
    uncoded_dir: str = "无番号",
    expected_file_ids: set[str] | None = None,
) -> Dict[str, Any]:
    """Ensure every STRM maps one-to-one to a classified, metadata-verified cloud file."""
    root = Path(root).resolve()
    if not root.is_dir():
        return {"ok": False, "total": 0, "valid": 0, "errors": 1,
                "issues": [{"file": str(root), "reason": "STRM 中间目录不存在"}]}
    issues: List[Dict[str, str]] = []
    seen: Dict[str, str] = {}
    files = sorted(path for path in root.rglob("*.strm")
                   if path.is_file() and not path.is_symlink()
                   and path.resolve().is_relative_to(root))
    valid = 0
    valid_ids: set[str] = set()
    for path in files:
        relative = path.relative_to(root)
        file_id = ""
        reason = ""
        try:
            if not relative.parts or relative.parts[0] not in {coded_dir, uncoded_dir}:
                raise ValueError("STRM 不在有番号/无番号分类目录内")
            url = read_strm_url(path)
            file_id = extract_guangya_file_id(url)
            if not url or not file_id:
                raise ValueError("STRM 播放地址无效或无法解析光鸭 file_id")
            if file_id in seen:
                raise ValueError(f"光鸭 file_id 重复，已对应 {seen[file_id]}")
            seen[file_id] = str(path)
            manifest = db.lookup_manifest(file_id=file_id)
            if not manifest:
                raise ValueError("找不到对应的网盘整理记录，无法确认来源文件")
            status = str(manifest.get("metadata_status") or "")
            code = str(manifest.get("code") or "")
            expected = coded_dir if code and status == "matched" else uncoded_dir
            if relative.parts[0] != expected:
                raise ValueError(
                    f"分类与网盘整理记录不一致：当前 {relative.parts[0]}，应为 {expected}"
                )
            if status == "error":
                raise ValueError("番号元数据查询失败，禁止进入后续处理")
            valid_ids.add(file_id)
            valid += 1
        except Exception as exc:
            reason = str(exc)
            issues.append({"file": str(path), "file_id": file_id, "reason": reason})
    if expected_file_ids is not None:
        missing_ids = sorted(set(expected_file_ids) - valid_ids)
        for missing_id in missing_ids:
            issues.append({"file": "", "file_id": missing_id,
                           "reason": "网盘整理清单中的文件尚未生成对应 STRM"})
    return {"ok": not issues, "total": len(files), "valid": valid,
            "expected": len(expected_file_ids) if expected_file_ids is not None else None,
            "missing_expected": max(0, len(expected_file_ids or set()) - len(valid_ids)),
            "errors": len(issues), "issues": issues[-200:]}
