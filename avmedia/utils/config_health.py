"""Configuration health check utility.

Inspired by MDCz and professional media tools: validate critical settings
on startup and report missing or recommended items.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from avmedia.config import AppConfig


@dataclass
class HealthItem:
    level: str  # "ok" | "warn" | "error"
    key: str
    message: str


@dataclass
class ConfigHealthReport:
    items: List[HealthItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(i.level == "error" for i in self.items)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "items": [{"level": i.level, "key": i.key, "message": i.message} for i in self.items],
        }


def check_config_health(cfg: AppConfig) -> ConfigHealthReport:
    """Run health checks against the current configuration."""
    report = ConfigHealthReport()

    # Web login
    if not cfg.schedule.web_password.strip():
        report.items.append(HealthItem(
            "warn", "schedule.web_password",
            "控制台密码未设置，建议设置以保护管理界面"
        ))

    # Guangya
    if not cfg.guangya.phone_number and not cfg.guangya.access_token:
        report.items.append(HealthItem(
            "warn", "guangya",
            "光鸭登录信息未配置，请通过控制台扫码或短信登录"
        ))

    # Organize
    if cfg.organize.enabled and not cfg.organize.source_dirs:
        report.items.append(HealthItem(
            "error", "organize.source_dirs",
            "已启用网盘整理但未配置源目录"
        ))

    # Scraper
    if cfg.scraper.enabled and not cfg.scraper.strm_library_dir:
        report.items.append(HealthItem(
            "error", "scraper.strm_library_dir",
            "已启用刮削但未配置本地 STRM 目录"
        ))

    if cfg.scraper.enable_poster_blur and cfg.scraper.poster_blur_radius < 1:
        report.items.append(HealthItem(
            "warn", "scraper.poster_blur_radius",
            "模糊半径过小，建议设置 10-25"
        ))

    # Emby
    if cfg.emby.enabled and not cfg.emby.api_key:
        report.items.append(HealthItem(
            "warn", "emby.api_key",
            "已启用 Emby 刷新但未配置 API Key"
        ))

    if not report.items:
        report.items.append(HealthItem("ok", "all", "配置检查通过"))

    return report
