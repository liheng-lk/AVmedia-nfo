# AVmedia-nfo 配置与使用指南

## 1. 推荐配置顺序

1. 登录 Web 管理员账号。
2. 进入「系统设置」，登录光鸭并测试账号。
3. 配置 TTD、MDCz、Emby 的服务地址与凭据。
4. 检查 AVmedia、TTD、MDCz、Emby 的共享宿主机媒体目录。
5. 回到「处理工作台」选择光鸭源目录与整理目标。
6. 执行扫描预览，核对有效番号与无有效番号数量。
7. 确认无误后执行网盘整理，再按顺序执行 TTD、元数据处理和 Emby 刷新。

## 2. 光鸭网盘

支持扫码登录、短信登录和手动导入 Token。登录后 AVmedia 使用官方 API 扫描源目录、移动/重命名视频、创建「有番号 / 无番号」目录。网盘只存放原视频，不在网盘生成 NFO、海报或 Fanart。

网盘整理前先预览。未识别到有效番号的资源进入「无番号」目录，这并不代表文件损坏。小文件过滤和广告关键词过滤可在配置文件中调整；首次建议谨慎启用自动回收站操作。

## 3. TgtoDrive（TTD）

| 参数 | 说明 |
|---|---|
| tgtodrive.base_url | TTD 服务地址 |
| tgtodrive.openapi_token | OpenAPI Bearer Token |
| tgtodrive.web_username / web_password | TTD Web 登录凭据，可用于自动签发 Token |
| tgtodrive.container_strm_dir | TTD 容器内 STRM 根目录 |
| scraper.strm_library_dir | AVmedia 容器内 STRM 根目录 |

TTD 输出目录由 Web 保存配置时与 scraper.strm_library_dir 对齐。TTD 的宿主机挂载必须与 AVmedia 读取该目录的挂载一致。

## 4. MDCz（有效番号元数据）

~~~yaml
mdcz:
  enabled: true
  base_url: "http://127.0.0.1:3838"
  api_key: "MDCZ_API_KEY"
  library_id: ""
  media_root: "/media/adult"
  request_timeout_sec: 15
  task_timeout_sec: 1800
~~~

- base_url：MDCz Web/API 地址。
- api_key：在 MDCz 设置中创建的 API Key。
- library_id：可选，指定 MDCz 媒体库。
- media_root：**MDCz 容器内**对应共享媒体根目录，不是 AVmedia 容器路径的必然副本。
- task_timeout_sec：等待 MDCz 任务终态的最长秒数。

MDCz 媒体库应配置正确的源目录与路径映射。为了让 MDCz 在现有 STRM 旁生成 NFO 和海报，建议使用 inPlace（就地处理）模式，避免移动/复制原 STRM。

AVmedia 调用：
- POST /api/automation/scrape/start
- GET /api/automation/library/recent

如果 MDCz API 连接成功但提示找不到媒体库或路径不存在，请检查 MDCz 媒体库源目录、容器挂载与路径映射；AVmedia 的连接测试只验证 API Key，不会启动测试刮削任务。

## 5. 无有效番号：FFmpeg / FFprobe

~~~yaml
scraper:
  strm_library_dir: "/media/adult"
  uncoded_subdir: "无番号"
  ffmpeg_bin: "ffmpeg"
  ffprobe_bin: "ffprobe"
  guangya_direct_url_fallback: true
  unknown_pending_tag: "待人工完善"
~~~

无番号分支从 STRM 解析光鸭 file_id，调用光鸭 API 获取临时直链。FFprobe 读取时长、视频/音频编码、分辨率、码率、帧率和字幕流；FFmpeg 选择画面有效的时间点生成 poster.jpg。生成同名 NFO，不下载完整视频。

如果获取不到光鸭直链，会尝试 STRM 原播放地址；两者都失败则记录任务错误，不会写入伪造的海报。

## 6. Emby

~~~yaml
emby:
  enabled: true
  server_url: "http://127.0.0.1:8096"
  api_key: "EMBY_API_KEY"
  library_id: "YOUR_LIBRARY_ID"
  media_path: "/media/adult"
~~~

Emby 容器必须挂载同一宿主机媒体目录，并将媒体库路径设置为 media_path 对应的 Emby 容器路径。Emby 接受刷新 API 请求不代表扫描已完成。

## 7. 自动任务

~~~yaml
schedule:
  enable_scheduler: false
  auto_strm_sync: false
  sync_interval_min: 30
  auto_scrape: false
  scrape_interval_min: 10
~~~

所有自动任务默认关闭。启用总开关后，可分别设置 TTD STRM 增量同步和元数据增量处理。自动元数据流程仍按有效番号 / 无有效番号分支执行。任务共用互斥锁，不会与手动任务同时运行。

## 8. 环境变量

| 环境变量 | 用途 |
|---|---|
| AVMEDIA_WEB_USER / AVMEDIA_WEB_PASSWORD | Web 管理员账号 |
| AVMEDIA_STRM_DIR | AVmedia 本地 STRM 根目录 |
| AVMEDIA_TTD_URL / AVMEDIA_TTD_USER / AVMEDIA_TTD_PASSWORD | TTD 连接 |
| AVMEDIA_MDCZ_URL | MDCz API 地址 |
| AVMEDIA_MDCZ_API_KEY | MDCz API Key |
| AVMEDIA_MDCZ_LIBRARY_ID | MDCz 媒体库 ID |
| AVMEDIA_MDCZ_MEDIA_ROOT | MDCz 容器内媒体根路径 |
| AVMEDIA_EMBY_URL / AVMEDIA_EMBY_API_KEY | Emby 连接 |

首次通过 Web 保存设置后，集成参数写入持久化配置，后续优先使用配置文件中的设置。不要把包含真实 Token/Key 的配置文件提交到公开仓库。

## 9. 故障排查

- 光鸭目录读取失败：重新扫码登录，检查光鸭授权是否过期。
- TTD 已提交但没有 STRM：检查 TTD 任务终态、TTD 与 AVmedia 的宿主机挂载是否一致。
- MDCz API 在线但找不到目录：检查 MDCz 媒体库 sourcePath、media_root、pathMappings 与 Docker volume。
- MDCz 完成但 Emby 没有元数据：检查媒体库是否使用 inPlace、NFO/海报是否在 STRM 同目录、Emby 是否指向同一挂载。
- 无番号截图失败：查看任务事件中的文件 ID 与直链错误，确认光鸭下载直链可用、FFmpeg/FFprobe 可执行。
- Emby 数量不更新：确认 Emby API Key、媒体库 ID、容器目录映射与 Emby 媒体库监控设置。
