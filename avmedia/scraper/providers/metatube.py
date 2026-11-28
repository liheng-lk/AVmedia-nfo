"""Optional Metatube Server API provider adapter."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import quote

from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.providers.base import BaseScraperProvider


class MetatubeProvider(BaseScraperProvider):
    """Queries a self-hosted Metatube backend (`/v1/movies/search`) when configured."""

    name = "metatube"

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        base = self.config.metatube_url.strip().rstrip("/")
        if not base:
            return None

        headers: Dict[str, str] = {}
        if self.config.metatube_token:
            headers["Authorization"] = f"Bearer {self.config.metatube_token}"

        search_url = f"{base}/v1/movies/search?q={quote(code)}&fallback=true"
        resp = self._get(search_url, headers=headers)
        if resp is None:
            return None

        try:
            payload: Dict[str, Any] = resp.json()
        except Exception:
            return None

        items = payload.get("data") or []
        if not isinstance(items, list) or not items:
            return None

        first = items[0]
        provider_name = str(first.get("provider") or "")
        movie_id = str(first.get("id") or "")
        detail = first

        if provider_name and movie_id:
            detail_url = f"{base}/v1/movies/{quote(provider_name)}/{quote(movie_id)}"
            d_resp = self._get(detail_url, headers=headers)
            if d_resp is not None:
                try:
                    d_json = d_resp.json()
                    if isinstance(d_json.get("data"), dict):
                        detail = d_json["data"]
                except Exception:
                    pass

        actors: List[ActorInfo] = []
        for a in detail.get("actors") or []:
            if isinstance(a, str) and a.strip():
                actors.append(ActorInfo(name=a.strip()))
            elif isinstance(a, dict) and a.get("name"):
                actors.append(ActorInfo(name=str(a["name"]).strip(), thumb_url=str(a.get("image_url") or "")))

        runtime_raw = detail.get("runtime")
        runtime = int(runtime_raw) if isinstance(runtime_raw, (int, float)) and runtime_raw > 0 else None
        score_raw = detail.get("score")
        rating = round(float(score_raw) * 2.0 if float(score_raw) <= 5.0 else float(score_raw), 1) if isinstance(score_raw, (int, float)) and score_raw > 0 else None

        meta = MovieMetadata(
            code=code,
            title=str(detail.get("title") or ""),
            original_title=str(detail.get("title") or ""),
            plot=str(detail.get("summary") or ""),
            release_date=str(detail.get("release_date") or "")[:10],
            runtime=runtime,
            rating=rating,
            studio=str(detail.get("maker") or ""),
            label=str(detail.get("label") or ""),
            series=str(detail.get("series") or ""),
            director=str(detail.get("director") or ""),
            genres=[str(g) for g in (detail.get("genres") or []) if g],
            actors=actors,
            cover_url=str(detail.get("big_cover_url") or detail.get("cover_url") or ""),
            poster_url=str(detail.get("thumb_url") or ""),
            extrafanart_urls=[str(u) for u in (detail.get("preview_images") or [])[:10] if u],
            source=f"metatube:{provider_name or 'auto'}",
            category=category,
        )
        meta.ensure_year()
        return meta if meta.is_valid else None
