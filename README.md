# Emby 字幕补全工具（Docker）

自动获取 Emby 媒体库（或直接扫描媒体目录），找出**缺失中文字幕**的电影 / 剧集，从**迅雷字幕**和**伪射手（Assrt）**搜索并下载字幕，写入视频 / `.strm` 文件同目录并通知 Emby 刷新。

- 原生支持 **`.strm`** 文件：字幕直接以同名外挂字幕（如 `Movie.zh-CN.srt`）写在 `.strm` 旁边，Emby 即可识别
- 零第三方 Python 依赖（只用标准库），镜像基于 `python:3.12-slim-bookworm`
- 单容器：常驻定时同步 / 一次性运行 / 只检查不下载（DRY-RUN）/ 配置自检

---

## 功能特性

| 功能 | 说明 |
| --- | --- |
| Emby 媒体库 | 通过 Emby API 获取媒体库、电影、剧集、已有字幕流（`MediaStreams`）、年份、时长（`RunTimeTicks`） |
| 本地 / `.strm` 扫描 | 递归扫描视频与 `.strm` 文件；不配置 Emby 也能用（根据文件名解析片名/年份/季集） |
| 缺字幕判定 | 综合 Emby 字幕流（内嵌 + 外挂）和同目录同名外挂字幕文件，按 `SUBTITLE_LANGS` 优先级判断缺失 |
| 迅雷字幕 | 免账号；按文件名 / 片名 + SxxExx 检索，适合 `.strm`；语言、年份、集数、时长过滤 |
| 伪射手（Assrt） | 配置 Token 后启用；支持单文件直链与整包（ZIP / RAR / 7z）下载，按目标语言 + 集数自动挑选包内字幕 |
| 多源回退 | 按 `SUBTITLE_PROVIDERS` 顺序尝试；前一个源无结果、下载失败或配额受限时自动尝试下一个 |
| 编码转换 | 下载的字幕统一转成 UTF-8（自动识别 GBK / Big5 / UTF-16 等），校验内容合法性后再落盘 |
| 状态与重试 | SQLite 记录下载与尝试历史；“无结果”和“失败”分别按不同间隔重试，避免反复请求 |
| Emby 刷新 | 有新字幕写入后调用 `POST /Library/Refresh`，让 Emby 发现新外挂字幕 |
| 安全写入 | 先写临时文件再原子替换；已存在同目标字幕不覆盖 |
| 运维友好 | `--check` 自检、`--dry-run` 预览、`--once` 单轮、`--verbose` 调试日志、常驻定时循环 |

---

## 工作流程

```
              ┌──────────────────────────────────────────────┐
              │ 配置（.env）：Emby / 媒体目录 / 目标语言 / 源 │
              └──────────────────────┬───────────────────────┘
                                     ▼
        ┌──────────────────────────────────────────────────────┐
        │ 1. 发现媒体                                          │
        │    · 扫描 MEDIA_PATHS 下的视频 + .strm               │
        │    · Emby API 获取电影/剧集元数据与已有字幕流         │
        │    · EMBY_PATH_MAPPING 映射路径，按路径合并两者       │
        └──────────────────────┬───────────────────────────────┘
                               ▼
        ┌──────────────────────────────────────────────────────┐
        │ 2. 判断缺失                                           │
        │    已有语言 = Emby 字幕流语言 ∪ 同目录外挂字幕语言     │
        │    对 SUBTITLE_LANGS 中每个目标语言检查是否已有        │
        └──────────────────────┬───────────────────────────────┘
                               ▼  缺失（受 MAX_SUBS_PER_ITEM / 重试窗口限制）
        ┌──────────────────────────────────────────────────────┐
        │ 3. 按 SUBTITLE_PROVIDERS 顺序搜索                     │
        │    ① xunlei：按文件名/片名检索 → 过滤 → 下载 CDN 字幕  │
        │    ② assrt ：Bearer Token 搜索 → detail → 直链/整包    │
        │    失败/无结果/配额受限 → 尝试下一个源                 │
        └──────────────────────┬───────────────────────────────┘
                               ▼
        ┌──────────────────────────────────────────────────────┐
        │ 4. 保存与收尾                                         │
        │    解码转 UTF-8 → 校验 srt/ass/... → 原子写入          │
        │    `<视频或 .strm 同名>.<语言标签>.<扩展名>`           │
        │    记录 SQLite → 全部结束后通知 Emby 刷新媒体库        │
        └──────────────────────────────────────────────────────┘
```

---

## 快速开始

### 1. 准备

- 安装 Docker 与 Docker Compose v2
- **媒体目录**：宿主机上存放视频 / `.strm` 的目录（程序需要**读写**权限，用于写字幕文件）
- 可选 **Emby**：后台 → 高级 → 安全 → **API Key**（管理员）
- 可选 **伪射手 Token**：在 [assrt.net](https://assrt.net) 注册并登录 → 用户面板（`https://assrt.net/usercp.php`）→ 查看 **API Token**（32 位）。不配置也能只用迅雷字幕

### 2. 配置

```bash
cp .env.example .env
vim .env
```

最小可用配置（只用迅雷 + 本地扫描）：

```dotenv
MEDIA_ROOT=/你的/媒体目录          # 宿主机目录，compose 会挂到容器内 /mnt/media
MEDIA_PATHS=/mnt/media             # 容器内扫描路径
SUBTITLE_LANGS=zh-cn,zh-tw
SUBTITLE_PROVIDERS=xunlei,assrt
ASSRT_TOKEN=                       # 可留空；填写后伪射手作为第二字幕源
```

接入 Emby（可以映射 Emby 路径并在 `.strm` 旁写字幕）：

```dotenv
EMBY_URL=http://192.168.1.10:8096  # 或同网络容器名 / host.docker.internal
EMBY_API_KEY=你的EmbyApiKey
EMBY_PATH_MAPPING=/volume1/media=/mnt/media   # 仅当 Emby 中路径与容器内路径不一致时需要
```

> **重要**：程序会把字幕写到**容器内看到的媒体文件旁边**。如果 Emby 运行在另一个容器 / 另一台机器上，该目录必须是 Emby 也能看到的共享存储（同一宿主机挂载、NFS、SMB 等），否则 Emby 看不到新字幕文件。

### 3. 启动

```bash
docker compose up -d --build
docker compose logs -f
```

默认是**常驻模式**：启动后立即同步一轮，然后每 `SCAN_INTERVAL_MINUTES`（默认 720 分钟，即 12 小时）再同步一轮。

### 4. 推荐的首次验证步骤

```bash
# ① 配置自检：检查 Emby 连接、媒体库、路径映射、字幕源、数据库
docker compose run --rm emby-subtitle python -m app --check

# ② 只检查不下载：列出哪些媒体缺字幕、能否搜到候选（不写任何文件/状态）
docker compose run --rm emby-subtitle python -m app --once --dry-run

# ③ 实际执行一轮（不等待定时）
docker compose run --rm emby-subtitle python -m app --once

# ④ 需要排错时输出 DEBUG 日志
docker compose run --rm emby-subtitle python -m app --once --verbose
```

> 如果服务已在运行，也可以用 `docker exec emby-subtitle python -m app --once --dry-run` 等方式执行。

### 不使用 docker-compose

```bash
docker build -t emby-subtitle:latest .
docker run -d --name emby-subtitle --restart unless-stopped \
  --env-file .env -e DB_PATH=/data/state.db \
  -v emby-subtitle-data:/data \
  -v /你的/媒体目录:/mnt/media \
  emby-subtitle:latest
```

---

## 配置说明（.env）

### Emby 与媒体发现

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `EMBY_URL` | 空 | Emby 地址，如 `http://192.168.1.10:8096`（容器内可用 `http://host.docker.internal:8096`） |
| `EMBY_API_KEY` | 空 | Emby API Key（管理员后台 → 高级 → 安全） |
| `EMBY_LIBRARIES` | 空 | 只处理指定媒体库，填名称或 ID，分号/换行分隔；留空处理全部影视库 |
| `EMBY_PATH_MAPPING` | 空 | Emby 路径 → 容器内路径映射，分号分隔，最长前缀优先。例：`/volume1/media=/mnt/media`；也兼容 Windows 反斜杠路径：`D:\Media=/mnt/media` |
| `EMBY_REFRESH` | `true` | 有新字幕写入后调用 `POST /Library/Refresh` |
| `EMBY_REFRESH_BATCH` | `100` | 每新增多少条字幕就调用一次 Emby 刷新（`0` = 仅在每轮同步结束时刷新一次）；大库首次补字幕时便于媒体库逐步看到新字幕 |
| `MEDIA_PATHS` | 空 | 容器内媒体目录（分号/换行分隔）。设置后会直接扫描视频与 `.strm`；留空则只用 Emby 返回的路径 |
| `SKIP_SAMPLE_FILES` | `true` | 跳过文件名含 `sample` / `trailer` / `preview` 的文件，以及 `Extras`、`Featurettes`、`Trailers`、`Samples`、`花絮` 等目录 |

**Emby 与本地扫描的关系**

- 设置了 `MEDIA_PATHS`：以本地扫描为准，逐个文件按路径合并 Emby 元数据（片名、年份、时长、已有字幕流）；Emby 中路径映射后存在、但不在扫描范围内的文件也会被补充处理。
- 未设置 `MEDIA_PATHS`、只设置 Emby：处理 Emby 返回且容器内存在对应文件的条目；映射后不存在的文件会计入“本地缺失”并给出提示。
- 两者都未设置：配置错误（退出码 2）。
- 兼容性提示：部分兼容服务器（例如 **LiMe**）的 Emby API 不返回本地文件路径（`Path` 为空，`MediaSources` 只有 http 流地址）。程序检测到后会跳过 Emby 元数据、自动改用 `MEDIA_PATHS` 本地扫描（根据文件夹/文件名解析片名、年份、季集），并保留下载后的 `Library/Refresh` 刷新调用。这类服务器请务必配置 `MEDIA_PATHS`，且字幕依据同目录外挂文件判断（无法读取内置字幕流）。

### 字幕规则

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SUBTITLE_LANGS` | `zh-cn,zh-tw` | 目标语言，按优先级排序。支持 `zh-cn`、`zh-tw`、`zh-ca`、`ze`、`en`、`ja`、`ko`、`pt-br` 等；别名如 `chs`/`zh-Hans` → `zh-cn`，`cht`/`zh-Hant`/`zh-HK` → `zh-tw` |
| `SUBTITLE_PROVIDERS` | `xunlei,assrt` | 字幕源及顺序，可选 `xunlei`、`assrt`。`assrt` 在未设置 `ASSRT_TOKEN` 时自动跳过并告警 |
| `MAX_SUBS_PER_ITEM` | `1` | 每个媒体每轮最多补几条字幕（1~10）。`1` = 只补优先级最高的缺失语言；设为 `2` 可在 `zh-cn`、`zh-tw` 都缺失时各下载一条 |
| `IGNORE_UNLABELED_SUBTITLES` | `false` | `false`：没有语言标记的字幕（如 `Movie.srt`）也算“已有字幕”；`true`：忽略这类字幕，只认带语言标记的（如 `Movie.zh-CN.srt`）或 Emby 已识别的字幕流 |
| `RETRY_NO_RESULT_HOURS` | `24` | 某个媒体 + 语言搜索无结果后，多少小时内不再重复搜索 |
| `RETRY_FAILED_MINUTES` | `30` | 某个媒体 + 语言搜索/下载出错后，多少分钟内不再重试 |
| `SUBTITLE_DURATION_TOLERANCE` | `0.15` | 当 Emby 提供了时长时，按相对误差过滤候选（默认 ±15%，且至少 ±90 秒），用于过滤花絮/预告/错配版本；`0` 关闭（范围 0~0.5） |

**语言标签与落盘文件名**

| 目标语言 | 文件名语言后缀 | 示例（媒体为 `Movie (2020).mkv` 或 `.strm`） |
| --- | --- | --- |
| `zh-cn` | `.zh-CN` | `Movie (2020).zh-CN.srt` |
| `zh-tw` | `.zh-TW` | `Movie (2020).zh-TW.srt` |
| `zh-ca` | `.zh-HK` | `Movie (2020).zh-HK.srt` |
| `ze` | `.zh` | `Movie (2020).zh.srt` |
| `en` / `ja` / `ko` | `.en` / `.ja` / `.ko` | `Movie (2020).en.srt` |
| `pt-br` 等带地区代码 | `.pt-BR` | `Movie (2020).pt-BR.srt` |

字幕扩展名保持下载到的实际格式：`srt`、`ass`、`ssa`、`vtt`、`sub`。Emby 官方文档中的外挂字幕命名规则（`zh-CN` / `zh-TW` / `zh-HK` 等）与此一致。

**“已有字幕”如何判定**

1. **Emby `MediaStreams`** 中所有 `Type=Subtitle` 的流（内嵌 + 外挂）语言，归一化为 `zh-cn` / `zh-tw` / `en` 等；
2. **媒体同目录下同名前缀的字幕文件**（`.srt .ass .ssa .vtt .sub`）：
   - `Movie.zh-CN.srt`、`Movie.zh-Hans.ass`、`Movie.chs.srt`、`Movie.cht.vtt`、`Movie.en.forced.srt`、`Movie.zh-CN.2.srt` 等带语言标记的会被识别；
   - `Movie.srt` / `Movie.forced.srt` 等无语言标记的被视为“语言未知的字幕”；
3. 满足规则：语言未知的中文字幕（`zh`）算满足任一中文目标；`zh-cn` 不满足 `zh-tw`，反之亦然；`zh-HK` 归一为繁体中文。

**重试与状态（SQLite）**

- 数据库默认在 Docker 数据卷 `/data/state.db`（本地运行默认 `data/state.db`，可用 `DB_PATH` 修改）；两张表：`attempts`（每个媒体 + 语言的状态：`downloaded` / `no_result` / `failed`）与 `downloads`（下载历史：字幕源、来源 ID、文件名、大小、时间）。
- 已下载的字幕文件如果被手动删除，下一轮会重新补抓。
- 给某个源临时加了配额/频率限制或 Token 失效时，该源本轮停用，但**不会**把条目记为“无结果”，稍后的轮次仍可补抓；只有所有启用的源都正常返回空结果才记录 `no_result`。
- 想整体重新检查，删除数据库文件即可（`docker compose down && docker volume rm <项目名>_emby-subtitle-data`，或直接删除 `DB_PATH`）。

### 字幕源

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ASSRT_TOKEN` | 空 | 伪射手 API Token（assrt.net 用户面板获取）；不填则不启用伪射手 |
| `ASSRT_API_BASE` | `https://api.assrt.net/v1` | 伪射手 API 地址；只写域名时自动补 `/v1`。备用：`http://api.makedie.me/v1`（明文 HTTP，谨慎使用） |
| `ASSRT_REQUESTS_PER_MINUTE` | `18` | 自限速（官方配额为每 Token+IP 每分钟 20 次）；收到配额超限（30900 / 429）会停用伪射手本轮剩余请求 |
| `XUNLEI_API_URL` | `https://api-shoulei-ssl.xunlei.com/oracle/subtitle` | 迅雷字幕接口（一般无需修改） |

#### 迅雷字幕（无需账号）

- 接口：`GET {XUNLEI_API_URL}?gcid=&cid=&name=<文件名或片名>`；按名称检索，**.strm 文件无需读取视频内容**即可搜索。
- 查询顺序：有意义的完整文件名（如 `Inception (2010).strm`、`Show.S01E02.1080p.mkv`）→ 片名 + 年份 / 片名 + `SxxEyy`（以及 Emby 提供的原始片名）。
- 候选过滤：
  - 仅接受 `srt / ass / ssa / vtt / sub`；跳过 `smi`、未知语言或非目标语言；
  - 解析 `languages`（如 `简体&英语`、`繁体`）与 `simple_name` 前缀；
  - 标题校验：候选的 `simple_name`（去掉语言标签）与 `name` 需与目标片名/剧名有足够词元重合（≥60%），防止迅雷无结果时返回其它剧集的同集数字幕或无关影片；
  - 电影：`simple_name` 明确标注年份且与目标相差超过 1 年则剔除；
  - 剧集：必须能从候选名称确认季/集一致（`S01E02`、`第2集`、`EP02` 等），避免宽泛查询串集；
  - 时长：Emby 提供 `RunTimeTicks` 时，过滤超出 `SUBTITLE_DURATION_TOLERANCE` 的候选（几乎能过滤掉花絮、预告和错配版本）。
- 排序：原始相关度顺序 + 字幕格式（`srt` 优先）、中文目标下的双语字幕（如“简英”）加分、时长接近度加分。
- 下载后自动把 GBK / Big5 等编码转换为 UTF-8。

#### 伪射手 Assrt（需要 Token）

- 请求头使用 `Authorization: Bearer <ASSRT_TOKEN>`，Token 不出现在 URL 中；API 请求内置每分钟限速。
- 查询顺序：片名 + 年份 → 片名（以及 Emby 的原始片名）→ 剧集 `片名 SxxEyy` → 文件名（`is_file=1`）。每次最多 4 个查询（第一个有匹配候选即停止）。
- 兼容旧版字段（`id`/`native_name`/`lang.langlist`/`lang.desc`）与新版字段（`fileid`/`sub_name`/`m_langn`/`m_lang`）。
- 候选过滤：年份 / 片名相似度（电影）、季/集匹配或整季包（剧集）、语言（`langchs` / `langcht` / `langeng` / `langdou` + 描述）；跳过 `VobSub`、`PGS` 等不支持的图形字幕。
- 下载：
  1. `GET /sub/detail?id=...` 获取临时下载地址；
  2. 若 `filelist` 存在：下载匹配目标语言（及集数）的单个文件；直链失败（例如 493）则回退整包；
  3. 整包下载后解压（ZIP 用标准库；RAR / 7z 调用镜像内的 `7z` 或 `bsdtar`），在包内按**目标语言 + 集数**选出最佳字幕：
     - 文件名语言标记如 `.chs` / `.cht` / `.简体&英文` / `.简英.ass` 等；
     - 中文目标下双语文件优先于单语；同语言下 `srt` 优先于 `ass`；
     - 整季包（如 `S01 Complete`、`第一季 全集`）必须能在包内找到目标集数对应的文件，否则视为失败并尝试下一个候选；
     - 忽略字体、图片、说明等非字幕文件，防压缩炸弹/路径穿越（大小、成员数上限）。
- 配额超限（状态码 `30900` 或 HTTP 429）或 Token 无效（`20001`/1、401/403）时停用伪射手本轮剩余请求，其它字幕源不受影响。

**多字幕源如何配合**

- 按 `SUBTITLE_PROVIDERS` 顺序逐个字幕源处理：**先让第一个源依次尝试该媒体所有缺失的目标语言**（每种语言最多 3 个候选），都不行再换下一个源兜底。这样主源（迅雷）能补到繁体/简体时，不会提前消耗备用源（伪射手）的限速配额。
- 某个源无结果/出错/候选全部下载失败 → 换下一个源；只有所有启用的源都正常尝试完仍无结果才写入 `no_result`；有源因配额/认证被停用时不写状态，下一轮/很快重试。
- 达到 `MAX_SUBS_PER_ITEM` 上限后，其余缺失语言本轮不再处理也不写状态，下一轮会重新评估（已有字幕的会自动跳过）。

### 运行与日志

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `RUN_ONCE` | `false` | `true`=运行一轮后退出；`false`=常驻循环 |
| `SCAN_INTERVAL_MINUTES` | `720` | 常驻模式下两轮之间的间隔（分钟）；每轮结束到下一轮开始计时 |
| `DRY_RUN` | `false` | 只扫描、判断缺失并搜索候选，不下载、不写字幕、不写数据库；可配合 `--once --dry-run` 使用 |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| `DB_PATH` | Docker 内 `/data/state.db` | 状态数据库路径 |
| `TZ` | `Asia/Shanghai` | 日志时区（docker-compose 与镜像默认） |
| `MEDIA_ROOT` | `/mnt/media` | 仅 docker-compose：宿主机媒体目录，挂载到容器 `/mnt/media` |

命令行参数（覆盖对应环境变量）：

| 参数 | 说明 |
| --- | --- |
| `--once` | 运行一轮后退出 |
| `--dry-run` | 只检查不下载（可与 `--once` 连用） |
| `--check` | 配置/数据库/Emby/各字幕源自检后退出；全部通过返回 0，有失败返回 1，配置错误返回 2 |
| `--verbose` | DEBUG 日志 |
| `--version` | 版本号 |

退出码（`--once` / `--check`）：`0` 成功；`1` 连接 Emby 失败/同步异常/自检失败；`2` 配置错误；`130` 被 Ctrl+C 中断。常驻模式遇到单轮异常会记录错误并在下个周期重试；配置错误直接退出。

---

## `.strm` 支持说明

- 扫描与 Emby 获取都将 `.strm` 视为媒体文件，字幕命名基于 `.strm` 文件名：
  - `电影/流浪地球 (2019)/流浪地球 (2019).strm` → `流浪地球 (2019).zh-CN.srt`
  - `剧集/庆余年/Season 1/庆余年.S01E01.2160p.strm` → `庆余年.S01E01.2160p.zh-CN.srt`
- 程序**不会**读取或下载 `.strm` 指向的远程视频，仅使用：
  - Emby 返回的元数据（`Path`、片名、年份、时长、已有字幕流等）；
  - `.strm` 文件名 / 目录名（季集、年份、标题）；
  - 迅雷按文件名/片名检索，因此不依赖本地视频文件。
- 请确保存放 `.strm` 的目录（以及云盘挂载 / 软链接实际指向的目录）以**可写**方式挂载到容器；程序写入后需对 Emby 可见。
- Emby 发现新字幕：程序在写入后会调用 `POST /Library/Refresh`（`EMBY_REFRESH=true`）；如果 Emby 媒体库已开启实时监控，也可自行发现。若仍未显示，可在 Emby 中刷新该媒体元数据。
- 纯本地模式（未配置 Emby）下，远端 `.strm` 视频里内嵌的字幕无法感知，只依据同目录外挂字幕判断；配置 Emby 后可读取 `MediaStreams`（若 Emby 已探测到）。

---

## 常见问题

**Q：`--check` 或运行时报 Emby 401 / 404？**
A：401 = `EMBY_API_KEY` 无效，确认是管理员 API Key；404 = `EMBY_URL` 不对，填 `http://IP:8096` 即可（程序自动补 `/emby` 前缀）。路径映射问题会在 `--check` 中提示“N 个路径在本机存在”。

**Q：Emby 有纪录片/动画在别的目录，没有处理？**
A：`MEDIA_PATHS` 设置后只扫描这些目录；把其它目录加进 `MEDIA_PATHS`（分号/换行分隔），或者留空 `MEDIA_PATHS` 完全按 Emby 路径处理（需挂载路径并配合 `EMBY_PATH_MAPPING`）。

**Q：已有 `.srt` 但程序又下载了一份？**
A：默认无语言标记的 `Movie.srt` 算已有字幕，不应重复下载；如你开启了 `IGNORE_UNLABELED_SUBTITLES=true` 则只认带语言标记的字幕。检查是否目标语言不同（已有 `zh-CN` 仍会补缺失的 `zh-TW`，如 `MAX_SUBS_PER_ITEM>1` 或已有 zh-cn 时）。

**Q：为什么某个媒体这轮没搜？**
A：看 DEBUG 日志。常见原因：处于重试等待期（`RETRY_NO_RESULT_HOURS` / `RETRY_FAILED_MINUTES`）；已有目标语言字幕/无标记字幕；`MAX_SUBS_PER_ITEM` 限制；所有字幕源本轮被停用（配额/认证）。

**Q：迅雷搜到的是花絮/错配版本？**
A：迅雷结果依赖名称匹配和过滤规则。配置 Emby 后可用 `RunTimeTicks` 时长过滤；可调小 `SUBTITLE_DURATION_TOLERANCE`。仍然匹配错误时，可把 `SUBTITLE_PROVIDERS` 顺序改为 `assrt,xunlei` 或仅用 `assrt`，并提交具体片名以便改进过滤。

**Q：伪射手报 `invalid token`（20001）？**
A：检查 `ASSRT_TOKEN` 是否为用户面板中的 32 位 Token；重新生成后更新 `.env` 并重启容器。

**Q：伪射手超时/连接被重置？**
A：`api.assrt.net` 在部分网络下不稳定，可尝试 `.env` 中 `ASSRT_API_BASE=http://api.makedie.me/v1`（HTTP 明文会暴露 Token，请自行评估网络环境）或稍后重试；即使伪射手不可用，迅雷字幕仍会继续工作。

**Q：容器写字幕报 `Permission denied`？**
A：容器以 uid/gid `1000` 的 `app` 用户运行；请确保宿主机媒体目录对 uid 1000 可写（`chown -R 1000:1000 /你的/媒体目录` 或 `chmod`），或在 compose 中使用 `user: "你的uid:你的gid"`。

**Q：怎么升级 / 替换 / 重跑？**
A：`git pull && docker compose up -d --build`。重置历史：停止服务后删除数据卷；只重跑单轮：`docker compose run --rm emby-subtitle python -m app --once`。

**Q：迅雷接口未来失效怎么办？**
A：迅雷接口是公开但非正式文档化接口；可先检查 `XUNLEI_API_URL` 并关注日志，必要时修改 `app/providers/xunlei.py` 或新增字幕源（实现 `app/providers/base.py` 的 `SubtitleProvider` 并在 `app/providers/__init__.py` 注册即可）。

---

## 项目结构

```
app/
  __main__.py            python -m app 入口
  main.py                CLI、自检、常驻循环、run_sync
  config.py              环境变量解析与校验
  models.py              数据模型与异常
  naming.py              文件名解析、语言归一化、字幕命名、外挂字幕识别
  scanner.py             媒体目录扫描与 Emby 路径映射
  emby.py                Emby API 客户端（媒体库、Items、字幕流、刷新）
  http.py                标准库 HTTP 客户端（重试/超时/gzip）
  engine.py              同步主流程（发现→缺失→搜索→保存→状态→刷新）
  state.py               SQLite 状态与历史
  subtitles.py           字幕解包、编码转换、合法性校验
  archives.py            ZIP / RAR / 7z 解压
  providers/
    base.py              字幕源接口
    xunlei.py            迅雷字幕
    assrt.py             伪射手（Assrt）
tests/                   单元测试与本地假服务集成测试（不访问外网）
Dockerfile / docker-compose.yml / .env.example
```

## 本地开发与测试

要求 Python 3.10+（镜像为 3.12）。

```bash
# 运行全部单元/集成测试（约 120+ 用例，全部使用本地假 HTTP 服务，不访问外网）
python3 -m unittest discover -s tests -t . -v

# 可选：真实接口在线测试（会访问迅雷/伪射手）
RUN_LIVE_TESTS=1 python3 -m unittest tests.test_live -v

# 本地直接运行
MEDIA_PATHS=/tmp/media SUBTITLE_PROVIDERS=xunlei RUN_ONCE=true DB_PATH=/tmp/emby-sub.db \
  python3 -m app --once --dry-run
```

## 说明与注意事项

- 本项目仅做个人媒体库的字幕整理与补全，请遵守字幕源的服务条款及所在地法律法规，不要高频抓取或用于商业用途。
- 迅雷字幕接口无需登录，但接口与返回字段可能随时调整；伪射手配额以官方说明为准（默认每分钟 20 次）。程序已内置限速、重试与缓存策略。
- `.env` 含 Emby API Key 与伪射手 Token，请勿提交到公开仓库；建议文件权限 `chmod 600 .env`。
- 程序写入的字幕为 UTF-8 编码；如 Emby 或播放器无法显示中文，请确认播放器/字体设置，字幕文件本身已统一转码。
