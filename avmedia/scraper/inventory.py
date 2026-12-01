"""Filesystem inventory checks for the final Emby media library."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict
import xml.etree.ElementTree as ET

from PIL import Image


def _valid_nfo(path: Path) -> bool:
    if not path.is_file() or path.is_symlink() or path.stat().st_size <= 0:
        return False
    try:
        return ET.parse(path).getroot().tag == "movie"
    except (ET.ParseError, OSError):
        return False


def _valid_poster(path: Path) -> bool:
    if not path.is_file() or path.is_symlink() or path.stat().st_size <= 0:
        return False
    try:
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:
        return False


def inspect_media_branch(root: Path, subdir: str) -> Dict[str, Any]:
    """Check metadata per STRM file, not merely once per containing folder.

    A folder poster may be shared by multi-part files, while each STRM must have
    its own non-empty same-stem NFO (or a non-empty movie.nfo fallback).
    Symlinked files are never accepted as valid metadata.
    """
    root = root.resolve()
    branch = (root / subdir).resolve()
    if not branch.is_relative_to(root):
        raise ValueError("媒体分类目录越界，拒绝检查")
    if not branch.is_dir():
        return {"path": str(branch), "strm": 0, "complete": 0,
                "missing_metadata": 0, "missing_files": []}

    files = sorted(
        path for path in branch.rglob("*.strm")
        if path.is_file() and not path.is_symlink()
        and path.resolve().is_relative_to(branch)
    )
    missing = []
    complete = 0
    for strm in files:
        nfo = strm.with_suffix(".nfo")
        fallback_nfo = strm.parent / "movie.nfo"
        poster = strm.parent / "poster.jpg"
        has_nfo = _valid_nfo(nfo) or _valid_nfo(fallback_nfo)
        has_poster = _valid_poster(poster)
        absent = []
        if not has_nfo:
            absent.append("NFO")
        if not has_poster:
            absent.append("poster.jpg")
        if absent:
            missing.append({"file": str(strm), "missing": absent})
        else:
            complete += 1

    return {
        "path": str(branch),
        "strm": len(files),
        "complete": complete,
        "missing_metadata": len(files) - complete,
        "missing_files": missing[-100:],
    }
