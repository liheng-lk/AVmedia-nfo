"""Command-line interface and background scheduler daemon for AVmedia-nfo."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import typer
import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from rich.console import Console

from avmedia.config import AppConfig, load_config
from avmedia.database import StateDatabase
from avmedia.guangya.auth import GuangyaAuthenticator
from avmedia.guangya.client import GuangyaCloudService
from avmedia.guangya.organizer import CloudOrganizer
from avmedia.scraper.pipeline import LocalStrmPipeline
from avmedia.ttd.client import TgtoDriveClient
from avmedia.utils.logging_setup import setup_logging
from avmedia.web.app import create_web_app

app = typer.Typer(
    name="avmedia",
    help="光鸭云盘整理 + TgtoDrive STRM 联动 + 本地 STRM 刮削与 Emby NFO/海报生成工具",
    add_completion=False,
)
console = Console()
logger = logging.getLogger(__name__)


def _boot(config_path: Optional[Path]) -> AppConfig:
    cfg = load_config(config_path)
    setup_logging(cfg.schedule.log_level, cfg.schedule.log_file)
    return cfg


@app.command("login")
def cmd_login(
    mode: str = typer.Option("qrcode", "--mode", "-m", help="登录方式: qrcode (扫码) 或 sms (短信)"),
    phone: str = typer.Option("", "--phone", "-p", help="短信登录手机号，如 '+86 13800138000'"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """使用光鸭云盘官方 API 登录（支持扫码登录与短信验证码登录）并保存持久化令牌。"""
    cfg = _boot(config)
    auth = GuangyaAuthenticator(cfg.guangya)
    try:
        if mode.lower() == "sms":
            target_phone = phone or cfg.guangya.phone_number or typer.prompt("请输入手机号 (如 +86 13800138000)")
            creds = auth.login_sms_interactive(target_phone)
        else:
            creds = auth.login_qrcode_interactive()
        console.print(
            f"[bold green]登录成功！[/bold green] 用户: {creds.nickname or creds.user_id or '已授权'} "
            f"(凭证已保存至 {cfg.guangya.auth_file})"
        )
    finally:
        auth.close()


@app.command("organize")
def cmd_organize(
    dry_run: Optional[bool] = typer.Option(
        None, "--dry-run/--execute", help="演练模式（仅打印计划，不实际改动网盘）或正式执行"
    ),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """阶段一：扫描光鸭网盘目录，执行小文件过滤、番号标准化重命名与分类目录归档（不在网盘生成 NFO/海报）。"""
    cfg = _boot(config)
    db = StateDatabase(cfg.schedule.state_db_path)
    with GuangyaCloudService(cfg.guangya) as cloud:
        organizer = CloudOrganizer(cfg.organize, cloud, db)
        report = organizer.run(dry_run=dry_run)
        console.print_json(json.dumps(report.to_dict(), ensure_ascii=False))


@app.command("sync-strm")
def cmd_sync_strm(
    full: bool = typer.Option(False, "--full", help="触发全量已配置 STRM 生成（默认直接增量同步整理目录）"),
    wait: bool = typer.Option(True, "--wait/--no-wait", help="等待 TgtoDrive 目录增量同步完成"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """阶段二：调用 TgtoDrive (TTD) OpenAPI 触发光鸭网盘 STRM 全量或按目录增量生成。"""
    cfg = _boot(config)
    folder_ids: list[str] = []
    if not full and cfg.organize.target_root_dir:
        try:
            with GuangyaCloudService(cfg.guangya) as cloud:
                root_id = cloud.resolve_dir_id(cfg.organize.target_root_dir, create_if_missing=False)
                if root_id:
                    folder_ids = [d.file_id for d in cloud.list_dir(root_id) if d.is_dir]
        except Exception as exc:
            logger.debug("解析光鸭整理根目录跳过: %s", exc)

    with TgtoDriveClient(cfg.tgtodrive) as ttd:
        res = ttd.trigger_strm_sync(
            full=full,
            folder_ids=folder_ids or None,
            wait=wait and bool(folder_ids),
        )
        console.print_json(json.dumps(res, ensure_ascii=False))


@app.command("scrape")
def cmd_scrape(
    full: bool = typer.Option(False, "--full", help="强制全量重新刮削所有 STRM（默认增量跳过已刮削项）"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """阶段三：对本地 STRM 目录执行有番号元数据刮削、无番号 ffmpeg 关键帧截图与 Emby NFO 生成。"""
    cfg = _boot(config)
    db = StateDatabase(cfg.schedule.state_db_path)

    cloud_ctx: Optional[GuangyaCloudService] = None
    try:
        resolver = None
        auth = GuangyaAuthenticator(cfg.guangya)
        has_creds = auth.creds.is_configured
        auth.close()
        if has_creds and cfg.scraper.guangya_direct_url_fallback:
            cloud_ctx = GuangyaCloudService(cfg.guangya)
            resolver = cloud_ctx.get_download_url

        with LocalStrmPipeline(cfg, db, guangya_url_resolver=resolver) as pipe:
            report = pipe.run(incremental=not full)
            console.print_json(json.dumps(report.to_dict(), ensure_ascii=False))
    finally:
        if cloud_ctx is not None:
            cloud_ctx.close()


@app.command("pipeline")
def cmd_pipeline(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """串联运行完整自动化流程：光鸭网盘整理 → TgtoDrive STRM 联动 → 本地 STRM 刮削与 Emby 刷新。"""
    cfg = _boot(config)
    db = StateDatabase(cfg.schedule.state_db_path)
    summary: dict[str, object] = {}
    folder_ids: list[str] = []

    with GuangyaCloudService(cfg.guangya) as cloud:
        if cfg.organize.enabled:
            org_rep = CloudOrganizer(cfg.organize, cloud, db).run()
            summary["organize"] = org_rep.to_dict()
            folder_ids = list(org_rep.top_dir_ids.values())
        with TgtoDriveClient(cfg.tgtodrive) as ttd:
            summary["ttd_sync"] = ttd.trigger_strm_sync(
                full=False,
                folder_ids=folder_ids or None,
                wait=bool(folder_ids),
            )
        if cfg.scraper.enabled:
            with LocalStrmPipeline(cfg, db, guangya_url_resolver=cloud.get_download_url) as pipe:
                summary["scrape"] = pipe.run().to_dict()

    console.print_json(json.dumps(summary, ensure_ascii=False))


@app.command("promote")
def cmd_promote(
    strm_path: Path = typer.Argument(..., help="待转正的无番号 video.strm 路径"),
    code: str = typer.Argument(..., help="人工确认的番号，如 SSIS-123"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """将无番号『待人工完善』的 STRM 条目补全番号，自动移入『有番号』目录并刮削完整 Emby 元数据。"""
    cfg = _boot(config)
    db = StateDatabase(cfg.schedule.state_db_path)
    with LocalStrmPipeline(cfg, db) as pipe:
        res = pipe.promote_unknown_to_coded(strm_path, code)
        console.print_json(json.dumps(res.__dict__, ensure_ascii=False))


@app.command("serve")
def cmd_serve(
    host: Optional[str] = typer.Option(None, "--host", help="监听地址（默认读取配置文件）"),
    port: Optional[int] = typer.Option(None, "--port", help="监听端口（默认 8090）"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="配置文件路径"),
) -> None:
    """启动 Web 管理控制台与可选的后台 Cron 定时调度器（Docker 默认入口）。"""
    cfg = _boot(config)
    scheduler: Optional[BackgroundScheduler] = None

    if cfg.schedule.enable_scheduler:
        scheduler = BackgroundScheduler()

        def _scheduled_organize() -> None:
            c = load_config(config)
            db = StateDatabase(c.schedule.state_db_path)
            with GuangyaCloudService(c.guangya) as cloud:
                CloudOrganizer(c.organize, cloud, db).run()
            with TgtoDriveClient(c.tgtodrive) as ttd:
                ttd.trigger_strm_sync(full=False)

        def _scheduled_scrape() -> None:
            c = load_config(config)
            db = StateDatabase(c.schedule.state_db_path)
            cloud_ctx: Optional[GuangyaCloudService] = None
            try:
                auth = GuangyaAuthenticator(c.guangya)
                ok = auth.creds.is_configured
                auth.close()
                if ok and c.scraper.guangya_direct_url_fallback:
                    cloud_ctx = GuangyaCloudService(c.guangya)
                with LocalStrmPipeline(
                    c,
                    db,
                    guangya_url_resolver=cloud_ctx.get_download_url if cloud_ctx else None,
                ) as pipe:
                    pipe.run(incremental=True)
            finally:
                if cloud_ctx:
                    cloud_ctx.close()

        scheduler.add_job(
            _scheduled_organize,
            CronTrigger.from_crontab(cfg.schedule.organize_cron),
            id="cloud_organize",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _scheduled_scrape,
            CronTrigger.from_crontab(cfg.schedule.scrape_cron),
            id="local_strm_scrape",
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        logger.info(
            "定时调度器已启用: 网盘整理=(%s), 本地刮削=(%s)",
            cfg.schedule.organize_cron,
            cfg.schedule.scrape_cron,
        )

    web_app = create_web_app(config)
    bind_host = host or cfg.schedule.web_host
    bind_port = port or cfg.schedule.web_port
    try:
        uvicorn.run(web_app, host=bind_host, port=bind_port, log_level="info")
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
