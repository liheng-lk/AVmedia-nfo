"""Artwork downloader and smart JAV right-half poster cropper using Pillow."""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlparse

import httpx
from PIL import Image

from avmedia.config import ScraperConfig
from avmedia.scraper.models import ActorInfo
from avmedia.scraper.blur_hook import apply_poster_blur_if_enabled

logger = logging.getLogger(__name__)


def _sanitize_actor_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "Actor"


class ArtworkManager:
    """Downloads fanart/poster images and generates vertical Emby posters."""

    def __init__(
        self,
        config: ScraperConfig,
        *,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._owns_client = http_client is None
        proxy = config.proxy.strip() or None
        self._http = http_client or httpx.Client(
            timeout=config.timeout_sec,
            follow_redirects=True,
            proxy=proxy,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def _download_bytes(self, url: str) -> Optional[bytes]:
        if not url or not url.startswith(("http://", "https://")):
            return None
        parsed = urlparse(url)
        referer = f"{parsed.scheme}://{parsed.netloc}/"
        try:
            resp = self._http.get(url, headers={"Referer": referer})
            if resp.status_code >= 400 or not resp.content:
                logger.warning("下载图片失败 HTTP %d: %s", resp.status_code, url)
                return None
            return resp.content
        except Exception as exc:
            logger.warning("下载图片异常 %s: %s", url, exc)
            return None

    @staticmethod
    def crop_poster_from_image(
        img: Image.Image,
        *,
        aspect_ratio: float = 0.70,
        align: str = "right",
    ) -> Image.Image:
        """Crop vertical poster (`width / height == aspect_ratio`) from a landscape cover.

        Standard JAV DVD covers place the front jacket on the right half (`align='right'`).
        FC2 / uncensored landscape screenshots use center crop (`align='center'`).
        """
        rgb = img.convert("RGB")
        w, h = rgb.size
        if w <= int(h * 1.12):
            # Already portrait or nearly square
            return rgb

        target_w = max(1, min(w, int(round(h * aspect_ratio))))
        if align == "right":
            left = w - target_w
        elif align == "left":
            left = 0
        else:
            left = (w - target_w) // 2
        return rgb.crop((left, 0, left + target_w, h))

    def save_movie_artwork(
        self,
        folder: Path,
        *,
        cover_url: str,
        poster_url: str = "",
        category: str = "standard",
        actors: Optional[Iterable[ActorInfo]] = None,
    ) -> dict[str, str]:
        """Download `fanart.jpg` and generate `poster.jpg` inside `folder`."""
        folder.mkdir(parents=True, exist_ok=True)
        saved: dict[str, str] = {"poster": "", "fanart": ""}

        cover_bytes = self._download_bytes(cover_url) if cover_url else None
        fanart_img: Optional[Image.Image] = None

        if cover_bytes:
            try:
                fanart_img = Image.open(io.BytesIO(cover_bytes)).convert("RGB")
                if self.config.download_fanart:
                    fanart_path = folder / "fanart.jpg"
                    fanart_img.save(fanart_path, format="JPEG", quality=92)
                    saved["fanart"] = str(fanart_path)
            except Exception as exc:
                logger.warning("解析封面图片失败 %s: %s", cover_url, exc)
                fanart_img = None

        if self.config.download_poster:
            poster_path = folder / "poster.jpg"
            explicit_poster_saved = False

            # Use explicit vertical poster_url only when not cropping from fanart or when fanart failed
            if poster_url and (not self.config.crop_poster_from_fanart or fanart_img is None):
                p_bytes = self._download_bytes(poster_url)
                if p_bytes:
                    try:
                        p_img = Image.open(io.BytesIO(p_bytes)).convert("RGB")
                        p_img.save(poster_path, format="JPEG", quality=92)
                        saved["poster"] = str(poster_path)
                        explicit_poster_saved = True
                    except Exception as exc:
                        logger.warning("解析独立海报失败 %s: %s", poster_url, exc)

            if not explicit_poster_saved and fanart_img is not None:
                if self.config.crop_poster_from_fanart:
                    align = "center" if category in {"fc2", "uncensored"} else "right"
                    poster_img = self.crop_poster_from_image(
                        fanart_img,
                        aspect_ratio=self.config.poster_aspect_ratio,
                        align=align,
                    )
                else:
                    poster_img = fanart_img
                poster_img.save(poster_path, format="JPEG", quality=92)
                saved["poster"] = str(poster_path)

            # Apply optional poster blur after saving
            if saved.get("poster"):
                apply_poster_blur_if_enabled(saved["poster"], self.config)

        if self.config.download_actor_avatars and actors:
            actors_dir = folder / ".actors"
            for actor in actors:
                if not actor.thumb_url or not actor.name:
                    continue
                a_bytes = self._download_bytes(actor.thumb_url)
                if not a_bytes:
                    continue
                try:
                    actors_dir.mkdir(parents=True, exist_ok=True)
                    a_img = Image.open(io.BytesIO(a_bytes)).convert("RGB")
                    a_file = actors_dir / f"{_sanitize_actor_filename(actor.name)}.jpg"
                    a_img.save(a_file, format="JPEG", quality=90)
                except Exception as exc:
                    logger.debug("保存演员头像失败 %s: %s", actor.name, exc)

        return saved
