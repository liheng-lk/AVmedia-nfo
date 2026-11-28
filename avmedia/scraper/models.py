"""Data models for scraped adult movie metadata."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ActorInfo:
    """Actress/actor metadata for Emby NFO `<actor>` nodes."""

    name: str
    thumb_url: str = ""
    role: str = ""


@dataclass
class MovieMetadata:
    """Normalized metadata aggregated across one or more AV scraper providers."""

    code: str
    title: str = ""
    original_title: str = ""
    plot: str = ""
    outline: str = ""
    release_date: str = ""  # YYYY-MM-DD
    year: str = ""  # YYYY
    runtime: Optional[int] = None  # minutes
    rating: Optional[float] = None  # 0.0 - 10.0
    studio: str = ""  # 片商 / 制作商
    label: str = ""  # 发行商 / 厂牌
    series: str = ""  # 系列
    director: str = ""
    genres: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    actors: List[ActorInfo] = field(default_factory=list)
    cover_url: str = ""  # Horizontal fanart / big cover URL
    poster_url: str = ""  # Optional vertical poster URL
    extrafanart_urls: List[str] = field(default_factory=list)
    source: str = ""
    category: str = "standard"

    @property
    def is_valid(self) -> bool:
        return bool(self.code and (self.title or self.cover_url))

    def ensure_year(self) -> None:
        if not self.year and self.release_date and len(self.release_date) >= 4:
            yr = self.release_date[:4]
            if yr.isdigit():
                self.year = yr

    def merge_from(self, other: "MovieMetadata") -> None:
        """Fill missing fields in `self` using complementary data from `other`."""
        if not self.title and other.title:
            self.title = other.title
        if not self.original_title and other.original_title:
            self.original_title = other.original_title
        if not self.plot and other.plot:
            self.plot = other.plot
        if not self.outline and other.outline:
            self.outline = other.outline
        if not self.release_date and other.release_date:
            self.release_date = other.release_date
        if not self.year and other.year:
            self.year = other.year
        if self.runtime is None and other.runtime is not None:
            self.runtime = other.runtime
        if self.rating is None and other.rating is not None:
            self.rating = other.rating
        if not self.studio and other.studio:
            self.studio = other.studio
        if not self.label and other.label:
            self.label = other.label
        if not self.series and other.series:
            self.series = other.series
        if not self.director and other.director:
            self.director = other.director
        if not self.cover_url and other.cover_url:
            self.cover_url = other.cover_url
        if not self.poster_url and other.poster_url:
            self.poster_url = other.poster_url

        if other.genres:
            existing = set(self.genres)
            for g in other.genres:
                if g not in existing:
                    self.genres.append(g)
                    existing.add(g)

        if other.tags:
            existing_t = set(self.tags)
            for t in other.tags:
                if t not in existing_t:
                    self.tags.append(t)
                    existing_t.add(t)

        if not self.actors and other.actors:
            self.actors = list(other.actors)
        elif other.actors:
            by_name = {a.name: a for a in self.actors}
            for oa in other.actors:
                if oa.name in by_name and not by_name[oa.name].thumb_url and oa.thumb_url:
                    by_name[oa.name].thumb_url = oa.thumb_url

        if not self.extrafanart_urls and other.extrafanart_urls:
            self.extrafanart_urls = list(other.extrafanart_urls)

        if other.source and other.source not in self.source.split("+"):
            self.source = f"{self.source}+{other.source}".strip("+")
        self.ensure_year()
