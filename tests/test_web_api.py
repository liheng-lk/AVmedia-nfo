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

    app = create_web_app(cfg_path)
    client = TestClient(app)

    # Public health & HTML UI
    assert client.get("/api/health").status_code == 200
    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert "AVmedia-nfo 控制台" in html_resp.text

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

    # Config read & update roundtrip
    read_cfg = client.get("/api/config", headers=headers).json()
    read_cfg["organize"]["min_video_size_mb"] = 180.0
    put_resp = client.put("/api/config", headers=headers, json=read_cfg)
    assert put_resp.status_code == 200
    assert put_resp.json()["config"]["organize"]["min_video_size_mb"] == 180.0
