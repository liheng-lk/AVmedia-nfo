"""Base HTTP scraper provider with proxy, polite rate limiting, and anti-bot challenge detection."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from time import sleep, time
from typing import Dict, Optional
from urllib.parse import urljoin

import httpx

from avmedia.config import ScraperConfig
from avmedia.scraper.models import MovieMetadata

logger = logging.getLogger(__name__)


class BaseScraperProvider(ABC):
    """Abstract metadata provider for adult video codes."""

    name: str = "base"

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
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
            },
        )
        self._last_ts = 0.0
        self.last_request_uncertain = False

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def _throttle(self) -> None:
        delay = self.config.request_delay_sec
        if delay > 0:
            elapsed = time() - self._last_ts
            if elapsed < delay:
                sleep(delay - elapsed)
        self._last_ts = time()

    def _get(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> Optional[httpx.Response]:
        """Perform GET request; gracefully skip if 404 or gated by anti-bot challenge."""
        self._throttle()
        try:
            resp = self._http.get(url, headers=headers, cookies=cookies)
        except Exception as exc:
            self.last_request_uncertain = True
            logger.warning("[%s] 请求失败 %s: %s", self.name, url, exc)
            return None

        if resp.status_code == 404:
            return None
        if resp.status_code in {403, 429, 503}:
            self.last_request_uncertain = True
            # Respect anti-bot / rate limit gates strictly without attempting bypass
            logger.warning(
                "[%s] 站点返回 HTTP %d (可能触发限流或人机验证)，跳过该源: %s",
                self.name,
                resp.status_code,
                url,
            )
            return None
        if resp.status_code >= 400:
            self.last_request_uncertain = True
            logger.warning("[%s] HTTP %d: %s", self.name, resp.status_code, url)
            return None
        return resp

    @staticmethod
    def abs_url(base: str, href: str) -> str:
        if not href:
            return ""
        return urljoin(base, href.strip())

    @abstractmethod
    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        """Fetch metadata for normalized `code` or return None if not found."""
