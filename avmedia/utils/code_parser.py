"""AV code (番号) extraction, attribute detection, and standardized filename builder."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Literal, Optional


# Prefixes that look like ALPHA-123 but are video codecs, resolutions, or generic labels
BLACKLIST_PREFIXES = {
    "UNKNOWN",
    "VIDEO",
    "MOVIE",
    "SAMPLE",
    "TRAILER",
    "PART",
    "DISC",
    "DISK",
    "CD",
    "DVD",
    "BD",
    "EP",
    "EPISODE",
    "SEASON",
    "VOL",
    "FPS",
    "BIT",
    "HDR",
    "SDR",
    "AVC",
    "HEVC",
    "AAC",
    "AC3",
    "DTS",
    "MP4",
    "MKV",
    "AVI",
    "WMV",
    "MOV",
    "ISO",
    "HTTP",
    "HTTPS",
    "WWW",
    "COM",
    "NET",
    "ORG",
    "UTF",
    "WIN",
    "MAC",
    "IMG",
    "VID",
    "MOVI",
    "CLIP",
    "TEST",
}

# Leading ad domains like "hhd800.com@", "[Thz.la]", "4k2.com@"
_NOISE_PATTERNS = [
    re.compile(r"^[a-z0-9.-]+\.(?:com|net|org|cc|me|la|tv|xyz|top|vip|pw|info)@", re.I),
    re.compile(r"\[[^\]]*\.(?:com|net|org|cc|me|la|tv|xyz|top|vip|pw|info)[^\]]*\]", re.I),
    re.compile(r"【[^】]*(?:网址|社区|论坛|首发|出品|发布|最新地址|\.com|\.net|\.cc|\.tv)[^】]*】", re.I),
    re.compile(
        r"(?<![A-Za-z0-9])(?:1080p|2160p|720p|480p|4k|8k|fhd|uhd|hdrip|bluray|web-?dl|x264|x265|h\.?264|h\.?265|hevc|10bit|60fps)(?![A-Za-z0-9])",
        re.I,
    ),
]

# Chinese subtitle / uncensored markers
_CHINESE_SUB_RE = re.compile(
    r"(?:(?<=[-_\s.\[])(?:C|CH|CHS|CHT|UC)(?=[-_\s.\]]|$)|中文字幕|中文|中字)",
    re.I,
)
_UNCENSORED_LEAK_RE = re.compile(
    r"(?:(?<=[-_\s.\[])(?:U|UC|LEAK)(?=[-_\s.\]]|$)|无码流出|無碼流出|流出|破解版|无码破解)",
    re.I,
)
# Multi-part markers like -CD1, _cd2, -part1, -pt2, _fhd1/_fhd2
_PART_EXPLICIT_RE = re.compile(
    r"(?:[-_.\s]|^)(?:cd|part|pt|disc|disk|fhd)[-_.\s]?0*([1-9])(?![0-9])",
    re.I,
)
_PART_CN_FIRST_RE = re.compile(r"(?:[-_.\s(\[]|^)(?:前编|前編|上编|上編|上集)(?=[-_.\s)\]]|$)")
_PART_CN_SECOND_RE = re.compile(r"(?:[-_.\s(\[]|^)(?:后编|後編|下编|下編|下集)(?=[-_.\s)\]]|$)")


@dataclass(frozen=True)
class ParsedMediaCode:
    """Result of parsing a video or STRM filename."""

    original_name: str
    clean_stem: str
    ext: str  # without leading dot, lowercase (e.g., "mp4", "strm")
    code: Optional[str] = None  # e.g., "SSIS-123", "FC2-1234567"
    prefix: str = ""  # e.g., "SSIS", "FC2"
    number: str = ""  # e.g., "123", "1234567"
    part_index: Optional[int] = None  # 1, 2, ...
    has_chinese_sub: bool = False
    is_uncensored_leak: bool = False
    category: Literal["fc2", "uncensored", "amateur", "standard", "custom", "unknown"] = "unknown"

    @property
    def is_coded(self) -> bool:
        return bool(self.code)

    @property
    def part_suffix(self) -> str:
        return f"-CD{self.part_index}" if self.part_index else ""

    @property
    def sub_suffix(self) -> str:
        if self.has_chinese_sub and self.is_uncensored_leak:
            return "-UC"
        if self.has_chinese_sub:
            return "-C"
        if self.is_uncensored_leak:
            return "-U"
        return ""


def _valid_mmddyy(six_digits: str) -> bool:
    """Check whether a 6-digit string is a plausible MMDDYY or YYMMDD date used by 1pondo/Carib."""
    if len(six_digits) != 6 or not six_digits.isdigit():
        return False
    a, b, c = int(six_digits[0:2]), int(six_digits[2:4]), int(six_digits[4:6])
    # MMDDYY: 01<=MM<=12, 01<=DD<=31
    mmddyy = (1 <= a <= 12) and (1 <= b <= 31)
    # YYMMDD: 01<=MM<=12, 01<=DD<=31
    yymmdd = (1 <= b <= 12) and (1 <= c <= 31)
    return mmddyy or yymmdd


def _normalize_dmm_number(prefix: str, raw_digits: str) -> str:
    """Convert DMM padded numbers like ssis00123 -> 123 while keeping 007 -> 007 and 1234 -> 1234."""
    if len(raw_digits) >= 5 and raw_digits.startswith("00"):
        trimmed = raw_digits[2:]
        if len(trimmed) >= 3:
            return trimmed
    if len(raw_digits) == 4 and raw_digits.startswith("0") and prefix not in {"MD", "XK", "CUS"}:
        # e.g. ipx0123 -> 123, while preserving MD-0182 (4-digit Chinese studio codes)
        return raw_digits[1:]
    return raw_digits


def clean_filename_stem(stem: str) -> str:
    """Strip common ad domains and resolution/codec tags from filename stem."""
    cleaned = stem.strip()
    for pat in _NOISE_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.")
    return cleaned or stem.strip()


def parse_media_filename(
    filename: str,
    *,
    fc2_prefix_style: Literal["FC2", "FC2-PPV"] = "FC2",
    custom_regexes: Optional[Iterable[str]] = None,
) -> ParsedMediaCode:
    """Extract normalized AV code and suffixes from a filename or folder name."""
    path_obj = Path(filename)
    suffix = path_obj.suffix
    ext = suffix.lstrip(".").lower() if suffix else ""
    raw_stem = path_obj.stem if suffix else path_obj.name

    # Fast skip for generated unknown placeholders like "未知-20241128-001" or "video"
    if re.match(r"^未知-\d{8}-\d+$", raw_stem) or raw_stem.lower() in {"video", "movie", "unknown"}:
        return ParsedMediaCode(original_name=path_obj.name, clean_stem=raw_stem, ext=ext)

    cleaned = clean_filename_stem(raw_stem)

    # Detect part index (-CD1, -part2, 前编/后编, etc.) before stripping it from code candidates
    part_index: Optional[int] = None
    part_match = _PART_EXPLICIT_RE.search(cleaned)
    work_text = cleaned
    if part_match:
        part_index = int(part_match.group(1))
        work_text = cleaned[: part_match.start()] + " " + cleaned[part_match.end() :]
    elif _PART_CN_FIRST_RE.search(cleaned):
        part_index = 1
    elif _PART_CN_SECOND_RE.search(cleaned):
        part_index = 2

    has_c_sub = bool(_CHINESE_SUB_RE.search(raw_stem))
    is_u_leak = bool(_UNCENSORED_LEAK_RE.search(raw_stem))

    # 0. User custom regexes
    if custom_regexes:
        for expr in custom_regexes:
            try:
                cre = re.compile(expr, re.I)
            except re.error:
                continue
            m = cre.search(work_text)
            if m:
                code_val = (
                    m.groupdict().get("code")
                    or (m.group(1) if m.lastindex else m.group(0))
                ).upper()
                code_val = re.sub(r"[\s_]+", "-", code_val)
                parts = code_val.split("-", 1)
                return ParsedMediaCode(
                    original_name=path_obj.name,
                    clean_stem=cleaned,
                    ext=ext,
                    code=code_val,
                    prefix=parts[0],
                    number=parts[1] if len(parts) > 1 else "",
                    part_index=part_index,
                    has_chinese_sub=has_c_sub,
                    is_uncensored_leak=is_u_leak,
                    category="custom",
                )

    # 1. FC2 (FC2-PPV-1234567 / FC2-1234567 / fc2ppv1234567)
    fc2_m = re.search(
        r"(?<![A-Za-z0-9])FC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})(?![0-9])",
        work_text,
        re.I,
    )
    if fc2_m:
        num = fc2_m.group(1)
        code = f"{fc2_prefix_style}-{num}"
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=code,
            prefix="FC2",
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="fc2",
        )

    # 2. HEYZO (HEYZO-1234 / heyzo_0812 / (Heyzo)(0474))
    heyzo_m = re.search(
        r"(?<![A-Za-z0-9])HEYZO(?:[-_\s]+|\)\s*\(|\s*\[)?(\d{3,5})(?![0-9])",
        work_text,
        re.I,
    )
    if heyzo_m:
        num = heyzo_m.group(1)
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"HEYZO-{num}",
            prefix="HEYZO",
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="uncensored",
        )

    # 3. Tokyo-Hot (Tokyo-Hot n1234 / tokyohot-k1234)
    th_m = re.search(
        r"tokyo[-_\s]*hot[-_\s]*([nk]\d{3,5})(?![0-9])",
        work_text,
        re.I,
    )
    if th_m:
        num = th_m.group(1).upper()
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"TOKYO-HOT-{num}",
            prefix="TOKYO-HOT",
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="uncensored",
        )

    # 3b. Mugen / KIRARI S-series: MKBD-S72, MKD-S59, SMD-S12
    mugen_m = re.search(
        r"(?<![A-Za-z0-9])(MKBD|MKD|SMD|CWPD|CWPBD)[-_\s]+(S\d{2,4})(?![A-Za-z0-9])",
        work_text,
        re.I,
    )
    if mugen_m:
        prefix = mugen_m.group(1).upper()
        s_num = mugen_m.group(2).upper()
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"{prefix}-{s_num}",
            prefix=prefix,
            number=s_num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="uncensored",
        )

    # 4. 1pondo / Pacopacomama / 10musume (MMDDYY_NNN or MMDDYY_NN) & Caribbeancom (MMDDYY-NNN)
    uncen_date_m = re.search(r"(?<![0-9])(\d{6})([_-])(\d{2,3})(?![0-9])", work_text)
    if uncen_date_m and _valid_mmddyy(uncen_date_m.group(1)):
        d_part, sep, seq_part = uncen_date_m.group(1), uncen_date_m.group(2), uncen_date_m.group(3)
        code = f"{d_part}{sep}{seq_part}"
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=code,
            prefix=d_part,
            number=seq_part,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="uncensored",
        )

    # 5. MGStage / Amateur numbered prefix: 259LUXU-1234, 200GANA-2890, 300MAAN-912
    ama_m = re.search(
        r"(?<![A-Za-z0-9])(\d{3}[A-Za-z]{3,6})[-_\s]?(\d{3,5})(?![0-9])",
        work_text,
        re.I,
    )
    if ama_m:
        prefix = ama_m.group(1).upper()
        num = ama_m.group(2)
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"{prefix}-{num}",
            prefix=prefix,
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="amateur",
        )

    # 6. Special alphanumeric studio prefixes: T28-612, S2MBD-015, SM3D2DBD-17, 3DSVR-1234, 91CM-188
    special_m = re.search(
        r"(?<![A-Za-z0-9])(T28|S2MBD|S2M|SM3D2DBD|SM3D2D|3DSVR|91CM|91KCM|91YCM|91BCM)[-_\s]?(\d{2,5})(?![0-9])",
        work_text,
        re.I,
    )
    if special_m:
        prefix = special_m.group(1).upper()
        num = special_m.group(2)
        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"{prefix}-{num}",
            prefix=prefix,
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="standard",
        )

    # 7. Standard JAV & Uncensored BD/Studio codes: SSIS-123, ssis00123, LAFBD-53, CDRPBD-05, SMDV-23
    for m in re.finditer(
        r"(?<![A-Za-z0-9])([A-Za-z]{2,8})([-_\s]|(?=\d{3,6}))(\d{2,6})(?:[-_]([A-Za-z]{1,2}))?(?![A-Za-z0-9])",
        work_text,
    ):
        prefix = m.group(1).upper()
        sep = m.group(2)
        raw_digits = m.group(3)
        tail = (m.group(4) or "").upper()

        if prefix in BLACKLIST_PREFIXES:
            continue
        # 2-digit numbers require an explicit hyphen (e.g. LAFBD-53, CDRPBD-05, SMDV-23, PT-71)
        if len(raw_digits) < 3 and sep != "-":
            continue
        num = _normalize_dmm_number(prefix, raw_digits)

        if tail in {"C", "CH"}:
            has_c_sub = True
        elif tail == "UC":
            has_c_sub = True
            is_u_leak = True
        elif tail == "U":
            is_u_leak = True
        elif tail in {"A", "B", "D"} and part_index is None and tail in {"A", "B"}:
            part_index = 1 if tail == "A" else 2

        return ParsedMediaCode(
            original_name=path_obj.name,
            clean_stem=cleaned,
            ext=ext,
            code=f"{prefix}-{num}",
            prefix=prefix,
            number=num,
            part_index=part_index,
            has_chinese_sub=has_c_sub,
            is_uncensored_leak=is_u_leak,
            category="standard",
        )

    return ParsedMediaCode(
        original_name=path_obj.name,
        clean_stem=cleaned,
        ext=ext,
        has_chinese_sub=has_c_sub,
        is_uncensored_leak=is_u_leak,
        part_index=part_index,
    )


def format_coded_filename(
    parsed: ParsedMediaCode,
    template: str = "{code}{part}{sub}.{ext}",
    *,
    keep_chinese_sub_suffix: bool = False,
    override_ext: Optional[str] = None,
) -> str:
    """Build standardized filename for a coded media file."""
    if not parsed.code:
        raise ValueError("Cannot format coded filename without a recognized code")
    ext = (override_ext if override_ext is not None else parsed.ext).lstrip(".")
    sub = parsed.sub_suffix if keep_chinese_sub_suffix else ""
    rendered = template.format(
        code=parsed.code,
        prefix=parsed.prefix,
        number=parsed.number,
        part=parsed.part_suffix,
        sub=sub,
        ext=ext,
    )
    return rendered


def resolve_maker_from_code(
    parsed: ParsedMediaCode, maker_map: Optional[Dict[str, str]] = None
) -> str:
    """Resolve studio/maker folder name from AV code prefix using config mapping."""
    if not parsed.prefix:
        return "其他厂牌"
    if maker_map and parsed.prefix.upper() in maker_map:
        return maker_map[parsed.prefix.upper()]
    return parsed.prefix.upper()


def resolve_actor_from_filename(
    original_name: str, actor_keyword_map: Optional[Dict[str, str]] = None
) -> str:
    """Resolve actress folder name if original filename matches configured actor keywords."""
    if actor_keyword_map:
        for kw, canonical in actor_keyword_map.items():
            if kw and kw in original_name:
                return canonical
    return "未知演员"
