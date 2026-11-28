"""AirAV Chinese title & plot summary scraper provider."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import quote

from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.providers.base import BaseScraperProvider


class AirAVProvider(BaseScraperProvider):
    """Fetches Chinese localized title, plot summary, and actress info from AirAV API."""

    name = "airav"

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        if category == "fc2":
            return None

        api_url = f"https://cn.airav.wiki/api/video/barcode/{quote(code)}?lng=zh-CN"
        resp = self._get(api_url)
        if resp is None:
            return None

        try:
            payload: Dict[str, Any] = resp.json()
        except Exception:
            return None

        result = payload.get("result")
        if not isinstance(result, dict) or not result.get("barcode"):
            return None

        title = str(result.get("name") or "").strip()
        plot = str(result.get("description") or "").strip()
        cover_url = str(result.get("img_url") or "").strip()
        release_date = str(result.get("publish_date") or "")[:10]

        actors: List[ActorInfo] = []
        for act in result.get("actors") or []:
            if isinstance(act, dict) and act.get("name"):
                actors.append(
                    ActorInfo(
                        name=str(act["name"]).strip(),
                        thumb_url=str(act.get("image") or "").strip(),
                    )
                )

        genres: List[str] = []
        for tag in result.get("tags") or []:
            if isinstance(tag, dict) and tag.get("name"):
                genres.append(str(tag["name"]).strip())

        factories = result.get("factories") or []
        studio = ""
        if factories and isinstance(factories[0], dict):
            studio = str(factories[0].get("name") or "").strip()

        meta = MovieMetadata(
            code=code,
            title=title,
            plot=plot,
            cover_url=cover_url,
            release_date=release_date,
            studio=studio,
            genres=genres,
            actors=actors,
            source=self.name,
            category=category,
        )
        meta.ensure_year()
        return meta if meta.is_valid else None
