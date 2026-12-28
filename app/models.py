"""核心数据模型与异常定义。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class ConfigError(Exception):
    """配置错误（启动时校验失败）。"""


class EmbyError(Exception):
    """Emby API 调用失败。"""


class SubtitleProviderError(Exception):
    """字幕源通用错误。"""


class ProviderAuthError(SubtitleProviderError):
    """字幕源凭据无效（如伪射手 Token 错误）。"""


class ProviderFrozenError(SubtitleProviderError):
    """字幕源连续失败过多，被临时冻结（冷却期内不再调用）。"""


class QuotaExceededError(SubtitleProviderError):
    """字幕源请求配额 / 频率超限。"""


class DownloadError(SubtitleProviderError):
    """单条字幕下载 / 解析失败（可以尝试下一个候选）。"""


# ---------------------------------------------------------------------------
# 媒体
# ---------------------------------------------------------------------------
@dataclass
class MediaItem:
    """一个待处理媒体（视频文件或 .strm 文件）。"""

    path: str
    kind: str  # "movie" | "episode"
    title: str
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    original_title: Optional[str] = None
    imdb_id: Optional[str] = None
    tmdb_id: Optional[str] = None
    duration_ms: Optional[int] = None
    emby_id: Optional[str] = None
    # Emby MediaStreams 中已存在的字幕语言（规范化 token）
    emby_existing: set[str] = field(default_factory=set)
    # Emby 中是否存在“外部但语言未知”的字幕
    emby_unlabeled: bool = False
    meta_source: str = "local"  # "emby" | "local"
    title_aliases: list[str] = field(default_factory=list)

    @property
    def basename(self) -> str:
        return os.path.basename(self.path)

    @property
    def label(self) -> str:
        if self.kind == "episode":
            s = f"{self.season:02d}" if self.season is not None else "??"
            e = f"{self.episode:02d}" if self.episode is not None else "??"
            return f"{self.title} S{s}E{e}"
        if self.year:
            return f"{self.title} ({self.year})"
        return self.title


# ---------------------------------------------------------------------------
# 字幕源
# ---------------------------------------------------------------------------
@dataclass
class SubtitleCandidate:
    """字幕源返回的一条候选字幕。"""

    provider: str
    candidate_id: str
    language: str  # 目标语言（规范化后的代码，如 zh-cn）
    title: str = ""
    format: str = ""  # srt / ass / ssa / vtt / sub
    score: float = 0.0
    release: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class DownloadedSubtitle:
    """下载得到的字幕文件原始字节。"""

    content: bytes
    file_name: str = ""
    ext: str = ""


@dataclass
class RunStats:
    """一轮同步的统计。"""

    scanned_items: int = 0
    skipped_existing: int = 0
    missing_items: int = 0
    downloaded: int = 0
    no_result: int = 0
    failed: int = 0
    retry_later: int = 0
    deferred: int = 0
    would_download: int = 0
    skipped_invalid: int = 0
    skipped_missing_file: int = 0
    skipped_whitelist: int = 0
    skipped_domestic: int = 0
    provider_errors: int = 0
    emby_items: int = 0
    duration_s: float = 0.0

    def summary(self) -> str:
        return (
            f"扫描 {self.scanned_items} 个媒体，已有字幕跳过 {self.skipped_existing}，"
            f"缺失 {self.missing_items}；下载 {self.downloaded}，"
            f"无结果 {self.no_result}，失败 {self.failed}，等待重试 {self.retry_later}，"
            f"延后 {self.deferred}，跳过无效 {self.skipped_invalid}，"
            f"本地缺失 {self.skipped_missing_file}，跳过名单 {self.skipped_whitelist}，"
            f"跳过国内 {self.skipped_domestic}，耗时 {self.duration_s:.1f}s"
        )
