# BUG-Task01-001：压制组 hash 与合集集号导致本地季集解析覆盖 Emby 正确集号

## 1. 基本信息

| 字段 | 内容 |
|------|------|
| Bug 编号 | BUG-Task01-001 |
| 关联任务 | Task01（见 `doc/蒋磊/任务/Task01-修复字幕获取异常与媒体库跳过统计.md` 的 `9. 实现索引`） |
| 发现日期 | 2026-12-28 |
| 严重程度 | 中 |
| 状态 | 已验证 |

## 2. Bug 描述

- 现象：批量修正 Emby 季/集号后，字幕程序刷新媒体库快照时，部分条目仍显示旧的错误集号，例如：
  - `[KRL][Kamen Rider Wizard][21]...[E2408BC6].strm` 被本地解析为第 2408 集；
  - `[KRL][Kamen Rider OOO][08]...[E4C9DA81].strm` 被解析为第 4 集；
  - `[KTXP+Team.Kaguya][Kaguya_Love_Is_War_3][12-13]...strm` 被解析为第 3 集。
- 复现步骤：Emby 中集号已修正为正确值后刷新媒体库快照，`SyncEngine._fill_missing` 调用 `parse_media_filename` 与 `prefer_local_episode` 覆盖回错误集号。
- 预期结果：本地解析优先识别方括号内明确集号，忽略压制组方括号 hash；合集 `[12-13]` 按首集 `12` 处理。
- 实际结果：hash 中的 `E+数字` 被当成集号；合集方括号未被支持，fallback 误选标题中的 `3`。

## 3. 影响分析

- 影响本地文件名解析、媒体库快照的季/集号显示，以及按季/集搜索字幕时的匹配；
- Emby 自身元数据已修正，但字幕程序侧仍可能使用错误的季/集号。

## 4. 根因分析

1. `parse_media_filename` 在剔除方括号 hash 前，先用 `_EP_TOKEN_RE` 搜索整个文件名，`[E2408BC6]` 中的 `E2408` 命中正则。
2. `_EP_BRACKET_RE` 只支持单集号 `[01]`，不支持 `[12-13]` 合集范围，导致随后 fallback 到独立数字正则并误选标题中的数字 `3`。

## 5. 修复方案

- 新增 `_BRACKET_HASH_RE`，在剧集文件名解析前剔除 6~12 位十六进制方括号 hash（如 `[E2408BC6]`）。
- 扩展 `_EP_BRACKET_RE` 支持 `[12-13]` / `【12-13】` 等合集范围，按首集号解析。
- 补充 `tests/test_naming.py` 回归用例，包括 hash 以 `E+数字` 开头、方括号合集，以及 `prefer_local_episode` 不覆盖已正确的 Emby 季/集。

## 6. 修复记录

| 类型 | 文件路径 | 关键位置 | 改动说明 |
|------|----------|----------|----------|
| 修改 | app/naming.py | `_EP_BRACKET_RE`、`_BRACKET_HASH_RE`、`parse_media_filename` | 剔除方括号 hash 后解析剧集；合集编号按首集号 |
| 修改 | tests/test_naming.py | `TestFilenameParsing.test_episodes`、`test_prefer_local_episode_fixes_emby_misparse` | 增加 hash/合集回归测试 |

关联实现索引：Task01 `9.1 最终实现方案` 与 `9.2 实际代码改动`。

## 7. 验证记录

| 项目 | 结果 | 说明 |
|------|------|------|
| 自动化测试 | 通过 | `python3 -m unittest discover -s tests -t .`：189 tests OK（skipped=2） |
| 线上快照验证 | 通过 | 容器内使用修复后的 `app/naming.py` 刷新媒体库快照，`Kamen Rider Wizard[21]` 为 `(1,21)`、`Kaguya [12-13]` 为 `(3,12)`，`bad_rows=0`；无上述 hash 覆盖回退 |

## 8. 备注

- 历史任务实现索引见 `Task01`；最终线上部署及验证结果以本次修复记录为准。
