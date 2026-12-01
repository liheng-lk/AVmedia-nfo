"""Tests for Stage 1 Guangya Cloud Organizer (verifies filtering, renaming, archiving, and no-NFO rule)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from avmedia.config import CloudOrganizeConfig, GuangyaConfig
from avmedia.database import StateDatabase
from avmedia.guangya.auth import GuangyaAuthenticator, GuangyaCredentials
from avmedia.guangya.client import GuangyaCloudService
from avmedia.guangya.organizer import CloudOrganizer


class FakeGuangyaSDK:
    """In-memory fake GuangyaClient simulating Guangya Cloud folder & file operations."""

    def __init__(self) -> None:
        self.token = "fake_access_token"
        self.refresh_token_value = "fake_refresh_token"
        self._next_id = 5000
        # Map node_id -> dict(fileId, fileName, parentId, fileSize, resType, fileType)
        self.nodes: Dict[str, Dict[str, Any]] = {
            "100": {
                "fileId": "100",
                "fileName": "待整理",
                "parentId": "",
                "fileSize": 0,
                "resType": 2,
                "fileType": 0,
            },
            "101": {
                "fileId": "101",
                "fileName": "小广告宣传片.mp4",
                "parentId": "100",
                "fileSize": 25 * 1024 * 1024,  # 25 MB -> should be deleted
                "resType": 1,
                "fileType": 2,
            },
            "102": {
                "fileId": "102",
                "fileName": "hhd800.com@ssis00123-C_1080p.mp4",
                "parentId": "100",
                "fileSize": 1800 * 1024 * 1024,  # 1.8 GB -> SSIS-123.mp4
                "resType": 1,
                "fileType": 2,
            },
            "103": {
                "fileId": "103",
                "fileName": "FC2-PPV-7654321.mkv",
                "parentId": "100",
                "fileSize": 950 * 1024 * 1024,  # 950 MB -> FC2-7654321.mkv
                "resType": 1,
                "fileType": 2,
            },
            "104": {
                "fileId": "104",
                "fileName": "周末自拍无编号高清.mp4",
                "parentId": "100",
                "fileSize": 600 * 1024 * 1024,  # 600 MB -> 无番号/原文件主名/原文件名.mp4
                "resType": 1,
                "fileType": 2,
            },
        }
        self.deleted_ids: List[str] = []
        self.uploaded_files: List[str] = []

    def close(self) -> None:
        pass

    def fs_files(
        self,
        parent_id: Optional[str] = None,
        page: int = 0,
        page_size: int = 100,
        **_: Any,
    ) -> Dict[str, Any]:
        pid = "" if parent_id is None else str(parent_id)
        items = [n for n in self.nodes.values() if n["parentId"] == pid and n["fileId"] not in self.deleted_ids]
        start = page * page_size
        return {"data": {"list": items[start : start + page_size]}}

    def fs_create_dir(
        self,
        dir_name: str,
        parent_id: Optional[str] = None,
        fail_if_name_exist: bool = True,
    ) -> Dict[str, Any]:
        pid = "" if parent_id is None else str(parent_id)
        for n in self.nodes.values():
            if n["parentId"] == pid and n["fileName"] == dir_name and n["resType"] == 2:
                return {"data": {"fileId": n["fileId"]}}
        self._next_id += 1
        fid = str(self._next_id)
        self.nodes[fid] = {
            "fileId": fid,
            "fileName": dir_name,
            "parentId": pid,
            "fileSize": 0,
            "resType": 2,
            "fileType": 0,
        }
        return {"data": {"fileId": fid}}

    def fs_rename(self, file_id: str, new_name: str) -> Dict[str, Any]:
        self.nodes[str(file_id)]["fileName"] = new_name
        return {"msg": "success"}

    def fs_move(self, file_ids: List[str], parent_id: Optional[str] = None) -> Dict[str, Any]:
        pid = "" if parent_id is None else str(parent_id)
        for fid in file_ids:
            self.nodes[str(fid)]["parentId"] = pid
        return {"msg": "success"}

    def fs_delete(self, file_ids: List[str]) -> Dict[str, Any]:
        for fid in file_ids:
            self.deleted_ids.append(str(fid))
        return {"msg": "success"}

    def file_upload(self, file_path: str, parent_id: Optional[int] = None) -> Dict[str, Any]:
        self.uploaded_files.append(file_path)
        raise AssertionError("Violation of core constraint: Cloud Organizer must NEVER upload files!")


def _metadata_lookup(code: str, category: str):
    return SimpleNamespace(is_valid=True, title=f"元数据：{code}"), "matched"


def _make_service(tmp_path: Path, sdk: FakeGuangyaSDK) -> GuangyaCloudService:
    gcfg = GuangyaConfig(
        auth_file=str(tmp_path / "auth.json"),
        access_token="fake_access_token",
        refresh_token="fake_refresh_token",
        request_interval_sec=0.0,
    )
    auth = GuangyaAuthenticator(gcfg)
    auth.creds = GuangyaCredentials(
        access_token="fake_access_token",
        refresh_token="fake_refresh_token",
    )
    return GuangyaCloudService(gcfg, authenticator=auth, sdk_client=sdk)  # type: ignore[arg-type]


def test_cloud_organizer_dry_run_does_not_mutate(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    ocfg = CloudOrganizeConfig(
        dry_run=True,
        source_dirs=["/待整理"],
        target_root_dir="/AV整理库",
        min_video_size_mb=100.0,
    )

    report = CloudOrganizer(ocfg, cloud, db, metadata_lookup=_metadata_lookup).run()
    assert report.dry_run is True
    assert report.scanned_videos == 4
    assert report.deleted_small == 1
    assert report.organized_coded == 2
    assert report.organized_uncoded == 1
    # Verify cloud state untouched in dry-run
    assert sdk.deleted_ids == []
    assert sdk.nodes["102"]["fileName"] == "hhd800.com@ssis00123-C_1080p.mp4"


def test_cloud_organizer_executes_cleanly_without_nfo_on_cloud(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    ocfg = CloudOrganizeConfig(
        dry_run=False,
        source_dirs=["/待整理"],
        target_root_dir="/AV整理库",
        min_video_size_mb=100.0,
    )

    report = CloudOrganizer(ocfg, cloud, db, metadata_lookup=_metadata_lookup).run()
    assert report.errors == 0
    assert report.deleted_small == 1
    assert "101" in sdk.deleted_ids
    assert report.organized_coded == 2
    assert report.organized_uncoded == 1

    # Check standardized filenames on Cloud
    assert sdk.nodes["102"]["fileName"] == "SSIS-123.mp4"
    assert sdk.nodes["103"]["fileName"] == "FC2-7654321.mkv"
    assert sdk.nodes["104"]["fileName"] == "周末自拍无编号高清.mp4"

    # Verify NO .nfo or .jpg exists anywhere on Cloud
    for node in sdk.nodes.values():
        assert not node["fileName"].endswith((".nfo", ".jpg", ".png"))
    assert sdk.uploaded_files == []

    # Verify manifest recorded original uncoded filename & Chinese sub flag
    m_coded = db.lookup_manifest(file_id="102")
    assert m_coded is not None
    assert m_coded["code"] == "SSIS-123"
    assert m_coded["has_chinese_sub"] == 1

    m_uncoded = db.lookup_manifest(file_id="104")
    assert m_uncoded is not None
    assert m_uncoded["original_name"] == "周末自拍无编号高清.mp4"
    assert m_uncoded["folder_name"] == "周末自拍无编号高清"
    assert m_uncoded["target_rel_dir"] == "无番号/周末自拍无编号高清"
    assert sdk.nodes[sdk.nodes["104"]["parentId"]]["fileName"] == "周末自拍无编号高清"
    assert m_uncoded["new_name"] == "周末自拍无编号高清.mp4"


def test_uncoded_keeps_exact_name_with_legacy_template(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    sdk.nodes["104"]["fileName"] = "周末 旅行 [高清].MP4"
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    cfg = CloudOrganizeConfig(
        dry_run=False, source_dirs=["/待整理"], target_root_dir="/AV整理库",
        uncoded_filename_template="video.{ext}", uncoded_dir_template="无番号/未知-{date}-{seq:03d}",
        min_video_size_mb=100.0,
    )
    report = CloudOrganizer(cfg, cloud, db, metadata_lookup=_metadata_lookup).run()
    assert report.errors == 0
    assert report.organized_uncoded == 1
    assert sdk.nodes["104"]["fileName"] == "周末 旅行 [高清].MP4"
    assert db.lookup_manifest(file_id="104")["new_name"] == "周末 旅行 [高清].MP4"



def test_uncoded_same_stem_collision_never_moves_second_video(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    sdk.nodes["105"] = dict(sdk.nodes["104"], fileId="105", fileName="周末自拍无编号高清.mkv")
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    cfg = CloudOrganizeConfig(dry_run=False, source_dirs=["/待整理"], target_root_dir="/AV整理库")
    report = CloudOrganizer(cfg, cloud, db, metadata_lookup=_metadata_lookup).run()
    assert report.organized_uncoded == 1
    assert report.errors == 1
    assert sdk.nodes["105"]["parentId"] == "100"
    assert sdk.nodes["105"]["fileName"] == "周末自拍无编号高清.mkv"
    assert sdk.nodes["104"]["parentId"] != "100"

def test_cleanup_only_emptied_source_children(tmp_path):
    sdk = FakeGuangyaSDK()
    sdk.nodes["201"] = dict(fileId="201",fileName="aaa",parentId="100",fileSize=0,resType=2,fileType=0)
    sdk.nodes["202"] = dict(fileId="202",fileName="keep",parentId="100",fileSize=0,resType=2,fileType=0)
    sdk.nodes["203"] = dict(fileId="203",fileName="note.txt",parentId="202",fileSize=1,resType=1,fileType=1)
    sdk.nodes["104"]["parentId"]="201"
    sdk.nodes["103"]["parentId"]="202"
    cloud = _make_service(tmp_path,sdk)
    cfg = CloudOrganizeConfig(dry_run=False,source_dirs=["/待整理"],target_root_dir="/AV整理库")
    db=StateDatabase(tmp_path/"state.db")
    preview=CloudOrganizer(cfg,cloud,db,metadata_lookup=_metadata_lookup).run(dry_run=True)
    assert preview.deleted_empty_dirs==0 and not sdk.deleted_ids
    result=CloudOrganizer(cfg,cloud,db,metadata_lookup=_metadata_lookup).run()
    assert result.deleted_empty_dirs==1
    assert "201" in sdk.deleted_ids
    assert "100" not in sdk.deleted_ids and "202" not in sdk.deleted_ids and "203" not in sdk.deleted_ids


def test_empty_cleanup_refuses_invalid_listing(tmp_path):
    sdk=FakeGuangyaSDK()
    sdk.nodes["201"]=dict(fileId="201",fileName="aaa",parentId="100",fileSize=0,resType=2,fileType=0)
    sdk.nodes["104"]["parentId"]="201"
    original=sdk.fs_files
    def fs_files(parent_id=None,**kwargs):
        # After the video has moved, simulate malformed/unauthorized listing.
        if str(parent_id)=="201" and sdk.nodes["104"]["parentId"]!="201":
            return {"code":401,"message":"unauthorized"}
        return original(parent_id=parent_id,**kwargs)
    sdk.fs_files=fs_files
    cloud=_make_service(tmp_path,sdk)
    cfg=CloudOrganizeConfig(dry_run=False,source_dirs=["/待整理"],target_root_dir="/AV整理库")
    result=CloudOrganizer(cfg,cloud,StateDatabase(tmp_path/"state.db"),metadata_lookup=_metadata_lookup).run()
    assert result.errors>=1 and "201" not in sdk.deleted_ids and "100" not in sdk.deleted_ids


def test_metadata_miss_moves_syntactic_code_to_uncoded_and_persists_reason(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    cfg = CloudOrganizeConfig(dry_run=False, source_dirs=["/待整理"], target_root_dir="/AV整理库",
                              min_video_size_mb=100.0)

    def lookup(code: str, category: str):
        if code == "SSIS-123":
            return None, "not_found"
        return _metadata_lookup(code, category)

    report = CloudOrganizer(cfg, cloud, db, metadata_lookup=lookup).run()
    assert report.errors == 0
    assert report.metadata_matched == 1
    assert report.metadata_unmatched == 1
    assert report.organized_coded == 1
    assert report.organized_uncoded == 2
    manifest = db.lookup_manifest(file_id="102")
    assert manifest is not None
    assert manifest["metadata_status"] == "not_found"
    assert manifest["candidate_code"] == "SSIS-123"
    assert manifest["code"] == ""
    assert manifest["target_rel_dir"].startswith("无番号/")
    assert sdk.nodes["102"]["fileName"] == "hhd800.com@ssis00123-C_1080p.mp4"


def test_metadata_lookup_error_keeps_candidate_file_in_source_for_retry(tmp_path: Path) -> None:
    sdk = FakeGuangyaSDK()
    cloud = _make_service(tmp_path, sdk)
    db = StateDatabase(tmp_path / "state.db")
    cfg = CloudOrganizeConfig(dry_run=False, source_dirs=["/待整理"], target_root_dir="/AV整理库",
                              min_video_size_mb=100.0)

    def lookup(code: str, category: str):
        return None, "error"

    report = CloudOrganizer(cfg, cloud, db, metadata_lookup=lookup).run()
    assert report.metadata_lookup_errors == 2
    assert report.errors == 2
    assert sdk.nodes["102"]["parentId"] == "100"
    assert sdk.nodes["103"]["parentId"] == "100"
    assert sdk.nodes["102"]["fileName"] == "hhd800.com@ssis00123-C_1080p.mp4"
    assert sdk.nodes["103"]["fileName"] == "FC2-PPV-7654321.mkv"
