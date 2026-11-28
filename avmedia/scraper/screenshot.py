"""FFmpeg keyframe screenshot extractor for STRM direct/302 URLs."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Callable, List, Optional

from PIL import Image, ImageStat

from avmedia.config import ScraperConfig, TgtoDriveConfig
from avmedia.ttd.client import extract_guangya_file_id, rewrite_strm_play_url

logger = logging.getLogger(__name__)


def is_nearly_black_frame(image_path: Path, brightness_threshold: float = 8.0) -> bool:
    """Return True if captured JPEG frame is nearly solid black (e.g. fade-in intro)."""
    try:
        with Image.open(image_path) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            return float(stat.mean[0]) < brightness_threshold and float(stat.stddev[0]) < 5.0
    except Exception:
        return True


class ScreenshotExtractor:
    """Extracts a representative keyframe (`poster.jpg`) from a `.strm` URL via `ffmpeg`."""

    def __init__(
        self,
        scraper_cfg: ScraperConfig,
        ttd_cfg: TgtoDriveConfig,
        *,
        guangya_url_resolver: Optional[Callable[[str], str]] = None,
    ) -> None:
        self.scraper_cfg = scraper_cfg
        self.ttd_cfg = ttd_cfg
        self.guangya_url_resolver = guangya_url_resolver

    def extract_poster(
        self,
        strm_url: str,
        output_poster: Path,
        *,
        copy_as_fanart: Optional[bool] = None,
    ) -> Optional[Path]:
        """Capture a keyframe from `strm_url` and write `output_poster` (`poster.jpg`).

        Uses input-side `-ss` before `-i` so `ffmpeg` performs an HTTP Range seek
        and fetches only a few megabytes rather than downloading the cloud video.
        """
        if not strm_url:
            return None

        primary_url = rewrite_strm_play_url(strm_url, self.ttd_cfg.play_url_host_rewrite)
        candidate_urls: List[str] = [primary_url]

        # Optional Guangya official API direct signedURL fallback if STRM points to /playgy/{file_id}
        if self.scraper_cfg.guangya_direct_url_fallback and self.guangya_url_resolver:
            fid = extract_guangya_file_id(strm_url)
            if fid:
                candidate_urls.append(f"__guangya_fid__:{fid}")

        timestamps = list(self.scraper_cfg.screenshot_timestamps_sec) or [30, 5, 1]
        if 0 not in timestamps:
            timestamps.append(0)

        output_poster.parent.mkdir(parents=True, exist_ok=True)
        tmp_frame = output_poster.parent / ".poster_capture_tmp.jpg"

        last_valid_tmp: Optional[Path] = None
        try:
            for cand in candidate_urls:
                play_url = cand
                if cand.startswith("__guangya_fid__:"):
                    fid = cand.split(":", 1)[1]
                    try:
                        assert self.guangya_url_resolver is not None
                        play_url = self.guangya_url_resolver(fid)
                    except Exception as exc:
                        logger.warning("光鸭官方直链回退获取失败 (file_id=%s): %s", fid, exc)
                        continue

                for idx, ts in enumerate(timestamps):
                    ok = self._run_ffmpeg_single_frame(play_url, ts, tmp_frame)
                    if not ok or not tmp_frame.exists() or tmp_frame.stat().st_size < 512:
                        continue

                    # Keep a backup in case all timestamps are dark, otherwise pick first non-black frame
                    if not is_nearly_black_frame(tmp_frame) or idx == len(timestamps) - 1:
                        shutil.move(str(tmp_frame), str(output_poster))
                        self._maybe_copy_fanart(output_poster, copy_as_fanart)
                        logger.info("成功从流截取关键帧海报 (t=%ds): %s", ts, output_poster)
                        return output_poster
                    else:
                        backup = output_poster.parent / ".poster_dark_fallback.jpg"
                        shutil.copy2(tmp_frame, backup)
                        last_valid_tmp = backup

                if output_poster.exists():
                    return output_poster

            # If only dark frame was captured, still use it rather than failing completely
            if last_valid_tmp and last_valid_tmp.exists():
                shutil.move(str(last_valid_tmp), str(output_poster))
                self._maybe_copy_fanart(output_poster, copy_as_fanart)
                return output_poster

            return None
        finally:
            for temp in (
                tmp_frame,
                output_poster.parent / ".poster_dark_fallback.jpg",
            ):
                if temp.exists():
                    try:
                        temp.unlink()
                    except OSError:
                        pass

    def _maybe_copy_fanart(self, poster_path: Path, copy_as_fanart: Optional[bool]) -> None:
        do_copy = (
            self.scraper_cfg.screenshot_copy_as_fanart
            if copy_as_fanart is None
            else copy_as_fanart
        )
        if do_copy and poster_path.exists():
            fanart = poster_path.parent / "fanart.jpg"
            if not fanart.exists():
                shutil.copy2(poster_path, fanart)

    def _run_ffmpeg_single_frame(self, url_or_path: str, seek_sec: int, dest_jpg: Path) -> bool:
        if dest_jpg.exists():
            dest_jpg.unlink()

        cmd: List[str] = [
            self.scraper_cfg.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
        ]
        if url_or_path.startswith(("http://", "https://")):
            cmd.extend(
                [
                    "-reconnect",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "5",
                    "-user_agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0",
                ]
            )
        if seek_sec > 0:
            cmd.extend(["-ss", str(seek_sec)])

        cmd.extend(
            [
                "-i",
                url_or_path,
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(dest_jpg),
            ]
        )

        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=max(15.0, self.scraper_cfg.timeout_sec * 1.5),
                check=False,
            )
            if proc.returncode != 0:
                logger.debug(
                    "ffmpeg 截图未命中 (t=%ds, rc=%d): %s",
                    seek_sec,
                    proc.returncode,
                    proc.stderr.decode("utf-8", errors="replace").strip()[:200],
                )
                return False
            return dest_jpg.exists() and dest_jpg.stat().st_size > 0
        except FileNotFoundError:
            logger.error("未找到 ffmpeg 可执行文件 '%s'，请检查环境或容器镜像", self.scraper_cfg.ffmpeg_bin)
            return False
        except subprocess.TimeoutExpired:
            logger.warning("ffmpeg 截图超时 (t=%ds): %s", seek_sec, url_or_path[:80])
            return False
