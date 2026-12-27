"""字幕源注册与创建。"""
from __future__ import annotations

import logging

from ..config import Config
from ..http import HttpClient
from .assrt import AssrtProvider
from .base import SubtitleProvider
from .xunlei import XunleiProvider

__all__ = ["AssrtProvider", "SubtitleProvider", "XunleiProvider", "create_providers"]


def create_providers(cfg: Config, http: HttpClient, logger: logging.Logger) -> list[SubtitleProvider]:
    """按 SUBTITLE_PROVIDERS 顺序创建可用字幕源。"""
    providers: list[SubtitleProvider] = []
    for name in cfg.usable_provider_names():
        if name == "xunlei":
            providers.append(
                XunleiProvider(http, logger, api_url=cfg.xunlei_api_url, duration_tolerance=cfg.duration_tolerance)
            )
        elif name == "assrt":
            providers.append(
                AssrtProvider(
                    cfg.assrt_token,
                    http,
                    logger,
                    api_base=cfg.assrt_api_base,
                    requests_per_minute=cfg.assrt_requests_per_minute,
                )
            )
    if "assrt" in cfg.subtitle_providers and not cfg.assrt_token:
        logger.warning("SUBTITLE_PROVIDERS 包含 assrt 但未设置 ASSRT_TOKEN，已跳过伪射手字幕源（Token 在 assrt.net 用户面板获取）")
    return providers
