"""FC2 official store & FC2PPVDB metadata scraper provider."""

from __future__ import annotations

import re
from typing import List, Optional

from bs4 import BeautifulSoup

from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.providers.base import BaseScraperProvider


class FC2Provider(BaseScraperProvider):
    """Scrapes FC2-PPV-xxxxxxx metadata from adult.contents.fc2.com and fc2ppvdb fallback."""

    name = "fc2"

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        m = re.search(r"FC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})", code, re.I)
        if not m:
            return None
        fc2_num = m.group(1)

        meta = self._scrape_official(code, fc2_num)
        if meta and meta.is_valid:
            return meta
        return self._scrape_fc2ppvdb(code, fc2_num)

    def _scrape_official(self, code: str, fc2_num: str) -> Optional[MovieMetadata]:
        url = f"https://adult.contents.fc2.com/article/{fc2_num}/"
        resp = self._get(url, cookies={"wei6H": "1"})
        if resp is None:
            return None

        soup = BeautifulSoup(resp.text, "lxml")
        h3 = soup.select_one("div.items_article_headerInfo h3")
        if not h3:
            return None

        title = h3.get_text(" ", strip=True)
        cover_url = ""
        thumb_img = soup.select_one("div.items_article_MainitemThumb img")
        if thumb_img and thumb_img.get("src"):
            src = str(thumb_img["src"])
            cover_url = ("https:" + src) if src.startswith("//") else self.abs_url(url, src)

        meta = MovieMetadata(
            code=code,
            title=title,
            original_title=title,
            cover_url=cover_url,
            studio="FC2",
            label="FC2",
            source=self.name,
            category="fc2",
        )

        # Seller name
        seller_el = soup.select_one("div.items_article_headerInfo ul li a[href*='/users/']")
        if seller_el:
            seller = seller_el.get_text(strip=True)
            if seller:
                meta.director = seller
                meta.studio = seller

        # Release date (販売日 : 2024/11/20)
        date_el = soup.select_one("div.items_article_Releasedate p")
        if date_el:
            dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", date_el.get_text())
            if dm:
                meta.release_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"

        # Runtime (e.g. 58:20 or 01:15:00 on thumb span)
        dur_el = soup.select_one("p.items_article_info")
        if dur_el:
            parts = [int(x) for x in re.findall(r"\d+", dur_el.get_text())]
            if len(parts) == 3:
                meta.runtime = parts[0] * 60 + parts[1]
            elif len(parts) == 2:
                meta.runtime = max(1, parts[0])

        # Tags
        genres: List[str] = ["FC2"]
        for tag_a in soup.select("section.items_article_TagArea a.tag"):
            t = tag_a.get_text(strip=True)
            if t and t not in genres:
                genres.append(t)
        meta.genres = genres

        meta.ensure_year()
        return meta if meta.is_valid else None

    def _scrape_fc2ppvdb(self, code: str, fc2_num: str) -> Optional[MovieMetadata]:
        url = f"https://fc2ppvdb.com/articles/{fc2_num}"
        resp = self._get(url)
        if resp is None:
            return None

        soup = BeautifulSoup(resp.text, "lxml")
        h2 = soup.select_one("h2 a") or soup.select_one("h2")
        if not h2:
            return None

        title = h2.get_text(" ", strip=True)
        cover_el = soup.select_one("img[alt*='" + fc2_num + "']") or soup.select_one("main img")
        cover_url = self.abs_url(url, str(cover_el["src"])) if (cover_el and cover_el.get("src")) else ""

        meta = MovieMetadata(
            code=code,
            title=title,
            original_title=title,
            cover_url=cover_url,
            studio="FC2",
            label="FC2",
            genres=["FC2"],
            source="fc2ppvdb",
            category="fc2",
        )

        text_blob = soup.get_text("\n", strip=True)
        dm = re.search(r"販売日[：:\s]*(\d{4}-\d{2}-\d{2})", text_blob)
        if dm:
            meta.release_date = dm.group(1)

        for a in soup.select("a[href*='/actresses/']"):
            act_name = a.get_text(strip=True)
            if act_name:
                meta.actors.append(ActorInfo(name=act_name))

        meta.ensure_year()
        return meta if meta.is_valid else None
