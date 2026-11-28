"""Stress tests for uncoded FFmpeg screenshot stability & TgtoDrive v8.8+ OpenAPI compatibility."""

from __future__ import annotations

import http.server
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Dict, Iterator, Tuple

import httpx
import pytest
from PIL import Image, ImageStat

from avmedia.config import ScraperConfig, TgtoDriveConfig
from avmedia.scraper.screenshot import ScreenshotExtractor
from avmedia.ttd.client import TgtoDriveClient, extract_guangya_file_id


@pytest.fixture()
def stream_stress_server(tmp_path: Path) -> Iterator[Tuple[str, Dict[str, int]]]:
    """HTTP 206 Range + 302 redirect server hosting tricky MP4 variants."""
    vdir = tmp_path / "videos"
    vdir.mkdir(parents=True)

    # 1) 6s video: first 3.5s SOLID BLACK, last 2.5s colorful testsrc!
    # At duration=6.0s, 15% is t=0s (black), 35% is t=2s (black), 55% is t=3s -> let's make 0..2.5s black, 2.5..6s colorful!
    black_then_color = vdir / "black_intro.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=640x360:d=2.5:r=15",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=640x360:d=3.5:r=15",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
            "-map",
            "[v]",
            "-g",
            "15",
            str(black_then_color),
        ],
        check=True,
    )

    # 2) Non-faststart 8s MP4 (moov atom explicitly at the end of file, NOT faststart)
    moov_end = vdir / "moov_end.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "smptebars=s=1920x1080:d=8:r=15",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "15",
            str(moov_end),
        ],
        check=True,
    )

    # 3) Ultra-short 1.8s clip
    short_clip = vdir / "short.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=640x360:d=1.8:r=15",
            "-pix_fmt",
            "yuv420p",
            str(short_clip),
        ],
        check=True,
    )

    files_map = {
        "/cdn/black_intro.mp4": black_then_color.read_bytes(),
        "/cdn/moov_end.mp4": moov_end.read_bytes(),
        "/cdn/short.mp4": short_clip.read_bytes(),
    }
    counters: Dict[str, int] = {"playgy_hits": 0, "cdn_range_hits": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            port_num = self.server.server_address[1]  # type: ignore[index]
            if self.path.startswith("/playgy/502_FAIL"):
                self.send_response(502)
                self.end_headers()
                self.wfile.write(b"Bad Gateway")
                return

            if self.path.startswith("/playgy/1960000000000000011"):
                counters["playgy_hits"] += 1
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_num}/cdn/black_intro.mp4")
                self.end_headers()
                return

            if self.path.startswith("/playgy/1960000000000000022"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_num}/cdn/moov_end.mp4")
                self.end_headers()
                return

            if self.path.startswith("/playgy/1960000000000000033"):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_num}/cdn/short.mp4")
                self.end_headers()
                return

            data = files_map.get(self.path)
            if data is not None:
                total = len(data)
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    counters["cdn_range_hits"] += 1
                    s_str, e_str = rng.split("=", 1)[1].split("-", 1)
                    start = int(s_str) if s_str else 0
                    end = min(total - 1, int(e_str)) if e_str else total - 1
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Type", "video/mp4")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(data)
                return

            self.send_response(404)
            self.end_headers()

    class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    with ThreadedServer(("127.0.0.1", 0), Handler) as srv:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        yield f"http://127.0.0.1:{port}", counters
        srv.shutdown()


def test_screenshot_skips_black_intro_and_single_hop_resolves_302(
    tmp_path: Path, stream_stress_server: Tuple[str, Dict[str, int]]
) -> None:
    base_url, counters = stream_stress_server
    extractor = ScreenshotExtractor(ScraperConfig(), TgtoDriveConfig())

    poster = tmp_path / "black_intro_poster.jpg"
    strm_url = f"{base_url}/playgy/1960000000000000011/gcid123/99999/video.mp4"
    assert extract_guangya_file_id(strm_url) == "1960000000000000011"

    out = extractor.extract_poster(strm_url, poster)
    assert out is not None and out.exists()

    # Verify /playgy/ was only hit ONCE thanks to 302 pre-resolution!
    assert counters["playgy_hits"] == 1

    # Verify captured frame skipped the 2.5s black intro and captured colorful content
    with Image.open(poster) as img:
        stat = ImageStat.Stat(img.convert("L"))
        assert stat.mean[0] > 20.0
        assert stat.stddev[0] > 15.0


def test_screenshot_handles_moov_at_end_1080p_and_scales_cleanly(
    tmp_path: Path, stream_stress_server: Tuple[str, Dict[str, int]]
) -> None:
    base_url, _ = stream_stress_server
    extractor = ScreenshotExtractor(ScraperConfig(), TgtoDriveConfig())

    poster = tmp_path / "moov_end_poster.jpg"
    out = extractor.extract_poster(f"{base_url}/playgy/1960000000000000022/video.mp4", poster)
    assert out is not None and out.exists()
    with Image.open(poster) as img:
        # Scaled down cleanly from 1920x1080 to max width 1280
        assert img.size[0] == 1280


def test_screenshot_handles_ultra_short_clip_and_502_guangya_fallback(
    tmp_path: Path, stream_stress_server: Tuple[str, Dict[str, int]]
) -> None:
    base_url, _ = stream_stress_server

    # 1) Short 1.8s clip even with default timestamps [90, 30, 5, 1]
    extractor = ScreenshotExtractor(ScraperConfig(), TgtoDriveConfig())
    short_poster = tmp_path / "short_poster.jpg"
    out1 = extractor.extract_poster(f"{base_url}/playgy/1960000000000000033", short_poster)
    assert out1 is not None and out1.exists()

    # 2) /playgy/502_FAIL999 returns 502 -> falls back to Guangya official signedURL resolver!
    fallback_calls: list[str] = []

    def fake_gy_resolver(fid: str) -> str:
        fallback_calls.append(fid)
        return f"{base_url}/cdn/short.mp4"

    extractor_fb = ScreenshotExtractor(
        ScraperConfig(guangya_direct_url_fallback=True),
        TgtoDriveConfig(),
        guangya_url_resolver=fake_gy_resolver,
    )
    fb_poster = tmp_path / "fb_poster.jpg"
    out2 = extractor_fb.extract_poster(f"{base_url}/playgy/502_FAIL999/video.mp4", fb_poster)
    assert out2 is not None and out2.exists()
    assert fallback_calls == ["502_FAIL999"]


def test_live_tgtodrive_openapi_compatibility_if_running() -> None:
    """When live TgtoDrive container is running on :12366, verify real OpenAPI handshake & sync."""
    try:
        probe = httpx.get("http://127.0.0.1:12366/login", timeout=2.0)
        if probe.status_code >= 500:
            pytest.skip("TgtoDrive not healthy")
    except Exception:
        pytest.skip("TgtoDrive container not running on 127.0.0.1:12366")

    tcfg = TgtoDriveConfig(
        base_url="http://127.0.0.1:12366",
        web_username="admin",
        web_password="ChangeMe_StrongPass_123",
    )
    with TgtoDriveClient(tcfg) as ttd:
        health = ttd.check_health()
        assert health["reachable"] is True

        token = ttd.ensure_bearer_token(token_name="pytest-verify")
        assert token != ""

        gy_status = ttd.get_guangya_token_status()
        assert gy_status.get("success") is True

        sync_res = ttd.trigger_strm_sync(full=True)
        assert sync_res["triggered"] is True
        assert sync_res["response"]["source"] == "光鸭云盘"
