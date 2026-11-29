# AVmedia-nfo

基于 Docker 的自动化媒体整理与元数据刮削流水线：**网盘整理 → TgtoDrive (TTD) 生成 STRM → 本地 STRM 刮削 / FFmpeg 截图 → Emby/Jellyfin 媒体库**。

---

## Overview

AVmedia-nfo 是一套面向个人媒体库的自动化解决方案，专为「网盘存储 + 本地刮削」场景设计。

**核心特点：**
- 网盘纯净整理：只重命名、分类、小文件过滤，**绝不在网盘写入 NFO 或海报**。
- 仅刮削本地 STRM：通过 TgtoDrive 生成轻量 STRM 后，在本地完成元数据刮削与海报生成。
- 有限并发刮削：支持 `max_workers` 配置（默认 4），加速处理。
- 无编码工作台：自动截图 + 待人工完善 + 一键转正。
- 官方光鸭登录：支持扫码与短信验证码，Token 自动续期。
- Emby NFO 优先：生成标准 NFO + poster.jpg + fanart.jpg。
- 单用户登录：管理员模式，支持用户名密码登录。
- 海报模糊：可选高斯模糊，支持生成模糊版或覆盖原图。

**适用场景：** 光鸭云盘存储媒体文件 → 本地 Emby 海报墙。

---

## 核心设计约束

1. **网盘纯净整理**：只在光鸭云盘执行小文件过滤、编号标准化重命名与目录分类归档，**绝不在网盘生成或上传任何 NFO 与海报图片**。
2. **仅刮削本地 STRM**：所有元数据刮削、封面裁切与无编码关键帧截图均针对本地 `.strm` 目录执行，**不下载完整原视频、不改动网盘源文件**。
3. **光鸭官方 API 认证**：内置光鸭官方 OAuth 设备码**扫码登录**与**短信验证码登录**（基于官方 `account.guangyapan.com` 接口与 `guangyaclient`），支持 `refresh_token` 自动无感续期。
4. **TgtoDrive (TTD) 联动**：由 TgtoDrive 负责光鸭目录全量与增量 `.strm` 生成（`/playgy/{file_id}` 302 直链播放），支持 OpenAPI 触发与共享卷增量扫描。
5. **Emby NFO 读取器优先兼容**：生成的 `<同名>.nfo`、`poster.jpg`、`fanart.jpg` 完全符合 Emby / Jellyfin NFO 标准。

---

## 最终输出目录结构

```text
/media/adult/
├── 有编码/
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
└── 无编码/
    ├── 未知-20261128-001/
    │   ├── video.strm
    │   ├── video.nfo
    │   └── poster.jpg
    └── ...
```

---

## 快速开始（Docker Compose）

两种部署均使用 Docker Hub 已发布镜像 `liheng6668/avmedia-nfo:latest`，无需下载源码或本地构建。下载对应 Compose 文件与 [.env.example](.env.example)，保存到同一目录，将 .env.example 复制为 .env 并修改。

| 部署方式 | Compose 文件 | 服务 |
| --- | --- | --- |
| 独立版（已有 TTD / Emby 推荐） | [docker-compose.standalone.yml](docker-compose.standalone.yml) | AVmedia-nfo |
| 完整版（全新部署） | [docker-compose.yml](docker-compose.yml) | AVmedia-nfo + TgtoDrive + Emby |

### 1. 独立版

```bash
cp .env.example .env
mkdir -p config data logs
```

编辑 .env，必须设置首次登录密码 AVMEDIA_WEB_PASSWORD，并按现有环境填写：

- MEDIA_ADULT_DIR：现有 TTD 的 /app/strm 对应宿主机媒体目录，必须是 Emby 正在读取的同一份媒体数据。
- TTD_DB_DIR：现有 TTD 的 /app/db 对应宿主机真实目录，不要指向一个新建的空目录。
- TTD_URL、TTD_WEB_USER、TTD_WEB_PASSWORD：现有 TTD 的服务地址和凭据；也可在 config.yaml 设置 OpenAPI token。
- EMBY_URL、EMBY_API_KEY：现有 Emby 的地址和 API Key（Emby 联动可选，需在配置中启用）。

```bash
docker compose -f docker-compose.standalone.yml config --quiet
docker compose -f docker-compose.standalone.yml pull
docker compose -f docker-compose.standalone.yml up -d
```

此版本不会创建、重启或删除现有 TTD / Emby 容器。使用 host 网络，127.0.0.1 指 NAS 本机；其他主机上的服务填写其可达地址。

### 2. 完整版

```bash
cp .env.example .env
mkdir -p config data logs media/adult tgtodrive/db emby/config
```

编辑 .env，设置独立强密码 AVMEDIA_WEB_PASSWORD 和 TTD_WEB_PASSWORD。TTD_WEB_PASSWORD 不可为空。按需修改数据目录。若已有同名容器或端口冲突，请改用独立版。

```bash
docker compose config --quiet
docker compose pull
docker compose up -d
```

完整部署使用 host 网络，TTD 和 Emby 共用同一个宿主机媒体目录；TTD_PORT / EMBY_PORT 仅指定 AVmedia-nfo 的连接端口，不会修改第三方容器的监听端口。各服务默认访问地址：

| 服务 | 默认访问地址 |
| --- | --- |
| AVmedia-nfo 控制台 | http://NAS_IP:8090 |
| TgtoDrive | http://NAS_IP:12366 |
| Emby | http://NAS_IP:8096 |

两种版本的 AVmedia-nfo 配置、数据、日志均持久化。首次启动可自动生成 config/config.yaml；也可提前复制 config/config.example.yaml 作为模板。首次整理前务必启用 organize.dry_run: true 并核对网盘路径。Emby 媒体库需自行添加 /media/adult，联动需自行设置 API Key、库 ID 并启用。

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

默认镜像：`liheng6668/avmedia-nfo:latest`，GHCR 备用镜像：`ghcr.io/liheng-lk/avmedia-nfo:latest`（可通过 AVMEDIA_IMAGE 切换）。

```bash
# 独立版仅更新 AVmedia-nfo
docker compose -f docker-compose.standalone.yml pull avmedia-manager
docker compose -f docker-compose.standalone.yml up -d avmedia-manager

# 完整版仅更新 AVmedia-nfo，不重建 TTD / Emby
docker compose pull avmedia-manager
docker compose up -d avmedia-manager

# 本地开发（需源码）
docker build -t avmedia-nfo:local .
AVMEDIA_IMAGE=avmedia-nfo:local docker compose -f docker-compose.standalone.yml up -d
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
