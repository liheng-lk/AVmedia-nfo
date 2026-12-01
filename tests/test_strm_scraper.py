"""End-to-end tests for Stage 3 Local STRM Scraper (Coded + Uncoded 302 FFmpeg screenshot + Emby NFO)."""

from __future__ import annotations

import http.server
import io
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Iterator
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from avmedia.config import AppConfig
from avmedia.database import StateDatabase
from avmedia.scraper.aggregator import MetadataAggregator
from avmedia.scraper.artwork import ArtworkManager
from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.pipeline import LocalStrmPipeline
from avmedia.scraper.providers.base import BaseScraperProvider


class FakeMetadataProvider(BaseScraperProvider):
    """Deterministic local provider returning rich metadata + local HTTP cover URL."""

    name = "javbus"

    def __init__(self, config, cover_url: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(config)
        self._cover_url = cover_url

    def scrape(self, code: str, category: str = "standard") -> MovieMetadata | None:
        if code == "SSIS-123":
            return MovieMetadata(
                code="SSIS-123",
                title="テスト作品タイトル",
                original_title="SSIS-123 テスト作品タイトル",
                plot="这是测试剧情简介。",
                release_date="2025-06-15",
                year="2025",
                runtime=120,
                rating=8.6,
                studio="S1 NO.1 STYLE",
                label="S1",
                series="测试系列",
                director="测试导演",
                genres=["单体作品", "高清"],
                actors=[ActorInfo(name="测试演员A")],
                cover_url=self._cover_url,
                source="javbus",
                category=category,
            )
        return None


@pytest.fixture()
def mock_ttd_media_server(tmp_path: Path) -> Iterator[str]:
    """Spin up a local HTTP server simulating TgtoDrive `/playgy/{file_id}` 302 -> MP4 + cover image."""
    srv_root = tmp_path / "http_srv"
    srv_root.mkdir(parents=True, exist_ok=True)

    # 1. Generate a real 3-second colorful MP4 video via ffmpeg (non-black frames!)
    mp4_path = srv_root / "cloud_video.mp4"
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
            "testsrc=duration=3:size=640x360:rate=15",
            "-pix_fmt",
            "yuv420p",
            str(mp4_path),
        ],
        check=True,
    )

    # 2. Generate a horizontal 800x538 JAV cover image (left blue, right red) to verify right-half crop!
    cover_path = srv_root / "cover.jpg"
    img = Image.new("RGB", (800, 538), color=(30, 80, 200))
    for x in range(400, 800):
        for y in range(538):
            img.putpixel((x, y), (220, 40, 60))
    img.save(cover_path, format="JPEG", quality=95)

    video_bytes = mp4_path.read_bytes()
    cover_bytes = cover_path.read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/playgy/"):
                # Simulate TgtoDrive 302 redirect to signed Guangya video URL
                self.send_response(302)
                port_num = self.server.server_address[1]  # type: ignore[index]
                self.send_header("Location", f"http://127.0.0.1:{port_num}/signed/video.mp4")
                self.end_headers()
                return
            if self.path.startswith("/signed/video.mp4"):
                # Support HTTP Range requests for ffmpeg -ss
                range_hdr = self.headers.get("Range")
                total = len(video_bytes)
                start, end = 0, total - 1
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr.split("=", 1)[1]
                    s_part, e_part = spec.split("-", 1)
                    if s_part:
                        start = int(s_part)
                    if e_part:
                        end = min(total - 1, int(e_part))
                    chunk = video_bytes[start : end + 1]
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
                self.wfile.write(video_bytes)
                return

            if self.path == "/cover.jpg":
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(cover_bytes)))
                self.end_headers()
                self.wfile.write(cover_bytes)
                return

            self.send_response(404)
            self.end_headers()

    class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    with ThreadedTCPServer(("127.0.0.1", 0), Handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{port}"
        httpd.shutdown()


def test_local_strm_pipeline_coded_and_uncoded_and_promote(
    tmp_path: Path, mock_ttd_media_server: str
) -> None:
    media_dir = tmp_path / "media" / "adult"
    db = StateDatabase(tmp_path / "state.db")

    # Simulate Stage 1 manifest entry for the uncoded video so original filename is preserved
    db.save_manifest_entry(
        file_id="1960000000000000099",
        original_name="神秘温泉旅行记录.mp4",
        new_name="神秘温泉旅行记录.mp4",
        folder_name="神秘温泉旅行记录",
        target_rel_dir="无番号/神秘温泉旅行记录",
    )

    # Create TTD-generated STRM files mirroring Stage 1 structure
    coded_dir = media_dir / "有番号" / "SSIS-123"
    coded_dir.mkdir(parents=True)
    (coded_dir / "SSIS-123.strm").write_text(
        f"{mock_ttd_media_server}/playgy/1960000000000000001\n", encoding="utf-8"
    )

    uncoded_dir = media_dir / "无番号" / "神秘温泉旅行记录"
    uncoded_dir.mkdir(parents=True)
    uncoded_strm = uncoded_dir / "神秘温泉旅行记录.strm"
    uncoded_strm.write_text(
        f"{mock_ttd_media_server}/playgy/1960000000000000099\n", encoding="utf-8"
    )

    cfg = AppConfig()
    cfg.scraper.strm_library_dir = str(media_dir)
    cfg.scraper.final_media_dir = str(media_dir)
    cfg.scraper.screenshot_timestamps_sec = [1, 0]
    cfg.scraper.request_delay_sec = 0.0

    fake_provider = FakeMetadataProvider(cfg.scraper, cover_url=f"{mock_ttd_media_server}/cover.jpg")
    agg = MetadataAggregator(cfg.scraper, providers=[fake_provider])

    with LocalStrmPipeline(cfg, db, aggregator=agg) as pipe:
        report = pipe.run(incremental=True)
        assert report.errors == 0
        assert report.coded_scraped == 1
        assert report.uncoded_processed == 1

        # 1. Verify Coded Branch output structure & Emby NFO content
        coded_nfo = coded_dir / "SSIS-123.nfo"
        coded_poster = coded_dir / "poster.jpg"
        coded_fanart = coded_dir / "fanart.jpg"
        assert coded_nfo.exists()
        assert coded_poster.exists()
        assert coded_fanart.exists()

        tree = ET.parse(coded_nfo)
        root = tree.getroot()
        assert root.tag == "movie"
        assert root.findtext("num") == "SSIS-123"
        assert "SSIS-123" in (root.findtext("title") or "")
        assert root.findtext("studio") == "S1 NO.1 STYLE"
        assert root.findtext("premiered") == "2025-06-15"
        assert root.find("actor/name") is not None
        assert root.find("actor/name").text == "测试演员A"  # type: ignore[union-attr]

        # Verify right-half poster cropping (should be red-dominant from right half of 800x538 cover)
        with Image.open(coded_poster) as p_img:
            pw, ph = p_img.size
            assert pw == int(round(538 * 0.70))
            assert ph == 538
            r, _, b = p_img.getpixel((pw // 2, ph // 2))
            assert r > 180 and b < 100

        # 2. Verify Uncoded Branch output structure: FFmpeg 302 keyframe poster.jpg + 同名 NFO + 待人工完善
        uncoded_nfo = uncoded_dir / "神秘温泉旅行记录.nfo"
        uncoded_poster = uncoded_dir / "poster.jpg"
        assert uncoded_nfo.exists()
        assert uncoded_poster.exists()
        assert uncoded_poster.stat().st_size > 2000

        u_root = ET.parse(uncoded_nfo).getroot()
        assert u_root.findtext("title") == "神秘温泉旅行记录"
        assert "未知" in (u_root.findtext("plot") or "")
        tags = [el.text for el in u_root.findall("tag")]
        assert "待人工完善" in tags

        # Verify incremental second run skips both items cleanly
        report2 = pipe.run(incremental=True)
        assert report2.skipped == 2
        assert report2.coded_scraped == 0
        assert report2.uncoded_processed == 0

        # 3. Verify Pending Unknowns workbench & Manual Code Promotion ("转正刮削")
        pending = db.list_pending_unknowns()
        assert len(pending) == 1
        assert pending[0]["original_title"] == "神秘温泉旅行记录"

        prom_res = pipe.promote_unknown_to_coded(uncoded_strm, "IPX-777")
        assert prom_res.status == "ok"
        assert prom_res.code == "IPX-777"
        assert (media_dir / "有番号" / "IPX-777" / "IPX-777.strm").exists()
        assert (media_dir / "有番号" / "IPX-777" / "IPX-777.nfo").exists()
        assert (media_dir / "有番号" / "IPX-777" / "poster.jpg").exists()
        assert not uncoded_dir.exists()
        assert db.list_pending_unknowns() == []
        promoted_manifest = db.lookup_manifest(file_id="1960000000000000099")
        assert promoted_manifest is not None
        assert promoted_manifest["code"] == "IPX-777"
        assert promoted_manifest["metadata_status"] == "manual"


def test_loose_uncoded_strm_keeps_filename_and_cloud_manifest(tmp_path: Path) -> None:
    from avmedia.utils.code_parser import parse_media_filename

    cfg = AppConfig()
    root = tmp_path / "library"
    root.mkdir()
    cfg.scraper.strm_library_dir = str(root)
    cfg.scraper.organize_loose_strm = True
    db = StateDatabase(tmp_path / "state.db")
    file_id = "1960000000000000099"
    original = "周末 旅行 [高清].MP4"
    db.save_manifest_entry(
        file_id=file_id, original_name=original, new_name=original,
        folder_name="旧目录", target_rel_dir="无番号/旧目录",
    )
    src = root / "周末 旅行 [高清].strm"
    url = f"http://127.0.0.1:12366/playgy/{file_id}"
    src.write_text(url, encoding="utf-8")
    existing = root / cfg.scraper.uncoded_subdir / src.stem
    existing.mkdir(parents=True)
    (existing / src.name).write_text("keep", encoding="utf-8")
    with LocalStrmPipeline(cfg, db) as pipe:
        parsed = parse_media_filename(src.name)
        assert not parsed.is_coded
        with pytest.raises(FileExistsError):
            pipe._ensure_standard_local_layout(src, root, parsed, "20261129", file_id)
        assert src.read_text(encoding="utf-8") == url
        assert (existing / src.name).read_text(encoding="utf-8") == "keep"
        (existing / src.name).unlink()
        existing.rmdir()
        dest = pipe._ensure_standard_local_layout(src, root, parsed, "20261129", file_id)
        assert dest.name == src.name
        assert dest.parent.name == src.stem
        assert dest.read_text(encoding="utf-8") == url
        assert not src.exists()
        assert db.lookup_manifest(file_id=file_id)["original_name"] == original
        assert pipe._ensure_standard_local_layout(dest, root, parsed, "20261129", file_id) == dest


def test_independent_poster_and_nfo_outputs(tmp_path, mock_ttd_media_server):
    cfg = AppConfig()
    root = tmp_path / "library"
    folder = root / "旅行记录"
    folder.mkdir(parents=True)
    path = folder / "旅行记录.strm"
    url = mock_ttd_media_server + "/playgy/1960000000000000099"
    path.write_text(url, encoding="utf-8")
    cfg.scraper.strm_library_dir = str(root)
    cfg.scraper.screenshot_timestamps_sec = [1, 0]
    db = StateDatabase(tmp_path / "output-state.db")
    events = []
    with LocalStrmPipeline(cfg, db) as pipe:
        nfo = pipe.run_outputs("nfo", progress=lambda event, **data: events.append((event,data)))
        assert nfo["success"] == 1 and path.with_suffix(".nfo").exists()
        assert not (folder / "poster.jpg").exists()
        assert ET.parse(path.with_suffix(".nfo")).getroot().findtext("title") == "旅行记录"
        before = path.with_suffix(".nfo").read_bytes()
        assert pipe.run_outputs("nfo")["skipped"] == 1
        poster = pipe.run_outputs("poster")
        assert poster["success"] == 1 and (folder / "poster.jpg").exists()
        assert path.read_text(encoding="utf-8") == url
        assert path.with_suffix(".nfo").read_bytes() == before
        assert pipe.run_outputs("poster")["skipped"] == 1
    assert any(event == "result" and data["file"] == str(path) and data["status"] == "success" for event,data in events)

def test_uncoded_manual_uses_cloud_link_first(tmp_path, monkeypatch):
    cfg=AppConfig()
    root=tmp_path/"library"
    folder=root/"旅行记录"
    folder.mkdir(parents=True)
    cfg.scraper.strm_library_dir=str(root)
    path=folder/"旅行记录.strm"
    path.write_text("http://localhost/playgy/1960000000000000099",encoding="utf-8")
    calls=[]
    probe_calls=[]
    with LocalStrmPipeline(cfg,StateDatabase(tmp_path/"state.db"),guangya_url_resolver=lambda fid: "https://example.test/direct.mp4") as pipe:
        def capture(url,target,**kwargs):
            calls.append(url)
            target.write_bytes(b"fake-poster")
            return target
        def probe(url):
            probe_calls.append(url)
            return {"duration_sec":3600,"video_codec":"h264","width":1920,"height":1080,"audio_codec":"aac","audio_channels":2}
        monkeypatch.setattr(pipe.screenshot,"extract_poster",capture)
        monkeypatch.setattr(pipe.screenshot,"probe_media_info",probe)
        result=pipe.run_outputs("uncoded")
        assert result["success"]==1 and path.with_suffix(".nfo").exists()
        assert calls==["https://example.test/direct.mp4"]
        assert probe_calls==["https://example.test/direct.mp4"]
        assert pipe.run_outputs("uncoded")["skipped"]==1


def test_uncoded_nfo_contains_ffprobe_stream_details():
    from avmedia.scraper.nfo import build_uncoded_nfo_xml
    from xml.etree import ElementTree as ET
    xml = build_uncoded_nfo_xml(title="旅行记录", unique_key="无番号/旅行记录/旅行记录",
                                media_info={"duration_sec": 3600, "video_codec": "h264",
                                            "width": 1920, "height": 1080,
                                            "audio_codec": "aac", "audio_channels": 2})
    root = ET.fromstring(xml)
    assert root.findtext("runtime") == "60"
    assert root.findtext("fileinfo/streamdetails/video/codec") == "h264"
    assert root.findtext("fileinfo/streamdetails/video/width") == "1920"
    assert root.findtext("fileinfo/streamdetails/audio/codec") == "aac"


def test_publish_strm_to_separate_final_media_root_and_keep_staging_immutable(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    final = tmp_path / "final"
    coded = staging / "有番号" / "SSIS-123" / "SSIS-123.strm"
    uncoded = staging / "无番号" / "SSIS-123 - 未匹配" / "SSIS-123 - 未匹配.strm"
    coded.parent.mkdir(parents=True)
    uncoded.parent.mkdir(parents=True)
    coded.write_text("http://ttd.local/playgy/1960000000000000001\\n", encoding="utf-8")
    uncoded.write_text("http://ttd.local/playgy/1960000000000000002\\n", encoding="utf-8")

    cfg = AppConfig()
    cfg.scraper.strm_library_dir = str(staging)
    cfg.scraper.final_media_dir = str(final)
    db = StateDatabase(tmp_path / "state.db")
    db.save_manifest_entry(
        file_id="1960000000000000002", original_name="SSIS-123 - 未匹配.mp4",
        new_name="SSIS-123 - 未匹配.mp4", folder_name="SSIS-123 - 未匹配",
        target_rel_dir="无番号/SSIS-123 - 未匹配", candidate_code="SSIS-123",
        metadata_status="not_found",
    )

    with LocalStrmPipeline(cfg, db) as pipe:
        first = pipe.publish_strm_to_final()
        assert first["created"] == 2 and first["errors"] == 0
        assert coded.exists() and uncoded.exists()  # staging is never moved
        final_uncoded = final / "无番号" / "SSIS-123 - 未匹配" / uncoded.name
        parsed, manifest = pipe._detect_code_and_manifest(final_uncoded, "1960000000000000002", root_dir=final)
        assert not parsed.is_coded
        assert manifest and manifest["metadata_status"] == "not_found"
        legacy_uncoded = final / "无番号" / "FC2-1234567 - 旧资源" / "FC2-1234567 - 旧资源.strm"
        legacy_uncoded.parent.mkdir(parents=True)
        legacy_uncoded.write_text("http://ttd.local/playgy/1960000000000000003", encoding="utf-8")
        parsed_without_manifest, _ = pipe._detect_code_and_manifest(
            legacy_uncoded, "1960000000000000003", root_dir=final)
        assert not parsed_without_manifest.is_coded
        legacy_uncoded.unlink()
        legacy_uncoded.parent.rmdir()
        second = pipe.publish_strm_to_final()
        assert second["skipped"] == 2 and second["errors"] == 0

        final_uncoded.with_suffix(".nfo").write_text("stale", encoding="utf-8")
        (final_uncoded.parent / "poster.jpg").write_bytes(b"stale")
        uncoded.write_text("http://ttd.local/playgy/1960000000000000099\\n", encoding="utf-8")
        third = pipe.publish_strm_to_final()
        assert third["updated"] == 1 and third["errors"] == 0
        assert not final_uncoded.with_suffix(".nfo").exists()
        assert not (final_uncoded.parent / "poster.jpg").exists()


def test_uncoded_requires_valid_ffprobe_metadata_before_nfo(tmp_path):
    cfg=AppConfig()
    root=tmp_path/"library"
    folder=root/"无番号"/"旅行记录"
    folder.mkdir(parents=True)
    path=folder/"旅行记录.strm"
    path.write_text("http://localhost/playgy/1960000000000000099",encoding="utf-8")
    with LocalStrmPipeline(cfg,StateDatabase(tmp_path/"state.db"),guangya_url_resolver=lambda fid:"https://example.test/direct.mp4") as pipe:
        pipe.screenshot.probe_media_info=lambda url: {}
        pipe.screenshot.extract_poster=lambda url,target,**kwargs: target
        result=pipe.run_outputs("uncoded",root_dir=root)
    assert result["errors"] == 1
    assert not path.with_suffix(".nfo").exists()
