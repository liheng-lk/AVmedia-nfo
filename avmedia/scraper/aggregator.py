"""Multi-source metadata aggregator combining providers with smart field merging."""

from __future__ import annotations

import logging
from typing import Dict, List, Optional, Type

from avmedia.config import ScraperConfig
from avmedia.scraper.models import MovieMetadata
from avmedia.scraper.providers.airav import AirAVProvider
from avmedia.scraper.providers.base import BaseScraperProvider
from avmedia.scraper.providers.fc2 import FC2Provider
from avmedia.scraper.providers.javbus import JavBusProvider
from avmedia.scraper.providers.javdb import JavDBProvider
from avmedia.scraper.providers.metatube import MetatubeProvider

logger = logging.getLogger(__name__)

PROVIDER_REGISTRY: Dict[str, Type[BaseScraperProvider]] = {
    "javbus": JavBusProvider,
    "javdb": JavDBProvider,
    "fc2": FC2Provider,
    "airav": AirAVProvider,
    "metatube": MetatubeProvider,
}


class MetadataAggregator:
    """Queries enabled scraper providers in priority order and merges complementary metadata."""

    def __init__(
        self,
        config: ScraperConfig,
        *,
        providers: Optional[List[BaseScraperProvider]] = None,
    ) -> None:
        self.config = config
        if providers is not None:
            self.providers = providers
            self._owns_providers = False
        else:
            self.providers = []
            for name in config.providers:
                cls = PROVIDER_REGISTRY.get(name)
                if cls:
                    self.providers.append(cls(config))
            self._owns_providers = True

    def close(self) -> None:
        if self._owns_providers:
            for p in self.providers:
                p.close()

    def __enter__(self) -> "MetadataAggregator":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _is_complete(meta: MovieMetadata) -> bool:
        """Return True when primary fields + plot are all populated so we can stop querying."""
        return bool(
            meta.title
            and meta.cover_url
            and meta.release_date
            and meta.plot
            and (meta.actors or meta.category == "fc2")
        )

    def scrape_with_status(self, code: str, category: str = "standard") -> tuple[Optional[MovieMetadata], str]:
        """Return metadata and a certainty status: matched, not_found, or error."""
        ordered = list(self.providers)
        if not ordered:
            logger.error("番号 %s 元数据验证失败：没有启用任何刮削数据源", code)
            return None, "error"
        if category == "fc2":
            ordered.sort(key=lambda p: 0 if p.name == "fc2" else (1 if p.name == "javdb" else 2))
        merged: Optional[MovieMetadata] = None
        uncertain = False
        for provider in ordered:
            provider.last_request_uncertain = False
            try:
                res = provider.scrape(code, category=category)
            except Exception as exc:
                uncertain = True
                logger.warning("刮削源 [%s] 处理 %s 异常: %s", provider.name, code, exc)
                continue
            uncertain = uncertain or bool(getattr(provider, "last_request_uncertain", False))
            if res is None or not res.is_valid:
                continue
            if merged is None:
                merged = res
            else:
                merged.merge_from(res)
            if self._is_complete(merged):
                break
        if merged and merged.is_valid:
            logger.info("番号 %s 元数据匹配成功 (来源: %s, 标题: %s)", code, merged.source, merged.title[:40])
            return merged, "matched"
        if uncertain:
            logger.warning("番号 %s 元数据查询结果不确定：至少一个数据源请求失败", code)
            return None, "error"
        logger.info("番号 %s 在所有可用数据源中均无匹配元数据", code)
        return None, "not_found"

    def scrape(self, code: str, category: str = "standard") -> Optional[MovieMetadata]:
        """Backward-compatible lookup; use scrape_with_status when certainty matters."""
        return self.scrape_with_status(code, category=category)[0]
