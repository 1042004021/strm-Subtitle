# 任务 - Task01

## 1. 基本信息

| 字段 | 值 |
|------|-----|
| 任务ID | Task01 |
| 关联需求 | 用户指令（2026-12-28 会话：字幕失败/无结果排查修复、媒体库跳过统计修正） |
| 创建时间 | 2026-12-28 |
| 负责人 | 蒋磊 |
| 预计工时 | 0.5 人天 |
| 优先级 | P1 |

## 2. 任务信息

### 2.1 任务名称

修复字幕获取失败/无结果特征问题，并让媒体库跳过搜索条目不计入缺失字幕统计

### 2.2 任务描述

- 排查同步失败与无结果条目，判断是命名/元数据问题还是字幕源问题。
- 修复源站字幕格式误标、尾部 NUL 填充、单连字符 SRT 时间轴、UTF-16 编码等问题。
- 修复 Emby 季/集解析异常和本地化片名与迅雷标题不一致导致的候选被误拒。
- 媒体库统计与“仅缺失字幕”筛选排除手动跳过搜索名单及国内影视自动跳过条目，单独展示“已跳过搜索”数量。

### 2.3 拆分方式

单任务（排查、修复、验证与部署闭环）。

### 2.4 依赖关系

| 前置任务 | 依赖说明 |
|----------|----------|
| 无 | - |

### 2.5 缺失资料

| 编号 | 缺失项 | 说明 | 影响范围 |
|------|--------|------|----------|
| 无 | - | 需求与服务器状态信息已从会话和线上环境获取 | - |

## 3. 技术方案（如有）

### 3.1 实现思路

- 字幕内容处理按实际内容识别格式并返回实际扩展名，写入时使用实际格式扩展名；兼容尾部 NUL 填充、UTF-16 无 BOM/损坏 BOM 前缀，规范化单连字符 SRT 时间轴。
- 媒体发现阶段统一用本地路径解析校正明显异常的 Emby 季/集，并保存本地片名别名供迅雷搜索/标题校验使用；日文假名纳入标题 token。
- 媒体快照保存 NFO 判定的 `domestic` 标记；Web 汇总与列表筛选统一排除白名单和国内自动跳过条目，新增 `skipped` 统计；预编译跳过名单提升批量查询性能。

### 3.2 计划涉及文件清单

| 文件路径 | 操作类型 | 说明 |
|----------|----------|------|
| app/subtitles.py | 修改 | 编码/格式识别、尾部 NUL、SRT 时间轴规范化 |
| app/naming.py | 修改 | 本地季/集优先级判断 |
| app/engine.py | 修改 | 本地元数据校正/片名别名、快照 domestic、实际扩展名保存、活跃源状态记录 |
| app/models.py | 修改 | MediaItem 增加标题别名 |
| app/providers/xunlei.py | 修改 | 片名别名与日文 token 匹配 |
| app/manual.py | 修改 | 手动下载/上传使用实际扩展名与元数据校正 |
| app/state.py | 修改 | media 表新增 domestic 字段与迁移 |
| app/web.py | 修改 | 跳过统计排除、筛选与性能优化 |
| app/webui.html | 修改 | 缺失统计说明与已跳过搜索卡片 |
| app/main.py | 修改 | 启动时确保状态库结构迁移 |

## 4. 验收标准

- [x] 误标为 SRT 的 ASS/SSA 字幕能识别并保存为实际格式扩展名。
- [x] 尾部 NUL 填充和单连字符 SRT 时间轴可修复；正文中 NUL 仍拒绝。
- [x] Emby 年份/hash 误当季集时按本地路径修正，片名别名可参与迅雷标题匹配。
- [x] 手动跳过与国内自动跳过条目不计入缺失字幕统计、按语言统计和“仅缺失字幕”筛选。
- [x] 代码规范检查通过
- [x] 自测通过（功能正常、边界情况处理）
- [x] 无引入新Bug

## 5. 接口设计（如有）

### 5.1 接口列表

| 接口名 | 方法 | 路径 | 说明 |
|--------|------|------|------|
| 状态概览 | GET | /api/status | library 汇总新增 skipped 字段，missing 不含跳过条目 |
| 媒体库列表 | GET | /api/library | missing/lang 筛选排除跳过条目，summary 返回 skipped |

### 5.2 输入对象

```json
{}
```

### 5.3 输出对象

```json
{
    "library": {
        "total": "number | 媒体总数",
        "missing": "number | 待补缺失字幕数量（不含跳过搜索）",
        "have": "number | 已有字幕数量",
        "skipped": "number | 缺字幕但已跳过搜索数量",
        "movies": "number | 电影数量",
        "episodes": "number | 剧集集数",
        "missing_by_lang": "object | 各目标语言待补数量（不含跳过）"
    }
}
```

## 6. 涉及技能（如有）

| 技能名称 | 用途说明 |
|----------|----------|
| funi-dev-process | 任务跟踪、实现索引与验证记录 |

## 7. 交付物

- 字幕内容/元数据匹配修复代码与回归测试
- 媒体库跳过统计修复与前端展示更新
- 服务器镜像部署与运行验证

## 8. 测试要点（供测试参考）

- 误标 ASS/SSA、尾部 NUL 填充、UTF-16 无 BOM、单连字符 SRT。
- Emby 年份/hash 误解析修正、假面骑士本地化标题别名匹配。
- 白名单跳过、国内自动跳过不计入缺失统计与列表筛选。

## 9. 实现索引（任务完成时必填）

### 9.1 最终实现方案

- 字幕准备阶段使用 `prepare_subtitle_ex` 返回 `(UTF-8 字节, 实际扩展名)`；先解包、转 UTF-8、清理尾部 NUL 填充、把单连字符时间轴规范为 `-->`，再按实际内容识别 ASS/SSA/SRT/VTT/SUB 并校验；引擎和手动下载按实际扩展名保存字幕。
- UTF-16 解码支持无 BOM、BOM 损坏为 UTF-8 替换符前缀的 SRT/ASS 文件；正文中仍含 NUL 的损坏文件继续拒绝，避免写入不可用字幕。
- `SyncEngine._fill_missing` 结合 `parse_media_filename` 与 `prefer_local_episode`：当 Emby 季/集为年份、超大编号或本地存在明确季目录/SxxExx 且与之冲突时采用本地解析，并收集本地片名别名写入 `MediaItem.title_aliases`。
- 迅雷标题匹配使用标题、原名与本地别名，改进 token 子串命中并将日文假名纳入 token；优先校验候选集数/季/标题，减少误拒。
- 活跃字幕源（迅雷）明确返回无结果/失败时，即使备用源（伪射手）冻结停用，也记录 `no_result`/`failed`，避免下一轮重复搜索。
- 媒体表新增 `domestic` 标记（快照写入 NFO 判定结果，旧库启动自动 `ALTER TABLE` 迁移）；Web 汇总与列表按当前配置排除手动跳过名单和国内自动跳过条目，新增 `skipped` 统计，`have` 按无缺失语言显式计算；预编译跳过词减少批量查询开销。

### 9.2 实际代码改动

| 类型 | 文件路径 | 关键位置 | 改动说明 |
|------|----------|----------|----------|
| 修改 | app/subtitles.py | `_decode_to_utf8`、`_decode_utf16_without_bom`、`detect_subtitle_format`、`prepare_subtitle_ex`、`prepare_subtitle` | UTF-16 无 BOM/损坏前缀兼容、尾部 NUL 填充清理、单连字符 SRT 时间轴规范化、按实际内容识别格式并返回实际扩展名 |
| 修改 | app/models.py | `MediaItem.title_aliases` | 保存本地路径解析出的片名别名 |
| 修改 | app/naming.py | `_EP_BRACKET_RE`、`_BRACKET_HASH_RE`、`parse_media_filename`、`prefer_local_episode` | 剔除压制组方括号 hash、支持合集集号，并判断本地季/集是否应覆盖异常的 Emby 季/集 |
| 修改 | app/engine.py | `SyncEngine._fill_missing`、`_snapshot_media`、`_save_subtitle`、`_process_missing` | 校正 Emby 元数据并补充别名、快照写入 domestic、按实际扩展名保存、活跃源无结果/失败正常落库 |
| 修改 | app/providers/xunlei.py | `_title_match`、`_TITLE_TOKEN_RE`、`_build_candidates` | 支持别名与日文假名 token 的标题校验，减少本地化片名候选误拒 |
| 修改 | app/manual.py | `media_item_from_row`、`download_candidate`、`upload_subtitle` | 手动操作复用元数据校正，并按实际字幕扩展名保存 |
| 修改 | app/state.py | `State.init`、`MEDIA_COLUMNS`、`replace_media_snapshot` | media 表新增 domestic 字段与旧库迁移，快照读写 domestic |
| 修改 | app/web.py | `_library_summary`、`_media_brief`、`_card_matches`、`_read_library`、`_read_item_detail`、`_skip_variants` | 缺失统计/筛选排除跳过条目，新增 skipped 与 search_skipped 标记，批量跳过匹配优化 |
| 修改 | app/webui.html | `renderLibrarySummary`、媒体库统计卡片 | 新增“已跳过搜索”统计卡并说明缺失统计不含跳过条目 |
| 修改 | app/main.py | 常驻模式启动阶段 | 启动 Web 前初始化/迁移状态库结构 |
| 测试 | tests/test_subtitles.py | `TestPrepareSubtitle` | 覆盖 ASS 误标 SRT、尾部 NUL、UTF-16 无 BOM、单连字符时间轴 |
| 测试 | tests/test_xunlei.py | `TestQueries.test_title_match` | 覆盖本地化标题别名与日文假名 token 校验 |
| 测试 | tests/test_naming.py | `TestFilenameParsing.test_episodes`、`test_prefer_local_episode_fixes_emby_misparse` | 覆盖 hash 以 E 开头、合集 `[12-13]` 解析，以及 Emby 年份/hash 季集误解析校正（含 BUG-Task01-001 回归） |
| 测试 | tests/test_engine.py | `TestEngineModes`、`TestAutoSkipDomestic` | 覆盖实际扩展名保存、元数据校正别名、domestic 快照 |
| 测试 | tests/test_web.py | `TestLibraryData.test_skipped_not_counted_in_missing_summary_and_filter` | 覆盖手动跳过/国内跳过不计入缺失统计与筛选 |
| 测试 | tests/test_assrt_freeze.py | `TestFreezeInEngineAndManual` | 同步更新备用源冻结时活跃源 no_result/failed 落库断言 |

### 9.3 接口、数据与外部依赖影响

| 类型 | 名称 | 影响说明 |
|------|------|----------|
| 接口 | GET /api/status、GET /api/library | `library.missing`/`missing_by_lang` 不含跳过条目；`have` 改为明确已有字幕数；新增 `library.skipped`；`/api/library` 每个条目新增 `auto_skipped`/`search_skipped`（保留 `skipped` 表示手动跳过名单） |
| 数据 | SQLite `media` 表 | 新增 `domestic INTEGER NOT NULL DEFAULT 0`，启动时自动迁移旧库；快照写入国内影视判定结果 |
| 外部依赖 | Emby、迅雷、伪射手 | 无新增外部依赖；Emby 路径映射保持 `/media/video/download/girl2/云下载/影视/Mediary Scout=/strm`；伪射手冻结状态未改动 |

### 9.4 验证记录与已知风险

| 项目 | 结果 | 说明 |
|------|------|------|
| 自动化测试 | 通过 | `python3 -m unittest discover -s tests -t .`：189 tests OK（skipped=2） |
| 缺陷回归（BUG-Task01-001） | 通过 | 压制组 hash `[E2408BC6]`、`[E4C9DA81]`、合集 `[12-13]` 本地解析修正；容器更新后刷新媒体库快照，`bad_rows=0`，Wizard `(1,21)`、辉夜合集 `(3,12)` 不再被本地解析覆盖 |
| 构建与静态检查 | 通过 | Docker 镜像重新构建成功（最新镜像 `069a5ab1308a`）并以 `--user 0:0` 重建容器部署；旧库 `media.domestic` 自动迁移成功 |
| 线上运行验证 | 通过 | 部署后一轮同步完成：媒体库汇总 `total=29076, missing=2731, have=20432, skipped=5913`（三项合计=29076），缺失统计已排除手动/国内跳过；`/api/status` 响应约 0.2s；已补下 `假如…？` 8 集、`奥斯曼帝国的崛起` 4 集、`破晓`、`某科学的超电磁炮 S02E07`（ASS 误标 + 尾部 NUL）、`Who Is America? S01E06`（单连字符时间轴）等字幕 |
| 已知风险或待验收项 | 待观察 | 魔神英雄传 3 个 Specila 条目（S00E03/04/05）的源字幕内部存在大量损坏替换字符/NUL，继续按无效字幕失败（S00E02 已通过 UTF-16 兼容解码成功）；足球小将、纸钞屋等源站无可用中文字幕的条目仍为无结果；Emby 标题/季集修复依赖本地路径解析规则，若后续出现特殊编号需按新样本补充规则 |

## 10. 修改记录

| 时间 | 修改内容 | 修改原因 | 确认人 |
|------|----------|----------|--------|
| 2026-12-28 | 创建并完成任务实现索引 | 修复字幕失败/无结果并修正媒体库跳过统计 | 用户 |
