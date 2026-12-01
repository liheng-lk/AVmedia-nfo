"""Stage 3 & 4: Local STRM scraping pipeline (Coded + Uncoded branches) & Emby refresh."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import re
import shutil
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

import httpx

from avmedia.config import AppConfig
from avmedia.database import StateDatabase
from avmedia.scraper.aggregator import MetadataAggregator
from avmedia.scraper.artwork import ArtworkManager
from avmedia.scraper.models import MovieMetadata
from avmedia.scraper.nfo import build_coded_nfo_xml, build_uncoded_nfo_xml, write_nfo_file
from avmedia.scraper.screenshot import ScreenshotExtractor
from avmedia.ttd.client import extract_guangya_file_id, read_strm_url
from avmedia.utils.code_parser import (
    ParsedMediaCode,
    format_coded_filename,
    parse_media_filename,
)

logger = logging.getLogger(__name__)


@dataclass
class ScrapeItemResult:
    """Result of processing a single `.strm` file."""

    strm_path: str
    code: str
    is_coded: bool
    status: str  # "ok" | "skipped" | "error"
    title: str = ""
    nfo_path: str = ""
    poster_path: str = ""
    fanart_path: str = ""
    detail: str = ""


@dataclass
class ScrapeReport:
    """Summary of a Stage 3 Local STRM Scrape run."""

    incremental: bool
    scanned_strm: int = 0
    coded_scraped: int = 0
    uncoded_processed: int = 0
    skipped: int = 0
    errors: int = 0
    emby_refreshed: bool = False
    items: List[ScrapeItemResult] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "incremental": self.incremental,
            "scanned_strm": self.scanned_strm,
            "coded_scraped": self.coded_scraped,
            "uncoded_processed": self.uncoded_processed,
            "skipped": self.skipped,
            "errors": self.errors,
            "emby_refreshed": self.emby_refreshed,
            "items": [i.__dict__ for i in self.items[-200:]],
        }


class LocalStrmPipeline:
    """Orchestrates Stage 3 local `.strm` scraping, artwork generation, and Emby NFO output.

    Core constraint enforced:
    - Operates strictly on local `.strm` directory (`strm_library_dir`).
    - Never modifies or downloads full source videos on Guangya Cloud.
    """

    def __init__(
        self,
        config: AppConfig,
        db: StateDatabase,
        *,
        aggregator: Optional[MetadataAggregator] = None,
        artwork: Optional[ArtworkManager] = None,
        screenshot: Optional[ScreenshotExtractor] = None,
        guangya_url_resolver: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.config = config
        self.guangya_url_resolver = guangya_url_resolver
        self.scfg = config.scraper
        self.db = db
        self._owns_agg = aggregator is None
        self.aggregator = aggregator or MetadataAggregator(self.scfg)
        self._owns_art = artwork is None
        self.artwork = artwork or ArtworkManager(self.scfg)
        self.screenshot = screenshot or ScreenshotExtractor(
            self.scfg,
            config.tgtodrive,
            guangya_url_resolver=guangya_url_resolver,
        )

    def close(self) -> None:
        if self._owns_agg:
            self.aggregator.close()
        if self._owns_art:
            self.artwork.close()

    def __enter__(self) -> "LocalStrmPipeline":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def run(self, *, incremental: Optional[bool] = None, progress=None, scope: str = 'all') -> ScrapeReport:
        """Scan `strm_library_dir` and process all `.strm` files."""
        inc = self.scfg.incremental if incremental is None else incremental
        report = ScrapeReport(incremental=inc)
        emit = progress or (lambda *args, **kwargs: None)
        emit('phase', phase='STRM 刮削', detail='扫描本地媒体库')

        if not self.scfg.enabled:
            logger.info("阶段三（本地 STRM 刮削）已在配置中禁用，跳过执行。")
            return report

        lib_root = Path(self.scfg.strm_library_dir)
        if not lib_root.exists():
            logger.warning("本地 STRM 目录尚不存在，自动创建: %s", lib_root)
            lib_root.mkdir(parents=True, exist_ok=True)
            return report

        if scope not in {"all", "coded", "uncoded"}:
            raise ValueError("未知刮削范围")
        strm_files = sorted(path for path in lib_root.rglob("*.strm") if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(lib_root.resolve()))
        if scope != "all":
            strm_files = [path for path in strm_files if self._detect_code_and_manifest(path, extract_guangya_file_id(read_strm_url(path)))[0].is_coded == (scope == "coded")]
        emit("total", total=len(strm_files))
        logger.info("在 %s 发现 %d 个本地 STRM 文件 (incremental=%s)", lib_root, len(strm_files), inc)

        changed_count = 0
        today_str = datetime.now().strftime("%Y%m%d")
        max_workers = 1 if self.scfg.organize_loose_strm else max(1, self.scfg.max_workers)
        logger.info("启动并发刮削 (max_workers=%d)", max_workers)

        def _safe_process(strm_file: Path) -> ScrapeItemResult:
            emit('start', key=str(strm_file), file=str(strm_file))
            logger.info('[STRM] 开始处理：%s', strm_file)
            if not strm_file.exists():
                return ScrapeItemResult(strm_path=str(strm_file), code="", is_coded=False, status="skipped", detail="file missing")
            return self._process_single_strm(
                strm_file=strm_file,
                lib_root=lib_root,
                incremental=inc,
                today_str=today_str,
            )

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(_safe_process, f): f for f in strm_files}
            for fut in as_completed(futures):
                res = fut.result()
                report.scanned_strm += 1
                report.items.append(res)
                result_status = 'error' if res.status == 'error' else 'skipped' if res.status == 'skipped' else 'success'
                emit('result', key=str(futures[fut]), file=str(futures[fut]), status=result_status, action='刮削', target=res.strm_path, detail=res.detail, poster=res.poster_path, nfo=res.nfo_path)
                logger.info('[STRM %d/%d] %s：%s %s', report.scanned_strm, len(strm_files), res.status, res.strm_path, res.detail)
                if res.status == "skipped":
                    report.skipped += 1
                elif res.status == "ok":
                    changed_count += 1
                    if res.is_coded:
                        report.coded_scraped += 1
                    else:
                        report.uncoded_processed += 1
                else:
                    report.errors += 1

        if changed_count > 0 and self.config.emby.enabled:
            report.emby_refreshed = self.notify_emby_refresh()

        logger.info(
            "本地 STRM 刮削完成: 扫描=%d, 有番号刮削=%d, 无番号处理=%d, 增量跳过=%d, 错误=%d",
            report.scanned_strm,
            report.coded_scraped,
            report.uncoded_processed,
            report.skipped,
            report.errors,
        )
        return report

    def publish_strm_to_final(self, *, progress=None) -> Dict[str, object]:
        """Atomically publish verified STRM files from the TTD staging tree to the final Emby tree.

        Only STRM files are copied. Source staging files are never moved or deleted.
        If a STRM URL changes, stale NFO/artwork in the destination folder is invalidated.
        """
        source_root = Path(self.scfg.strm_library_dir).resolve()
        final_root = Path(self.scfg.final_media_dir).resolve()
        emit = progress or (lambda *args, **kwargs: None)
        if source_root == final_root or source_root in final_root.parents or final_root in source_root.parents:
            raise ValueError("STRM 中间目录与最终媒体目录不能相同或互相嵌套")
        if not source_root.is_dir():
            raise FileNotFoundError(f"STRM 中间目录不存在：{source_root}")
        final_root.mkdir(parents=True, exist_ok=True)
        categories = {self.scfg.coded_subdir, self.scfg.uncoded_subdir}
        files = sorted(path for path in source_root.rglob("*.strm")
                       if path.is_file() and not path.is_symlink()
                       and path.resolve().is_relative_to(source_root))
        counts = {"total": len(files), "processed": 0, "created": 0, "updated": 0,
                  "skipped": 0, "errors": 0}
        items = []
        emit("phase", phase="发布 STRM 到最终媒体库", detail="校验播放地址与光鸭 file_id")
        emit("total", total=len(files))
        for index, source in enumerate(files, 1):
            relative = source.relative_to(source_root)
            status, detail = "error", ""
            target = final_root / relative
            emit("start", key=str(source), file=str(source))
            file_id = ""
            try:
                if not relative.parts or relative.parts[0] not in categories:
                    raise ValueError("STRM 不在有番号/无番号分类目录内")
                url = read_strm_url(source)
                file_id = extract_guangya_file_id(url)
                if not url or not file_id:
                    raise ValueError("STRM 播放地址为空或无法解析光鸭 file_id")
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.resolve().is_relative_to(final_root):
                    raise ValueError("目标路径越界，拒绝写入")
                if target.is_symlink():
                    raise ValueError("目标 STRM 是符号链接，拒绝覆盖")
                content = source.read_bytes()
                previous = target.read_bytes() if target.is_file() else None
                if previous == content:
                    status, detail = "skipped", "STRM 内容未变化"
                    counts["skipped"] += 1
                else:
                    temporary = target.with_name(target.name + ".avmedia-tmp")
                    if temporary.exists() or temporary.is_symlink():
                        temporary.unlink()
                    temporary.write_bytes(content)
                    temporary.replace(target)
                    if previous is None:
                        counts["created"] += 1
                        detail = "已发布新 STRM"
                    else:
                        counts["updated"] += 1
                        detail = "播放地址已变化，已更新 STRM 并清理过期元数据"
                        for stale in (target.with_suffix(".nfo"), target.parent / "poster.jpg",
                                      target.parent / "fanart.jpg", target.parent / "movie.nfo"):
                            if stale.is_file() and not stale.is_symlink():
                                stale.unlink()
                    status = "success"
            except Exception as exc:
                detail = str(exc)
                counts["errors"] += 1
                logger.warning("[最终媒体库] 发布失败 %s: %s", source, exc)
            counts["processed"] += 1
            item = {"source": str(source), "target": str(target), "file_id": file_id,
                    "status": status, "detail": detail}
            items.append(item)
            emit("result", key=str(source), file=str(source), target=str(target),
                 status="error" if status == "error" else "skipped" if status == "skipped" else "success",
                 action="发布 STRM", detail=detail)
            logger.info("[最终媒体库 %d/%d] %s：%s", index, len(files), status, target)
        return {**counts, "source_root": str(source_root), "final_root": str(final_root),
                "items": items[-200:]}

    def run_outputs(self, mode: str, *, overwrite: bool = False, progress=None,
                    root_dir: Optional[str | Path] = None) -> Dict[str, object]:
        """Generate only requested output, without moving or renaming source STRM files."""
        if mode not in {"poster", "nfo", "uncoded"}:
            raise ValueError("未知输出类型")
        root = Path(root_dir or self.scfg.strm_library_dir).resolve()
        emit = progress or (lambda *args, **kwargs: None)
        label = {"poster":"海报截图","nfo":"NFO 生成","uncoded":"无番号 · 网盘直链提取"}[mode]
        emit("phase", phase=label, detail="扫描本地媒体库")
        if not root.is_dir():
            raise FileNotFoundError("STRM 媒体库目录不存在")
        files = sorted(path for path in root.rglob("*.strm")
                       if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root))
        if mode == "uncoded":
            files = [path for path in files if not self._detect_code_and_manifest(path, extract_guangya_file_id(read_strm_url(path)), root_dir=root)[0].is_coded]
        counts = {"total": len(files), "processed": 0, "success": 0, "skipped": 0, "errors": 0}
        items = []
        emit("total", total=len(files))
        logger.info("[%s] 共 %d 个 STRM", label, len(files))
        # Sequential processing avoids concurrent writes to folder-scoped posters.
        for index, path in enumerate(files, 1):
            status, detail = "error", ""
            target = path.parent / "poster.jpg" if mode == "poster" else path.with_suffix(".nfo")
            emit("start", file=str(path))
            logger.info("[%s %d/%d] 开始：%s", label, index, len(files), path)
            try:
                if target.is_symlink():
                    raise ValueError("拒绝写入符号链接")
                if mode == "uncoded":
                    nfo, poster = path.with_suffix(".nfo"), path.parent / "poster.jpg"
                    if nfo.is_symlink() or poster.is_symlink() or len(list(path.parent.glob("*.strm"))) > 1:
                        raise ValueError("不安全的输出位置或同目录存在多个 STRM")
                    if nfo.exists() and poster.exists() and not overwrite:
                        status, detail = "skipped", "NFO 与海报已存在"
                    else:
                        url = read_strm_url(path)
                        fid = extract_guangya_file_id(url)
                        direct = ""
                        _, manifest = self._detect_code_and_manifest(path, fid, root_dir=root)
                        title = Path(str(manifest["original_name"])).stem if manifest and manifest.get("original_name") else path.stem
                        if self.scfg.guangya_direct_url_fallback and fid and self.guangya_url_resolver:
                            try:
                                direct = self.guangya_url_resolver(fid)
                            except Exception:
                                logger.warning("网盘直链获取失败，尝试原 STRM 链接")
                        source_url = direct or url
                        media_info = self.screenshot.probe_media_info(source_url)
                        if not any(media_info.get(key) for key in ("duration_sec", "video_codec", "width", "height", "audio_codec")):
                            raise RuntimeError("ffprobe 未提取到有效媒体参数，未生成不完整的无番号 NFO")
                        if overwrite or not nfo.exists():
                            xml = build_uncoded_nfo_xml(title=title, unique_key=str(path.relative_to(root).with_suffix("")),
                                                        default_plot=self.scfg.unknown_default_plot,
                                                        pending_tag=self.scfg.unknown_pending_tag, lockdata=self.scfg.nfo_lockdata,
                                                        media_info=media_info)
                            write_nfo_file(xml, nfo)
                        if overwrite or not poster.exists():
                            shot = self.screenshot.extract_poster(source_url, poster, copy_as_fanart=False)
                            if not shot and direct and url != direct:
                                shot = self.screenshot.extract_poster(url, poster, copy_as_fanart=False)
                            if not shot:
                                raise RuntimeError("NFO 已保留，但截图失败，请检查网盘直链或 TTD 播放")
                        self.db.upsert_pending_unknown(strm_path=path, folder_path=path.parent, folder_name=path.parent.name,
                            original_title=title, strm_url=url, file_id=fid, poster_path=str(poster), nfo_path=str(nfo), status="pending")
                        status, detail = "success", "基础 NFO 与海报已生成"
                elif target.exists() and not overwrite:
                    status, detail = "skipped", "输出已存在"
                else:
                    url = read_strm_url(path)
                    fid = extract_guangya_file_id(url)
                    parsed, manifest = self._detect_code_and_manifest(path, fid, root_dir=root)
                    if mode == "poster":
                        if not url:
                            raise ValueError("STRM 播放地址为空")
                        if len(list(path.parent.glob("*.strm"))) > 1:
                            raise ValueError("同目录有多个 STRM，请先整理为独立目录，避免海报互相覆盖")
                        shot = self.screenshot.extract_poster(url, target, copy_as_fanart=False)
                        if not shot:
                            raise RuntimeError("FFmpeg 截图失败，请检查播放直链")
                    elif parsed.is_coded:
                        assert parsed.code
                        meta = self.aggregator.scrape(parsed.code, category=parsed.category)
                        if meta is None:
                            meta = MovieMetadata(code=parsed.code, title=parsed.code, source="fallback", category=parsed.category)
                        tags = []
                        if parsed.has_chinese_sub or (manifest and manifest.get("has_chinese_sub")):
                            tags.append("中文字幕")
                        if parsed.is_uncensored_leak:
                            tags.append("无码流出")
                        xml = build_coded_nfo_xml(meta, title_template=self.scfg.nfo_title_template,
                                                  lockdata=self.scfg.nfo_lockdata, extra_tags=tags)
                        write_nfo_file(xml, target)
                    else:
                        title = Path(str(manifest["original_name"])).stem if manifest and manifest.get("original_name") else path.stem
                        xml = build_uncoded_nfo_xml(title=title, unique_key=str(path.relative_to(root).with_suffix("")),
                                                    default_plot=self.scfg.unknown_default_plot,
                                                    pending_tag=self.scfg.unknown_pending_tag, lockdata=self.scfg.nfo_lockdata)
                        write_nfo_file(xml, target)
                    status, detail = "success", str(target)
            except Exception as exc:
                detail = str(exc)
            counts["processed"] += 1
            counts[{"success": "success", "skipped": "skipped", "error": "errors"}[status]] += 1
            item = {"file": str(path), "status": status, "action": label, "target": str(target), "detail": detail}
            items.append(item)
            emit("result", **item)
            logger.log(logging.WARNING if status == "error" else logging.INFO,
                       "[%s %d/%d] %s：%s | %s", label, index, len(files), status, path, detail)
        logger.info("[%s] 完成：成功 %d，跳过 %d，失败 %d", label, counts["success"], counts["skipped"], counts["errors"])
        return {**counts, "mode": mode, "overwrite": overwrite, "items": items[-200:]}

    def _detect_code_and_manifest(
        self, strm_file: Path, file_id: str, *, root_dir: Optional[str | Path] = None
    ) -> tuple[ParsedMediaCode, Optional[Dict[str, object]]]:
        """Resolve AV code and Stage 1 manifest metadata from STRM filename, folder, or `file_id`."""
        manifest = self.db.lookup_manifest(
            file_id=file_id,
            folder_name=strm_file.parent.name,
        )
        parsed = parse_media_filename(
            strm_file.name,
            fc2_prefix_style=self.config.organize.fc2_prefix_style,
            custom_regexes=self.config.organize.custom_code_regexes,
        )
        # Stage 1 may have parsed a syntactically valid but unverified candidate.
        # Preserve that classification across the STRM hand-off using the file-id manifest.
        library_root = Path(root_dir or self.scfg.strm_library_dir).resolve()
        try:
            relative_parts = strm_file.resolve().relative_to(library_root).parts
        except ValueError:
            relative_parts = ()
        # The top-level Stage 1 category is authoritative. A filename that happens
        # to contain a code-like token inside 无番号 must not be reclassified.
        force_uncoded = bool(
            (relative_parts and relative_parts[0] == self.scfg.uncoded_subdir)
            or (manifest and manifest.get("metadata_status") == "not_found")
        )
        if force_uncoded:
            parsed = replace(parsed, code=None, prefix="", number="", category="unknown")
        if not force_uncoded and not parsed.is_coded:
            parent_parsed = parse_media_filename(
                f"{strm_file.parent.name}.strm",
                fc2_prefix_style=self.config.organize.fc2_prefix_style,
                custom_regexes=self.config.organize.custom_code_regexes,
            )
            if parent_parsed.is_coded:
                parsed = parent_parsed

        if not force_uncoded and not parsed.is_coded and manifest and manifest.get("code"):
            m_code = str(manifest["code"])
            m_parsed = parse_media_filename(
                f"{m_code}.strm",
                fc2_prefix_style=self.config.organize.fc2_prefix_style,
                custom_regexes=self.config.organize.custom_code_regexes,
            )
            if m_parsed.is_coded:
                parsed = m_parsed

        return parsed, manifest

    def _ensure_standard_local_layout(
        self,
        strm_file: Path,
        lib_root: Path,
        parsed: ParsedMediaCode,
        today_str: str,
        file_id: str,
    ) -> Path:
        """If `organize_loose_strm` is enabled, ensure `.strm` resides in `有番号/{CODE}/` or `无番号/<original stem>/`."""
        if not self.scfg.organize_loose_strm:
            return strm_file

        try:
            rel_parts = strm_file.relative_to(lib_root).parts
        except ValueError:
            return strm_file

        coded_top = self.scfg.coded_subdir
        uncoded_top = self.scfg.uncoded_subdir

        if parsed.is_coded:
            assert parsed.code is not None
            # Already inside 有番号/.../<movie_folder>/<file>.strm (at least 3 parts)
            if len(rel_parts) >= 3 and rel_parts[0] == coded_top:
                return strm_file

            new_strm_name = format_coded_filename(
                parsed,
                template="{code}{part}.strm",
                keep_chinese_sub_suffix=False,
                override_ext="strm",
            )
            dest_dir = lib_root / coded_top / parsed.code
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / new_strm_name
            if dest_path.resolve() != strm_file.resolve():
                old_parent = strm_file.parent
                if dest_path.exists() or dest_path.is_symlink():
                    raise FileExistsError(f'目标 STRM 已存在，拒绝覆盖: {dest_path}')
                shutil.move(str(strm_file), str(dest_path))
                self._cleanup_empty_dir(old_parent, stop_at=lib_root)
            return dest_path

        # Uncoded STRM
        if len(rel_parts) >= 3 and rel_parts[0] == uncoded_top:
            return strm_file

        # Archive only; retain the exact STRM filename and use its stem as folder name.
        folder_name = strm_file.stem
        if folder_name in {"", ".", ".."}:
            raise ValueError(f"无番号文件主文件名不能用于目录: {strm_file.name}")
        dest_dir = lib_root / uncoded_top / folder_name
        # Atomic directory reservation: never overwrite or group different videos.
        try:
            dest_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise FileExistsError(f"无番号目录已存在，保留原位置: {dest_dir}") from exc
        dest_path = dest_dir / strm_file.name

        # Do not overwrite the cloud manifest's original filename.
        if not file_id or self.db.lookup_manifest(file_id=file_id) is None:
            self.db.save_manifest_entry(
                file_id=file_id or f"local:{uncoded_top}/{folder_name}",
                original_name=strm_file.name,
                new_name=strm_file.name,
                folder_name=folder_name,
                target_rel_dir=f"{uncoded_top}/{folder_name}",
            )

        if dest_path.resolve() != strm_file.resolve():
            old_parent = strm_file.parent
            shutil.move(str(strm_file), str(dest_path))
            self._cleanup_empty_dir(old_parent, stop_at=lib_root)
        return dest_path

    @staticmethod
    def _cleanup_empty_dir(directory: Path, *, stop_at: Path) -> None:
        curr = directory
        while curr != stop_at and curr.exists():
            try:
                if any(curr.iterdir()):
                    break
                curr.rmdir()
                curr = curr.parent
            except OSError:
                break

    def _is_already_scraped(self, strm_file: Path, strm_mtime: float) -> bool:
        nfo_file = strm_file.with_suffix(".nfo")
        poster_file = strm_file.parent / "poster.jpg"
        if not nfo_file.exists() or not poster_file.exists():
            return False
        rec = self.db.get_strm_record(strm_file)
        if rec is None:
            return nfo_file.stat().st_size > 0 and poster_file.stat().st_size > 0
        if rec.get("status") == "ok" and abs(float(rec["strm_mtime"]) - strm_mtime) < 1e-3:
            return True
        return False

    def _process_single_strm(
        self,
        *,
        strm_file: Path,
        lib_root: Path,
        incremental: bool,
        today_str: str,
    ) -> ScrapeItemResult:
        try:
            strm_url = read_strm_url(strm_file)
            file_id = extract_guangya_file_id(strm_url)
            parsed, manifest = self._detect_code_and_manifest(strm_file, file_id, root_dir=self.scfg.final_media_dir)

            strm_file = self._ensure_standard_local_layout(
                strm_file, lib_root, parsed, today_str, file_id
            )
            # Refresh manifest lookup if folder changed
            if manifest is None:
                manifest = self.db.lookup_manifest(
                    file_id=file_id, folder_name=strm_file.parent.name
                )

            mtime = strm_file.stat().st_mtime
            if incremental and self._is_already_scraped(strm_file, mtime):
                return ScrapeItemResult(
                    strm_path=str(strm_file),
                    code=parsed.code or "",
                    is_coded=parsed.is_coded,
                    status="skipped",
                    nfo_path=str(strm_file.with_suffix(".nfo")),
                    poster_path=str(strm_file.parent / "poster.jpg"),
                )

            if parsed.is_coded:
                return self._run_coded_branch(
                    strm_file=strm_file,
                    strm_mtime=mtime,
                    strm_url=strm_url,
                    file_id=file_id,
                    parsed=parsed,
                    manifest=manifest,
                )
            return self._run_uncoded_branch(
                strm_file=strm_file,
                strm_mtime=mtime,
                strm_url=strm_url,
                file_id=file_id,
                manifest=manifest,
            )
        except Exception as exc:
            logger.error("处理本地 STRM 异常 %s: %s", strm_file, exc)
            return ScrapeItemResult(
                strm_path=str(strm_file),
                code="",
                is_coded=False,
                status="error",
                detail=str(exc),
            )

    def _run_coded_branch(
        self,
        *,
        strm_file: Path,
        strm_mtime: float,
        strm_url: str,
        file_id: str,
        parsed: ParsedMediaCode,
        manifest: Optional[Dict[str, object]],
    ) -> ScrapeItemResult:
        assert parsed.code is not None
        folder = strm_file.parent
        nfo_path = strm_file.with_suffix(".nfo")

        meta = self.aggregator.scrape(parsed.code, category=parsed.category)
        if meta is None:
            # Fallback minimal coded metadata so NFO + ffmpeg poster still work cleanly
            logger.warning("番号 %s 未刮削到在线详情，生成番号兜底 NFO 并尝试流截图海报", parsed.code)
            meta = MovieMetadata(
                code=parsed.code,
                title=parsed.code,
                original_title=parsed.code,
                source="fallback",
                category=parsed.category,
            )

        extra_tags: List[str] = []
        has_c_sub = parsed.has_chinese_sub or bool(manifest and manifest.get("has_chinese_sub"))
        if has_c_sub:
            extra_tags.append("中文字幕")
        if parsed.is_uncensored_leak:
            extra_tags.append("无码流出")

        xml_str = build_coded_nfo_xml(
            meta,
            title_template=self.scfg.nfo_title_template,
            lockdata=self.scfg.nfo_lockdata,
            extra_tags=extra_tags,
        )
        write_nfo_file(xml_str, nfo_path, also_write_movie_nfo=self.scfg.also_write_movie_nfo)

        logger.info('[NFO] 已生成：%s', nfo_path)
        logger.info('[海报] 开始获取：%s', strm_file.name)
        art = self.artwork.save_movie_artwork(
            folder,
            cover_url=meta.cover_url,
            poster_url=meta.poster_url,
            category=meta.category,
            actors=meta.actors,
        )
        poster_path = art.get("poster", "")
        fanart_path = art.get("fanart", "")

        # If online cover was unavailable, fallback to ffmpeg screenshot from STRM
        if self.scfg.download_poster and not poster_path and strm_url:
            shot = self.screenshot.extract_poster(
                strm_url,
                folder / "poster.jpg",
                copy_as_fanart=self.scfg.download_fanart and not fanart_path,
            )
            if shot:
                poster_path = str(shot)
                if (folder / "fanart.jpg").exists():
                    fanart_path = str(folder / "fanart.jpg")

        self.db.upsert_strm_record(
            strm_path=strm_file,
            strm_mtime=strm_mtime,
            strm_url=strm_url,
            file_id=file_id,
            code=parsed.code,
            is_coded=True,
            status="ok",
            title=meta.title,
            nfo_path=str(nfo_path),
            poster_path=poster_path,
            fanart_path=fanart_path,
        )
        return ScrapeItemResult(
            strm_path=str(strm_file),
            code=parsed.code,
            is_coded=True,
            status="ok",
            title=meta.title,
            nfo_path=str(nfo_path),
            poster_path=poster_path,
            fanart_path=fanart_path,
        )

    def _run_uncoded_branch(
        self,
        *,
        strm_file: Path,
        strm_mtime: float,
        strm_url: str,
        file_id: str,
        manifest: Optional[Dict[str, object]],
    ) -> ScrapeItemResult:
        folder = strm_file.parent
        folder_name = folder.name
        nfo_path = strm_file.with_suffix(".nfo")
        poster_target = folder / "poster.jpg"

        # Prefer original filename for <title> as requested by spec
        title = ""
        if manifest and manifest.get("original_name"):
            orig_stem = Path(str(manifest["original_name"])).stem
            if orig_stem.lower() not in {"video", "unknown"}:
                title = orig_stem
        if not title and strm_file.stem.lower() not in {"video", "unknown"}:
            title = strm_file.stem
        if not title:
            title = folder_name

        # Extract keyframe from STRM direct/302 URL using ffmpeg
        logger.info('[海报] 开始 STRM 截图：%s', strm_file.name)
        shot = self.screenshot.extract_poster(strm_url, poster_target)
        poster_path = str(shot) if shot else (str(poster_target) if poster_target.exists() else "")

        xml_str = build_uncoded_nfo_xml(
            title=title,
            unique_key=folder_name,
            default_plot=self.scfg.unknown_default_plot,
            pending_tag=self.scfg.unknown_pending_tag,
            lockdata=self.scfg.nfo_lockdata,
        )
        write_nfo_file(xml_str, nfo_path, also_write_movie_nfo=self.scfg.also_write_movie_nfo)

        logger.info("[NFO] 已生成：%s", nfo_path)
        if not poster_path:
            logger.warning("[海报] 截图未成功：%s", strm_file.name)
        status = "ok" if poster_path else "ok_no_poster"
        self.db.upsert_strm_record(
            strm_path=strm_file,
            strm_mtime=strm_mtime,
            strm_url=strm_url,
            file_id=file_id,
            code="",
            is_coded=False,
            status="ok",
            title=title,
            nfo_path=str(nfo_path),
            poster_path=poster_path,
            error_msg="" if poster_path else "ffmpeg 截图未生成海报，请检查播放直链连通性",
        )
        self.db.upsert_pending_unknown(
            strm_path=strm_file,
            folder_path=folder,
            folder_name=folder_name,
            original_title=title,
            strm_url=strm_url,
            file_id=file_id,
            poster_path=poster_path,
            nfo_path=str(nfo_path),
            status="pending",
        )
        return ScrapeItemResult(
            strm_path=str(strm_file),
            code="",
            is_coded=False,
            status="ok",
            title=title,
            nfo_path=str(nfo_path),
            poster_path=poster_path,
            detail=status,
        )

    def promote_unknown_to_coded(self, strm_path: str | Path, manual_code: str) -> ScrapeItemResult:
        """Manually assign an AV code (e.g. discovered via whos.tv / SauceNAO) to an uncoded STRM.

        Moves `无番号/<original>/<original>.strm` -> `有番号/{CODE}/{CODE}.strm`, cleans old files,
        scrapes full metadata + cover, and marks the pending record resolved.
        """
        src_strm = Path(strm_path)
        if not src_strm.exists():
            raise FileNotFoundError(f"找不到指定的 STRM 文件: {src_strm}")

        parsed = parse_media_filename(
            f"{manual_code.strip()}.strm",
            fc2_prefix_style=self.config.organize.fc2_prefix_style,
            custom_regexes=self.config.organize.custom_code_regexes,
        )
        if not parsed.is_coded or not parsed.code:
            # Force normalized code if user entered an uncommon custom code
            norm_code = re.sub(r"[\s_]+", "-", manual_code.strip().upper())
            parts = norm_code.split("-", 1)
            parsed = ParsedMediaCode(
                original_name=f"{norm_code}.strm",
                clean_stem=norm_code,
                ext="strm",
                code=norm_code,
                prefix=parts[0],
                number=parts[1] if len(parts) > 1 else "",
                category="custom",
            )

        lib_root = Path(self.scfg.final_media_dir)
        dest_dir = lib_root / self.scfg.coded_subdir / parsed.code
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_strm = dest_dir / f"{parsed.code}.strm"

        old_folder = src_strm.parent
        if dest_strm.exists() or dest_strm.is_symlink():
            raise FileExistsError(f'目标 STRM 已存在，拒绝覆盖: {dest_strm}')
        shutil.move(str(src_strm), str(dest_strm))

        # Remove old uncoded NFO/poster and clean up old folder
        for leftover in (src_strm.with_suffix(".nfo"), old_folder / "movie.nfo", old_folder / "poster.jpg", old_folder / "fanart.jpg"):
            if leftover.exists() and leftover.parent != dest_dir:
                leftover.unlink()
        self._cleanup_empty_dir(old_folder, stop_at=lib_root)

        self.db.remove_strm_record(src_strm)
        self.db.mark_unknown_resolved(src_strm, parsed.code)

        strm_url = read_strm_url(dest_strm)
        file_id = extract_guangya_file_id(strm_url)
        old_manifest = self.db.lookup_manifest(file_id=file_id) if file_id else None
        if file_id:
            self.db.save_manifest_entry(
                file_id=file_id,
                original_name=str((old_manifest or {}).get("original_name") or src_strm.name),
                new_name=dest_strm.name,
                folder_name=parsed.code,
                target_rel_dir=f"{self.scfg.coded_subdir}/{parsed.code}",
                code=parsed.code,
                candidate_code=parsed.code,
                has_chinese_sub=parsed.has_chinese_sub,
                size_bytes=dest_strm.stat().st_size,
                metadata_status="manual",
                metadata_title=str((old_manifest or {}).get("metadata_title") or ""),
            )
        res = self._run_coded_branch(
            strm_file=dest_strm,
            strm_mtime=dest_strm.stat().st_mtime,
            strm_url=strm_url,
            file_id=file_id,
            parsed=parsed,
            manifest=None,
        )
        if self.config.emby.enabled and res.status == "ok":
            self.notify_emby_refresh()
        return res

    def notify_emby_refresh(self, *, force: bool = False) -> bool:
        """Trigger Emby library scan via REST API when Stage 4 Emby notification is enabled."""
        ecfg = self.config.emby
        if (not ecfg.enabled and not force) or not ecfg.api_key:
            logger.warning("Emby 刷新未执行：未启用联动或缺少 API Key")
            return False

        base = ecfg.server_url.rstrip("/")
        if ecfg.library_id:
            url = f"{base}/emby/Items/{ecfg.library_id}/Refresh"
            params = {
                "Recursive": "true",
                "ImageRefreshMode": "Default",
                "MetadataRefreshMode": "Default",
            }
        else:
            url = f"{base}/emby/Library/Refresh"
            params = {}

        try:
            logger.info("请求 Emby 刷新：%s", ecfg.library_id or "全部媒体库")
            resp = httpx.post(url, params=params, headers={"X-Emby-Token": ecfg.api_key}, timeout=10.0, follow_redirects=False)
            ok = 200 <= resp.status_code < 300
            if ok:
                logger.info("Emby 已接受刷新请求 (%s, HTTP %d)，不代表扫描已经完成", base, resp.status_code)
            else:
                logger.warning("通知 Emby 刷新返回 HTTP %d: %s", resp.status_code, resp.text[:200])
            return ok
        except Exception as exc:
            logger.warning("连接 Emby (%s) 触发刷新失败: %s", base, exc)
            return False

