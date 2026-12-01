# AVmedia-nfo

基于 Docker 的媒体工作流工作台：**光鸭扫描与元数据验证 → 网盘整理 → TTD STRM 中间库 → 发布到最终媒体库 → 有番号交给 MDCz / 无番号交给 FFmpeg → 完整性校验 → Emby**。

---

## Overview

AVmedia-nfo 是一套面向个人媒体库的自动化解决方案，专为「网盘存储 + 本地刮削」场景设计。

**核心特点：**
- 网盘纯净整理：只重命名、分类、小文件过滤，**绝不在网盘写入 NFO 或海报**。
- 有番号使用 MDCz：通过 Automation API 将有番号 STRM 目录提交给 MDCz，统一处理 NFO、海报和元数据。\n- 无番号使用 FFmpeg：通过 STRM 对应的光鸭源文件读取时长、分辨率、编码、音频信息，提取代表帧并生成基础 NFO。
- 增量处理：TTD 增量生成 STRM，MDCz 识别已登记项目，FFmpeg 仅补齐缺失的无番号元数据。
- 无编码工作台：无番号视频按原文件主名建目录并保留原始文件名，自动截图 + 待人工完善 + 一键转正。旧版已经改成 video 的文件不会被自动批量重命名。
- 官方光鸭登录：支持扫码与短信验证码，Token 自动续期。
- Emby NFO 优先：生成标准 NFO + poster.jpg + fanart.jpg。
- 单用户登录：管理员模式，支持用户名密码登录。
- 海报模糊：可选高斯模糊，支持生成模糊版或覆盖原图。

**适用场景：** 光鸭云盘存储媒体文件 → 本地 Emby 海报墙。

---

## 核心设计约束

1. **网盘纯净整理**：只在光鸭云盘执行小文件过滤、编号标准化重命名与目录分类归档，**绝不在网盘生成或上传任何 NFO 与海报图片**。
2. **中间库与最终库隔离**：TTD 只向 STRM 中间库生成 `.strm`；AVmedia 校验后将 STRM 发布到最终媒体库，再由 MDCz / FFmpeg 生成元数据，**不下载完整原视频、不改动网盘源文件**。
3. **光鸭官方 API 认证**：内置光鸭官方 OAuth 设备码**扫码登录**与**短信验证码登录**（基于官方 `account.guangyapan.com` 接口与 `guangyaclient`），支持 `refresh_token` 自动无感续期。
4. **TgtoDrive (TTD) 联动**：由 TgtoDrive 负责光鸭目录全量与增量 `.strm` 生成（`/playgy/{file_id}` 302 直链播放），支持 OpenAPI 触发与共享卷增量扫描。
5. **Emby NFO 读取器优先兼容**：生成的 `<同名>.nfo`、`poster.jpg`、`fanart.jpg` 完全符合 Emby / Jellyfin NFO 标准。

---

## 最终输出目录结构

```text
/media/strm/                 # TTD 写入的中间库，仅有 STRM
├── 有番号/
└── 无番号/

/media/adult/                # 最终媒体库，供 Emby 读取
├── 有番号/
│   ├── SSIS-123/
│   │   ├── SSIS-123.strm
│   │   ├── SSIS-123.nfo
│   │   ├── poster.jpg
│   │   └── fanart.jpg
│   └── FC2-1234567/
│       ├── FC2-1234567.strm
│       ├── FC2-1234567.nfo
│       ├── poster.jpg
│       └── fanart.jpg
└── 无番号/
    ├── 原始文件名/
    │   ├── 原始文件名.strm
    │   ├── 原始文件名.nfo
    │   └── poster.jpg
    └── ...
```

---

## 快速开始（Docker Compose 单文件部署）

两种部署均默认使用 Docker Hub 镜像 `liheng6668/avmedia-nfo:latest`。只需下载或复制对应的 Compose 文件，直接编辑其中的 `environment`、`volumes` 和 `image`，无需 .env、源码或预先创建配置文件。运行时配置、数据库和日志仍会自动生成并持久化。

| 部署方式 | Compose 文件 | 服务 |
| --- | --- | --- |
| 独立版（已有 TTD / Emby 推荐） | [docker-compose.standalone.yml](docker-compose.standalone.yml) | AVmedia-nfo |
| 完整版（全新部署） | [docker-compose.yml](docker-compose.yml) | AVmedia-nfo + TgtoDrive + Emby（MDCz 可选 profile） |

### 1. 独立版

下载 docker-compose.standalone.yml，直接修改：

- `environment.AVMEDIA_WEB_PASSWORD`：首次登录前必须设置独立强密码。
- `AVMEDIA_TTD_URL`、`AVMEDIA_TTD_USER`、`AVMEDIA_TTD_PASSWORD`：已有 TTD 的服务地址及登录凭据；也可在运行时配置中设置 OpenAPI token。
- `AVMEDIA_EMBY_URL`、`AVMEDIA_EMBY_API_KEY`：已有 Emby 的连接信息（联动可选，需在配置中启用）。
- `volumes`：将 /app/ttd_db 左侧改为已有 TTD 的 /app/db 对应宿主机实际目录；/media/strm 左侧映射到 TTD 的 STRM 中间目录；/media/adult 左侧沿用现有 Emby 最终媒体库目录。两组目录必须分开。

```bash
docker compose -f docker-compose.standalone.yml config --quiet
docker compose -f docker-compose.standalone.yml pull
docker compose -f docker-compose.standalone.yml up -d
```

独立版不会创建或重启 TTD / Emby。使用 host 网络，127.0.0.1 指 NAS 本机；其他主机填写可达地址。

### 2. 完整版

下载 docker-compose.yml，直接编辑 environment。启动前必须设置 `AVMEDIA_WEB_PASSWORD` 和 `AVMEDIA_TTD_PASSWORD`，两者使用不同强密码。TTD 服务的账号密码通过 YAML 锚点自动复用 AVmedia-nfo 中的 TTD 配置，无需重复填写。密码默认留空是模板占位，不应直接启动未配置密码的完整部署。

如需修改 volumes，AVmedia 与 TTD 必须共享 STRM 中间目录；AVmedia、MDCz 与 Emby 必须共享最终媒体目录。两组媒体目录不能混用，AVmedia-nfo 和 TTD 的数据库挂载源也应一致。已有同名容器或端口冲突时请选独立版。

```bash
docker compose config --quiet
docker compose pull
docker compose up -d
```

完整部署使用 host 网络，默认端口如下。修改 AVmedia-nfo 中的连接 URL 不会修改第三方服务的监听端口。

| 服务 | 默认访问地址 |
| --- | --- |
| AVmedia-nfo 控制台 | http://NAS_IP:8090 |
| TgtoDrive | http://NAS_IP:12366 |
| Emby | http://NAS_IP:8096 |

两种版本首次启动均可自动生成 config/config.yaml。首次整理前务必执行扫描预览并核对网盘路径。Emby 媒体库需自行添加 /media/adult，联动需设置 API Key、库 ID 并启用。升级旧版时，系统会把原来共用的 /media/adult 自动保留为最终媒体库，并把 TTD 中间库迁移到 /media/strm；首次升级后请确认 TTD 的 /app/strm 映射到新中间目录，并执行一次 TTD 全量同步/重建。不要删除原 /media/adult。/media/adult 默认沿用旧版最终媒体路径，便于保留已有媒体库；/media/strm 是新建的 TTD 中间库。请勿将填入真实密码的 Compose 文件提交到公开仓库；密码包含美元符号时按 Compose 规则使用双美元符号转义。

---

## 配置教程

完整配置说明请查看：**[docs/CONFIG_GUIDE.md](docs/CONFIG_GUIDE.md)**

主要包含：
- 单用户登录（管理员模式）配置
- 海报模糊选项
- 网盘整理、刮削、Emby 等全部参数说明
- 环境变量与常见问题

---

## Docker 镜像发布与更新

默认镜像：`liheng6668/avmedia-nfo:latest`，GHCR 备用镜像：`ghcr.io/liheng-lk/avmedia-nfo:latest`（直接修改 Compose 中的 image 切换）。

```bash
# 独立版仅更新 AVmedia-nfo
docker compose -f docker-compose.standalone.yml pull avmedia-manager
docker compose -f docker-compose.standalone.yml up -d avmedia-manager

# 完整版仅更新 AVmedia-nfo，不重建 TTD / Emby
docker compose pull avmedia-manager
docker compose up -d avmedia-manager

# 本地开发（需源码）
docker build -t avmedia-nfo:local .
# 将 Compose 中 avmedia-manager 的 image 改为 avmedia-nfo:local
docker compose -f docker-compose.standalone.yml up -d
```

GitHub Actions 在 main 更新后执行测试，通过后构建 linux/amd64 和 linux/arm64 并同时发布 Docker Hub 与 GHCR。推送 v* 标签时发布版本标签。仓库维护者需设置 DOCKERHUB_USERNAME 和具备读写权限的 DOCKERHUB_TOKEN；普通部署用户无需设置这些 Secrets。公开镜像可直接拉取。

## 本地开发与测试

```bash
pip install -e ".[dev]"
pytest -v
```

---

## 注意事项

- 刮削并发度可在 `config.yaml` 的 `scraper.max_workers` 中调整（建议 3-6）。
- 首次运行建议先开启 `organize.dry_run: true` 预览整理计划。
- 无编码视频可通过 Web 控制台「待人工完善」工作台进行识图与转正。
- 登录与模糊详细配置请参见 [docs/CONFIG_GUIDE.md](docs/CONFIG_GUIDE.md)。

## Web 控制台配置

登录后台后进入工作流工作台；设置抽屉集中管理光鸭登录、源/目标目录、TTD、MDCz、共享媒体路径和 Emby。主界面先扫描预览，再启动完整工作流。光鸭登录页显示真实接口返回的昵称或账号 ID；没有返回昵称时不会编造。Compose 中的集成环境变量作为初始配置，第一次通过 Web 保存后以持久化配置为准；Web 管理员登录账号密码仍由 Compose 环境变量优先控制。修改宿主机挂载仍需修改 Compose。连接测试不触发媒体整理或刷新。

## 实时任务进度

工作流主界面统一展示五个处理阶段、分类统计和任务状态；任务中心统一展示阶段时间线、系统事件与错误。任务面板每 2 秒获取当前阶段、已处理数量、正在处理文件、最近 300 条操作结果及失败原因；实时日志显示最近 300 条记录。独立输出不移动 STRM，不覆盖已存在的文件。TTD 只有 API 明确返回成功完成时才能确认同步结束，否则显示已提交或未知状态，全流程暂停后续刮削。进度面板为当前 Web 进程内的手动任务，重启后清空；历史日志仍可从挂载日志目录查看。

### 分阶段工作台

网盘整理、STRM 生成、STRM 刮削、Emby 联动分别有独立导航和对应设置、执行按钮及共享实时任务监控。TTD 整理目录模式仅同步目标库下有番号/无番号目录，失败不会自动回退到全局同步；同步前验证 TTD API 与光鸭登录状态，结束后显示本地 STRM/NFO/海报统计。TTD 配置任务模式只提交请求，不宣称全量重建。Emby 支持独立刷新请求和输出完成后自动联动，API 接受请求不等于媒体库扫描完成。

### 自动任务与共享媒体库

自动任务默认关闭；Web 配置可以启用 TTD 定时同步、仅有番号定期增量刮削，统一任务锁避免与手动任务并发。无番号直链提取为手动操作。旧版 Cron 配置不再自动触发网盘移动；需要重新在 Web 开启自动任务。三个服务应映射同一宿主机目录；Emby 通过 API 验证媒体库路径，不能证明真实宿主机挂载相同。空目录仅清理本次成功处理后重新确认为空的源子目录，保护源根目录与目标目录。

## 媒体工作流 V3（新工作台）

新版 Web 入口采用单工作台结构：**扫描识别 → 网盘整理 → TTD 生成 STRM → 有番号交给 MDCz / 无番号交给 FFmpeg → Emby 刷新**。不再将每个后台服务拆成独立侧栏页面。设置收纳在右侧抽屉，任务进度、阶段时间线和日志集中到任务中心。

### MDCz 接入

- 可选启用 Compose 中的 `mdcz` profile：`docker compose --profile mdcz up -d mdcz`。
- 首次打开 `http://NAS_IP:3838` 完成管理员初始化，在 MDCz 设置中创建媒体库，媒体库 Source Path 设置为 `/media/adult`，Placement 选择 **In place（原位）**，避免 MDCz 将最终媒体库中的 STRM 移出共享目录。
- 在 MDCz Settings → Integrations 创建 Automation API Key。AVmedia 设置中填写 `http://127.0.0.1:3838`、API Key，以及 MDCz 容器内最终媒体根路径 `/media/adult`。
- AVmedia 的 `scraper.strm_library_dir` 与 TTD 的 `container_strm_dir` 必须映射到同一宿主机中间目录（默认 /media/strm ↔ /app/strm）。AVmedia 的 `scraper.final_media_dir`、MDCz 的 `media_root` 与 Emby 的 `media_path` 必须映射到同一宿主机最终目录（默认 /media/adult）。两组目录必须独立。

MDCz API 只处理「有番号」子目录。无番号分支使用 TTD STRM 中的光鸭播放 URL / file ID 获取源视频流，ffprobe 读取时长、分辨率、编码、音频信息，FFmpeg 提取代表帧并生成本地 NFO / poster。不会下载完整视频，也不会向光鸭上传 NFO 或海报。

### 工作流安全

必须先执行扫描预览，确认分类与目标路径后才能启动完整流程。番号无法识别的视频进入「无番号」，不作为无效文件删除；读取失败、移动冲突等进入异常统计。TTD 未确认完成时不启动元数据阶段。MDCz 对已登记文件返回 duplicate 时，只有最终目录中的 NFO 与海报均通过磁盘校验才视为已完成；缺少元数据时阻止 Emby 刷新。Emby 刷新仅在元数据分支结束后触发。


V3 详细工作流说明：[docs/MEDIA_WORKFLOW_V3.md](docs/MEDIA_WORKFLOW_V3.md)。


## 独立的 STRM 中间库与最终媒体库

新工作流将本地目录分为两套，避免 TTD 增量同步与刮削流程互相移动文件：

- AVmedia 的 scraper.strm_library_dir：TTD 写入的 STRM 中间库，例如 /media/strm。
- AVmedia 的 scraper.final_media_dir：刮削后供 Emby 使用的最终媒体库，默认沿用旧版路径 /media/adult。
- TTD 的 container_strm_dir：TTD 容器内的中间库挂载路径，例如 /app/strm。
- MDCz 的 media_root：MDCz 容器内最终媒体库挂载路径，默认 /media/adult。
- Emby 的 media_path：Emby 容器内最终媒体库挂载路径，默认 /media/adult。

Docker Compose 必须将 AVmedia 与 TTD 的中间目录映射到同一个宿主机目录；AVmedia、MDCz、Emby 的最终媒体目录也必须映射到同一个宿主机目录。两组目录必须相互独立。

阶段一默认启用在线元数据验证：只有号码解析成功且数据源返回有效元数据才归入“有番号”；明确未命中则归入“无番号”；数据源网络异常、限流或服务错误时保留原文件并报告错误，不将未知状态误判为无番号。

阶段三仅在 MDCz 与 FFmpeg 的输出文件完整性检查通过后提交 Emby 刷新请求。Emby 接受刷新请求不等于实际扫描已完成，最终入库状态需在 Emby 内确认。
