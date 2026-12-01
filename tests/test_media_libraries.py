from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from avmedia.config import AppConfig, MediaLibraryConfig, load_config, save_config
from avmedia.media_libraries import apply_media_library_to_config, legacy_media_library, validate_media_library
from avmedia.web.app import create_web_app


def _library(**overrides):
    payload = {
        "id": "library-1",
        "name": "测试媒体库",
        "enabled": True,
        "cloud_source_dirs": ["/待整理"],
        "cloud_archive_dir": "/AV整理库",
        "strm_staging_dir": "/media/strm",
        "strm_source_dir": "/media/strm",
        "media_output_dir": "/media/adult",
        "ttd_container_dir": "/app/strm",
        "mdcz_media_root": "/media/adult",
        "emby_media_path": "/media/adult",
    }
    payload.update(overrides)
    return payload


def test_legacy_config_migrates_to_default_media_library(tmp_path):
    config_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.organize.source_dirs = ["/incoming"]
    cfg.organize.target_root_dir = "/archive"
    cfg.scraper.strm_library_dir = "/mnt/staging"
    cfg.scraper.final_media_dir = "/mnt/library"
    save_config(cfg, config_path)

    loaded = load_config(config_path)

    assert len(loaded.media_libraries) == 1
    library = loaded.media_libraries[0]
    assert library.id == "default"
    assert loaded.active_media_library_id == "default"
    assert library.cloud_source_dirs == ["/incoming"]
    assert library.cloud_archive_dir == "/archive"
    assert library.strm_staging_dir == "/mnt/staging"
    assert library.strm_source_dir == "/mnt/staging"
    assert library.media_output_dir == "/mnt/library"


def test_load_config_recovers_when_saved_active_library_id_is_missing(tmp_path):
    config_path = tmp_path / "config.yaml"
    cfg = AppConfig(
        media_libraries=[MediaLibraryConfig.model_validate(_library(id="only-library"))],
        active_media_library_id="deleted-library",
    )
    save_config(cfg, config_path)

    loaded = load_config(config_path)

    assert loaded.active_media_library_id == "only-library"
    assert load_config(config_path).active_media_library_id == "only-library"


def test_valid_media_library_accepts_same_staging_and_source():
    result = validate_media_library(_library())
    assert result["strm_staging_dir"] == result["strm_source_dir"]


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("strm_staging_dir", "relative/staging", "绝对路径"),
        ("media_output_dir", "/", "根目录"),
        ("ttd_container_dir", "app/strm", "绝对路径"),
    ],
)
def test_rejects_invalid_paths(field, value, message):
    with pytest.raises(ValueError, match=message):
        validate_media_library(_library(**{field: value}))


def test_rejects_nested_staging_and_output():
    with pytest.raises(ValueError, match="中间目录"):
        validate_media_library(_library(media_output_dir="/media/strm/final"))


def test_rejects_strm_source_that_is_not_the_staging_directory():
    with pytest.raises(ValueError, match="来源必须与 TTD 中间库相同"):
        validate_media_library(_library(strm_source_dir="/media/adult/input"))


def test_apply_media_library_maps_runtime_config_without_conflating_container_paths():
    cfg = AppConfig()
    library = _library(
        strm_staging_dir="/srv/avmedia/staging",
        strm_source_dir="/srv/avmedia/staging",
        media_output_dir="/srv/avmedia/final",
        ttd_container_dir="/app/strm",
        mdcz_media_root="/mnt/movies",
        emby_media_path="/data/library",
    )
    apply_media_library_to_config(cfg, library)

    assert cfg.organize.source_dirs == ["/待整理"]
    assert cfg.organize.target_root_dir == "/AV整理库"
    assert cfg.scraper.strm_library_dir == "/srv/avmedia/staging"
    assert cfg.scraper.final_media_dir == "/srv/avmedia/final"
    assert cfg.tgtodrive.strm_output_dir == "/srv/avmedia/staging"
    assert cfg.tgtodrive.container_strm_dir == "/app/strm"
    assert cfg.mdcz.media_root == "/mnt/movies"
    assert cfg.emby.media_path == "/data/library"
    assert cfg.active_media_library_id == "library-1"
    assert cfg.ui_managed_settings is True


def test_rejects_cloud_source_archive_overlap():
    with pytest.raises(ValueError, match="云端来源目录"):
        validate_media_library(_library(cloud_archive_dir="/待整理/归档"))


def test_rejects_duplicate_cloud_sources():
    with pytest.raises(ValueError, match="不能重复"):
        validate_media_library(_library(cloud_source_dirs=["/incoming", "/incoming"]))


def test_media_library_api_crud_and_last_library_protection(tmp_path):
    config_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    save_config(cfg, config_path)

    client = TestClient(create_web_app(config_path))
    headers = {"X-Access-Token": "test-token"}

    listed = client.get("/api/media-libraries", headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    assert listed.json()["items"][0]["id"] == "default"
    assert listed.json()["active_id"] == "default"

    created = client.post(
        "/api/media-libraries",
        headers=headers,
        json=_library(ttd_container_dir="/app/ttd-strm", mdcz_media_root="/mnt/mdcz-movies", emby_media_path="/library/films"),
    )
    assert created.status_code == 200
    assert created.json()["created"] is True

    activated = client.post(
        "/api/media-libraries/library-1/activate",
        headers=headers,
    )
    assert activated.status_code == 200
    assert activated.json()["active_id"] == "library-1"
    assert activated.json()["config"]["scraper"]["strm_library_dir"] == "/media/strm"
    assert activated.json()["config"]["organize"]["source_dirs"] == ["/待整理"]
    assert activated.json()["config"]["tgtodrive"]["container_strm_dir"] == "/app/ttd-strm"
    assert activated.json()["config"]["mdcz"]["media_root"] == "/mnt/mdcz-movies"
    assert activated.json()["config"]["emby"]["media_path"] == "/library/films"

    reloaded = load_config(config_path)
    assert reloaded.active_media_library_id == "library-1"
    assert reloaded.scraper.final_media_dir == "/media/adult"

    updated_payload = _library(name="更新后的媒体库", media_output_dir="/srv/updated-library", ttd_container_dir="/app/ttd-strm", mdcz_media_root="/mnt/mdcz-movies", emby_media_path="/library/films")
    updated = client.put(
        "/api/media-libraries/library-1",
        headers=headers,
        json=updated_payload,
    )
    assert updated.status_code == 200
    assert updated.json()["item"]["name"] == "更新后的媒体库"
    assert updated.json()["active"] is True
    assert load_config(config_path).scraper.final_media_dir == "/srv/updated-library"

    deleted = client.delete("/api/media-libraries/library-1", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert deleted.json()["active_id"] == "default"
    assert load_config(config_path).active_media_library_id == "default"

    protected = client.delete("/api/media-libraries/default", headers=headers)
    assert protected.status_code == 409


def test_media_library_api_rejects_duplicate_name(tmp_path):
    config_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    save_config(cfg, config_path)

    client = TestClient(create_web_app(config_path))
    headers = {"X-Access-Token": "test-token"}
    first = client.post("/api/media-libraries", headers=headers, json=_library())
    assert first.status_code == 200

    duplicate = client.post(
        "/api/media-libraries",
        headers=headers,
        json=_library(id="library-2"),
    )
    assert duplicate.status_code == 422
    assert "名称已存在" in duplicate.json()["detail"]



def test_config_update_rejects_unknown_active_media_library(tmp_path):
    config_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    save_config(cfg, config_path)

    client = TestClient(create_web_app(config_path))
    headers = {"X-Access-Token": "test-token"}
    payload = load_config(config_path).model_dump(mode="json")
    payload["active_media_library_id"] = "missing-library"

    response = client.put("/api/config", headers=headers, json=payload)
    assert response.status_code == 422
    assert "当前选中的媒体库不存在" in response.json()["detail"]



def test_local_directory_browser_lists_configured_mounts_and_blocks_escape(tmp_path):
    staging = tmp_path / "staging"
    final = tmp_path / "final"
    child = staging / "season"
    outside = tmp_path / "outside"
    child.mkdir(parents=True)
    final.mkdir()
    outside.mkdir()

    config_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.schedule.web_access_token = "test-token"
    cfg.schedule.state_db_path = str(tmp_path / "state.db")
    cfg.scraper.strm_library_dir = str(staging)
    cfg.scraper.final_media_dir = str(final)
    save_config(cfg, config_path)

    client = TestClient(create_web_app(config_path))
    headers = {"X-Access-Token": "test-token"}

    root = client.get("/api/directories/local", headers=headers)
    assert root.status_code == 200
    root_paths = {item["path"] for item in root.json()["directories"]}
    assert str(staging) in root_paths
    assert str(final) in root_paths

    children = client.get(
        "/api/directories/local",
        params={"path": str(staging)},
        headers=headers,
    )
    assert children.status_code == 200
    assert children.json()["directories"] == [
        {"path": str(child), "name": "season"}
    ]

    denied = client.get(
        "/api/directories/local",
        params={"path": str(outside)},
        headers=headers,
    )
    assert denied.status_code == 403
