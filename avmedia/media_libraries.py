"""Media-library configuration validation helpers.

These helpers deliberately validate AVmedia-visible paths only. Paths inside
TTD, MDCz and Emby containers are separate namespaces and must be checked
through service-specific diagnostics rather than compared as host paths.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any


LOCAL_PATH_FIELDS = (
    "strm_staging_dir",
    "strm_source_dir",
    "media_output_dir",
)
SERVICE_PATH_FIELDS = (
    "ttd_container_dir",
    "mdcz_media_root",
    "emby_media_path",
)


def _is_nested(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def _cloud_path(value: str) -> PurePosixPath | None:
    value = value.strip()
    if not value.startswith("/"):
        return None  # Cloud provider file/folder ID, not a POSIX path.
    return PurePosixPath("/" + "/".join(part for part in value.split("/") if part))


def validate_media_library(library: Any) -> dict[str, Any]:
    """Validate one media-library model/dict and return its normalized payload."""
    data = library.model_dump(mode="json") if hasattr(library, "model_dump") else dict(library)

    library_id = str(data.get("id") or "").strip()
    name = str(data.get("name") or "").strip()
    if not library_id:
        raise ValueError("媒体库 ID 不能为空")
    if not name:
        raise ValueError("媒体库名称不能为空")

    cloud_sources = [str(item).strip() for item in data.get("cloud_source_dirs", []) if str(item).strip()]
    if len(cloud_sources) != len(set(cloud_sources)):
        raise ValueError("云端来源目录不能重复")

    archive = str(data.get("cloud_archive_dir") or "").strip()
    if cloud_sources and not archive:
        raise ValueError("配置了云端来源目录时，必须设置云端归档目录")

    archive_path = _cloud_path(archive) if archive else None
    for source in cloud_sources:
        source_path = _cloud_path(source)
        if source_path is not None and archive_path is not None:
            if source_path == archive_path or source_path in archive_path.parents or archive_path in source_path.parents:
                raise ValueError("云端来源目录与归档目录不能相同或互相嵌套")

    resolved: dict[str, Path] = {}
    for field in LOCAL_PATH_FIELDS + SERVICE_PATH_FIELDS:
        value = str(data.get(field) or "").strip()
        if not value:
            raise ValueError(f"{field} 不能为空")
        path = Path(value)
        if not path.is_absolute():
            raise ValueError(f"{field} 必须是对应容器内的绝对路径")
        if path == Path("/"):
            raise ValueError(f"{field} 不能配置为文件系统根目录")
        resolved[field] = path.resolve(strict=False)

    staging = resolved["strm_staging_dir"]
    source = resolved["strm_source_dir"]
    output = resolved["media_output_dir"]

    # Current workflow has one authoritative STRM input: the TTD staging tree.
    # Keep the legacy field as an explicit alias, never as an unused second path.
    if source != staging:
        raise ValueError("当前工作流的 STRM 整理来源必须与 TTD 中间库相同")
    if _is_nested(staging, output):
        raise ValueError("STRM 中间目录与最终媒体目录不能相同或互相嵌套")

    data["strm_source_dir"] = data["strm_staging_dir"]

    data["id"] = library_id
    data["name"] = name
    data["cloud_source_dirs"] = cloud_sources
    data["cloud_archive_dir"] = archive
    return data


def legacy_media_library(cfg: Any) -> dict[str, Any]:
    """Build a backward-compatible default library from the existing global config."""
    return {
        "id": "default",
        "name": "默认媒体库",
        "enabled": True,
        "cloud_source_dirs": list(cfg.organize.source_dirs),
        "cloud_archive_dir": cfg.organize.target_root_dir,
        "strm_staging_dir": cfg.scraper.strm_library_dir,
        "strm_source_dir": cfg.scraper.strm_library_dir,
        "media_output_dir": cfg.scraper.final_media_dir,
        "ttd_container_dir": cfg.tgtodrive.container_strm_dir,
        "mdcz_media_root": cfg.mdcz.media_root,
        "emby_media_path": cfg.emby.media_path,
    }
}


def apply_media_library_to_config(cfg: Any, library: Any) -> Any:
    """Apply a selected library to the legacy single-workflow runtime config."""
    data = validate_media_library(library)
    cfg.organize.source_dirs = list(data["cloud_source_dirs"])
    cfg.organize.target_root_dir = data["cloud_archive_dir"]
    cfg.scraper.strm_library_dir = data["strm_staging_dir"]
    cfg.scraper.final_media_dir = data["media_output_dir"]
    cfg.tgtodrive.strm_output_dir = data["strm_staging_dir"]
    cfg.tgtodrive.container_strm_dir = data["ttd_container_dir"]
    cfg.mdcz.media_root = data["mdcz_media_root"]
    cfg.emby.media_path = data["emby_media_path"]
    cfg.active_media_library_id = data["id"]
    cfg.ui_managed_settings = True
    return cfg
