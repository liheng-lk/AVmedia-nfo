"""Stage 1: Guangya Cloud video organizer (small file filter + AV code rename + folder archive).

Core constraint enforced:
- ONLY performs file filtering, renaming, and folder organization on Guangya Cloud.
- NEVER creates or uploads NFO, poster, or fanart files to Guangya Cloud.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from avmedia.config import CloudOrganizeConfig
from avmedia.database import StateDatabase
from avmedia.guangya.client import GuangyaCloudService, GuangyaFileEntry
from avmedia.utils.code_parser import (
    format_coded_filename,
    parse_media_filename,
    resolve_actor_from_filename,
    resolve_maker_from_code,
)

logger = logging.getLogger(__name__)


@dataclass
class OrganizeAction:
    """Audit record for a single planned or executed cloud action."""

    action: str  # "delete_small" | "organize_coded" | "organize_uncoded" | "skip" | "error"
    file_id: str
    original_name: str
    size_mb: float
    code: str = ""
    new_name: str = ""
    target_rel_dir: str = ""
    detail: str = ""
    candidate_code: str = ""
    metadata_status: str = "not_applicable"
    metadata_title: str = ""


@dataclass
class OrganizeReport:
    """Summary of a Stage 1 Cloud Organize run."""

    dry_run: bool
    scanned_videos: int = 0
    deleted_small: int = 0
    organized_coded: int = 0
    organized_uncoded: int = 0
    skipped: int = 0
    errors: int = 0
    deleted_empty_dirs: int = 0
    metadata_matched: int = 0
    metadata_unmatched: int = 0
    metadata_lookup_errors: int = 0
    top_dir_ids: Dict[str, str] = field(default_factory=dict)
    actions: List[OrganizeAction] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "dry_run": self.dry_run,
            "scanned_videos": self.scanned_videos,
            "deleted_small": self.deleted_small,
            "organized_coded": self.organized_coded,
            "organized_uncoded": self.organized_uncoded,
            "skipped": self.skipped,
            "errors": self.errors,
            "deleted_empty_dirs": self.deleted_empty_dirs,
            "metadata_matched": self.metadata_matched,
            "metadata_unmatched": self.metadata_unmatched,
            "metadata_lookup_errors": self.metadata_lookup_errors,
            "top_dir_ids": dict(self.top_dir_ids),
            "actions": [a.__dict__ for a in self.actions[-200:]],
        }


def _sanitize_cloud_segment(seg: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", seg).strip()
    return cleaned or "未命名"


class CloudOrganizer:
    """Stage 1 orchestrator for Guangya Cloud organization."""

    def __init__(
        self,
        config: CloudOrganizeConfig,
        cloud: GuangyaCloudService,
        db: StateDatabase,
        *,
        metadata_lookup: Optional[Callable[[str, str], tuple[Optional[Any], str]]] = None,
    ) -> None:
        self.config = config
        self.cloud = cloud
        self.db = db
        self.metadata_lookup = metadata_lookup
        self._metadata_cache: Dict[tuple[str, str], tuple[Optional[Any], str]] = {}
        self._video_exts = {
            ext.lower() if ext.startswith(".") else f".{ext.lower()}"
            for ext in config.video_extensions
        }

    def is_video_file(self, name: str) -> bool:
        suffix = Path(name).suffix.lower()
        return suffix in self._video_exts

    def should_delete_as_small_or_ad(self, entry: GuangyaFileEntry) -> Optional[str]:
        """Return deletion reason if file should be filtered out, else None."""
        if not self.config.enable_small_file_filter:
            return None
        size_mb = entry.size / (1024 * 1024)
        if self.config.min_video_size_mb > 0 and size_mb < self.config.min_video_size_mb:
            return f"小于设定阈值 ({size_mb:.1f} MB < {self.config.min_video_size_mb:.1f} MB)"

        for kw in self.config.ad_filename_keywords:
            if kw and kw.lower() in entry.name.lower():
                if size_mb <= self.config.ad_keyword_max_size_mb:
                    return f"命中广告关键词 '{kw}' 且体积 {size_mb:.1f} MB"
        return None

    def run(self, *, dry_run: Optional[bool] = None, progress=None) -> OrganizeReport:
        """Execute recursive scan, small file cleanup, AV code rename, and folder archiving."""
        is_dry = self.config.dry_run if dry_run is None else dry_run
        report = OrganizeReport(dry_run=is_dry)
        emit = progress or (lambda *args, **kwargs: None)
        emit('phase', phase='网盘整理预览' if is_dry else '网盘整理', detail='扫描源目录')

        if not self.config.enabled:
            logger.info("阶段一（网盘整理）已在配置中禁用，跳过执行。")
            return report
        if self.config.verify_metadata_on_organize and self.metadata_lookup is None:
            report.errors += 1
            report.metadata_lookup_errors += 1
            message = "已启用番号元数据验证，但没有可用的元数据查询器；为防止误分类，停止网盘整理"
            emit("result", status="error", action="元数据验证", detail=message)
            logger.error(message)
            return report

        # Resolve target root dir ID (if organize_folders is enabled)
        target_root_id = ""
        skip_ids: set[str] = set()
        if self.config.organize_folders and self.config.target_root_dir:
            if is_dry:
                try:
                    target_root_id = self.cloud.resolve_dir_id(
                        self.config.target_root_dir, create_if_missing=False
                    )
                except FileNotFoundError:
                    target_root_id = "DRY_RUN_TARGET_ROOT"
            else:
                target_root_id = self.cloud.resolve_dir_id(
                    self.config.target_root_dir, create_if_missing=True
                )
            if target_root_id and target_root_id != "DRY_RUN_TARGET_ROOT":
                skip_ids.add(target_root_id)

        today_str = datetime.now().strftime("%Y%m%d")
        collected: list[tuple[str, GuangyaFileEntry]] = []

        source_roots = []
        discovered_dirs = {}
        moved_parents = set()
        seen_files = set()
        for src_spec in self.config.source_dirs:
            emit('message', detail=f'扫描源目录：{src_spec}')
            try:
                src_id = self.cloud.resolve_dir_id(src_spec, create_if_missing=False)
            except FileNotFoundError as exc:
                logger.warning("跳过不存在的扫描源目录 '%s': %s", src_spec, exc)
                report.errors += 1
                emit('message', detail=f'源目录不存在：{src_spec}')
                continue

            if src_id == target_root_id:
                report.errors += 1
                emit("message", detail="源目录与整理目标相同，拒绝整理")
                continue
            source_roots.append((src_spec, src_id))

        protected = {src_id for _, src_id in source_roots} | skip_ids | {"", "0"}
        for src_spec, src_id in source_roots:
            logger.info("开始扫描光鸭目录 '%s' (dir_id=%s, dry_run=%s)...", src_spec, src_id, is_dry)
            def remember_dir(item, rel):
                old = discovered_dirs.get(item.file_id)
                if old is None or old[2] < rel.count('/'):
                    discovered_dirs[item.file_id] = (item.parent_id, item.name, rel.count('/'))
            for rel_dir, entry in self.cloud.walk_files(src_id, skip_dir_ids=skip_ids, on_dir=remember_dir):
                if not self.is_video_file(entry.name) or entry.file_id in seen_files:
                    continue
                seen_files.add(entry.file_id)
                collected.append((rel_dir, entry))

        # Sort largest files first so highest-bitrate/1080p version claims primary {code}.{ext}
        # while smaller duplicate resolutions become {code} - v2.{ext} (Emby multi-version standard).
        collected.sort(key=lambda pair: pair[1].size, reverse=True)
        allocated_names: Dict[str, set[str]] = {}

        emit('total', total=len(collected))
        logger.info('网盘扫描结束，共 %d 个视频', len(collected))
        for rel_dir, entry in collected:
            report.scanned_videos += 1
            source = f'{rel_dir}/{entry.name}'
            emit('start', key=entry.file_id, file=source)
            logger.info('[网盘 %d/%d] 开始：%s', report.scanned_videos, len(collected), source)
            old_actions, old_errors = len(report.actions), report.errors
            self._process_single_video(
                entry=entry,
                rel_dir=rel_dir,
                target_root_id=target_root_id,
                today_str=today_str,
                is_dry=is_dry,
                allocated_names=allocated_names,
                report=report,
            )
            action = report.actions[-1] if len(report.actions) > old_actions else None
            status = 'error' if report.errors > old_errors else 'skipped' if action is None or action.action == 'skip' else 'success'
            target = f'{action.target_rel_dir}/{action.new_name}' if action and action.new_name else ''
            detail = action.detail if action else ''
            kind = action.action if action else ('error' if status == 'error' else 'skip')
            if not is_dry and status == 'success' and kind in {'organize_coded','organize_uncoded','delete_small'} and entry.parent_id not in protected:
                moved_parents.add(entry.parent_id)
            if status == 'error' and not detail:
                detail = '操作失败，请查看实时日志'
            emit('result', key=entry.file_id, file=source, status=status, action=kind, code=action.code if action else '', target=target, detail=detail)
            logger.info('[网盘 %d/%d] %s：%s → %s %s', report.scanned_videos, len(collected), kind, source, target, detail)

        if not is_dry and self.config.cleanup_empty_source_dirs and moved_parents:
            candidates = set()
            for parent in moved_parents:
                while parent in discovered_dirs and parent not in protected and parent not in candidates:
                    candidates.add(parent)
                    parent = discovered_dirs[parent][0]
            emit('phase', phase='空目录清理', detail='保护源根目录和整理目标')
            emit('total', total=len(candidates))
            for fid in sorted(candidates, key=lambda x: discovered_dirs[x][2], reverse=True):
                parent, name, _ = discovered_dirs[fid]
                emit('start', file=name, key=fid)
                try:
                    siblings = self.cloud.list_dir(parent, strict=True)
                    if not any(node.file_id == fid and node.is_dir for node in siblings):
                        status, detail = 'skipped', '目录已不存在或位置改变'
                    elif self.cloud.list_dir(fid, strict=True):
                        status, detail = 'skipped', '目录非空，保留'
                    else:
                        self.cloud.delete_files([fid])
                        report.deleted_empty_dirs += 1
                        status, detail = 'success', '空目录已移入回收站'
                    emit('result', file=name, key=fid, status=status, action='空目录清理', detail=detail)
                    logger.info('[空目录] %s：%s', name, detail)
                except Exception as exc:
                    report.errors += 1
                    emit('result', file=name, key=fid, status='error', action='空目录清理', detail=str(exc))
        if not is_dry and self.config.organize_folders and target_root_id:
            try:
                for child in self.cloud.list_dir(target_root_id):
                    if child.is_dir:
                        report.top_dir_ids[child.name] = child.file_id
            except Exception as exc:
                logger.debug("读取整理根目录子文件夹列表跳过: %s", exc)

        logger.info(
            "网盘整理完成 (dry_run=%s): 扫描视频=%d, 过滤删除小文件=%d, 有番号归档=%d, 无番号归档=%d, 跳过=%d, 错误=%d",
            is_dry,
            report.scanned_videos,
            report.deleted_small,
            report.organized_coded,
            report.organized_uncoded,
            report.skipped,
            report.errors,
        )
        return report

    @staticmethod
    def _dedupe_version_name(desired_name: str, taken_lower: set[str]) -> str:
        """Append Emby multi-version suffix ` - v2`, ` - v3` if `desired_name` is already taken."""
        if desired_name.lower() not in taken_lower:
            taken_lower.add(desired_name.lower())
            return desired_name
        p = Path(desired_name)
        stem, suffix = p.stem, p.suffix
        ver = 2
        while True:
            candidate = f"{stem} - v{ver}{suffix}"
            if candidate.lower() not in taken_lower:
                taken_lower.add(candidate.lower())
                return candidate
            ver += 1

    def _process_single_video(
        self,
        *,
        entry: GuangyaFileEntry,
        rel_dir: str,
        target_root_id: str,
        today_str: str,
        is_dry: bool,
        allocated_names: Dict[str, set[str]],
        report: OrganizeReport,
    ) -> None:
        size_mb = round(entry.size / (1024 * 1024), 2)

        # 1. Small file / ad video filter
        del_reason = self.should_delete_as_small_or_ad(entry)
        if del_reason:
            logger.info("[小文件过滤] %s (%s) -> %s", entry.name, del_reason, "演练跳过" if is_dry else "移入回收站")
            try:
                if not is_dry:
                    self.cloud.delete_files([entry.file_id])
                report.deleted_small += 1
                report.actions.append(
                    OrganizeAction(
                        action="delete_small",
                        file_id=entry.file_id,
                        original_name=entry.name,
                        size_mb=size_mb,
                        detail=del_reason,
                    )
                )
            except Exception as exc:
                logger.error("删除小文件失败 %s: %s", entry.name, exc)
                report.errors += 1
            return

        # 2. Parse AV code (check filename first, fallback to immediate parent folder name)
        parsed = parse_media_filename(
            entry.name,
            fc2_prefix_style=self.config.fc2_prefix_style,
            custom_regexes=self.config.custom_code_regexes,
        )
        if not parsed.is_coded and rel_dir:
            parent_folder_name = rel_dir.rsplit("/", 1)[-1]
            parent_parsed = parse_media_filename(
                f"{parent_folder_name}.{parsed.ext}",
                fc2_prefix_style=self.config.fc2_prefix_style,
                custom_regexes=self.config.custom_code_regexes,
            )
            if parent_parsed.is_coded:
                # Preserve multi-part marker from child filename (e.g. _前编 / _后编)
                parsed = parse_media_filename(
                    f"{parent_parsed.code}{parsed.part_suffix}{parsed.sub_suffix}.{parsed.ext}",
                    fc2_prefix_style=self.config.fc2_prefix_style,
                    custom_regexes=self.config.custom_code_regexes,
                )

        # 2b. A syntactically valid code is not enough: require an actual metadata hit.
        candidate_code = parsed.code or ""
        metadata_status = "not_applicable"
        metadata_title = ""
        classification_detail = ""
        if candidate_code and self.config.verify_metadata_on_organize:
            cache_key = (candidate_code, parsed.category)
            if cache_key not in self._metadata_cache:
                try:
                    self._metadata_cache[cache_key] = self.metadata_lookup(candidate_code, parsed.category)  # type: ignore[misc]
                except Exception as exc:
                    self._metadata_cache[cache_key] = (None, "error")
                    logger.warning("番号元数据查询异常 %s: %s", candidate_code, exc)
            metadata, lookup_status = self._metadata_cache[cache_key]
            if lookup_status == "error":
                report.errors += 1
                report.metadata_lookup_errors += 1
                detail = f"番号 {candidate_code} 元数据查询异常，未移动原文件；请检查网络或刮削源后重试"
                report.actions.append(OrganizeAction(
                    action="error", file_id=entry.file_id, original_name=entry.name,
                    size_mb=size_mb, candidate_code=candidate_code,
                    metadata_status="error", detail=detail,
                ))
                logger.error("[元数据验证] %s：%s", entry.name, detail)
                return
            if lookup_status == "matched" and metadata is not None and getattr(metadata, "is_valid", False):
                metadata_status = "matched"
                metadata_title = str(getattr(metadata, "title", "") or "")
                report.metadata_matched += 1
            else:
                metadata_status = "not_found"
                report.metadata_unmatched += 1
                classification_detail = f"番号候选 {candidate_code} 未匹配到有效元数据，按无番号归档"
                parsed = replace(parsed, code=None, prefix="", number="", category="unknown")
        elif candidate_code:
            metadata_status = "unverified"

        # 3. Determine new filename and target relative directory
        if parsed.is_coded:
            assert parsed.code is not None
            new_name = (
                format_coded_filename(
                    parsed,
                    template=self.config.coded_filename_template,
                    keep_chinese_sub_suffix=self.config.keep_chinese_sub_suffix,
                )
                if self.config.enable_rename
                else entry.name
            )
            maker = resolve_maker_from_code(parsed, self.config.maker_prefix_map)
            actor = resolve_actor_from_filename(entry.name, self.config.actor_keyword_map)
            target_rel_dir = self.config.coded_dir_template.format(
                code=parsed.code,
                prefix=parsed.prefix,
                maker=_sanitize_cloud_segment(maker),
                actor=_sanitize_cloud_segment(actor),
            ).strip("/")
            folder_name = target_rel_dir.rsplit("/", 1)[-1] if target_rel_dir else parsed.code
            action_kind = "organize_coded"
        else:
            # One uncoded video per original-stem directory; ignore legacy date templates.
            folder_name = _sanitize_cloud_segment(Path(entry.name).stem)
            if folder_name in {".", ".."}:
                folder_name = "未命名"
            target_rel_dir = f"无番号/{folder_name}"
            # Uncoded media keeps the exact original basename and extension.
            # Ignore legacy uncoded_filename_template values (including video.{ext}).
            new_name = entry.name
            action_kind = "organize_uncoded"

        effective_dir_key = target_rel_dir if self.config.organize_folders else rel_dir
        # Uncoded directories must not group distinct videos, even if their extensions differ.
        allocation_key = effective_dir_key if parsed.is_coded else effective_dir_key.casefold()
        taken_set = allocated_names.setdefault(allocation_key, set())

        if not self.config.organize_folders and new_name == entry.name:
            taken_set.add(new_name.lower())
            report.skipped += 1
            return

        try:
            dest_dir_id = ""
            if not parsed.is_coded and self.config.organize_folders:
                if taken_set:
                    raise FileExistsError(f"无番号目录已被其他视频占用，保留原位置: {target_rel_dir}")
                # Check existing destination during preview as well, without creating folders.
                if target_root_id and target_root_id != "DRY_RUN_TARGET_ROOT":
                    try:
                        existing_id = self.cloud.ensure_dir_path(
                            target_rel_dir.split("/"), root_parent_id=target_root_id,
                            create_if_missing=False,
                        )
                    except FileNotFoundError:
                        existing_id = None
                    if existing_id is not None and any(
                        item.file_id != entry.file_id for item in self.cloud.list_dir(existing_id)
                    ):
                        raise FileExistsError(f"无番号目录非空，保留原位置: {target_rel_dir}")
            if not is_dry and self.config.organize_folders and target_rel_dir:
                segments = [
                    _sanitize_cloud_segment(s)
                    for s in target_rel_dir.split("/")
                    if s.strip()
                ]
                dest_dir_id = self.cloud.ensure_dir_path(
                    segments, root_parent_id=target_root_id, create_if_missing=True
                )
                # Recheck uncoded destination before moving to avoid sharing a folder.
                if not parsed.is_coded and any(
                    item.file_id != entry.file_id for item in self.cloud.list_dir(dest_dir_id)
                ):
                    raise FileExistsError(f"无番号目录非空，保留原位置: {target_rel_dir}")
                # Populate taken_set from existing cloud files in dest_dir_id once
                if not taken_set:
                    for existing in self.cloud.list_dir(dest_dir_id):
                        if not existing.is_dir and existing.file_id != entry.file_id:
                            taken_set.add(existing.name.lower())

            if parsed.is_coded and self.config.enable_rename:
                new_name = self._dedupe_version_name(new_name, taken_set)
            else:
                if not parsed.is_coded and new_name.lower() in taken_set:
                    raise FileExistsError(f"无番号文件同名冲突，保留原名并跳过移动: {new_name}")
                taken_set.add(new_name.lower())

            logger.info(
                "[网盘整理] %s -> %s/%s (code=%s, dry_run=%s)",
                entry.name,
                effective_dir_key,
                new_name,
                parsed.code or "无番号",
                is_dry,
            )

            if not is_dry:
                if new_name != entry.name:
                    self.cloud.rename_file(entry.file_id, new_name)
                if dest_dir_id and dest_dir_id != entry.parent_id:
                    self.cloud.move_files([entry.file_id], dest_dir_id)

                self.db.save_manifest_entry(
                    file_id=entry.file_id,
                    original_name=entry.name,
                    new_name=new_name,
                    folder_name=folder_name,
                    target_rel_dir=target_rel_dir,
                    code=parsed.code or "",
                    has_chinese_sub=parsed.has_chinese_sub,
                    size_bytes=entry.size,
                    candidate_code=candidate_code,
                    metadata_status=metadata_status,
                    metadata_title=metadata_title,
                )

            if parsed.is_coded:
                report.organized_coded += 1
            else:
                report.organized_uncoded += 1

            report.actions.append(
                OrganizeAction(
                    action=action_kind,
                    file_id=entry.file_id,
                    original_name=entry.name,
                    size_mb=size_mb,
                    code=parsed.code or "",
                    new_name=new_name,
                    target_rel_dir=target_rel_dir if self.config.organize_folders else rel_dir,
                    detail=classification_detail,
                    candidate_code=candidate_code,
                    metadata_status=metadata_status,
                    metadata_title=metadata_title,
                )
            )
        except Exception as exc:
            logger.error("整理文件失败 %s (id=%s): %s", entry.name, entry.file_id, exc)
            report.errors += 1
            report.actions.append(
                OrganizeAction(
                    action="error",
                    file_id=entry.file_id,
                    original_name=entry.name,
                    size_mb=size_mb,
                    code=parsed.code or "",
                    detail=str(exc),
                    candidate_code=candidate_code,
                    metadata_status=metadata_status,
                    metadata_title=metadata_title,
                )
            )
