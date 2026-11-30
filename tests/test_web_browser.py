"""Browser smoke test for the unified AVmedia Studio workflow UI."""
from pathlib import Path
import socket
import threading
import time

import pytest
import uvicorn

from avmedia.config import AppConfig, save_config
from avmedia.web.app import create_web_app


def test_browser_workflow_studio_layout_and_settings(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    shots = Path("web-screenshots-v3")
    shots.mkdir(exist_ok=True)
    cfg = AppConfig()
    cfg.schedule.web_password = "browser-test-password"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    cfg.scraper.strm_library_dir = str(tmp_path / "media")
    Path(cfg.scraper.strm_library_dir).mkdir()
    cfg.mdcz.media_root = "/media/adult"
    config_path = tmp_path / "config.yaml"
    save_config(cfg, config_path)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_web_app(config_path), log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.05)
        assert server.started
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                page.goto(f"http://127.0.0.1:{port}/login")
                page.locator('input[name="username"]').fill("admin")
                page.locator('input[name="password"]').fill("browser-test-password")
                page.locator("form").evaluate("(form) => form.requestSubmit()")
                page.wait_for_url(f"http://127.0.0.1:{port}/")
                page.get_by_role("heading", name="媒体整理工作台").wait_for()
                assert page.locator(".sidebar").count() == 0
                assert page.locator(".io-layout > .io-zone").count() == 3
                assert page.locator(".steps .step").count() == 5
                for heading in ("输入口", "处理口", "结果口"):
                    assert page.get_by_role("heading", name=heading, exact=True).is_visible()
                assert page.locator("#runBtn").is_disabled()
                assert page.locator("#sourceDirs").count() == 1
                assert page.locator("#targetDir").count() == 1
                assert page.get_by_role("button", name="扫描与预览").is_visible()
                assert page.get_by_role("button", name="开始完整整理").is_visible()
                page.screenshot(path=str(shots / "01-workflow.png"), animations="disabled")

                page.get_by_role("button", name="设置").click()
                page.locator("#mdczUrl").fill("http://mdcz.test:3838")
                page.locator("#mdczRoot").fill("/media/adult")
                page.locator("#mdczEnabled").select_option("true")
                page.locator("#mdczKey").fill("test-automation-key")
                page.get_by_role("button", name="保存设置").click()
                page.get_by_text("配置已保存").wait_for(timeout=5000)
                page.screenshot(path=str(shots / "02-settings.png"), animations="disabled")
                page.get_by_role("button", name="关闭").click()

                page.get_by_role("button", name="查看日志").click()
                page.get_by_role("heading", name="任务日志", exact=True).wait_for()
                page.screenshot(path=str(shots / "03-task-center.png"), animations="disabled")
                page.locator("#detailDialog").get_by_role("button", name="关闭").click()
                page.set_viewport_size({"width": 390, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(shots / "04-mobile.png"), animations="disabled")
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
