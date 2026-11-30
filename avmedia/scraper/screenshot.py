"""Hardened FFmpeg keyframe screenshot extractor for STRM direct & 302 redirect URLs.

Stability features:
1. Single-hop 302 pre-resolution: resolves `/playgy/{file_id}` -> signed CDN URL once via HTTP Range
   probe so `ffprobe` and `ffmpeg` reuse direct CDN keep-alive connections (`-multiple_requests 1`)
   without repeatedly hitting TgtoDrive or Guangya rate limits.
2. Automatic Guangya official API fallback: if `/playgy/{file_id}` returns 4xx/5xx or is unreachable,
   seamlessly falls back to `GuangyaCloudService.get_download_url(file_id)`.
3. Duration-aware seek (`ffprobe`): probes clip duration first so both short clips (e.g. 5s) and
   full-length videos with 90s studio intros pick optimal relative timestamps (15%, 35%, 55%).
4. Multi-criteria low-quality frame rejection: skips pure-black, pure-white blowout, and flat/corrupted
   frames (`stddev < 5`), advancing to the next timestamp automatically.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Callable, List, Optional

import httpx
from PIL import Image, ImageStat

from avmedia.config import ScraperConfig, TgtoDriveConfig
from avmedia.ttd.client import extract_guangya_file_id, rewrite_strm_play_url

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"


def is_low_quality_frame(
    image_path: Path,
    *,
    min_brightness: float = 8.0,
    max_brightness: float = 248.0,
    min_stddev: float = 5.0,
) -> bool:
    """Return True if frame is nearly solid black, solid white blowout, or uniform flat/corrupted."""
    try:
        with Image.open(image_path) as img:
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            mean = float(stat.mean[0])
            stddev = float(stat.stddev[0])
            if mean < min_brightness:
                return True
            if mean > max_brightness and stddev < 8.0:
                return True
            if stddev < min_stddev:
                return True
            return False
    except Exception:
        return True


def is_nearly_black_frame(image_path: Path, brightness_threshold: float = 8.0) -> bool:
    """Backward-compatible helper delegating to `is_low_quality_frame`."""
    return is_low_quality_frame(image_path, min_brightness=brightness_threshold)


class ScreenshotExtractor:
    """Extracts a representative keyframe (`poster.jpg`) from a `.strm` URL via `ffprobe` + `ffmpeg`."""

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

    def _resolve_redirect_url(self, url: str) -> Optional[str]:
        """Resolve 301/302/307/308 redirects (up to 3 hops) without downloading stream body.

        Returns None if upstream returns >=400 or connection fails, triggering fallback.
        """
        if not url.startswith(("http://", "https://")):
            return url

        current = url
        try:
            with httpx.Client(
                follow_redirects=False,
                timeout=min(12.0, self.scraper_cfg.timeout_sec),
                headers={"User-Agent": DEFAULT_USER_AGENT},
            ) as client:
                for _ in range(3):
                    with client.stream(
                        "GET", current, headers={"Range": "bytes=0-0"}
                    ) as resp:
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = resp.headers.get("Location")
                            if not loc:
                                return None
                            current = str(httpx.URL(current).join(loc))
                            continue
                        if resp.status_code in {200, 206}:
                            return current
                        logger.debug(
                            "STRM 播放地址预检返回 HTTP %d: %s", resp.status_code, current[:100]
                        )
                        return None
            return current
        except Exception as exc:
            logger.debug("STRM 播放地址预解析失败 (%s): %s", url[:80], exc)
            return None

    def _probe_duration_sec(self, play_url: str) -> Optional[float]:
        """Probe stream duration in seconds via `ffprobe` so seek points fit actual clip length."""
        rw_timeout_us = str(int(min(12.0, self.scraper_cfg.timeout_sec) * 1_000_000))
        cmd: List[str] = [
            self.scraper_cfg.ffprobe_bin,
            "-v",
            "error",
        ]
        if play_url.startswith(("http://", "https://")):
            cmd.extend(
                [
                    "-rw_timeout",
                    rw_timeout_us,
                    "-reconnect",
                    "1",
                    "-user_agent",
                    DEFAULT_USER_AGENT,
                ]
            )
        cmd.extend(
            [
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                play_url,
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10.0,
                check=False,
            )
            if proc.returncode != 0:
                return None
            txt = proc.stdout.decode("utf-8", errors="replace").strip()
            if not txt or txt == "N/A":
                return None
            dur = float(txt.splitlines()[0])
            return dur if dur > 0 else None
        except Exception:
            return None

    def probe_media_info(self, play_url: str) -> dict:
        """Read technical metadata from a direct cloud URL without downloading the full video."""
        if not play_url:
            return {}
        resolved = self._resolve_redirect_url(rewrite_strm_play_url(play_url, self.ttd_cfg.play_url_host_rewrite))
        if not resolved:
            resolved = play_url
        cmd = [self.scraper_cfg.ffprobe_bin, "-v", "error"]
        if resolved.startswith(("http://", "https://")):
            cmd.extend(["-rw_timeout", str(int(self.scraper_cfg.timeout_sec * 1_000_000)),
                        "-reconnect", "1", "-user_agent", DEFAULT_USER_AGENT])
        cmd.extend([
            "-show_entries",
            "format=duration,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate,bit_rate,channels,sample_rate:stream_tags=language",
            "-of", "json", resolved,
        ])
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=max(15.0, self.scraper_cfg.timeout_sec), check=False)
            if proc.returncode != 0:
                logger.debug("ffprobe 媒体信息提取失败：%s", proc.stderr.decode("utf-8", errors="replace")[:200])
                return {}
            payload = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
            streams = payload.get("streams") or []
            video = next((s for s in streams if s.get("codec_type") == "video"), {})
            audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
            fmt = payload.get("format") or {}
            duration = float(fmt.get("duration") or 0)
            def fps(value):
                try:
                    numerator, denominator = str(value).split("/", 1)
                    return round(float(numerator) / float(denominator), 3) if float(denominator) else ""
                except (ValueError, ZeroDivisionError):
                    return ""
            vinfo = {}
            if video:
                vinfo = {
                    "codec": video.get("codec_name", ""),
                    "width": video.get("width", ""),
                    "height": video.get("height", ""),
                    "durationinseconds": round(duration, 2) if duration else "",
                    "bitrate": video.get("bit_rate") or fmt.get("bit_rate", ""),
                    "framerate": fps(video.get("avg_frame_rate")),
                    "aspect": (f"{video.get('width')}:{video.get('height')}" if video.get("width") and video.get("height") else ""),
                }
            ainfo = {}
            if audio:
                ainfo = {
                    "codec": audio.get("codec_name", ""),
                    "channels": audio.get("channels", ""),
                    "samplingrate": audio.get("sample_rate", ""),
                    "bitrate": audio.get("bit_rate", ""),
                }
            subtitles = [{"language": (s.get("tags") or {}).get("language", ""),
                          "codec": s.get("codec_name", "")}
                         for s in streams if s.get("codec_type") == "subtitle"]
            return {"duration": duration, "runtime": round(duration / 60) if duration else None,
                    "video": vinfo, "audio": ainfo, "subtitles": subtitles}
        except Exception as exc:
            logger.debug("ffprobe 媒体信息提取异常：%s", exc)
            return {}

    def _build_candidate_timestamps(self, duration_sec: Optional[float]):
        """Build ordered candidate timestamps tailored to video duration (or config fallback)."""
        if duration_sec is not None and duration_sec > 1.0:
            max_seek = max(0, int(duration_sec - 0.8))
            raw_candidates = [
                int(duration_sec * 0.15),
                int(duration_sec * 0.35),
                int(duration_sec * 0.55),
                min(5, int(duration_sec * 0.05)),
                0,
            ]
            dedup: List[int] = []
            for t in raw_candidates:
                clamped = max(0, min(max_seek, t))
                if clamped not in dedup:
                    dedup.append(clamped)
            return dedup or [0]

        configured = list(self.scraper_cfg.screenshot_timestamps_sec) or [30, 5, 1]
        if 0 not in configured:
            configured.append(0)
        return configured

    def extract_poster(
        self,
        strm_url: str,
        output_poster: Path,
        *,
        copy_as_fanart: Optional[bool] = None,
    ) -> Optional[Path]:
        """Capture a clean keyframe from `strm_url` and write `output_poster` (`poster.jpg`)."""
        if not strm_url:
            return None

        primary_url = rewrite_strm_play_url(strm_url, self.ttd_cfg.play_url_host_rewrite)
        sources: List[str] = [primary_url]

        if self.scraper_cfg.guangya_direct_url_fallback and self.guangya_url_resolver:
            fid = extract_guangya_file_id(strm_url)
            if fid:
                sources.append(f"__guangya_fid__:{fid}")

        output_poster.parent.mkdir(parents=True, exist_ok=True)
        tmp_frame = output_poster.parent / ".poster_capture_tmp.jpg"
        fallback_frame = output_poster.parent / ".poster_lowq_fallback.jpg"
        has_fallback = False

        try:
            for src in sources:
                if src.startswith("__guangya_fid__:"):
                    fid = src.split(":", 1)[1]
                    try:
                        assert self.guangya_url_resolver is not None
                        resolved_url: Optional[str] = self.guangya_url_resolver(fid)
                    except Exception as exc:
                        logger.warning("光鸭官方直链兜底获取失败 (file_id=%s): %s", fid, exc)
                        continue
                else:
                    resolved_url = self._resolve_redirect_url(src)

                if not resolved_url:
                    continue

                duration = self._probe_duration_sec(resolved_url)
                timestamps = self._build_candidate_timestamps(duration)

                for ts in timestamps:
                    logger.info('[截图] %s，尝试时间点 %d 秒', output_poster, ts)
                    ok = self._run_ffmpeg_single_frame(resolved_url, ts, tmp_frame)
                    if not ok or not tmp_frame.exists() or tmp_frame.stat().st_size < 512:
                        continue

                    if not is_low_quality_frame(tmp_frame):
                        shutil.move(str(tmp_frame), str(output_poster))
                        self._maybe_copy_fanart(output_poster, copy_as_fanart)
                        logger.info(
                            "成功截取高清关键帧海报 (t=%ds, duration=%s): %s",
                            ts,
                            f"{duration:.1f}s" if duration else "unknown",
                            output_poster,
                        )
                        return output_poster

                    if not has_fallback:
                        shutil.copy2(tmp_frame, fallback_frame)
                        has_fallback = True

            if has_fallback and fallback_frame.exists():
                shutil.move(str(fallback_frame), str(output_poster))
                self._maybe_copy_fanart(output_poster, copy_as_fanart)
                logger.info("所有时间点画面对比度偏低，已使用兜底帧生成海报: %s", output_poster)
                return output_poster

            logger.warning('[截图] 全部候选帧提取失败：%s', output_poster)
            return None
        finally:
            for temp in (tmp_frame, fallback_frame):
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

        rw_timeout_us = str(int(max(12.0, self.scraper_cfg.timeout_sec) * 1_000_000))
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
                    "-rw_timeout",
                    rw_timeout_us,
                    "-reconnect",
                    "1",
                    "-reconnect_at_eof",
                    "1",
                    "-reconnect_streamed",
                    "1",
                    "-reconnect_delay_max",
                    "5",
                    "-multiple_requests",
                    "1",
                    "-seekable",
                    "1",
                    "-user_agent",
                    DEFAULT_USER_AGENT,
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
                "-vf",
                "scale='min(1280,iw)':-2",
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
                timeout=max(20.0, self.scraper_cfg.timeout_sec * 1.5),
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
            logger.warning("ffmpeg 截图超时 (t=%ds)", seek_sec)
            return False
