# AVmedia-nfo 配置教程

本教程说明如何完整配置 AVmedia-nfo，包含单用户登录与海报模糊选项。

---

## 1. 快速配置步骤

### 1.1 复制配置文件

```bash
cp config/config.example.yaml config/config.yaml
```

Docker 单文件部署直接在 Compose 的 `environment` 中设置 `AVMEDIA_WEB_PASSWORD`，无需额外环境变量文件。请在启动前填写自己的强密码，不要将真实密码提交到公开仓库。

### 1.2 设置单用户登录（管理员模式）

编辑 `config/config.yaml`：

```yaml
schedule:
  web_username: "admin"
  web_password: "your_secure_password"   # 建议设置强密码
  web_port: 8090
```

- 必须设置管理员密码。密码留空时，管理 API 会拒绝访问（HTTP 503），不会以免密方式开放。
- 登录后由 HttpOnly Session Cookie 保护 Web 管理接口；原有 `web_access_token` 仍可用于脚本/API 调用。
- 也可通过环境变量设置：
  - `AVMEDIA_WEB_USER=admin`
  - `AVMEDIA_WEB_PASSWORD=your_password`

### 1.3 启用海报模糊（可选）

```yaml
scraper:
  enable_poster_blur: true
  poster_blur_radius: 15          # 模糊半径，值越大越模糊（建议 10-25）
  blur_overwrite_original: false  # false=生成 poster_blur.jpg，true=覆盖原图
```

---

## 2. 完整配置说明

### 2.1 光鸭云盘（guangya）

| 参数 | 说明 | 示例 |
|------|------|------|
| `phone_number` | 短信登录默认手机号 | `+86 13800138000` |
| `request_interval_sec` | API 请求间隔 | `0.35` |

### 2.2 网盘整理（organize）

| 参数 | 说明 | 建议值 |
|------|------|--------|
| `dry_run` | 演练模式（不实际修改） | 首次运行设 `true` |
| `min_video_size_mb` | 小文件过滤阈值（MB） | `120` |
| `coded_dir_template` | 有编码归档模板 | `有番号/{code}` |
| `uncoded_dir_template` | 旧版兼容字段，固定使用原文件主名归档 | `无番号/{stem}` |

### 2.3 TgtoDrive（tgtodrive）

| 参数 | 说明 |
|------|------|
| `base_url` | TTD 服务地址 |
| `web_username` / `web_password` | TTD 管理账号密码 |
| `openapi_token` | OpenAPI 令牌（可留空自动签发） |

### 2.4 刮削（scraper）

| 参数 | 说明 | 建议 |
|------|------|------|
| `max_workers` | 刮削并发数 | `3-6` |
| `enable_poster_blur` | 是否启用模糊 | 按需 |
| `poster_blur_radius` | 模糊半径 | `15` |
| `blur_overwrite_original` | 是否覆盖原图 | `false` |
| `proxy` | 刮削代理 | `http://127.0.0.1:7890` |

### 2.5 Emby（emby）

| 参数 | 说明 |
|------|------|
| `enabled` | 是否自动通知 Emby 刷新 |
| `server_url` | Emby 地址 |
| `api_key` | Emby API Key |

### 2.6 定时任务（schedule）

| 参数 | 说明 |
|------|------|
| `web_username` | 控制台登录用户名 |
| `web_password` | 控制台登录密码 |
| `enable_scheduler` | 是否开启定时任务 |

---

## 3. 登录与使用

1. 启动服务后访问：`http://<IP>:8090/login`
2. 输入 `web_username` 和 `web_password`
3. 登录成功后进入控制台

---

## 4. 海报模糊说明

- 启用后，刮削生成的 `poster.jpg` 会自动模糊。
- `blur_overwrite_original: false` 时生成 `poster_blur.jpg`，原图保留。
- `blur_overwrite_original: true` 时直接覆盖原 `poster.jpg`。

---

## 5. 环境变量（Docker）

| 变量 | 作用 |
|------|------|
| `AVMEDIA_WEB_USER` | 覆盖登录用户名 |
| `AVMEDIA_WEB_PASSWORD` | 覆盖登录密码 |
| `AVMEDIA_STRM_DIR` | 覆盖本地 STRM 目录 |
| `AVMEDIA_PROXY` | 覆盖刮削代理 |

---

## 6. 常见问题

- **无法登录**：检查 `web_username` / `web_password` 是否正确。
- **模糊未生效**：确认 `enable_poster_blur: true` 且 Pillow 已安装。
- **首次整理**：建议先设 `organize.dry_run: true` 预览。

### 无番号视频命名

无番号视频按原文件主名建立独立目录，不改变原始文件名（包括大小写和视频扩展名）。本地 STRM 与 NFO 使用同一原始主文件名；网盘目录中的不合法字符按原有规则替换。旧版配置中的 `uncoded_filename_template` 和 `uncoded_dir_template` 不再生效，无需修改旧配置即可升级。目录同名冲突时保留原位置并记录错误，不自动改名或覆盖。旧版已归档目录和已改为 `video` 的历史文件不会自动迁移。
