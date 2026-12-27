"""字幕源抽象基类。"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod

from ..models import DownloadedSubtitle, MediaItem, SubtitleCandidate


class SubtitleProvider(ABC):
    """字幕源接口。

    实现者需提供 search / download 两个方法：
    - search 返回按推荐度从高到低排序的候选列表；没有结果返回空列表。
    - download 下载指定候选，返回原始字节；失败抛 DownloadError。
    - 配额/频率限制抛 QuotaExceededError；凭据无效抛 ProviderAuthError。
    """

    name: str = ""
    logger: logging.Logger

    @abstractmethod
    def search(self, item: MediaItem, language: str) -> list[SubtitleCandidate]:
        """搜索指定目标语言的字幕候选（已过滤、已排序）。"""

    @abstractmethod
    def download(self, candidate: SubtitleCandidate) -> DownloadedSubtitle:
        """下载候选字幕，返回原始内容。"""

    def check(self) -> str:
        """连通性/凭据自检，成功返回说明文字，失败抛异常。"""
        return f"{self.name} 已配置"

    def freeze_reason(self):
        """字幕源被熔断冻结时返回原因，否则返回 None；普通字幕源无需实现。"""
        return None

    def close(self) -> None:
        """释放资源（可选）。"""
