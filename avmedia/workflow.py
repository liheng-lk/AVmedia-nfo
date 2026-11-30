"""High-level metadata branch orchestration for the AVmedia media workflow."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from avmedia.config import AppConfig
from avmedia.database import StateDatabase
from avmedia.integrations.mdcz import MDCzClient
from avmedia.scraper.pipeline import LocalStrmPipeline
from avmedia.ttd.client import extract_guangya_file_id, read_strm_url
from avmedia.utils.code_parser import parse_media_filename

logger = logging.getLogger(__name__)


def _safe_strm_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    resolved_root = root.resolve()
    excluded = {".ttd-strm-quarantine", ".quarantine", "@eaDir", "@Recycle", "#recycle", "lost+found"}
    result = []
    for path in root.rglob("*.strm"):
        try:
            relative = path.relative_to(root)
            if any(part in excluded or part.startswith(".") for part in relative.parts[:-1]):
                continue
            if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(resolved_root):
                result.append(path)
        except (OSError, ValueError):
            continue
    return sorted(result)


def _has_sibling_videos(path: Path) -> bool:
    return sum(1 for candidate in path.parent.glob("*.strm") if candidate.is_file() and not candidate.is_symlink()) > 1


def _find_nfo(path: Path) -> Optional[Path]:
    candidates = (path.with_suffix(".nfo"),) if _has_sibling_videos(path) else (path.with_suffix(".nfo"), path.parent / "movie.nfo")
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _find_poster(path: Path) -> Optional[Path]:
    candidates = (path.parent / f"{path.stem}-poster.jpg",) if _has_sibling_videos(path) else (
        path.parent / "poster.jpg", path.parent / f"{path.stem}-poster.jpg",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def classify_strm(path: Path, config: AppConfig, db: StateDatabase) -> Dict[str, Any]:
    try:
        url = read_strm_url(path)
    except Exception:
        url = ""
    file_id = extract_guangya_file_id(url)
    manifest = db.lookup_manifest(file_id=file_id) if file_id else None
    parsed = parse_media_filename(path.name, fc2_prefix_style=config.organize.fc2_prefix_style,
                                  custom_regexes=config.organize.custom_code_regexes)
    if not parsed.is_coded:
        parsed = parse_media_filename(f"{path.parent.name}.strm",
                                       fc2_prefix_style=config.organize.fc2_prefix_style,
                                       custom_regexes=config.organize.custom_code_regexes)
    if not parsed.is_coded and manifest and manifest.get("code"):
        parsed = parse_media_filename(f"{manifest['code']}.strm",
                                      fc2_prefix_style=config.organize.fc2_prefix_style,
                                      custom_regexes=config.organize.custom_code_regexes)
    nfo_path, poster_path = _find_nfo(path), _find_poster(path)
    return {"path": str(path), "file_id": file_id, "code": parsed.code or "",
            "is_coded": bool(parsed.is_coded), "original_name": (manifest or {}).get("original_name", path.name),
            "has_nfo": nfo_path is not None, "nfo_path": str(nfo_path) if nfo_path else "",
            "has_poster": poster_path is not None, "poster_path": str(poster_path) if poster_path else "",
            "status": "ready" if nfo_path and poster_path else "metadata_missing"}


class MetadataWorkflow:
    """Dispatch coded media to MDCz and uncoded media to FFmpeg/FFprobe."""

    def __init__(self, config: AppConfig, db: StateDatabase) -> None:
        self.config, self.db = config, db

    def inventory(self) -> Dict[str, Any]:
        root = Path(self.config.scraper.strm_library_dir).resolve()
        items = [classify_strm(path, self.config, self.db) for path in _safe_strm_files(root)]
        coded = [item for item in items if item["is_coded"]]
        uncoded = [item for item in items if not item["is_coded"]]
        return {"root": str(root), "total": len(items), "coded": len(coded), "uncoded": len(uncoded),
                "coded_ready": sum(item["status"] == "ready" for item in coded),
                "uncoded_ready": sum(item["status"] == "ready" for item in uncoded),
                "coded_missing": sum(item["status"] != "ready" for item in coded),
                "uncoded_missing": sum(item["status"] != "ready" for item in uncoded),
                "items": items}

    def run(self, *, cloud_url_resolver=None, progress=None, incremental: bool = True) -> Dict[str, Any]:
        emit = progress or (lambda *args, **kwargs: None)
        inventory = self.inventory()
        root = Path(inventory["root"])
        coded_dir = root / self.config.scraper.coded_subdir
        coded_items = [item for item in inventory["items"] if item["is_coded"]]
        uncoded_items = [item for item in inventory["items"] if not item["is_coded"]]
        result: Dict[str, Any] = {
            "inventory": {key: inventory[key] for key in ("total", "coded", "uncoded")},
            "mdcz": {"status": "not_needed", "submitted": False, "confirmed": True},
            "ffmpeg": {"total": len(uncoded_items), "success": 0, "skipped": 0, "errors": 0},
            "outputs_written": False,
            "no_work": not bool(inventory["total"]),
        }

        if coded_items:
            emit("phase", phase="有效番号 · MDCz", detail=f"提交 {len(coded_items)} 个 STRM")
            try:
                if not all(Path(item["path"]).resolve().is_relative_to(coded_dir.resolve()) for item in coded_items):
                    result["mdcz"] = {
                        "status": "invalid_layout", "submitted": False, "confirmed": False,
                        "error": f"有番号 STRM 必须位于 {self.config.scraper.coded_subdir} 子目录内；请先完成 TTD 目录同步",
                    }
                elif not self.config.mdcz.enabled:
                    result["mdcz"] = {
                        "status": "not_configured", "submitted": False, "confirmed": False,
                        "error": "存在有效番号资源，但 MDCz 尚未启用",
                    }
                else:
                    with MDCzClient(self.config.mdcz) as client:
                        health = client.test_connection()
                        if not health.get("ok"):
                            result["mdcz"] = {
                                "status": "connection_error", "submitted": False, "confirmed": False,
                                "error": health.get("message"),
                            }
                        else:
                            mdc_path = client.map_path(coded_dir, root)
                            submission = client.start_scrape(mdc_path)
                            task = submission.get("task") if isinstance(submission.get("task"), dict) else None
                            if submission.get("duplicate"):
                                ready = all(item["has_nfo"] and item["has_poster"] for item in coded_items)
                                result["mdcz"] = {
                                    "status": "already_processed" if ready else "duplicate_unverified",
                                    "submitted": False, "duplicate": True, "confirmed": bool(ready),
                                    "path": mdc_path,
                                    "message": "MDCz 判定为重复资源；" + (
                                        "本地 NFO 与海报完整" if ready
                                        else "本地元数据尚不完整，请检查 MDCz 媒体库和任务记录"
                                    ),
                                }
                            elif not task or not task.get("id"):
                                result["mdcz"] = {
                                    "status": "submit_error", "submitted": False, "confirmed": False,
                                    "error": "MDCz 未返回任务 ID", "response": submission,
                                }
                            else:
                                task_id = str(task["id"])
                                final = client.wait_for_task(task_id, progress=emit)
                                status = str(final.get("status") or "").lower()
                                errors = final.get("errors") or []
                                result["mdcz"] = {
                                    "status": status, "submitted": True,
                                    "confirmed": status == "completed" and not errors,
                                    "task_id": task_id, "path": mdc_path,
                                    "summary": final.get("summary", ""), "errors": errors,
                                }
            except Exception as exc:
                logger.exception("MDCz 有番号刮削阶段失败")
                result["mdcz"] = {
                    "status": "error", "submitted": False, "confirmed": False, "error": str(exc),
                }

            for item in coded_items:
                path = Path(item["path"])
                nfo_path = _find_nfo(path)
                poster_path = _find_poster(path)
                has_nfo, has_poster = nfo_path is not None, poster_path is not None
                status = "ok" if has_nfo and has_poster else "partial" if has_nfo or has_poster else "error"
                try:
                    self.db.upsert_strm_record(
                        strm_path=path, strm_mtime=path.stat().st_mtime,
                        strm_url=read_strm_url(path), file_id=item["file_id"], code=item["code"],
                        is_coded=True, status=status, title=path.stem,
                        nfo_path=str(nfo_path) if nfo_path else "",
                        poster_path=str(poster_path) if poster_path else "",
                        error_msg="" if status == "ok" else "MDCz 输出资产不完整",
                    )
                except Exception:
                    logger.exception("记录 MDCz 输出状态失败：%s", path)
            result["mdcz"]["nfo_ready"] = sum(_find_nfo(Path(item["path"])) is not None for item in coded_items)
            result["mdcz"]["poster_ready"] = sum(_find_poster(Path(item["path"])) is not None for item in coded_items)
            result["mdcz"]["assets_complete"] = (
                result["mdcz"]["nfo_ready"] == len(coded_items)
                and result["mdcz"]["poster_ready"] == len(coded_items)
            )
            result["mdcz"]["confirmed"] = bool(result["mdcz"].get("confirmed")) and result["mdcz"]["assets_complete"]
            result["outputs_written"] = bool(result["mdcz"].get("submitted") and result["mdcz"].get("status") == "completed")
            emit(
                "result", file="有番号媒体",
                status="success" if result["mdcz"]["confirmed"] else "error",
                action="MDCz 刮削",
                detail=result["mdcz"].get("message") or result["mdcz"].get("error") or result["mdcz"].get("status", ""),
            )

        if uncoded_items:
            emit("phase", phase="无有效番号 · FFmpeg/FFprobe", detail=f"处理 {len(uncoded_items)} 个 STRM")
            try:
                with LocalStrmPipeline(self.config, self.db, guangya_url_resolver=cloud_url_resolver) as pipe:
                    result["ffmpeg"] = pipe.run_outputs(
                        "uncoded", overwrite=not incremental, progress=emit,
                    )
            except Exception as exc:
                logger.exception("FFmpeg 无番号媒体处理阶段失败")
                result["ffmpeg"]["errors"] = 1
                result["ffmpeg"]["error"] = str(exc)
            result["outputs_written"] = result["outputs_written"] or result["ffmpeg"].get("success", 0) > 0

        result["confirmed"] = (
            bool(result["mdcz"].get("confirmed"))
            and result["ffmpeg"].get("errors", 0) == 0
        )
        result["partial"] = bool(result["outputs_written"]) and not result["confirmed"]
        result["errors"] = int(result["ffmpeg"].get("errors", 0)) + (
            0 if result["mdcz"].get("confirmed") else (1 if coded_items else 0)
        )
        return result
