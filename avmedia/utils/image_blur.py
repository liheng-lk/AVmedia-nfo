"""Simple Gaussian blur utility for poster images."""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from PIL import Image, ImageFilter
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
    logger.warning("Pillow 未安装，海报模糊功能将不可用。请安装: pip install Pillow")


def blur_poster(
    src_path: Path | str,
    dst_path: Path | str | None = None,
    radius: int = 15,
    overwrite: bool = False,
) -> Path | None:
    """Apply Gaussian blur to a poster image.

    Args:
        src_path: Source image path (poster.jpg).
        dst_path: Destination path. If None and overwrite=False, saves as poster_blur.jpg.
        radius: Blur radius in pixels.
        overwrite: If True, overwrite the original file.

    Returns:
        Path of the blurred image, or None if failed.
    """
    if not HAS_PIL:
        logger.error("无法模糊图片：Pillow 未安装")
        return None

    src = Path(src_path)
    if not src.exists():
        logger.warning("模糊源文件不存在: %s", src)
        return None

    if overwrite:
        dst = src
    elif dst_path:
        dst = Path(dst_path)
    else:
        dst = src.with_name(src.stem + "_blur" + src.suffix)

    try:
        with Image.open(src) as img:
            # Convert to RGB if necessary
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            blurred = img.filter(ImageFilter.GaussianBlur(radius=radius))
            # Preserve format
            fmt = img.format or "JPEG"
            blurred.save(dst, format=fmt, quality=90)
        logger.info("已生成模糊海报: %s (radius=%d)", dst, radius)
        return dst
    except Exception as exc:
        logger.error("模糊图片失败 %s: %s", src, exc)
        return None
