"""Configuration models and YAML loader/saver for AVmedia-nfo."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Dict, List, Literal, Optional

import yaml
from pydantic import BaseModel, Field

from avmedia.media_libraries import legacy_media_library


DEFAULT_VIDEO_EXTENSIONS: List[str] = [
    ".mp4",
    ".mkv",
    ".avi",
    ".wmv",
    ".mov",
    ".ts",
    ".m2ts",
    ".iso",
    ".flv",
    ".rmvb",
    ".webm",
    ".m4v",
]


class GuangyaConfig(BaseModel):
    """光鸭云盘官方 API 连接与认证配置."""

    client_id: str = Field(default="aMe-8VSlkrbQXpUR", description="光鸭官方客户端 ID")
    auth_file: str = Field(
        default="/app/data/guangya_auth.json",
        description="持久化保存 access_token / refresh_token 的路径",
    )
    access_token: str = Field(default="", description="可选：初始 access_token（优先读取 auth_file）")
    refresh_token: str = Field(default="", description="可选：初始 refresh_token（优先读取 auth_file）")
    phone_number: str = Field(default="", description="短信登录默认手机号，如 +86 13800138000")
    request_interval_sec: float = Field(
        default=0.35, ge=0.0, le=10.0, description="API 请求最小间隔（秒），防止触发风控"
    )
    max_retries: int = Field(default=3, ge=0, le=10, description="请求失败最大重试次数")
    timeout_sec: float = Field(default=20.0, ge=3.0, le=120.0, description="HTTP 超时时间（秒）")


class CloudOrganizeConfig(BaseModel):
    """阶段一：光鸭网盘整理配置（仅整理，不在网盘生成 NFO 或海报）."""

    enabled: bool = Field(default=True, description="是否启用网盘整理阶段")
    dry_run: bool = Field(default=False, description="演练模式：仅打印计划操作，不实际修改/删除网盘文件")
    source_dirs: List[str] = Field(
        default=["/待整理"],
        description="待递归扫描的光鸭网盘目录列表（支持网盘路径如 '/待整理' 或目录 fileId）",
    )
    target_root_dir: str = Field(
        default="/AV整理库",
        description="整理后的网盘根目录（支持路径如 '/AV整理库' 或目录 fileId）",
    )
    video_extensions: List[str] = Field(
        default_factory=lambda: list(DEFAULT_VIDEO_EXTENSIONS),
        description="识别为视频文件的后缀列表",
    )

    # 小文件过滤
    enable_small_file_filter: bool = Field(default=True, description="是否开启小文件过滤删除")
    min_video_size_mb: float = Field(
        default=120.0, ge=0.0, description="小于该大小（MB）的视频文件将被移入网盘回收站"
    )
    ad_filename_keywords: List[str] = Field(
        default_factory=lambda: ["宣传", "澳门新葡京", "裸聊", "社区最新地址", "网址发布"],
        description="可选：文件名命中广告关键词且小于 ad_keyword_max_size_mb 时一并过滤",
    )
    ad_keyword_max_size_mb: float = Field(
        default=300.0, ge=0.0, description="命中广告关键词时的最大过滤体积（MB）"
    )

    # 番号重命名与分类目录规则
    verify_metadata_on_organize: bool = Field(default=True, description="阶段一必须在线匹配到有效元数据才归入有番号；查询异常则保留原文件并报错")
    enable_rename: bool = Field(default=True, description="是否启用番号识别与标准化重命名")
    fc2_prefix_style: Literal["FC2", "FC2-PPV"] = Field(
        default="FC2", description="FC2 番号标准化格式：FC2-1234567 或 FC2-PPV-1234567"
    )
    coded_filename_template: str = Field(
        default="{code}{part}{sub}.{ext}",
        description="有番号文件重命名模板。可用变量: {code}, {prefix}, {part}(如-CD1), {sub}(如-C), {ext}",
    )
    keep_chinese_sub_suffix: bool = Field(
        default=False,
        description="是否在文件名中保留 -C 中文字幕后缀（关闭则生成纯 SSIS-123.mp4，字幕仍记录进 NFO tag）",
    )

    # 目录归档结构
    cleanup_empty_source_dirs: bool = Field(default=True, description='清理本次整理后为空的源子目录，保护源根目录')
    organize_folders: bool = Field(
        default=True, description="是否按规则自动创建网盘分类文件夹并移动文件"
    )
    coded_dir_template: str = Field(
        default="有番号/{code}",
        description=(
            "有番号视频的相对归档目录模板（相对于 target_root_dir）。"
            "支持: '有番号/{code}'、'有番号/{maker}/{code}'、'有番号/{actor}/{code}'"
        ),
    )
    uncoded_dir_template: str = Field(
        default="无番号/{stem}",
        description="旧版兼容字段，无番号视频固定按无番号/原文件主名归档，不再使用日期序号模板",
    )
    uncoded_filename_template: str = Field(
        default="{original_name}",
        description="旧版兼容字段，不再参与重命名；无番号视频始终保留完整原文件名",
    )
    maker_prefix_map: Dict[str, str] = Field(
        default_factory=lambda: {
            "SSIS": "S1",
            "SONE": "S1",
            "SSNI": "S1",
            "IPX": "IdeaPocket",
            "IPZZ": "IdeaPocket",
            "MIDV": "MOODYZ",
            "MIDA": "MOODYZ",
            "MIDE": "MOODYZ",
            "STARS": "SOD",
            "START": "SOD",
            "ABW": "Prestige",
            "ABF": "Prestige",
            "PRED": "Premium",
            "JUL": "Madonna",
            "ADN": "Attackers",
            "CAWD": "kawaii",
            "FC2": "FC2",
            "HEYZO": "HEYZO",
        },
        description="番号前缀到厂牌名称映射表（当 coded_dir_template 使用 {maker} 时生效）",
    )
    actor_keyword_map: Dict[str, str] = Field(
        default_factory=dict,
        description="可选：原文件名包含演员关键词时的归档映射（当 coded_dir_template 使用 {actor} 时生效）",
    )
    custom_code_regexes: List[str] = Field(
        default_factory=list,
        description="可选：用户自定义高优先级番号提取正则（需包含命名组 (?P<code>...) 或第1捕获组）",
    )


class TgtoDriveConfig(BaseModel):
    """阶段二：TgtoDrive (TTD) STRM 生成联动配置（已对齐 TTD v8.8+ 真实 OpenAPI）."""

    base_url: str = Field(
        default="http://127.0.0.1:12366",
        description="TgtoDrive 服务访问地址（容器使用 host 网络或内部互通地址）",
    )
    openapi_token: str = Field(
        default="",
        description="TgtoDrive「系统工具 → 实用工具 → OpenAPI」创建的 Bearer 令牌（留空且填了账号密码时支持自动创建）",
    )
    web_username: str = Field(default="admin", description="TgtoDrive Web 登录账号（用于自动签发 OpenAPI 令牌或会话调用）")
    web_password: str = Field(default="", description="TgtoDrive Web 登录密码")
    strm_source_name: str = Field(
        default="光鸭云盘",
        description="POST /api/strm-sync/run 使用的网盘来源名称（TTD 固定为 '光鸭云盘'）",
    )
    container_strm_dir: str = Field(
        default="/app/strm",
        description="TgtoDrive 容器内挂载的 STRM 根目录（用于 POST /api/manual-strm-sync/run 直接按目录增量同步）",
    )
    strm_output_dir: str = Field(
        default="/media/strm",
        description="AVmedia 容器内的 STRM 中间目录（必须与 TTD 输出挂载同一宿主机目录）",
    )
    borrow_guangya_token: bool = Field(
        default=True,
        description="当本地未配置光鸭凭证时，允许通过 TTD OpenAPI (/api/guangya/openapi-token) 复用 TTD 已登录的光鸭主号 Token",
    )
    play_url_host_rewrite: str = Field(
        default="",
        description=(
            "可选：本地 ffmpeg 截图访问 STRM 内链接时的地址重写。"
            "例如 STRM 内写的是 http://192.168.1.10:12366/playgy/xxx，容器内可重写为 http://127.0.0.1:12366"
        ),
    )


class ScraperConfig(BaseModel):
    """阶段三：本地 STRM 刮削与元数据/海报生成配置（仅操作本地 STRM 目录）."""

    enabled: bool = Field(default=True, description="是否启用本地 STRM 刮削阶段")
    strm_library_dir: str = Field(
        default="/media/strm",
        description="TTD 生成的本地 STRM 中间库根目录（只存放 STRM，不作为 Emby 最终媒体库）",
    )
    final_media_dir: str = Field(
        default="/media/adult",
        description="阶段三处理完成后发布到的最终媒体库目录（默认沿用旧版 /media/adult，兼容现有 Emby 库）",
    )
    organize_loose_strm: bool = Field(
        default=True,
        description="若发现未按 有番号/{CODE}/ 或 无番号/原文件主名/ 归档的散落 STRM，是否在本地自动归档到对应子目录",
    )
    coded_subdir: str = Field(default="有番号", description="有番号本地子目录名")
    uncoded_subdir: str = Field(default="无番号", description="无番号本地子目录名")
    incremental: bool = Field(default=True, description="默认增量刮削（跳过已有完整 NFO+海报且未变更的 STRM）")
    max_workers: int = Field(
        default=4, ge=1, le=16,
        description="刮削并发度（ThreadPoolExecutor 线程数）。建议 3-6，过高可能触发刮削站点限流或网盘风控"
    )

    # 刮削源配置
    providers: List[Literal["javbus", "javdb", "fc2", "airav", "metatube"]] = Field(
        default_factory=lambda: ["javbus", "javdb", "fc2", "airav"],
        description="启用的刮削数据源及优先级顺序",
    )
    proxy: str = Field(default="", description="刮削请求代理，如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
    javbus_base_url: str = Field(default="https://www.javbus.com", description="JavBus 域名或镜像站地址")
    javdb_base_url: str = Field(default="https://javdb.com", description="JavDB 域名或镜像站地址")
    javdb_cookie: str = Field(default="", description="可选：JavDB 登录 Cookie，提高限流阈值")
    metatube_url: str = Field(default="", description="可选：自建 Metatube Server 地址，如 http://127.0.0.1:8080")
    metatube_token: str = Field(default="", description="可选：Metatube API Token")
    request_delay_sec: float = Field(default=1.0, ge=0.0, le=30.0, description="刮削站点请求间隔（秒）")
    timeout_sec: float = Field(default=20.0, ge=3.0, le=120.0, description="刮削 HTTP 超时时间（秒）")

    # 海报与图片设置
    download_poster: bool = Field(default=True, description="是否下载并生成 poster.jpg")
    download_fanart: bool = Field(default=True, description="是否下载并生成 fanart.jpg")
    download_actor_avatars: bool = Field(default=False, description="是否下载演员头像到 .actors/ 目录")
    crop_poster_from_fanart: bool = Field(
        default=True,
        description="当封面为横版大图时，自动裁切右半边正面作为竖版 poster.jpg（经典 JAV 海报比例 0.70）",
    )
    poster_aspect_ratio: float = Field(default=0.70, gt=0.3, lt=1.5, description="竖版海报宽高比")

    # 图片模糊选项
    enable_poster_blur: bool = Field(
        default=False,
        description="是否对生成的 poster.jpg 进行高斯模糊处理（适用于需要隐私保护的场景）"
    )
    poster_blur_radius: int = Field(
        default=15, ge=1, le=50,
        description="海报模糊半径（像素），值越大模糊越强"
    )
    blur_overwrite_original: bool = Field(
        default=False,
        description="模糊是否覆盖原始 poster.jpg（关闭则额外生成 poster_blur.jpg）"
    )

    # NFO 生成规则（Emby NFO 读取器优先模式兼容）
    nfo_title_template: str = Field(
        default="{code} {title}",
        description="有番号 NFO <title> 模板，支持 {code}, {title}, {actor}",
    )
    nfo_lockdata: bool = Field(
        default=False,
        description="是否在 NFO 中写入 <lockdata>true</lockdata> 锁定元数据防止 Emby 二次联网覆盖",
    )
    also_write_movie_nfo: bool = Field(
        default=False,
        description="除 <同名>.nfo 外，是否额外写一份 movie.nfo（默认仅生成 <同名>.nfo 即完美兼容 Emby）",
    )

    # 无番号截图与基础 NFO 配置
    ffmpeg_bin: str = Field(default="ffmpeg", description="ffmpeg 可执行文件路径")
    ffprobe_bin: str = Field(default="ffprobe", description="ffprobe 可执行文件路径")
    screenshot_timestamps_sec: List[int] = Field(
        default_factory=lambda: [90, 30, 5, 1],
        description="无番号 STRM 关键帧截图候选时间点（秒），按顺序尝试直至成功截取非空画面",
    )
    screenshot_copy_as_fanart: bool = Field(
        default=False, description="无番号截图生成的 poster.jpg 是否同时复制一份为 fanart.jpg"
    )
    guangya_direct_url_fallback: bool = Field(
        default=True,
        description="当本地无法通过 TTD /playgy/{file_id} 访问流时，自动使用光鸭官方 API 获取签名直链供 ffmpeg 截图",
    )
    unknown_default_plot: str = Field(
        default="未知", description="无番号基础 NFO 的默认简介文本（可留空或写 '未知'）"
    )
    unknown_pending_tag: str = Field(
        default="待人工完善", description="无番号视频写入 NFO <tag> 的待完善标记"
    )


class MdcxConfig(BaseModel):
    """MDCz metadata scraping service integration."""
    enabled: bool = False
    base_url: str = "http://127.0.0.1:3838"
    api_key: str = ""
    media_root: str = "/media/adult"
    timeout_sec: int = Field(default=21600, ge=60, le=86400)
    poll_interval_sec: int = Field(default=10, ge=2, le=120)


class EmbyConfig(BaseModel):
    """阶段四：Emby 联动通知配置."""

    enabled: bool = Field(default=False, description="刮削完成后是否自动通知 Emby 刷新媒体库")
    server_url: str = Field(default="http://127.0.0.1:8096", description="Emby 服务地址")
    api_key: str = Field(default="", description="Emby API Key（在 Emby 后台 → 高级 → API 密钥 创建）")
    library_id: str = Field(default="", description="可选：仅刷新指定媒体库 ID（留空则触发全局扫描）")
    media_path: str = Field(default="/media/adult", description="Emby 容器对应最终媒体库根路径")


class ScheduleConfig(BaseModel):
    """定时自动化任务与服务端口配置."""

    enable_scheduler: bool = Field(default=False, description="自动任务总开关")
    auto_strm_sync: bool = False
    sync_interval_min: int = Field(default=30, ge=5, le=1440)
    auto_scrape: bool = False
    scrape_interval_min: int = Field(default=10, ge=1, le=1440)
    auto_pipeline: bool = False
    pipeline_interval_min: int = Field(default=30, ge=5, le=1440)
    organize_cron: str = Field(default="0 */6 * * *", description="网盘整理 Cron 表达式（默认每 6 小时）")
    scrape_cron: str = Field(default="20 */2 * * *", description="本地 STRM 增量刮削 Cron 表达式（默认每 2 小时）")
    web_host: str = Field(default="0.0.0.0", description="Web 管理控制台监听地址")
    web_port: int = Field(default=8090, ge=1, le=65535, description="Web 管理控制台监听端口")
    # 单用户登录（管理员模式）
    web_username: str = Field(default="admin", description="Web 控制台登录用户名（单用户管理员）")
    web_password: str = Field(default="", description="Web 控制台登录密码（留空则免密访问，建议设置）")
    web_access_token: str = Field(default="", description="可选：兼容旧版 Token 访问（优先使用用户名密码登录）")
    state_db_path: str = Field(default="/app/data/state.db", description="SQLite 状态数据库文件路径")
    log_level: str = Field(default="INFO", description="日志级别：DEBUG / INFO / WARNING / ERROR")
    log_file: str = Field(default="/app/logs/avmedia.log", description="日志文件路径")


class MediaLibraryConfig(BaseModel):
    """独立媒体库配置；路径均为对应服务容器内的绝对路径。"""

    id: str = ""
    name: str = "默认媒体库"
    enabled: bool = True
    cloud_source_dirs: List[str] = Field(default_factory=list)
    cloud_archive_dir: str = ""
    strm_staging_dir: str = "/media/strm"
    strm_source_dir: str = "/media/strm"
    media_output_dir: str = "/media/adult"
    ttd_container_dir: str = "/app/strm"
    mdcz_media_root: str = "/media/adult"
    emby_media_path: str = "/media/adult"


class AppConfig(BaseModel):
    """顶层完整应用配置."""

    media_libraries: List[MediaLibraryConfig] = Field(default_factory=list)
    active_media_library_id: str = "default"
    ui_managed_settings: bool = False  # Once saved in WebUI, integration settings take precedence over Compose defaults.
    guangya: GuangyaConfig = Field(default_factory=GuangyaConfig)
    organize: CloudOrganizeConfig = Field(default_factory=CloudOrganizeConfig)
    tgtodrive: TgtoDriveConfig = Field(default_factory=TgtoDriveConfig)
    scraper: ScraperConfig = Field(default_factory=ScraperConfig)
    mdcz: MdcxConfig = Field(default_factory=MdcxConfig)
    emby: EmbyConfig = Field(default_factory=EmbyConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)


def resolve_config_path(config_path: Optional[str | Path] = None) -> Path:
    """Resolve configuration file path from argument, AVMEDIA_CONFIG env var, or default."""
    if config_path:
        return Path(config_path)
    env_path = os.environ.get("AVMEDIA_CONFIG")
    if env_path:
        return Path(env_path)
    return Path("config/config.yaml")


def load_config(config_path: Optional[str | Path] = None) -> AppConfig:
    """Load AppConfig from YAML file, falling back to defaults + example template initialization."""
    path = resolve_config_path(config_path)
    if not path.exists():
        example = path.parent / "config.example.yaml"
        if example.exists():
            raw = yaml.safe_load(example.read_text(encoding="utf-8")) or {}
            cfg = AppConfig.model_validate(raw)
        else:
            cfg = AppConfig()
        save_config(cfg, path)
    else:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg = AppConfig.model_validate(raw)

    # Migrate the previous single-directory layout without moving existing Emby media.
    # The old /media/adult remains the final library; TTD receives a new isolated staging mount.
    legacy_strm = Path(cfg.scraper.strm_library_dir)
    final_media = Path(cfg.scraper.final_media_dir)
    migrated_legacy_layout = (
        legacy_strm == Path("/media/adult")
        and final_media == Path("/media/adult")
    )
    if migrated_legacy_layout:
        cfg.scraper.strm_library_dir = "/media/strm"
        cfg.tgtodrive.strm_output_dir = "/media/strm"
        if path.exists():
            save_config(cfg, path)

    # Allow convenient environment variable overrides in Docker
    if not cfg.ui_managed_settings:
        if os.environ.get("AVMEDIA_STRM_DIR"):
            strm_dir = os.environ["AVMEDIA_STRM_DIR"]
            cfg.scraper.strm_library_dir = strm_dir
            cfg.tgtodrive.strm_output_dir = strm_dir
        if os.environ.get("AVMEDIA_TTD_URL"):
            cfg.tgtodrive.base_url = os.environ["AVMEDIA_TTD_URL"]
        if os.environ.get("AVMEDIA_TTD_USER"):
            cfg.tgtodrive.web_username = os.environ["AVMEDIA_TTD_USER"]
        if os.environ.get("AVMEDIA_TTD_PASSWORD"):
            cfg.tgtodrive.web_password = os.environ["AVMEDIA_TTD_PASSWORD"]
        if os.environ.get("AVMEDIA_EMBY_URL"):
            cfg.emby.server_url = os.environ["AVMEDIA_EMBY_URL"]
        if os.environ.get("AVMEDIA_EMBY_API_KEY"):
            cfg.emby.api_key = os.environ["AVMEDIA_EMBY_API_KEY"]
        if os.environ.get("AVMEDIA_PROXY"):
            cfg.scraper.proxy = os.environ["AVMEDIA_PROXY"]
    if os.environ.get("AVMEDIA_WEB_USER"):
        cfg.schedule.web_username = os.environ["AVMEDIA_WEB_USER"]
    if os.environ.get("AVMEDIA_WEB_PASSWORD"):
        cfg.schedule.web_password = os.environ["AVMEDIA_WEB_PASSWORD"]

    # Migrate legacy single-library settings without changing existing paths.
    migrated_libraries = False
    if not cfg.media_libraries:
        cfg.media_libraries = [MediaLibraryConfig.model_validate(legacy_media_library(cfg))]
        migrated_libraries = True

    # Recover configs created before active-library persistence, or whose active
    # library was removed by an older UI version.
    if cfg.media_libraries and not any(
        item.id == cfg.active_media_library_id for item in cfg.media_libraries
    ):
        cfg.active_media_library_id = cfg.media_libraries[0].id
        migrated_libraries = True
    if migrated_libraries and path.exists():
        save_config(cfg, path)
    return cfg


def save_config(cfg: AppConfig, config_path: Optional[str | Path] = None) -> Path:
    """Persist AppConfig to YAML file cleanly."""
    path = resolve_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = yaml.safe_dump(
        cfg.model_dump(mode="json"),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    # Atomic replace prevents a crash or disk interruption from leaving a
    # partially written YAML file that prevents the service from starting.
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary_path, 0o600)
        except OSError:
            pass
        os.replace(temporary_path, path)
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            # Some mounted filesystems do not support directory fsync.
            pass
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path
