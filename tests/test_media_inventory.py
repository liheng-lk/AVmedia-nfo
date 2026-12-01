from pathlib import Path

from avmedia.scraper.inventory import inspect_media_branch
from PIL import Image


def test_inventory_requires_nfo_for_each_strm_but_allows_shared_folder_poster(tmp_path: Path):
    root = tmp_path / "library"
    folder = root / "有番号" / "ABC-123"
    folder.mkdir(parents=True)
    first = folder / "ABC-123-CD1.strm"
    second = folder / "ABC-123-CD2.strm"
    first.write_text("https://example.invalid/play/1", encoding="utf-8")
    second.write_text("https://example.invalid/play/2", encoding="utf-8")
    first.with_suffix(".nfo").write_text("<movie/>", encoding="utf-8")
    Image.new("RGB", (4, 4)).save(folder / "poster.jpg")

    result = inspect_media_branch(root, "有番号")

    assert result["strm"] == 2
    assert result["complete"] == 1
    assert result["missing_metadata"] == 1
    assert result["missing_files"] == [{"file": str(second), "missing": ["NFO"]}]


def test_inventory_accepts_movie_nfo_fallback_and_rejects_empty_poster(tmp_path: Path):
    root = tmp_path / "library"
    folder = root / "无番号" / "original"
    folder.mkdir(parents=True)
    media = folder / "original.strm"
    media.write_text("https://example.invalid/play/1", encoding="utf-8")
    (folder / "movie.nfo").write_text("<movie/>", encoding="utf-8")
    (folder / "poster.jpg").write_bytes(b"")

    result = inspect_media_branch(root, "无番号")

    assert result["complete"] == 0
    assert result["missing_files"] == [{"file": str(media), "missing": ["poster.jpg"]}]


def test_inventory_rejects_category_path_escape(tmp_path: Path):
    root = tmp_path / "library"
    root.mkdir()
    try:
        inspect_media_branch(root, "../outside")
    except ValueError as exc:
        assert "越界" in str(exc)
    else:
        raise AssertionError("category path escape must be rejected")


def test_inventory_rejects_non_xml_nfo_and_non_image_poster(tmp_path: Path):
    root = tmp_path / "library"
    folder = root / "有番号" / "ABC-123"
    folder.mkdir(parents=True)
    media = folder / "ABC-123.strm"
    media.write_text("https://example.invalid/play/1", encoding="utf-8")
    media.with_suffix(".nfo").write_text("not xml", encoding="utf-8")
    (folder / "poster.jpg").write_bytes(b"not a jpeg")

    result = inspect_media_branch(root, "有番号")

    assert result["complete"] == 0
    assert result["missing_files"] == [{"file": str(media), "missing": ["NFO", "poster.jpg"]}]
