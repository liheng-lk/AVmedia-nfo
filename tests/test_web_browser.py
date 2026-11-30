"""Browser integration for the unified media workflow console."""
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from avmedia.config import AppConfig, save_config, load_config
from avmedia.guangya.auth import GuangyaAuthenticator
from avmedia.web.app import create_web_app


def test_browser_unified_workflow_console(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    import avmedia.web.app as web

    shots = Path("web-screenshots")
    shots.mkdir(exist_ok=True)
    media = tmp_path / "media"
    coded = media / "有番号" / "SSIS-123"
    uncoded = media / "无番号" / "旅行记录"
    coded.mkdir(parents=True)
    uncoded.mkdir(parents=True)
    (coded / "SSIS-123.strm").write_text("http://ttd.test/playgy/1960000000000000001", encoding="utf-8")
    (uncoded / "旅行记录.strm").write_text("http://ttd.test/playgy/1960000000000000002", encoding="utf-8")

    cfg = AppConfig()
    cfg.schedule.web_password = "browser-test-password"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    cfg.guangya.access_token = "fake"
    cfg.scraper.strm_library_dir = str(media)
    cfg.tgtodrive.strm_output_dir = str(media)
    cfg.emby.api_key = "emby-test"
    cfg.emby.library_id = "42"
    cfg.emby.enabled = True
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    class FakeCloud:
        auth = SimpleNamespace(creds=SimpleNamespace(is_configured=True))
        def __init__(self, config): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def resolve_dir_id(self, path, **kwargs): return "root-id"
        def list_dir(self, parent_id, **kwargs):
            return [
                SimpleNamespace(file_id="coded-id", name="有番号", is_dir=True),
                SimpleNamespace(file_id="uncoded-id", name="无番号", is_dir=True),
            ]

    class FakeTTD:
        def __init__(self, config): self.config = config
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def check_health(self): return {"reachable": True, "base_url": "http://ttd.test:12366"}
        def test_connection(self): return {"ok": True, "message": "TTD API 验证成功"}
        def trigger_strm_sync(self, *, folder_ids, wait, progress):
            assert folder_ids == ["coded-id", "uncoded-id"]
            assert wait
            progress("phase", phase="TTD STRM 生成")
            progress("total", total=2)
            progress("result", file="有番号", status="success", action="STRM 同步")
            progress("result", file="无番号", status="success", action="STRM 同步")
            return {"triggered": True, "confirmed": True, "local_delta": 2}

    class FakeMDCz:
        def __init__(self, config): self.config = config
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def test_connection(self): return {"ok": True, "message": "MDCz API Key 验证成功"}

    class FakeOrganizer:
        def __init__(self, config, cloud, db): pass
        def run(self, *, dry_run, progress):
            progress("phase", phase="番号识别", detail="扫描光鸭源目录")
            progress("total", total=2)
            progress("result", file="SSIS-123.mp4", status="success", action="有效番号", detail="识别成功")
            progress("result", file="旅行记录.mp4", status="success", action="无有效番号", detail="进入无番号队列")
            progress("finish", state="finished", detail="扫描预览完成" if dry_run else "整理完成")
            return SimpleNamespace(to_dict=lambda: {
                "dry_run": dry_run, "scanned_videos": 2, "organized_coded": 1,
                "organized_uncoded": 1, "skipped": 0, "errors": 0, "deleted_empty_dirs": 0,
                "actions": [],
            })

    monkeypatch.setattr(web, "GuangyaCloudService", FakeCloud)
    monkeypatch.setattr(web, "TgtoDriveClient", FakeTTD)
    monkeypatch.setattr(web, "MDCzClient", FakeMDCz)
    monkeypatch.setattr(web, "CloudOrganizer", FakeOrganizer)
    monkeypatch.setattr(GuangyaAuthenticator, "get_user_info", lambda self: {"data": {"nickname": "浏览器测试昵称", "userId": "123"}})

    def fake_emby_get(url, **kwargs):
        assert kwargs["headers"]["X-Emby-Token"] == "emby-test"
        if url.endswith("/emby/Items"):
            return httpx.Response(200, json={"TotalRecordCount": 128})
        if url.endswith("/emby/Library/VirtualFolders"):
            return httpx.Response(200, json=[{"ItemId": "42", "Name": "测试媒体库", "Locations": ["/media/adult"]}])
        raise AssertionError(url)
    monkeypatch.setattr(web.httpx, "get", fake_emby_get)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_web_app(cfg_path), log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                def shot(name):
                    page.screenshot(path=str(shots / (name + ".png")), animations="disabled")

                page.goto(f"http://127.0.0.1:{port}/login")
                page.locator('input[name="username"]').fill("admin")
                page.locator('input[name="password"]').fill("browser-test-password")
                page.locator("form").evaluate("(form) => form.requestSubmit()")
                page.wait_for_url(f"http://127.0.0.1:{port}/")
                playwright.expect(page.locator(".nav button")).to_have_count(4)
                playwright.expect(page.locator('[data-page="auth"]')).to_have_count(0)
                playwright.expect(page.locator("#statTotal")).not_to_have_text("—", timeout=10000)
                shot("01-workbench")

                page.locator('[data-page="settings"]').click()
                playwright.expect(page.locator("#gyProfile")).to_contain_text("浏览器测试昵称")
                page.locator("#cfgTtdUrl").fill("http://ttd.test:12366")
                page.locator("#cfgMdczUrl").fill("http://mdcz.test:3838")
                page.locator("#cfgMdczKey").fill("mdcz-test")
                page.locator("#cfgMdczRoot").fill("/media/adult")
                page.locator("#cfgEmbyUrl").fill("http://emby.test:8096")
                page.locator("#cfgEmbyKey").fill("emby-test")
                page.locator("#cfgEmbyLibrary").fill("42")
                page.locator("#cfgEmbyPath").fill("/media/adult")
                page.get_by_role("button", name="保存全部设置").click()
                playwright.expect(page.locator("#settingsMessage")).to_contain_text("设置已保存")
                page.locator("#btnTestMdcz").click()
                playwright.expect(page.locator("#mdczMessage")).to_contain_text("MDCz API Key 验证成功")
                page.locator("#btnTestTtdSettings").click()
                playwright.expect(page.locator("#ttdMessage")).to_contain_text("TTD API 验证成功")
                page.locator("#btnTestEmby").click()
                playwright.expect(page.locator("#embyMessage")).to_contain_text("成功")
                shot("02-settings")

                page.locator('[data-page="workspace"]').click()
                page.locator("#cfgSources").fill("/待整理")
                page.locator("#cfgTarget").fill("/AV整理库")
                page.locator("#btnPreview").click()
                playwright.expect(page.locator("#progressPhase")).to_have_text("番号识别", timeout=10000)
                playwright.expect(page.locator("#progressCounts")).to_contain_text("成功 2", timeout=10000)
                playwright.expect(page.locator("#organizeSummary")).to_contain_text("扫描 2 个视频", timeout=10000)
                shot("03-preview-result")

                page.locator('[data-page="library"]').click()
                playwright.expect(page.locator("#resourceRows tr")).to_have_count(2)
                shot("04-library")

                page.locator('[data-page="tasks"]').click()
                playwright.expect(page.locator("#runList")).to_contain_text("资源扫描与分类预览", timeout=10000)
                playwright.expect(page.locator("#runEvents")).to_contain_text("番号识别", timeout=10000)
                shot("05-tasks")

                page.set_viewport_size({"width": 390, "height": 844})
                page.locator('[data-page="workspace"]').click()
                shot("06-mobile")
                saved = load_config(cfg_path)
                assert saved.mdcz.enabled and saved.mdcz.api_key == "mdcz-test"
                assert saved.organize.source_dirs == ["/待整理"]
                assert saved.organize.target_root_dir == "/AV整理库"
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
