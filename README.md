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

## 快速开始（Docker Compose 一键部署）

### 1. 准备配置与环境变量

```bash
cp .env.example .env
mkdir -p config data logs media/adult tgtodrive/db emby/config
cp config/config.example.yaml config/config.yaml
```

按需编辑 `.env` 中的配置。**必须设置 `AVMEDIA_WEB_PASSWORD` 为独立强密码**（AVmedia-nfo 管理后台密码）；`TTD_WEB_PASSWORD` 是 TgtoDrive 自身的管理密码，两者不要混用。未设置 AVmedia 管理密码时，管理 API 会被锁定。

### 2. 启动全套容器

```bash
docker compose up -d
```

启动后各服务默认端口（`network_mode: host`）：

| 服务 | 默认访问地址 | 用途 |
| --- | --- | --- |
| **AVmedia-nfo 控制台** | `http://<NAS_IP>:8090` | 光鸭扫码/短信登录、参数配置、任务运行、无编码待完善工作台 |
| **TgtoDrive (TTD)** | `http://<NAS_IP>:12366` | 光鸭云盘 STRM 全量/增量生成与 Emby 302 直链反代 |
| **Emby Server** | `http://<NAS_IP>:8096` | 最终海报墙展示与播放 |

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

默认镜像：`ghcr.io/liheng-lk/avmedia-nfo:latest`。

```bash
# 首次部署或更新前拉取已发布镜像
docker compose pull avmedia-manager
docker compose up -d --no-build avmedia-manager

# 本地开发构建
docker compose up -d --build
```

GitHub Actions 会在 `main` 分支更新后运行完整测试；测试通过后构建并发布 `linux/amd64` 与 `linux/arm64` 镜像。推送 `v*` 标签时会同时发布版本标签，镜像还会带有提交 SHA 标签，便于精确回滚。

默认发布到 GHCR。首次发布后，请在 GitHub 仓库的 Packages 中将镜像可见性设为 Public，NAS 才能免登录拉取。若希望同步发布到 Docker Hub，在仓库 Secrets 中添加 `DOCKERHUB_USERNAME` 和 `DOCKERHUB_TOKEN`。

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
