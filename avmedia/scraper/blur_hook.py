"""Hook to apply poster blur after artwork is saved."""

from __future__ import annotations

import logging
from pathlib import Path

from avmedia.config import ScraperConfig
from avmedia.utils.image_blur import blur_poster

logger = logging.getLogger(__name__)


def apply_poster_blur_if_enabled(poster_path: str | Path | None, scfg: ScraperConfig) -> None:
    """Apply Gaussian blur to poster if enabled in config."""
    if not poster_path or not scfg.enable_poster_blur:
        return

    src = Path(poster_path)
    if not src.exists():
        return

    try:
        blur_poster(
            src,
            radius=scfg.poster_blur_radius,
            overwrite=scfg.blur_overwrite_original,
        )
    except Exception as exc:
        logger.warning("海报模糊失败 %s: %s", src, exc)
