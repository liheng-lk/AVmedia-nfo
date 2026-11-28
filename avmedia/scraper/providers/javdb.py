"""JavDB metadata scraper provider."""

from __future__ import annotations

import re
from typing import Dict, List, Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.providers.base import BaseScraperProvider


class JavDBProvider(BaseScraperProvider):
    """Scrapes movie metadata, rating, actors, and cover from JavDB."""

    name = "javdb"

    def _cookies(self) -> Dict[str, str]:
        cookies = {"over18": "1", "locale": "zh"}
        if self.config.javdb_cookie:
            for part in self.config.javdb_cookie.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    cookies[k.strip()] = v.strip()
        return cookies

    @staticmethod
    def _norm_code(text: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", text.upper())

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        base = self.config.javdb_base_url.rstrip("/")
        q = code.replace("FC2-PPV-", "FC2-")
        search_url = f"{base}/search?q={quote(q)}&f=all"
        resp = self._get(search_url, cookies=self._cookies(), headers={"Referer": f"{base}/"})
        if resp is None:
            return None

        soup = BeautifulSoup(resp.text, "lxml")
        target_norm = self._norm_code(code)
        alt_fc2_norm = self._norm_code(code.replace("FC2-", "FC2PPV-"))

        detail_href = ""
        for item in soup.select("div.movie-list div.item a.box"):
            uid_el = item.select_one("div.video-title strong")
            if not uid_el:
                continue
            found_norm = self._norm_code(uid_el.get_text(strip=True))
            if found_norm in {target_norm, alt_fc2_norm} or target_norm.endswith(found_norm):
                detail_href = str(item.get("href") or "")
                break

        if not detail_href:
            return None

        detail_url = self.abs_url(base, detail_href)
        d_resp = self._get(detail_url, cookies=self._cookies(), headers={"Referer": search_url})
        if d_resp is None:
            return None

        dsoup = BeautifulSoup(d_resp.text, "lxml")
        title_el = dsoup.select_one("h2.title strong.current-title") or dsoup.select_one("h2.title")
        orig_el = dsoup.select_one("h2.title span.origin-title")
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if title.upper().startswith(code.upper()):
            title = title[len(code) :].strip()
        orig_title = orig_el.get_text(" ", strip=True) if orig_el else title

        cover_el = dsoup.select_one("div.column-video-cover img.video-cover") or dsoup.select_one(
            "div.column-video-cover a img"
        )
        cover_url = ""
        if cover_el and cover_el.get("src"):
            cover_url = self.abs_url(base, str(cover_el["src"]))

        meta = MovieMetadata(
            code=code,
            title=title,
            original_title=orig_title,
            cover_url=cover_url,
            source=self.name,
            category=category,
        )

        for block in dsoup.select("nav.movie-panel-info div.panel-block"):
            label_el = block.find("strong")
            if not label_el:
                continue
            label_txt = label_el.get_text(strip=True)
            val_el = block.select_one("span.value")
            val_txt = val_el.get_text(" ", strip=True) if val_el else block.get_text(" ", strip=True)

            if "日期" in label_txt:
                m = re.search(r"(\d{4}-\d{2}-\d{2})", val_txt)
                if m:
                    meta.release_date = m.group(1)
            elif "時長" in label_txt or "时长" in label_txt:
                m = re.search(r"(\d+)", val_txt)
                if m:
                    meta.runtime = int(m.group(1))
            elif "導演" in label_txt or "导演" in label_txt:
                meta.director = val_txt
            elif "片商" in label_txt or "賣家" in label_txt or "卖家" in label_txt:
                meta.studio = val_txt
            elif "發行" in label_txt or "发行" in label_txt:
                meta.label = val_txt
            elif "系列" in label_txt:
                meta.series = val_txt
            elif "評分" in label_txt or "评分" in label_txt:
                # JavDB uses 5-point scale (e.g. 4.25分) -> convert to Emby 10-point scale
                m = re.search(r"(\d+(?:\.\d+)?)", val_txt)
                if m:
                    raw_score = float(m.group(1))
                    meta.rating = round(raw_score * 2.0 if raw_score <= 5.0 else raw_score, 1)
            elif "類別" in label_txt or "类别" in label_txt:
                if val_el:
                    meta.genres = [a.get_text(strip=True) for a in val_el.find_all("a") if a.get_text(strip=True)]
            elif "演員" in label_txt or "演员" in label_txt:
                if val_el:
                    actors: List[ActorInfo] = []
                    for a in val_el.find_all("a"):
                        # Prefer female symbol ♀ or include all listed performers
                        nxt = a.next_sibling
                        sym = str(nxt) if nxt else ""
                        a_name = a.get_text(strip=True)
                        if a_name and ("♂" not in sym):
                            actors.append(ActorInfo(name=a_name))
                    meta.actors = actors

        meta.ensure_year()
        return meta if meta.is_valid else None
