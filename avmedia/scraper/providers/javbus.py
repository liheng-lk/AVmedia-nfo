"""JavBus metadata scraper provider."""

from __future__ import annotations

import re
from typing import List, Optional

from bs4 import BeautifulSoup

from avmedia.scraper.models import ActorInfo, MovieMetadata
from avmedia.scraper.providers.base import BaseScraperProvider


class JavBusProvider(BaseScraperProvider):
    """Scrapes movie metadata, big cover, genres, studio, and actresses from JavBus."""

    name = "javbus"

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        if category == "fc2":
            return None

        base = self.config.javbus_base_url.rstrip("/")
        # For Tokyo-Hot, JavBus uses e.g. n1234
        lookup_code = code
        if code.upper().startswith("TOKYO-HOT-"):
            lookup_code = code.split("-")[-1].lower()

        url = f"{base}/{lookup_code}"
        resp = self._get(
            url,
            cookies={"existmag": "all", "age": "verified", "dv": "1"},
            headers={"Referer": f"{base}/"},
        )
        if resp is None:
            return None

        soup = BeautifulSoup(resp.text, "lxml")
        h3 = soup.select_one("div.container h3")
        if not h3:
            return None

        full_title = h3.get_text(" ", strip=True)
        title = full_title
        if title.upper().startswith(code.upper()):
            title = title[len(code) :].strip()

        big_img = soup.select_one("a.bigImage")
        cover_url = ""
        if big_img and big_img.get("href"):
            cover_url = self.abs_url(base, str(big_img["href"]))
        else:
            img_el = soup.select_one("a.bigImage img")
            if img_el and img_el.get("src"):
                cover_url = self.abs_url(base, str(img_el["src"]))

        meta = MovieMetadata(
            code=code,
            title=title or full_title,
            original_title=full_title,
            cover_url=cover_url,
            source=self.name,
            category=category,
        )

        # Parse info panel paragraphs
        info_div = soup.select_one("div.col-md-3.info")
        if info_div:
            for p in info_div.find_all("p"):
                text = p.get_text(" ", strip=True)
                if any(k in text for k in ("發行日期:", "发行日期:")):
                    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
                    if m and m.group(1) != "0000-00-00":
                        meta.release_date = m.group(1)
                elif any(k in text for k in ("長度:", "长度:")):
                    m = re.search(r"(\d+)", text)
                    if m:
                        meta.runtime = int(m.group(1))
                elif any(k in text for k in ("導演:", "导演:")):
                    a = p.find("a")
                    if a:
                        meta.director = a.get_text(strip=True)
                elif any(k in text for k in ("製作商:", "制作商:")):
                    a = p.find("a")
                    if a:
                        meta.studio = a.get_text(strip=True)
                elif any(k in text for k in ("發行商:", "发行商:")):
                    a = p.find("a")
                    if a:
                        meta.label = a.get_text(strip=True)
                elif "系列:" in text:
                    a = p.find("a")
                    if a:
                        meta.series = a.get_text(strip=True)

            # Genres (exclude actress star-box checkboxes)
            genres: List[str] = []
            for span in info_div.select("span.genre"):
                if "onmouseover" in span.attrs or span.find_parent(id="star-div"):
                    continue
                a = span.find("a")
                if a and "/genre/" in str(a.get("href", "")):
                    g_text = a.get_text(strip=True)
                    if g_text:
                        genres.append(g_text)
            meta.genres = genres

        # Parse actresses & avatars
        actors: List[ActorInfo] = []
        for box in soup.select("a.avatar-box"):
            name_el = box.select_one("span")
            img_el = box.select_one("img")
            if not name_el:
                continue
            a_name = name_el.get_text(strip=True)
            thumb = ""
            if img_el and img_el.get("src") and "nowprinting" not in str(img_el.get("src")):
                thumb = self.abs_url(base, str(img_el["src"]))
            if a_name:
                actors.append(ActorInfo(name=a_name, thumb_url=thumb))

        if not actors and info_div:
            for a in info_div.select("span.genre a[href*='/star/']"):
                a_name = a.get_text(strip=True)
                if a_name:
                    actors.append(ActorInfo(name=a_name))
        meta.actors = actors

        # Extrafanart sample images
        samples: List[str] = []
        for s_box in soup.select("#sample-waterfall a.sample-box"):
            href = s_box.get("href")
            if href:
                samples.append(self.abs_url(base, str(href)))
        meta.extrafanart_urls = samples[:10]

        meta.ensure_year()
        return meta if meta.is_valid else None
