# AVmedia-nfo

基于 Docker 的自动化成人影视整理与元数据刮削流水线：**光鸭云盘整理 → TgtoDrive (TTD) 生成 STRM → 本地 STRM 刮削 / FFmpeg 截图 → Emby/Jellyfin 媒体库**。

---

## 核心设计约束

1. **网盘纯净整理**：只在光鸭云盘执行小文件过滤、番号标准化重命名与目录分类归档，**绝不在网盘生成或上传任何 NFO 与海报图片**。
2. **仅刮削本地 STRM**：所有元数据刮削、封面裁切与无番号关键帧截图均针对本地 `.strm` 目录执行，**不下载完整原视频、不改动网盘源文件**。
3. **光鸭官方 API 认证**：内置光鸭官方 OAuth 设备码**扫码登录**与**短信验证码登录**（基于官方 `account.guangyapan.com` 接口与 `guangyaclient`），支持 `refresh_token` 自动无感续期。
4. **TgtoDrive (TTD) 联动**：由 TgtoDrive 负责光鸭目录全量与增量 `.strm` 生成（`/playgy/{file_id}` 302 直链播放），支持 OpenAPI 触发与共享卷增量扫描。
5. **Emby NFO 读取器优先兼容**：生成的 `<同名>.nfo`、`poster.jpg`、`fanart.jpg` 完全符合 Emby / Jellyfin NFO 标准。

---

## 最终输出目录结构

```text
/media/adult/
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

按需编辑 `.env` 中的 `MEDIA_ADULT_DIR`（宿主机本地媒体库路径）与 `TTD_WEB_PASSWORD`（TgtoDrive 管理密码）。

### 2. 启动全套容器

```bash
docker compose up -d --build
```

启动后各服务默认端口（`network_mode: host`）：

| 服务 | 默认访问地址 | 用途 |
| --- | --- | --- |
| **AVmedia-nfo 控制台** | `http://<NAS_IP>:8090` | 光鸭扫码/短信登录、参数配置、任务运行、无番号待完善工作台 |
| **TgtoDrive (TTD)** | `http://<NAS_IP>:12366` | 光鸭云盘 STRM 全量/增量生成与 Emby 302 直链反代 |
| **Emby Server** | `http://<NAS_IP>:8096` | 最终海报墙展示与播放 |

---

## 四阶段完整工作流指南

### 阶段一：光鸭云盘登录与盘内整理

1. **登录光鸭云盘**（任选其一）：
   - **Web 界面登录**：打开 `http://<NAS_IP>:8090` → 切换到「**光鸭官方登录**」标签页 → 点击「生成登录二维码」用手机光鸭 App 扫码，或输入手机号进行短信验证码登录。
   - **CLI 命令行登录**：
     ```bash
     # 扫码登录
     docker exec -it avmedia-manager avmedia login --mode qrcode
     # 短信验证码登录
     docker exec -it avmedia-manager avmedia login --mode sms --phone "+86 13800138000"
     ```
2. **配置整理规则**（`config/config.yaml` 或 Web「参数配置」页）：
   - `organize.source_dirs`：待扫描的网盘目录（如 `["/待整理"]` 或目录 `fileId`）。
   - `organize.target_root_dir`：整理归档后的网盘根目录（如 `"/AV整理库"`）。
   - `organize.min_video_size_mb`：小于该体积（默认 `120` MB）的广告/采样小视频自动移入网盘回收站。
   - `organize.coded_dir_template`：默认 `"有番号/{code}"`（也可设为 `"有番号/{maker}/{code}"` 或 `"有番号/{actor}/{code}"`）。
   - `organize.uncoded_dir_template`：默认 `"无番号/未知-{date}-{seq:03d}"`（同时自动在本地 SQLite 清单记录原文件名，供阶段三生成 NFO 标题）。
3. **先演练后执行**：
   ```bash
   # Dry-Run 预览计划，不改动网盘任何文件
   docker exec -it avmedia-manager avmedia organize --dry-run
   # 确认无误后正式执行
   docker exec -it avmedia-manager avmedia organize --execute
   ```

---

### 阶段二：配置 TgtoDrive 生成 STRM（已对齐 TgtoDrive v8.8+ 真实 OpenAPI）

1. **账号状态自动共享**：`docker-compose.yml` 已将 `./tgtodrive/db` 共享给 `avmedia-manager`（`/app/ttd_db`）。你在 `AVmedia-nfo` 完成扫码或短信登录后，光鸭凭据会自动同步写入 `tgtodrive/db/guangya_token.json`（若需刷新内存态可 `docker compose restart tgtodrive`）。
2. **OpenAPI 自动签发与按目录直连同步**：
   - 在 `.env` 配置好 `TTD_WEB_USER` / `TTD_WEB_PASSWORD` 后，`avmedia-manager` 会自动登录并调用 `POST /api/openapi/tokens` 签发 OpenAPI Bearer 令牌（也可手动在 TTD「系统工具 → 实用工具 → OpenAPI」创建填入 `tgtodrive.openapi_token`）。
   - 执行全流程流水线时，`avmedia-manager` 会将阶段一整理产出的 `有番号`、`无番号` 目录 ID 直接提交给 TTD 官方接口 `POST /api/manual-strm-sync/run`（输出至 `/app/strm`，对应宿主机 `/media/adult/有番号` 与 `/media/adult/无番号`），并轮询 `GET /api/manual-strm-groups?provider=guangya` 等待生成完毕后再进入阶段三刮削。
   - 若执行 `avmedia sync-strm --full`，则会调用 `POST /api/strm-sync/run`（`{"source": "光鸭云盘"}`）触发 TTD 全局光鸭 STRM 任务。
3. **跨设备播放地址配置**：如需局域网/外网播放器直接播放 `.strm`（而不走 Emby 反代），可在 `http://<NAS_IP>:12366` 的「光鸭云盘 → STRM 生成」将播放服务地址设为 `http://<NAS_IP>:12366`。

---

### 阶段三：本地 STRM 刮削与元数据生成

运行方式：在 Web 控制台点击「**阶段三：本地 STRM 增量刮削**」，或执行：

```bash
# 增量刮削（默认跳过已有完整 NFO 与 poster.jpg 的条目）
docker exec -it avmedia-manager avmedia scrape
# 强制全量重刮
docker exec -it avmedia-manager avmedia scrape --full
```

- **有番号分支**：
  - 自动从文件名、目录名或阶段一清单识别标准番号（支持 `SSIS-123`、`IPX-123`、`FC2-1234567`、`HEYZO-1234`、`1pondo`、`Caribbeancom`、`Tokyo-Hot`、`259LUXU-1234`、国产传媒番号及 `-CD1`/`-CD2`、`-C` 中字标签）。
  - 按优先级聚合多源元数据（`JavBus`、`JavDB`、`FC2`、`AirAV`、可选 `Metatube`）。
  - 下载高清 `fanart.jpg`，并针对横版 JAV 封面自动右半幅裁切生成标准竖版 `poster.jpg`。
  - 生成标准 `<同名>.nfo`（如 `SSIS-123.nfo`）。
- **无番号分支**：
  - 读取 `.strm` 中的播放地址，通过 `ffmpeg`（前置 `-ss` HTTP Range 跳转，支持 302 重定向及光鸭官方直链自动兜底，不下载整片）自动避开纯黑帧截取关键帧保存为 `poster.jpg`。
  - 生成 `video.nfo`（`<title>` 优先采用阶段一保留的原文件名，`<plot>` 为 `未知`，自动打上 `<tag>待人工完善</tag>`）。
  - 自动进入 Web 控制台「**待人工完善 (无番号)**」工作台：可预览截图并跳转 [whos.tv](https://whos.tv) / [SauceNAO](https://saucenao.com) 反向识图，识别出番号后直接在网页输入番号点击「**转正刮削**」，即可自动迁移至 `有番号/{CODE}/` 并补全完整元数据！

---

### 阶段四：接入 Emby 与安装 StrmAssistant

1. **安装 StrmAssistant（神医助手）插件**：
   ```bash
   ./scripts/install_strm_assistant.sh ./emby/config/plugins
   docker compose restart emby
   ```
2. **添加 Emby 媒体库**：
   - 打开 Emby 后台 `http://<NAS_IP>:8096` → **设置 → 媒体库 → + 新媒体库**。
   - **内容类型**：选择 `电影 (Movies)`（或 `混合内容`）。
   - **文件夹**：添加 `/media/adult/有番号` 与 `/media/adult/无番号`（也可分为「成人-有番号」和「成人-无番号」两个独立媒体库，观感更整洁）。
   - **元数据读取器 (Metadata Readers)**：勾选 **Nfo** 并将其置于首位（**开启 NFO 读取器优先**）。
   - **元数据下载器 (Movie Metadata Downloaders)**：**取消勾选** TMDB / OMDB 等常规电影刮削器，避免 Emby 用无关电影覆盖本地 NFO！
   - **图像获取器**：无需开启联网刮削器，Emby 会直接读取同目录下的本地 `poster.jpg` 与 `fanart.jpg`。
3. **配合 TgtoDrive 302 反代（推荐）**：
   - 在 TgtoDrive「系统工具 → Emby 与飞牛反代」填写上游 `http://127.0.0.1:8096` 与客户端反代监听端口，客户端连接反代端口即可享受网盘 302 极速直链播放。

---

## 本地开发与测试

```bash
pip install -e ".[dev]"
pytest -v
```
