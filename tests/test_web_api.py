"""Tests for FastAPI Web Console configuration, status, auth token, and access protection."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from avmedia.config import AppConfig, save_config
from avmedia.web.app import create_web_app


def test_web_console_endpoints_and_config_roundtrip(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.guangya.auth_file = str(tmp_path / "guangya_auth.json")
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.scraper.strm_library_dir = str(tmp_path / "media")
    cfg.schedule.web_access_token = "secret123"

    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)
    assert cfg_path.exists()
    assert not list(tmp_path.glob(".config.yaml.*.tmp"))
    assert cfg_path.stat().st_mode & 0o777 == 0o600

    app = create_web_app(cfg_path)
    client = TestClient(app)

    # Public health & HTML UI
    assert client.get("/api/health").status_code == 200
    ready = client.get("/api/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert "AVmedia Studio" in html_resp.text
    assert "媒体整理工作台" in html_resp.text
    assert all(zone in html_resp.text for zone in ("input-zone", "process-zone", "output-zone"))

    # Protected API rejects missing token
    assert client.get("/api/status").status_code == 401

    headers = {"X-Access-Token": "secret123"}
    status_resp = client.get("/api/status", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["guangya"]["configured"] is False

    # Save manual token & re-check status
    tk_resp = client.post(
        "/api/auth/token",
        headers=headers,
        json={"access_token": "acc_abc", "refresh_token": "ref_xyz"},
    )
    assert tk_resp.status_code == 200
    assert client.get("/api/status", headers=headers).json()["guangya"]["configured"] is True

    # Workflow execution requires explicit preview confirmation.
    assert client.post("/api/tasks/pipeline", headers=headers, json={}).status_code == 400

    # Config read & update roundtrip
    read_cfg = client.get("/api/config", headers=headers).json()
    read_cfg["organize"]["min_video_size_mb"] = 180.0
    put_resp = client.put("/api/config", headers=headers, json=read_cfg)
    assert put_resp.status_code == 200
    assert put_resp.json()["config"]["organize"]["min_video_size_mb"] == 180.0



def test_web_login_session_protects_api_and_logout(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.guangya.auth_file = str(tmp_path / "guangya_auth.json")
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_username = "admin"
    cfg.schedule.web_password = "a-strong-test-password"
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    client = TestClient(create_web_app(cfg_path))
    assert client.get("/api/config").status_code == 401

    wrong = client.post(
        "/login",
        data={"username": "admin", "password": "wrong"},
        follow_redirects=False,
    )
    assert wrong.status_code == 303
    assert client.get("/api/config").status_code == 401

    good = client.post(
        "/login",
        data={"username": "admin", "password": "a-strong-test-password"},
        follow_redirects=False,
    )
    assert good.status_code == 303
    assert "avmedia_session" in good.cookies
    assert client.get("/api/config").status_code == 200

    client.get("/logout", follow_redirects=False)
    assert client.get("/api/config").status_code == 401


def test_web_api_fails_closed_when_no_admin_password_or_token(tmp_path: Path) -> None:
    cfg = AppConfig()
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_password = ""
    cfg.schedule.web_access_token = ""
    cfg_path = tmp_path / "config.yaml"
    save_config(cfg, cfg_path)

    client = TestClient(create_web_app(cfg_path))
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/config").status_code == 503
    assert client.get("/login").status_code == 503


def test_ui_settings_override_compose_integration_defaults(tmp_path, monkeypatch):
    from avmedia.config import load_config
    monkeypatch.setenv("AVMEDIA_TTD_URL", "http://compose:12366")
    monkeypatch.setenv("AVMEDIA_STRM_DIR", "/media/default")
    monkeypatch.setenv("AVMEDIA_EMBY_URL", "http://compose:8096")
    cfg = AppConfig()
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_access_token = "test-token"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token": "test-token"}
    data = client.get("/api/config", headers=headers).json()
    assert data["tgtodrive"]["base_url"] == "http://compose:12366"
    data["tgtodrive"]["base_url"] = "http://ttd:12366"
    data["emby"]["server_url"] = "http://emby:8096"
    data["scraper"]["strm_library_dir"] = str(tmp_path / "media")
    data["organize"]["source_dirs"] = ["/源目录/子目录"]
    data["organize"]["target_root_dir"] = "/整理目录"
    assert client.put("/api/config", headers=headers, json=data).status_code == 200
    saved = load_config(path)
    assert saved.tgtodrive.base_url == "http://ttd:12366"
    assert saved.emby.server_url == "http://emby:8096"
    assert saved.scraper.strm_library_dir == saved.tgtodrive.strm_output_dir == str(tmp_path / "media")
    assert saved.organize.source_dirs == ["/源目录/子目录"]
    assert TestClient(create_web_app(path)).get("/api/config", headers=headers).json()["organize"]["target_root_dir"] == "/整理目录"


def test_directory_browsers_are_authenticated_and_list_only_folders(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import avmedia.web.app as web
    cfg = AppConfig()
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_access_token = "test-token"
    root = tmp_path / "media"
    root.mkdir()
    (root / "child").mkdir()
    (root / "file.strm").touch()
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    cfg.scraper.strm_library_dir = str(root)
    cfg.scraper.final_media_dir = str(root)
    path = tmp_path / "config.yaml"
    save_config(cfg, path)

    class FakeCloud:
        auth = SimpleNamespace(creds=SimpleNamespace(is_configured=True))
        def __init__(self, config): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def list_dir(self, parent_id):
            assert parent_id == "123456"
            return [SimpleNamespace(file_id="123457", name="子目录", is_dir=True),
                    SimpleNamespace(file_id="123458", name="file.mp4", is_dir=False)]

    monkeypatch.setattr(web, "GuangyaCloudService", FakeCloud)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token": "test-token"}
    assert client.get("/api/directories/cloud").status_code == 401
    assert client.get("/api/directories/local").status_code == 401
    assert client.get("/api/directories/cloud", params={"parent_id":"123456"}, headers=headers).json()["directories"] == [{"id":"123457","name":"子目录"}]
    local = client.get("/api/directories/local", params={"path":str(root)}, headers=headers)
    assert local.json()["directories"] == [{"path":str(root / "child"),"name":"child"}]
    assert client.get("/api/directories/local", params={"path":str(tmp_path)}, headers=headers).status_code == 403
    assert client.get("/api/directories/local", params={"path":str(root / "escape")}, headers=headers).status_code == 403


def test_profile_nested_fields_and_emby_test(tmp_path, monkeypatch):
    import httpx
    import avmedia.web.app as web
    from avmedia.guangya.auth import GuangyaAuthenticator
    cfg = AppConfig()
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_access_token = "test-token"
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    cfg.guangya.access_token = "fake"
    cfg.emby.api_key = "fake-emby"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    monkeypatch.setattr(GuangyaAuthenticator, "get_user_info", lambda self: {"data":{"user":{"nickName":"测试昵称","userId":"123"}}})
    def fake_get(url, **kw):
        assert url.endswith("/emby/Library/VirtualFolders")
        assert kw["headers"]["X-Emby-Token"] == "fake-emby"
        return httpx.Response(200, json=[{"ItemId":"11","Name":"媒体库"}])
    monkeypatch.setattr(web.httpx, "get", fake_get)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token": "test-token"}
    assert client.get("/api/auth/profile", headers=headers).json()["nickname"] == "测试昵称"
    assert client.post("/api/connections/test/emby", headers=headers).json()["libraries"] == [{"id":"11","name":"媒体库"}]
    assert client.post("/api/connections/test/emby").status_code == 401


def test_ttd_connection_checks_real_http_response_without_minting_token():
    import httpx
    from avmedia.config import TgtoDriveConfig
    from avmedia.ttd.client import TgtoDriveClient
    paths = []
    def handler(request):
        paths.append(request.url.path)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer fake-token"
        return httpx.Response(200, json={"success": True, "status": {"has_access_token": True}})
    config = TgtoDriveConfig(openapi_token="fake-token")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with TgtoDriveClient(config, http_client=http) as ttd:
            result = ttd.test_connection()
            assert result["ok"] and result["guangya_logged_in"]
    assert paths == ["/api/guangya/token/status"]
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(401, json={"success":False}))) as http:
        with TgtoDriveClient(config, http_client=http) as ttd:
            assert not ttd.test_connection()["ok"]


def test_qr_poll_reuses_device_identity(tmp_path, monkeypatch):
    from avmedia.guangya.auth import GuangyaAuthenticator
    cfg = AppConfig()
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.web_access_token = "test-token"
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    seen = []
    def start(self):
        seen.append(self.creds.device_id)
        return {"device_code":"qr-test","qr_image_data_url":"data:image/png;base64,","verification_uri_complete":"https://example.org","expires_in":300,"interval":3}
    def poll(self, code):
        assert code == "qr-test"
        assert self.creds.device_id == seen[0]
        return {"status":"authorized","nickname":"测试账号"}
    monkeypatch.setattr(GuangyaAuthenticator, "qrcode_start", start)
    monkeypatch.setattr(GuangyaAuthenticator, "qrcode_poll", poll)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token":"test-token"}
    assert client.post("/api/auth/qrcode/start", headers=headers).status_code == 200
    assert client.post("/api/auth/qrcode/poll", headers=headers, json={"device_code":"qr-test"}).json()["nickname"] == "测试账号"
    assert client.post("/api/auth/qrcode/poll", headers=headers, json={"device_code":"qr-test"}).json()["status"] == "expired"


def test_task_progress_and_nfo_endpoint(tmp_path):
    import time
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    root = tmp_path / "media"
    root.mkdir()
    cfg.scraper.strm_library_dir = str(root)
    cfg.scraper.final_media_dir = str(root)
    source = root / "旅行记录.strm"
    source.write_text("http://localhost/example", encoding="utf-8")
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token":"test-token"}
    assert client.get("/api/tasks/progress").status_code == 401
    assert client.post("/api/tasks/nfo", headers=headers, json={}).status_code == 200
    for _ in range(100):
        data = client.get("/api/tasks/progress", headers=headers).json()
        if not data["task"]["running"]:
            break
        time.sleep(.05)
    assert data["task"]["last_result"]["ok"]
    assert data["progress"]["total"] == data["progress"]["success"] == 1
    assert data["progress"]["active"] == []
    assert any(item.get("file") == str(source) for item in data["progress"]["items"])
    assert source.with_suffix(".nfo").exists()
    history = client.get("/api/tasks/history", headers=headers)
    assert history.status_code == 200
    assert history.json()["items"][0]["task_id"] == data["task"]["task_id"]
    detail = client.get("/api/tasks/history/" + data["task"]["task_id"], headers=headers)
    assert detail.status_code == 200
    assert detail.json()["status"] == "succeeded"
    assert detail.json()["events"]
    assert any(event["type"] == "phase" for event in detail.json()["events"])
    assert detail.json()["steps"][0]["step_key"] == "output_nfo"
    assert detail.json()["steps"][0]["status"] == "succeeded"


def test_ttd_organized_sync_does_not_fallback_and_emby_refresh(tmp_path, monkeypatch):
    import time
    import httpx
    import avmedia.web.app as web
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.scraper.strm_library_dir = str(tmp_path / "media")
    Path(cfg.scraper.strm_library_dir).mkdir()
    cfg.emby.api_key = "emby-test"
    cfg.emby.library_id = "42"
    path = tmp_path / "config.yaml"
    save_config(cfg, path)
    calls = []
    class Cloud:
        def __init__(self, config): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def resolve_dir_id(self, path, **kwargs): return "123456"
        def list_dir(self, parent): return []
    class TTD:
        def __init__(self, config): calls.append("ttd")
    monkeypatch.setattr(web, "GuangyaCloudService", Cloud)
    monkeypatch.setattr(web, "TgtoDriveClient", TTD)
    def fake_post(url, **kwargs):
        calls.append(url)
        assert kwargs["headers"]["X-Emby-Token"] == "emby-test"
        return httpx.Response(204)
    monkeypatch.setattr(web.httpx, "post", fake_post)
    client = TestClient(create_web_app(path))
    headers = {"X-Access-Token":"test-token"}
    def wait():
        for _ in range(100):
            data = client.get("/api/tasks/progress", headers=headers).json()
            if not data["task"]["running"]:
                return data
            time.sleep(.05)
        raise AssertionError("task did not finish")
    assert client.post("/api/tasks/ttd-sync", headers=headers, json={"mode":"organized"}).status_code == 200
    assert not wait()["task"]["last_result"]["ok"]
    assert calls == []
    assert client.post("/api/tasks/emby-refresh", headers=headers, json={}).status_code == 200
    result = wait()
    assert result["task"]["last_result"]["ok"]
    assert result["progress"]["state"] == "submitted"
    assert calls == ["http://127.0.0.1:8096/emby/Items/42/Refresh"]


def test_ttd_manual_folder_sync_confirms_only_successful_completion():
    import httpx
    from avmedia.config import TgtoDriveConfig
    from avmedia.ttd.client import TgtoDriveClient
    requests = []
    def handler(req):
        requests.append((req.method, req.url.path))
        assert req.headers["Authorization"] == "Bearer test-token"
        if req.url.path == "/api/manual-strm-sync/run":
            import json
            assert json.loads(req.content) == {"provider":"guangya","folder_id":"123459","strm_dir":"/app/strm"}
            return httpx.Response(202,json={"success":True,"task_id":"task-1"})
        if req.url.path == "/api/manual-strm-groups":
            return httpx.Response(200,json={"tasks":{"task-1":{"status":"completed","running":False}}})
        raise AssertionError(req.url)
    cfg = TgtoDriveConfig(openapi_token="test-token")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with TgtoDriveClient(cfg,http_client=http) as client:
            result = client.trigger_strm_sync(folder_ids=["123459"],wait=True)
    assert result["triggered"] and result["confirmed"]
    assert requests == [("POST","/api/manual-strm-sync/run"),("GET","/api/manual-strm-groups")]


def test_incremental_scheduler_defaults_off_and_respects_interval(tmp_path):
    cfg = AppConfig()
    cfg.schedule.web_password = "scheduler-test-password"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.schedule.enable_scheduler = True
    cfg.schedule.auto_pipeline = True
    cfg.schedule.pipeline_interval_min = 30
    cfg_path = tmp_path / "scheduler.yaml"
    save_config(cfg, cfg_path)
    app = create_web_app(cfg_path)
    first = app.state.scheduler_tick(0)
    assert first["pipeline"]["enabled"] is True
    assert first["pipeline"]["next_in_seconds"] == 1800
    second = app.state.scheduler_tick(1799)
    assert second["pipeline"]["next_in_seconds"] == 1
    cfg.schedule.auto_pipeline = False
    save_config(cfg, cfg_path)
    disabled = app.state.scheduler_tick(1800)
    assert disabled["pipeline"]["enabled"] is False


def test_load_config_migrates_legacy_single_media_path_without_changing_emby_root(tmp_path):
    from avmedia.config import load_config
    path = tmp_path / "config.yaml"
    path.write_text(
        "ui_managed_settings: true\n"
        "scraper:\n  strm_library_dir: /media/adult\n"
        "tgtodrive:\n  strm_output_dir: /media/adult\n",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.scraper.strm_library_dir == "/media/strm"
    assert cfg.tgtodrive.strm_output_dir == "/media/strm"
    assert cfg.scraper.final_media_dir == "/media/adult"
    assert cfg.mdcz.media_root == "/media/adult"
    assert cfg.emby.media_path == "/media/adult"
    persisted = load_config(path)
    assert persisted.scraper.strm_library_dir == "/media/strm"


def test_resume_endpoint_blocks_unconfirmed_remote_task(tmp_path):
    from fastapi.testclient import TestClient
    from avmedia.utils.task_store import TaskRunStore

    cfg = AppConfig()
    cfg.schedule.web_access_token = "resume-test-token"
    cfg.schedule.state_db_path = str(tmp_path / "resume-state.db")
    cfg.guangya.auth_file = str(tmp_path / "auth.json")
    config_path = tmp_path / "config.yaml"
    save_config(cfg, config_path)

    store = TaskRunStore(cfg.schedule.state_db_path)
    store.create("pending-run", "TTD 同步", "strm", task_type="ttd_sync", payload={"mode": "organized"})
    store.plan_step("pending-run", "ttd_sync", "TTD 同步", inputs={"mode": "organized"})
    store.start_step("pending-run", "ttd_sync")
    store.finish_step(
        "pending-run", "ttd_sync", "awaiting_confirmation",
        result={"triggered": True, "confirmed": False, "task_id": "remote-1"},
    )
    store.finish("pending-run", "awaiting_confirmation")

    client = TestClient(create_web_app(config_path))
    response = client.post(
        "/api/tasks/history/pending-run/resume",
        headers={"X-Access-Token": "resume-test-token"},
    )
    assert response.status_code == 409
    assert "尚未核验" in response.json()["detail"]
