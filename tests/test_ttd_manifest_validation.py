from pathlib import Path

from avmedia.database import StateDatabase
from avmedia.ttd.validation import validate_strm_manifest


def _write_strm(path: Path, file_id: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"http://127.0.0.1:12366/playgy/{file_id}", encoding="utf-8")


def _save(db, file_id: str, *, code: str, status: str, folder: str):
    db.save_manifest_entry(
        file_id=file_id, original_name=f"{file_id}.mp4", new_name=f"{file_id}.mp4",
        folder_name=folder, target_rel_dir=f"{folder}/{file_id}", code=code,
        metadata_status=status,
    )


def test_ttd_manifest_accepts_only_matching_coded_and_uncoded_files(tmp_path: Path):
    root = tmp_path / "strm"
    db = StateDatabase(tmp_path / "state.db")
    _write_strm(root / "有番号" / "ABC-123" / "ABC-123.strm", "100001")
    _write_strm(root / "无番号" / "original" / "original.strm", "100002")
    _save(db, "100001", code="ABC-123", status="matched", folder="有番号")
    _save(db, "100002", code="", status="not_found", folder="无番号")

    result = validate_strm_manifest(root, db)

    assert result["ok"] is True
    assert result["total"] == result["valid"] == 2
    assert result["errors"] == 0


def test_ttd_manifest_rejects_unknown_duplicate_and_wrong_category(tmp_path: Path):
    root = tmp_path / "strm"
    db = StateDatabase(tmp_path / "state.db")
    _write_strm(root / "有番号" / "ABC-123" / "one.strm", "200001")
    _write_strm(root / "无番号" / "original" / "two.strm", "200001")
    _write_strm(root / "有番号" / "MISSING" / "three.strm", "299999")
    _save(db, "200001", code="ABC-123", status="matched", folder="有番号")

    result = validate_strm_manifest(root, db)

    assert result["ok"] is False
    assert result["errors"] == 3
    assert any("重复" in item["reason"] for item in result["issues"])
    assert any("找不到对应" in item["reason"] for item in result["issues"])


def test_ttd_manifest_does_not_accept_unverified_number_as_coded(tmp_path: Path):
    root = tmp_path / "strm"
    db = StateDatabase(tmp_path / "state.db")
    _write_strm(root / "有番号" / "ABC-123" / "ABC-123.strm", "300001")
    _save(db, "300001", code="ABC-123", status="unverified", folder="有番号")

    result = validate_strm_manifest(root, db)

    assert result["ok"] is False
    assert "应为 无番号" in result["issues"][0]["reason"]


def test_ttd_manifest_rejects_strm_generation_that_omits_organized_cloud_files(tmp_path: Path):
    root = tmp_path / "strm"
    db = StateDatabase(tmp_path / "state.db")
    _write_strm(root / "有番号" / "ABC-123" / "ABC-123.strm", "400001")
    _save(db, "400001", code="ABC-123", status="matched", folder="有番号")

    result = validate_strm_manifest(root, db, expected_file_ids={"400001", "400002"})

    assert result["ok"] is False
    assert result["expected"] == 2
    assert result["missing_expected"] == 1
    assert "尚未生成" in result["issues"][-1]["reason"]
