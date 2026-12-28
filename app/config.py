"""环境变量配置解析与校验。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

from .models import ConfigError
from .naming import parse_target_languages

VALID_PROVIDERS = ("xunlei", "assrt")
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_ASSRT_API_BASE = "https://api.assrt.net/v1"


def _env_str(env: Mapping[str, str], key: str, default: str = "") -> str:
    raw = env.get(key)
    if raw is None:
        return default
    raw = str(raw).strip()
    return raw if raw else default


def _env_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "y", "on"):
        return True
    if v in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{key} 必须是 true/false，当前值: {raw!r}")


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except ValueError as e:
        raise ConfigError(f"{key} 必须是整数，当前值: {raw!r}") from e


def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError as e:
        raise ConfigError(f"{key} 必须是数字，当前值: {raw!r}") from e


def _split_multi(raw: str) -> list[str]:
    """按分号或换行拆分（目录名中可能包含逗号/空格，因此不按逗号拆）。"""
    return [p.strip() for p in re.split(r"[;\n\r]+", raw or "") if p.strip()]


def parse_path_mapping(raw: str) -> list[tuple[str, str]]:
    """解析 EMBY_PATH_MAPPING，例如 `/mnt/media=/media;D:\\Media=/media`。"""
    mappings: list[tuple[str, str]] = []
    for entry in _split_multi(raw):
        if "=" not in entry:
            raise ConfigError(f"EMBY_PATH_MAPPING 条目格式应为 源路径=目标路径，当前值: {entry!r}")
        src, dst = entry.split("=", 1)
        src, dst = src.strip(), dst.strip()
        if not src or not dst:
            raise ConfigError(f"EMBY_PATH_MAPPING 条目不完整: {entry!r}")
        mappings.append((src, dst))
    return mappings


@dataclass
class Config:
    # ---- Emby ----
    emby_url: str = ""
    emby_api_key: str = ""
    emby_path_mapping: list[tuple[str, str]] = field(default_factory=list)
    emby_libraries: list[str] = field(default_factory=list)
    emby_refresh: bool = True
    emby_refresh_batch: int = 100
    # ---- 媒体扫描 ----
    media_paths: list[str] = field(default_factory=list)
    skip_sample_files: bool = True
    # 跳过字幕白名单：片名关键词或路径片段，命中的媒体不参与搜索/下载
    subtitle_skip_whitelist: list[str] = field(default_factory=list)
    # 国内剧集/电影自动跳过字幕下载（按 NFO 国家 / 中文原名判断）
    auto_skip_domestic: bool = False
    # ---- 字幕规则 ----
    subtitle_langs: list[str] = field(default_factory=lambda: ["zh-cn", "zh-tw"])
    subtitle_providers: list[str] = field(default_factory=lambda: ["xunlei"])
    xunlei_api_url: str = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
    max_subs_per_item: int = 1
    ignore_unlabeled_subtitles: bool = False
    retry_no_result_hours: float = 24.0
    retry_failed_minutes: float = 30.0
    duration_tolerance: float = 0.15
    # ---- 伪射手 (Assrt) ----
    assrt_token: str = ""
    assrt_api_base: str = DEFAULT_ASSRT_API_BASE
    assrt_requests_per_minute: int = 18
    # ---- 运行 ----
    dry_run: bool = False
    db_path: str = "data/state.db"
    run_once: bool = False
    scan_interval_minutes: int = 720
    log_level: str = "INFO"
    # ---- 新片入库监听（无人值守：发现新媒体文件立即触发同步） ----
    watch_enabled: bool = True
    watch_interval_seconds: int = 15
    # ---- Web 可视化面板 ----
    web_enabled: bool = True
    web_host: str = "0.0.0.0"
    web_port: int = 8090
    web_username: str = "admin"
    web_password: str = ""

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env
        cfg = cls()

        cfg.emby_url = _env_str(env, "EMBY_URL").rstrip("/")
        cfg.emby_api_key = _env_str(env, "EMBY_API_KEY")
        cfg.emby_path_mapping = parse_path_mapping(_env_str(env, "EMBY_PATH_MAPPING"))
        cfg.emby_libraries = _split_multi(_env_str(env, "EMBY_LIBRARIES"))
        cfg.emby_refresh = _env_bool(env, "EMBY_REFRESH", True)
        cfg.emby_refresh_batch = _env_int(env, "EMBY_REFRESH_BATCH", 100)

        cfg.media_paths = _split_multi(_env_str(env, "MEDIA_PATHS"))
        cfg.skip_sample_files = _env_bool(env, "SKIP_SAMPLE_FILES", True)
        cfg.subtitle_skip_whitelist = _split_multi(_env_str(env, "SUBTITLE_SKIP_WHITELIST"))
        cfg.auto_skip_domestic = _env_bool(env, "AUTO_SKIP_DOMESTIC", False)

        raw_langs = _env_str(env, "SUBTITLE_LANGS", "zh-cn,zh-tw")
        try:
            cfg.subtitle_langs = parse_target_languages(raw_langs)
        except ValueError as e:
            raise ConfigError(f"SUBTITLE_LANGS 配置错误: {e}") from e

        raw_providers = _env_str(env, "SUBTITLE_PROVIDERS", "xunlei")
        providers: list[str] = []
        for name in re.split(r"[,;\s]+", raw_providers.lower()):
            if not name:
                continue
            if name not in providers:
                providers.append(name)
        cfg.subtitle_providers = providers
        cfg.xunlei_api_url = _env_str(env, "XUNLEI_API_URL", "https://api-shoulei-ssl.xunlei.com/oracle/subtitle")

        cfg.max_subs_per_item = _env_int(env, "MAX_SUBS_PER_ITEM", 1)
        cfg.ignore_unlabeled_subtitles = _env_bool(env, "IGNORE_UNLABELED_SUBTITLES", False)
        cfg.retry_no_result_hours = _env_float(env, "RETRY_NO_RESULT_HOURS", 24.0)
        cfg.retry_failed_minutes = _env_float(env, "RETRY_FAILED_MINUTES", 30.0)
        cfg.duration_tolerance = _env_float(env, "SUBTITLE_DURATION_TOLERANCE", 0.15)

        cfg.assrt_token = _env_str(env, "ASSRT_TOKEN")
        base = _env_str(env, "ASSRT_API_BASE", DEFAULT_ASSRT_API_BASE).rstrip("/")
        if not re.search(r"/v1$", base):
            base = base + "/v1"
        cfg.assrt_api_base = base
        cfg.assrt_requests_per_minute = _env_int(env, "ASSRT_REQUESTS_PER_MINUTE", 18)

        cfg.dry_run = _env_bool(env, "DRY_RUN", False)
        cfg.db_path = _env_str(env, "DB_PATH", "data/state.db")
        cfg.run_once = _env_bool(env, "RUN_ONCE", False)
        cfg.scan_interval_minutes = _env_int(env, "SCAN_INTERVAL_MINUTES", 720)
        cfg.log_level = _env_str(env, "LOG_LEVEL", "INFO").upper()
        cfg.watch_enabled = _env_bool(env, "WATCH_ENABLED", True)
        cfg.watch_interval_seconds = _env_int(env, "WATCH_INTERVAL_SECONDS", 15)

        cfg.web_enabled = _env_bool(env, "WEB_ENABLED", True)
        cfg.web_host = _env_str(env, "WEB_HOST", "0.0.0.0")
        cfg.web_port = _env_int(env, "WEB_PORT", 8090)
        cfg.web_username = _env_str(env, "WEB_USERNAME", "admin")
        cfg.web_password = _env_str(env, "WEB_PASSWORD", "")
        return cfg

    # ------------------------------------------------------------------
    def is_configured(self) -> bool:
        """是否已完成可运行配置（媒体来源 + 至少一个可用字幕源）。"""
        has_source = bool(self.media_paths) or bool(self.emby_url and self.emby_api_key)
        return has_source and bool(self.usable_provider_names())

    def usable_provider_names(self) -> list[str]:
        """实际可用的字幕源（assrt 需要 token）。"""
        out: list[str] = []
        for name in self.subtitle_providers:
            if name == "assrt" and not self.assrt_token:
                continue
            out.append(name)
        return out

    def validate(self, *, require_source: bool = True) -> None:
        """校验配置，失败抛出 ConfigError。require_source=False 用于启动引导阶段（允许尚未配置媒体来源，稍后在页面配置）。"""
        if require_source and not self.media_paths and not self.emby_url and not self.emby_api_key:
            raise ConfigError(
                "未配置媒体来源：请设置 MEDIA_PATHS（本地扫描目录）或 EMBY_URL + EMBY_API_KEY（可在 Web 控制台「设置」页填写）"
            )
        if self.emby_url and not self.emby_url.lower().startswith(("http://", "https://")):
            raise ConfigError("EMBY_URL 必须以 http:// 或 https:// 开头，例如 http://192.168.1.10:8096")
        if self.emby_url and not self.emby_api_key:
            raise ConfigError("设置了 EMBY_URL 但缺少 EMBY_API_KEY（Emby 后台 → 高级 → 安全 → API Key）")
        if self.emby_api_key and not self.emby_url:
            raise ConfigError("设置了 EMBY_API_KEY 但缺少 EMBY_URL")

        if not self.subtitle_langs:
            raise ConfigError("SUBTITLE_LANGS 不能为空，例如 zh-cn,zh-tw")
        if len(self.subtitle_langs) > 10:
            raise ConfigError("SUBTITLE_LANGS 过多（最多 10 个）")

        if not self.subtitle_providers:
            raise ConfigError(f"SUBTITLE_PROVIDERS 不能为空，可选值: {', '.join(VALID_PROVIDERS)}")
        for name in self.subtitle_providers:
            if name not in VALID_PROVIDERS:
                raise ConfigError(f"未知字幕源 {name!r}，SUBTITLE_PROVIDERS 可选值: {', '.join(VALID_PROVIDERS)}")
        if not self.usable_provider_names():
            raise ConfigError(
                "没有可用的字幕源：ASSRT_TOKEN 未设置（在 assrt.net 用户面板获取 Token），"
                "且未启用 xunlei 字幕源"
            )

        if not (0 <= self.emby_refresh_batch <= 10000):
            raise ConfigError("EMBY_REFRESH_BATCH 取值范围为 0~10000（0 表示仅在每轮结束后刷新一次）")
        if not (1 <= self.max_subs_per_item <= 10):
            raise ConfigError("MAX_SUBS_PER_ITEM 取值范围为 1~10")
        if self.retry_no_result_hours < 0 or self.retry_failed_minutes < 0:
            raise ConfigError("RETRY_NO_RESULT_HOURS / RETRY_FAILED_MINUTES 不能为负数")
        if not (0.0 <= self.duration_tolerance <= 0.5):
            raise ConfigError("SUBTITLE_DURATION_TOLERANCE 取值范围为 0~0.5（0 表示关闭时长过滤）")
        if not (1 <= self.assrt_requests_per_minute <= 60):
            raise ConfigError("ASSRT_REQUESTS_PER_MINUTE 取值范围为 1~60（官方配额为每分钟 20 次）")
        if not self.assrt_api_base.lower().startswith(("http://", "https://")):
            raise ConfigError("ASSRT_API_BASE 必须以 http:// 或 https:// 开头")
        if not self.xunlei_api_url.lower().startswith(("http://", "https://")):
            raise ConfigError("XUNLEI_API_URL 必须以 http:// 或 https:// 开头")
        if not (1 <= self.web_port <= 65535):
            raise ConfigError("WEB_PORT 取值范围为 1~65535")
        if not (2 <= self.watch_interval_seconds <= 3600):
            raise ConfigError("WATCH_INTERVAL_SECONDS 取值范围为 2~3600")
        if self.scan_interval_minutes < 1:
            raise ConfigError("SCAN_INTERVAL_MINUTES 必须大于等于 1")
        if self.log_level not in VALID_LOG_LEVELS:
            raise ConfigError(f"LOG_LEVEL 必须是 {', '.join(VALID_LOG_LEVELS)} 之一，当前值: {self.log_level!r}")
