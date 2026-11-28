"""Unit tests for AV code recognition and standardized filename formatting."""

from __future__ import annotations

import pytest

from avmedia.utils.code_parser import (
    format_coded_filename,
    parse_media_filename,
    resolve_maker_from_code,
)


@pytest.mark.parametrize(
    ("raw_name", "expected_code", "expected_part", "expected_sub"),
    [
        ("SSIS-123.mp4", "SSIS-123", None, False),
        ("hhd800.com@SSIS-123-C.mp4", "SSIS-123", None, True),
        ("[Thz.la]ipx_456_1080p.mkv", "IPX-456", None, False),
        ("ssis00891.mp4", "SSIS-891", None, False),
        ("SONE-205-CD1.mp4", "SONE-205", 1, False),
        ("SONE-205_cd2_中文字幕.mp4", "SONE-205", 2, True),
        ("FC2-PPV-1234567.mp4", "FC2-1234567", None, False),
        ("fc2_4321987_1080p.mp4", "FC2-4321987", None, False),
        ("heyzo_1031_full.mp4", "HEYZO-1031", None, False),
        ("Tokyo-Hot n1234 FHD.mp4", "TOKYO-HOT-N1234", None, False),
        ("051824_001.mp4", "051824_001", None, False),
        ("051824-001.mp4", "051824-001", None, False),
        ("259LUXU-1456.mp4", "259LUXU-1456", None, False),
        ("3DSVR-1088.mp4", "3DSVR-1088", None, False),
        ("MD-0182.mp4", "MD-0182", None, False),
        ("91CM-188.mp4", "91CM-188", None, False),
        ("STARS-912-UC.mp4", "STARS-912", None, True),
    ],
)
def test_coded_filenames_recognized(
    raw_name: str,
    expected_code: str,
    expected_part: int | None,
    expected_sub: bool,
) -> None:
    parsed = parse_media_filename(raw_name)
    assert parsed.is_coded is True
    assert parsed.code == expected_code
    assert parsed.part_index == expected_part
    assert parsed.has_chinese_sub is expected_sub


@pytest.mark.parametrize(
    "uncoded_name",
    [
        "未知-20241128-001.strm",
        "video.strm",
        "酒店自拍流出高清版_1080p_x264.mp4",
        "20241128_生活记录_hevc.mkv",
        "sample_720p_60fps.mp4",
    ],
)
def test_uncoded_filenames_not_falsely_matched(uncoded_name: str) -> None:
    parsed = parse_media_filename(uncoded_name)
    assert parsed.is_coded is False
    assert parsed.code is None


def test_fc2_ppv_prefix_style() -> None:
    parsed = parse_media_filename("fc2ppv1234567.mp4", fc2_prefix_style="FC2-PPV")
    assert parsed.code == "FC2-PPV-1234567"


def test_custom_regex_priority() -> None:
    parsed = parse_media_filename(
        "MYLAB_9988_raw.mp4",
        custom_regexes=[r"(?P<code>MYLAB_\d{4})"],
    )
    assert parsed.is_coded is True
    assert parsed.code == "MYLAB-9988"


def test_format_coded_filename_and_maker() -> None:
    parsed = parse_media_filename("hhd800.com@SSIS-123-C-CD1.mp4")
    assert format_coded_filename(parsed, keep_chinese_sub_suffix=False) == "SSIS-123-CD1.mp4"
    assert format_coded_filename(parsed, keep_chinese_sub_suffix=True) == "SSIS-123-CD1-C.mp4"
    assert resolve_maker_from_code(parsed, {"SSIS": "S1"}) == "S1"
