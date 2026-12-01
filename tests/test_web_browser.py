"""Browser smoke test for the unified AVmedia Studio workflow UI."""
from pathlib import Path
import re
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
                assert page.locator(".input-zone #finalMediaDir").count() == 1
                assert page.locator("#settings #finalMediaDir").count() == 0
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

                # Simulated provider responses: exercise real UI interactions without moving cloud files.
                preview_data = {"dry_run": True, "scanned_videos": 240, "organized_coded": 183,
                                "organized_uncoded": 57, "errors": 0, "deleted_small": 0,
                                "metadata_matched":183,"metadata_unmatched":57,"metadata_lookup_errors":0,
                                "actions": [{"original_name":"sample-001.mp4","code":"DEMO-001","action":"organize_coded",
                                             "metadata_status":"matched","target_rel_dir":"有番号/DEMO-001","new_name":"DEMO-001.mp4"},
                                            {"original_name":"SSIS-999 - sample.mp4","candidate_code":"SSIS-999","action":"organize_uncoded",
                                             "metadata_status":"not_found","target_rel_dir":"无番号/SSIS-999 - sample","new_name":"SSIS-999 - sample.mp4"}]}
                fixture = {"mode":"idle"}
                def task_response(route):
                    mode = fixture["mode"]
                    p = {"phase":"", "state":"idle","total":None,"processed":0,"success":0,"errors":0,"stages":[],"items":[]}
                    result = None
                    if mode == "preview_running":
                        p.update(phase="光鸭网盘整理预览",state="running",total=240,processed=60,success=60)
                    if mode == "preview_done":
                        p.update(phase="光鸭网盘整理预览",state="finished",total=240,processed=240,success=240)
                        result={"task":"阶段一：光鸭网盘整理 (演练)","task_id":"preview-1","ok":True,"data":preview_data}
                    if mode == "run_done":
                        p.update(phase="无番号 · FFmpeg",state="finished",total=57,processed=57,success=57)
                        result={"task":"全流程流水线","task_id":"run-1","ok":True,
                                "data":{"organize":{**preview_data,"dry_run":False},"ttd_sync":{"triggered":True,"confirmed":True,"local_delta":240},
                                        "stage_three":{"publish":{"total":240,"created":240,"updated":0,"skipped":0,"errors":0},
                                                       "mdcz":{"status":"completed","confirmed":True,"verified_on_disk":True},
                                                       "uncoded":{"success":57,"errors":0,"verified_on_disk":True},
                                                       "final_inventory":{"strm":240,"complete":240,"missing_metadata":0},
                                                       "emby_refresh":{"accepted":True,"scan_confirmed":False}}}}
                    route.fulfill(json={"busy":mode=="preview_running","task":{"last_result":result},
                                        "progress":p,"latest_workflow":result if mode=="run_done" else None})
                page.route("**/api/tasks/progress",task_response)
                def submit_preview(route):
                    fixture["mode"]="preview_running"
                    route.fulfill(json={"started":True,"task_id":"preview-1"})
                page.route("**/api/tasks/organize",submit_preview)
                def submit_run(route):
                    fixture["mode"]="run_done"
                    route.fulfill(json={"started":True,"task_id":"run-1"})
                page.route("**/api/tasks/pipeline",submit_run)
                page.route("**/api/dashboard",lambda route:route.fulfill(json={"cloud":{"ok":True,"nickname":"测试账号"},
                    "ttd":{"reachable":True},"mdcz":{"ok":True},"emby":{"authorized":True,"movies":1120},
                    "local":{"exists":True,"path":"/media/strm","strm":1240,"nfo":0,"poster":0},
                    "final":{"exists":True,"path":"/media/library","strm":1240,"nfo":1183,"poster":1170},
                    "scheduler":{"pipeline":{"enabled":False}},"time":"12:00:00"}))
                page.route(re.compile(r".*/api/tasks/history\?limit=50$"), lambda route: route.fulfill(json={"items":[
                    {"task_id":"old-run","task":"增量媒体工作流","workspace":"dashboard","status":"interrupted",
                     "task_type":"incremental","can_resume":True,"started_at":"2026-12-01T10:00:00"}
                ]}))
                page.route("**/api/tasks/history/old-run/resume", lambda route: route.fulfill(json={"started":True,"task_id":"resumed-run"}))
                page.evaluate("refreshDashboard()")
                page.locator("#sourceDirs").fill("/待整理/示例")
                page.locator("#targetDir").fill("/整理完成")
                page.locator("#strmDir").fill("/media/strm")
                page.get_by_role("button", name="扫描与预览").click()
                playwright.expect(page.locator("#previewTag")).to_have_text("扫描中")
                assert page.locator("#runBtn").is_disabled()
                fixture["mode"]="preview_done"
                playwright.expect(page.locator("#mTotal")).to_have_text("240",timeout=8000)
                playwright.expect(page.locator("#mCoded")).to_have_text("183")
                playwright.expect(page.locator("#mUncoded")).to_have_text("57")
                playwright.expect(page.locator("#mStrm")).to_have_text("1,240")
                assert page.locator("#runBtn").is_enabled()
                page.screenshot(path=str(shots / "05-preview-demo.png"), animations="disabled")
                page.locator(".result-section").first.get_by_role("button",name="明细").click()
                playwright.expect(page.locator("#previewRows")).to_contain_text("sample-001.mp4")
                playwright.expect(page.locator("#previewRows")).to_contain_text("SSIS-999")
                playwright.expect(page.locator("#previewRows")).to_contain_text("候选番号未匹配")
                page.locator("#detailDialog").get_by_role("button",name="关闭").click()
                page.once("dialog", lambda dialog: dialog.accept())
                page.locator("#runBtn").click()
                playwright.expect(page.locator("#rStrm")).to_have_text("已确认 · 240 项发布",timeout=8000)
                playwright.expect(page.locator("#rEmby")).to_have_text("已提交刷新（扫描待确认）")
                page.locator(".result-section").nth(1).get_by_role("button",name="明细").click()
                playwright.expect(page.locator("#resultDetails")).to_contain_text("最终媒体库校验")
                page.locator("#detailDialog").get_by_role("button",name="关闭").click()
                playwright.expect(page.locator("#stage1")).to_have_text("已验证 183 个番号")
                playwright.expect(page.locator("#stage3")).to_contain_text("已确认")
                playwright.expect(page.locator("#stage5")).to_have_text("已提交 · 扫描待确认")
                playwright.expect(page.locator("#mdczStage")).to_have_text("元数据已校验")
                playwright.expect(page.locator("#ffmpegStage")).to_have_text("元数据已校验")
                playwright.expect(page.locator("#toast")).to_be_hidden(timeout=5000)
                playwright.expect(page.locator("#mCoded")).to_have_text("183")
                page.screenshot(path=str(shots / "06-result-demo.png"), animations="disabled")
                page.locator("#sourceDirs").fill("/另一个目录")
                assert page.locator("#runBtn").is_disabled()

                page.get_by_role("button", name="任务历史").click()
                page.get_by_role("heading", name="任务历史", exact=True).wait_for()
                page.get_by_role("button", name="从断点恢复").wait_for(state="visible", timeout=5000)
                page.once("dialog", lambda dialog: dialog.accept())
                page.get_by_role("button", name="从断点恢复").click()
                page.get_by_text("恢复任务已启动：resumed-run").wait_for(timeout=5000)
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
