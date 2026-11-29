"""Browser integration: actual console and FastAPI, mocked external providers."""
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


def test_browser_directory_selection_and_configuration(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    import avmedia.web.app as web
    shots=Path('web-screenshots'); shots.mkdir(exist_ok=True)

    media = tmp_path / "media"
    media.mkdir()
    (media / "STRM子目录").mkdir()
    cfg = AppConfig()
    cfg.schedule.web_password = "browser-test-password"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    cfg.guangya.access_token = "fake"
    cfg.scraper.strm_library_dir = str(media)
    cfg.tgtodrive.strm_output_dir = str(media)
    cfg.organize.source_dirs = []
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    class FakeCloud:
        auth = SimpleNamespace(creds=SimpleNamespace(is_configured=True))
        def __init__(self, config): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def resolve_dir_id(self, path, **kwargs):
            assert path == "/整理库"
            return "123458"
        def list_dir(self, parent_id, **kwargs):
            return {
                "123458": [SimpleNamespace(file_id="123459",name="无番号",is_dir=True)],
                "": [SimpleNamespace(file_id="123456",name="待整理",is_dir=True),
                     SimpleNamespace(file_id="123458",name="整理库",is_dir=True)],
                "123456": [SimpleNamespace(file_id="123457",name="子目录",is_dir=True)],
            }.get(parent_id, [])

    class FakeTTD:
        def __init__(self, config): self.config = config
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def check_health(self): return {"reachable":True}
        def test_connection(self):
            assert self.config.base_url == "http://ttd.test:12366"
            return {"ok":True,"message":"TTD API 验证成功","guangya_logged_in":True}
        def trigger_strm_sync(self, *, folder_ids, wait, progress):
            assert folder_ids == ["123459"] and wait
            assert self.config.container_strm_dir == "/app/strm"
            root = media / "STRM子目录"
            (root / "旅行记录.strm").write_text("http://localhost/test", encoding="utf-8")
            progress("phase",phase="TTD STRM 生成")
            progress("total",total=1)
            progress("result",file="123459",status="success",action="STRM 同步")
            return {"triggered":True,"confirmed":True}

    monkeypatch.setattr(web, "GuangyaCloudService", FakeCloud)
    monkeypatch.setattr(web, "TgtoDriveClient", FakeTTD)
    monkeypatch.setattr(GuangyaAuthenticator, "get_user_info", lambda self: {"data":{"nickname":"浏览器测试昵称","userId":"123"}})
    def fake_emby_get(url, **kwargs):
        if url.endswith("/emby/Items"):
            return httpx.Response(200,json={"TotalRecordCount":128})
        assert url == "http://emby.test:8096/emby/Library/VirtualFolders"
        assert kwargs["headers"]["X-Emby-Token"] == "emby-test"
        return httpx.Response(200,json=[{"ItemId":"42","Name":"测试库","Locations":["/media/adult"]}])
    monkeypatch.setattr(web.httpx, "get", fake_emby_get)
    emby_calls = []
    def fake_emby_post(url, **kwargs):
        assert url == "http://emby.test:8096/emby/Items/42/Refresh"
        assert kwargs["headers"]["X-Emby-Token"] == "emby-test"
        emby_calls.append(url)
        return httpx.Response(204)
    monkeypatch.setattr(web.httpx, "post", fake_emby_post)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_web_app(cfg_path), log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width":1440,"height":1000})
                def shot(name):
                    page.screenshot(path=str(shots/(name+".png")),animations="disabled")
                page.goto(f"http://127.0.0.1:{port}/login")
                page.locator('input[name="username"]').fill("admin")
                page.locator('input[name="password"]').fill("browser-test-password")
                page.locator('form').evaluate("(form) => form.requestSubmit()")
                page.wait_for_url(f"http://127.0.0.1:{port}/")
                page.locator('[data-page="config"]').click()
                playwright.expect(page.locator("#gyProfile")).to_contain_text("浏览器测试昵称")
                shot("01-service-config")
                page.locator('[data-page="organize"]').click()
                playwright.expect(page.locator("#cfgTarget")).not_to_have_value("")
                page.get_by_role("button",name="选择 / 添加源目录").click()
                page.locator("#pickerList").get_by_text("待整理").click()
                page.locator("#pickerList").get_by_text("子目录").click()
                page.locator("#pickerSelect").click()
                playwright.expect(page.locator("#cfgSources")).to_have_value("/待整理/子目录")
                page.get_by_role("button",name="选择整理目录").click()
                page.locator("#pickerList").get_by_text("整理库").click()
                page.locator("#pickerSelect").click()
                shot("02-cloud-organize")
                page.locator('[data-page="strm"]').click()
                page.get_by_role("button",name="选择 STRM 目录").click()
                page.locator("#pickerList").get_by_text(str(media),exact=False).click()
                page.locator("#pickerList").get_by_text("STRM子目录").click()
                page.locator("#pickerSelect").click()
                shot("03-strm-generation")
                page.locator('[data-page="config"]').click()
                page.locator("#cfgTtdUrl").fill("http://ttd.test:12366")
                page.get_by_role("button",name="保存并测试 TTD").click()
                playwright.expect(page.locator("#configResult")).to_contain_text("TTD API 验证成功")
                page.locator('[data-page="emby"]').click()
                page.locator("#cfgEmbyUrl").fill("http://emby.test:8096")
                page.locator("#cfgEmbyKey").fill("emby-test")
                page.get_by_role("button",name="保存并测试 / 获取媒体库").click()
                playwright.expect(page.locator("#embyLibraries option")).to_have_attribute("value","42")
                page.locator("#cfgEmbyLibrary").fill("42")
                page.locator('[data-page="config"]').click()
                page.get_by_role("button",name="保存配置",exact=True).click()
                playwright.expect(page.locator("#configResult")).to_have_text("配置已保存")
                page.reload()
                page.locator('[data-page="emby"]').click()
                playwright.expect(page.locator("#cfgEmbyLibrary")).to_have_value("42")
                playwright.expect(page.locator("#cfgTarget")).to_have_value("/整理库")
                playwright.expect(page.locator("#cfgStrm")).to_have_value(str(media / "STRM子目录"))
                saved = load_config(cfg_path)
                assert saved.organize.source_dirs == ["/待整理/子目录"]
                assert saved.tgtodrive.strm_output_dir == str(media / "STRM子目录")
                page.locator('[data-page="strm"]').click()
                playwright.expect(page.get_by_role("button",name="生成 STRM（TTD）")).to_be_visible()
                page.get_by_role("button",name="生成 STRM（TTD）").click()
                playwright.expect(page.locator("#taskResult")).to_contain_text('"local_delta": 1', timeout=10000)
                assert (media / "STRM子目录" / "旅行记录.strm").exists()
                page.locator('[data-page="scrape"]').click()
                playwright.expect(page.get_by_role("button",name="提取无番号海报与 NFO")).to_be_visible()
                playwright.expect(page.locator("#progressPhase")).to_have_text("暂无任务",timeout=10000)
                shot("04-scrape")
                page.get_by_text("独立工具（所有 STRM）").click()
                page.get_by_role("button",name="生成缺失 NFO").click()
                playwright.expect(page.locator("#progressItems")).to_contain_text("旅行记录.strm", timeout=10000)
                playwright.expect(page.locator("#progressCounts")).to_contain_text("成功 1")
                shot("08-scrape-result")
                page.locator('[data-page="emby"]').click()
                page.get_by_role("button",name="刷新 Emby 媒体库").click()
                playwright.expect(page.locator("#taskResult")).to_contain_text("外部请求已提交",timeout=10000)
                assert len(emby_calls) == 1
                shot("05-emby")
                page.locator('[data-page="dashboard"]').click()
                playwright.expect(page.locator("#stEmby")).to_have_text("128",timeout=15000)
                shot("06-dashboard")
                page.set_viewport_size({"width":390,"height":844})
                page.locator('[data-page="organize"]').click()
                shot("07-mobile")
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
