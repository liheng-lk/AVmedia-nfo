# AVmedia-nfo

**面向光鸭网盘与 Emby 的媒体资源自动整理工作流。**

AVmedia-nfo 不再把每个外部服务拆成互不相干的工具菜单，而是围绕一条完整业务链运行：

**光鸭资源扫描 → 番号识别与分类 → 网盘整理 → TTD 生成 STRM → MDCz / FFmpeg 双路线元数据 → 本地媒体库校验 → Emby 刷新。**

## 1. 业务流程

| 阶段 | 输入 | 处理 | 输出 |
|---|---|---|---|
| 01 网盘资源整理 | 光鸭源目录 | 扫描视频、识别有效番号、重命名、分类、归档 | 光鸭「有番号 / 无番号」目录 |
| 02 STRM 生成 | 整理后的网盘目录 | 调用 TgtoDrive（TTD）目录同步 API | 本地 STRM 文件 |
| 03A 有效番号 | 有番号 STRM | 调用 MDCz Automation API | 番号元数据、NFO、海报等 |
| 03B 无有效番号 | 无番号 STRM + 光鸭 file ID | 获取光鸭临时直链，FFprobe 读取媒体参数，FFmpeg 截取关键帧 | 基础 NFO、poster.jpg |
| 04 媒体库交付 | STRM + NFO + 海报 | 校验输出并请求 Emby 刷新 | Emby 媒体库 |

### 番号分类规则

- 文件名能被 AVmedia 的番号解析规则识别，归入「有番号」。
- 未能识别有效番号，归入「无番号」。这代表没有可用番号，不代表视频文件损坏或资源无效。
- **番号识别成功不等于 MDCz 刮削成功**。识别状态、元数据处理状态和最终资产完整度分别记录。
- 网盘原文件不上传 NFO、海报或 Fanart；所有媒体元数据只写入本地共享媒体目录。

### 有效番号：交给 MDCz

AVmedia 只负责将「有番号」目录提交给 MDCz，不再重复实现一套与 MDCz 并行的番号刮削引擎。

MDCz 连接使用：
- POST /api/automation/scrape/start
- GET /api/automation/library/recent

通过 API Key 认证，并可指定 MDCz 媒体库 ID。为保留 TTD 已生成的 STRM，MDCz 媒体库建议设置为 **就地处理（inPlace）**，让 NFO 与海报写入 STRM 所在目录，不要将资源移动到另一个输出目录。MDCz 媒体库源目录必须能访问同一份共享文件。

### 无有效番号：FFmpeg / FFprobe

1. 从 STRM 地址中提取光鸭 file_id。
2. 使用光鸭官方 API 获取临时签名直链。
3. FFprobe 读取视频时长、分辨率、编码、码率、帧率、音频与字幕流信息。
4. FFmpeg 从视频中选择有效关键帧，生成 poster.jpg。
5. 生成基础 Emby NFO，写入文件名、时长及可读取的媒体技术信息，并标记为「待人工完善」。

不下载完整视频，不修改网盘源文件。直链无法获取时会记录失败原因，不伪造截图或元数据。

完整状态机、安全边界与错误恢复规则见 [WORKFLOW_ARCHITECTURE.md](docs/WORKFLOW_ARCHITECTURE.md)。

## 2. Web 控制台

控制台按业务而非服务拆分为四个入口：

- **处理工作台**：从网盘整理开始，按顺序执行 STRM、元数据和 Emby 交付；每一步有独立执行按钮，也支持完整流程。
- **资源清单**：集中查看全部资源、有效番号、无有效番号及元数据不完整项目。
- **任务中心**：统一查看任务历史、阶段事件、逐项结果和系统日志。
- **系统设置**：集中管理光鸭登录、TTD、MDCz、Emby 和共享目录映射。

任务状态、任务摘要和结构化事件持久化在 SQLite state.db，不会只依赖浏览器当前页面的临时状态。

## 3. 共享目录映射

三个以上容器应指向同一个宿主机媒体目录。容器内路径允许不同，但必须分别配置正确。

| 服务 | 容器内路径 | 用途 |
|---|---|---|
| AVmedia-nfo | /media/adult | 扫描 STRM、写入无番号 NFO/海报 |
| TgtoDrive | /app/strm | 生成 STRM |
| MDCz | /media/adult | 读取有番号 STRM 并就地写入 NFO/海报 |
| Emby | /media/adult | 扫描与播放 |

示例宿主机目录可以是 /volume1/media/adult；四个容器都应挂载该目录，而不是各自创建独立空目录。若 MDCz 使用不同容器路径，请在 Web「系统设置」填写 MDCz 看到的根路径，并在 MDCz 自身配置好相应的路径映射。

**只凭 Emby API 返回的库路径无法证明 Docker 实际挂载相同**，最终仍需核对 Compose 的 volumes。

## 4. 配置 MDCz

1. 在 MDCz 中创建或选择媒体库。
2. 媒体库源目录应包含 AVmedia/TTD 生成的「有番号」STRM。
3. 将媒体库整理模式设为 inPlace（就地处理），避免 MDCz 将现有 STRM 移走或复制到另一套目录。
4. 在 MDCz 设置中创建 API Key。
5. 在 AVmedia「系统设置」填写 MDCz 地址、API Key、媒体库 ID（可选）和 MDCz 容器内媒体根路径。
6. 点击「测试 MDCz API」，通过后回到处理工作台执行元数据处理。

MDCz 官方项目及 API 说明：
- https://github.com/ShotHeadman/mdcz
- https://github.com/ShotHeadman/mdcz/blob/main/apps/server/README.md

## 5. Docker 部署

镜像：liheng6668/avmedia-nfo:latest

### 独立版（已有 TTD / MDCz / Emby）

修改 docker-compose.standalone.yml：
- AVMEDIA_WEB_PASSWORD：必须设置控制台管理员密码。
- AVMEDIA_TTD_URL、AVMEDIA_TTD_USER、AVMEDIA_TTD_PASSWORD：已有 TTD 服务地址与凭据。
- AVMEDIA_MDCZ_URL、AVMEDIA_MDCZ_API_KEY：已有 MDCz 服务地址与 API Key。
- AVMEDIA_MDCZ_MEDIA_ROOT：MDCz 容器看到的共享媒体根路径。
- AVMEDIA_EMBY_URL、AVMEDIA_EMBY_API_KEY：Emby 服务地址和 API Key。
- volumes：将 AVmedia 的 /media/adult 映射到已有 TTD、MDCz、Emby 使用的同一宿主机目录。

启动：

~~~bash
docker compose -f docker-compose.standalone.yml config --quiet
docker compose -f docker-compose.standalone.yml pull
docker compose -f docker-compose.standalone.yml up -d
~~~

独立版不会创建或重启 TTD、MDCz、Emby。

### 完整版（AVmedia + TTD + Emby）

修改 docker-compose.yml，设置控制台密码、TTD 密码和宿主机媒体目录。MDCz 仍作为独立服务接入，不会被本 Compose 自动创建。

~~~bash
docker compose config --quiet
docker compose pull
docker compose up -d
~~~

访问：http://NAS_IP:8090

首次运行先登录光鸭，在处理工作台设置源目录与整理目标，执行「扫描识别 / 预览」，确认分类无误后再执行实际整理。

## 6. 自动任务

自动任务默认关闭：
- TTD 增量同步 STRM：可设置分钟间隔。
- 增量元数据处理：有番号走 MDCz，无番号走 FFmpeg/FFprobe。

定时任务和手动任务共用全局任务锁，避免并发移动文件或重复写入。自动处理只作用于本地 STRM，不会自动清理光鸭源根目录。网盘整理仍建议手动预览后执行。

## 7. 开发与测试

~~~bash
pip install -e ".[dev]"
pytest -q
~~~

仓库工作流会检查 Python 测试、Compose 语法和 Web JavaScript，并运行真实 Chromium 页面测试、上传界面截图供审核。

## 8. 安全与数据

- 管理员密码、光鸭 Token、TTD Token、MDCz API Key、Emby API Key 不要提交到公开仓库。
- config/config.yaml、data/、logs/ 应持久化挂载。
- 网盘整理涉及移动或重命名，首次必须先预览。
- TTD 请求已接受不代表 STRM 已生成完成；只有收到明确完成状态才允许后续自动阶段继续。
- MDCz 任务完成后还要核对 NFO 与海报是否落盘。
