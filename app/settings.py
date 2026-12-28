"""页面化配置：设置保存在 SQLite `settings` 表，页面保存后运行期立即生效（无需改环境变量/重启）。"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Optional

from . import __version__
from .config import Config, VALID_PROVIDERS, parse_path_mapping
from .models import ConfigError
from .naming import normalize_target_language, parse_target_languages

_SETTINGS_KEY = "config"

# 可持久化到数据库并在页面编辑的字段；其余（db_path/web_host/web_port/web_enabled/run_once/dry_run/log_level）属于启动引导参数
PERSISTED_FIELDS = (
    "emby_url", "emby_api_key", "emby_path_mapping", "emby_libraries", "emby_refresh", "emby_refresh_batch",
    "media_paths", "skip_sample_files", "subtitle_skip_whitelist", "auto_skip_domestic", "watch_enabled", "watch_interval_seconds",
    "subtitle_langs", "subtitle_providers", "max_subs_per_item", "ignore_unlabeled_subtitles",
    "retry_no_result_hours", "retry_failed_minutes", "duration_tolerance",
    "xunlei_api_url", "assrt_token", "assrt_api_base", "assrt_requests_per_minute",
    "scan_interval_minutes", "web_username", "web_password",
)


# ---------------------------------------------------------------------------
# 类型转换辅助
# ---------------------------------------------------------------------------
def _as_bool(value: Any, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "y", "on"):
            return True
        if v in ("0", "false", "no", "n", "off"):
            return False
    raise ConfigError(f"{key} 必须是 true/false")


def _as_int(value: Any, key: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{key} 必须是整数")
    try:
        if isinstance(value, str) and not value.strip():
            raise ValueError
        f = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{key} 必须是整数") from None
    if isinstance(value, str) and "." in value and f != int(f):
        raise ConfigError(f"{key} 必须是整数")
    return int(f)


def _as_float(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{key} 必须是数字")
    try:
        if isinstance(value, str) and not value.strip():
            raise ValueError
        return float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{key} 必须是数字") from None


def _as_str(value: Any, key: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        raise ConfigError(f"{key} 必须是字符串")
    return str(value).strip()


def _split_lines(value: Any, key: str) -> list[str]:
    """分号/换行分隔的多值字段（目录、媒体库名等，内部可含逗号/空格）。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [x.strip() for x in re.split(r"[;\n\r]+", value) if x.strip()]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                raise ConfigError(f"{key} 格式错误")
            s = str(item).strip()
            if s:
                out.append(s)
        return out
    raise ConfigError(f"{key} 格式错误")


def _as_path_mapping(value: Any) -> list[tuple[str, str]]:
    if value is None:
        return []
    entries: list[str] = []
    if isinstance(value, str):
        entries = [x.strip() for x in re.split(r"[;\n\r]+", value) if x.strip()]
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                entries.append(f"{item[0]}={item[1]}")
            elif isinstance(item, dict) and "from" in item and "to" in item:
                entries.append(f"{item['from']}={item['to']}")
            elif isinstance(item, str):
                if item.strip():
                    entries.append(item.strip())
            else:
                raise ConfigError("emby_path_mapping 格式错误")
    else:
        raise ConfigError("emby_path_mapping 格式错误")
    try:
        return parse_path_mapping(";".join(entries))
    except ConfigError as e:
        raise ConfigError(str(e).replace("EMBY_PATH_MAPPING", "路径映射")) from None


def _as_languages(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            return parse_target_languages(value)
        except ValueError as e:
            raise ConfigError(f"目标语言配置错误: {e}") from None
    if isinstance(value, (list, tuple)):
        langs: list[str] = []
        for raw in value:
            s = str(raw).strip()
            if not s:
                continue
            try:
                code = normalize_target_language(s)
            except ValueError as e:
                raise ConfigError(f"目标语言配置错误: {e}") from None
            if code not in langs:
                langs.append(code)
        return langs
    raise ConfigError("目标语言格式错误")


def _as_providers(payload: dict[str, Any], current: Config) -> list[str]:
    if "primary_provider" in payload or "backup_provider" in payload:
        cur = list(current.subtitle_providers or [])
        primary = str(payload.get("primary_provider", cur[0] if cur else "xunlei") or "").strip().lower()
        backup_raw = payload.get("backup_provider", cur[1] if len(cur) > 1 else "")
        backup = str(backup_raw or "").strip().lower()
        if backup in ("", "none", "off", "null", "无"):
            backup = ""
        if not primary:
            raise ConfigError("必须选择主字幕源")
        if primary not in VALID_PROVIDERS:
            raise ConfigError(f"未知主字幕源 {primary!r}，可选: {', '.join(VALID_PROVIDERS)}")
        if backup and backup not in VALID_PROVIDERS:
            raise ConfigError(f"未知备用字幕源 {backup!r}，可选: {', '.join(VALID_PROVIDERS)} 或留空")
        if backup == primary:
            backup = ""
        return [primary] + ([backup] if backup else [])
    if "subtitle_providers" in payload:
        raw = payload.get("subtitle_providers")
        if isinstance(raw, str):
            items = [x.strip().lower() for x in re.split(r"[,;\s]+", raw) if x.strip()]
        elif isinstance(raw, (list, tuple)):
            items = [str(x).strip().lower() for x in raw if str(x).strip()]
        else:
            raise ConfigError("字幕源配置格式错误")
        out: list[str] = []
        for name in items:
            if name not in VALID_PROVIDERS:
                raise ConfigError(f"未知字幕源 {name!r}，可选: {', '.join(VALID_PROVIDERS)}")
            if name not in out:
                out.append(name)
        return out
    return list(current.subtitle_providers)


# ---------------------------------------------------------------------------
# Config <-> dict
# ---------------------------------------------------------------------------
def _config_to_stored(cfg: Config) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for field in PERSISTED_FIELDS:
        value = getattr(cfg, field)
        if field == "emby_path_mapping":
            value = [f"{src}={dst}" for src, dst in value]
        elif isinstance(value, tuple):
            value = list(value)
        elif isinstance(value, list):
            value = list(value)
        data[field] = value
    return data


def _build_config(base: Config, data: dict[str, Any]) -> Config:
    """从存储的 JSON 还原 Config（保留 base 的启动引导字段）。"""
    cfg = copy.deepcopy(base)
    if not isinstance(data, dict):
        return cfg
    for field in PERSISTED_FIELDS:
        if field not in data:
            continue
        value = data[field]
        if field == "emby_path_mapping":
            setattr(cfg, field, _as_path_mapping(value))
        elif field == "emby_libraries":
            setattr(cfg, field, _split_lines(value, "emby_libraries"))
        elif field == "media_paths":
            setattr(cfg, field, _split_lines(value, "media_paths"))
        elif field == "subtitle_skip_whitelist":
            setattr(cfg, field, _split_lines(value, "subtitle_skip_whitelist"))
        elif field == "subtitle_langs":
            setattr(cfg, field, _as_languages(value))
        elif field == "subtitle_providers":
            raw = value if isinstance(value, (list, tuple)) else _split_lines(value, "subtitle_providers")
            setattr(cfg, field, [str(x).strip().lower() for x in raw if str(x).strip()])
        elif field == "emby_refresh" or field == "skip_sample_files" or field == "watch_enabled" or field == "ignore_unlabeled_subtitles" or field == "auto_skip_domestic":
            setattr(cfg, field, _as_bool(value, field))
        elif field in ("emby_refresh_batch", "watch_interval_seconds", "max_subs_per_item", "assrt_requests_per_minute", "scan_interval_minutes"):
            setattr(cfg, field, _as_int(value, field))
        elif field in ("retry_no_result_hours", "retry_failed_minutes", "duration_tolerance"):
            setattr(cfg, field, _as_float(value, field))
        elif field == "assrt_api_base":
            s = _as_str(value, field).rstrip("/")
            if s and not s.endswith("/v1"):
                s += "/v1"
            setattr(cfg, field, s)
        else:
            setattr(cfg, field, _as_str(value, field))
    if not cfg.web_username:
        cfg.web_username = "admin"
    return cfg


def _apply_payload(cur: Config, payload: dict[str, Any]) -> Config:
    new = copy.deepcopy(cur)

    # ---- 密钥类：留空保持不变，支持 clear_* 清除 ----
    if payload.get("clear_emby_api_key") is True:
        new.emby_api_key = ""
    elif isinstance(payload.get("emby_api_key"), str) and payload["emby_api_key"].strip():
        new.emby_api_key = payload["emby_api_key"].strip()

    if payload.get("clear_assrt_token") is True:
        new.assrt_token = ""
    elif isinstance(payload.get("assrt_token"), str) and payload["assrt_token"].strip():
        new.assrt_token = payload["assrt_token"].strip()

    if payload.get("clear_web_password") is True:
        new.web_password = ""
    elif isinstance(payload.get("web_password"), str) and payload["web_password"]:
        new.web_password = payload["web_password"]  # 密码保留首尾空格原样

    # ---- 普通字段 ----
    if "emby_url" in payload:
        new.emby_url = _as_str(payload["emby_url"], "Emby 地址").rstrip("/")
    if "emby_libraries" in payload:
        new.emby_libraries = _split_lines(payload["emby_libraries"], "媒体库过滤")
    if "emby_path_mapping" in payload:
        new.emby_path_mapping = _as_path_mapping(payload["emby_path_mapping"])
    if "emby_refresh" in payload:
        new.emby_refresh = _as_bool(payload["emby_refresh"], "Emby 刷新")
    if "emby_refresh_batch" in payload:
        new.emby_refresh_batch = _as_int(payload["emby_refresh_batch"], "Emby 分批刷新条数")

    if "media_paths" in payload:
        new.media_paths = _split_lines(payload["media_paths"], "媒体目录")
    if "subtitle_skip_whitelist" in payload:
        new.subtitle_skip_whitelist = _split_lines(payload["subtitle_skip_whitelist"], "跳过字幕白名单")
    if "skip_sample_files" in payload:
        new.skip_sample_files = _as_bool(payload["skip_sample_files"], "跳过 sample/花絮")
    if "auto_skip_domestic" in payload:
        new.auto_skip_domestic = _as_bool(payload["auto_skip_domestic"], "自动跳过国内剧集/电影")
    if "watch_enabled" in payload:
        new.watch_enabled = _as_bool(payload["watch_enabled"], "新片监听开关")
    if "watch_interval_seconds" in payload:
        new.watch_interval_seconds = _as_int(payload["watch_interval_seconds"], "新片监听间隔")

    if "subtitle_langs" in payload:
        new.subtitle_langs = _as_languages(payload["subtitle_langs"])
    new.subtitle_providers = _as_providers(payload, cur)
    if "max_subs_per_item" in payload:
        new.max_subs_per_item = _as_int(payload["max_subs_per_item"], "每媒体最多字幕数")
    if "ignore_unlabeled_subtitles" in payload:
        new.ignore_unlabeled_subtitles = _as_bool(payload["ignore_unlabeled_subtitles"], "忽略无语言标记字幕")
    if "retry_no_result_hours" in payload:
        new.retry_no_result_hours = _as_float(payload["retry_no_result_hours"], "无结果重试间隔（小时）")
    if "retry_failed_minutes" in payload:
        new.retry_failed_minutes = _as_float(payload["retry_failed_minutes"], "失败重试间隔（分钟）")
    if "duration_tolerance" in payload:
        new.duration_tolerance = _as_float(payload["duration_tolerance"], "时长容差")

    if "xunlei_api_url" in payload:
        new.xunlei_api_url = _as_str(payload["xunlei_api_url"], "迅雷接口地址")
    if "assrt_api_base" in payload:
        base = _as_str(payload["assrt_api_base"], "伪射手 API 地址").rstrip("/")
        if base and not base.endswith("/v1"):
            base += "/v1"
        new.assrt_api_base = base
    if "assrt_requests_per_minute" in payload:
        new.assrt_requests_per_minute = _as_int(payload["assrt_requests_per_minute"], "伪射手每分钟请求数")

    if "scan_interval_minutes" in payload:
        new.scan_interval_minutes = _as_int(payload["scan_interval_minutes"], "定时同步间隔（分钟）")
    if "web_username" in payload:
        new.web_username = _as_str(payload["web_username"], "控制台用户名") or "admin"

    # ---- 语义校验 ----
    if "assrt" in new.subtitle_providers and not new.assrt_token:
        raise ConfigError("已选择伪射手（assrt）作为主字幕源或备用字幕源，请填写伪射手 Token")
    if not new.subtitle_providers:
        raise ConfigError("主字幕源不能为空")
    new.validate(require_source=True)
    return new


def public_settings(cfg: Config) -> dict[str, Any]:
    """返回给前端的设置（密钥类只返回是否已设置，不返回明文）。"""
    providers = list(cfg.subtitle_providers or [])
    return {
        "emby_url": cfg.emby_url,
        "emby_api_key_set": bool(cfg.emby_api_key),
        "emby_libraries": list(cfg.emby_libraries),
        "emby_path_mapping": [f"{src}={dst}" for src, dst in cfg.emby_path_mapping],
        "emby_refresh": cfg.emby_refresh,
        "emby_refresh_batch": cfg.emby_refresh_batch,
        "media_paths": list(cfg.media_paths),
        "skip_sample_files": cfg.skip_sample_files,
        "subtitle_skip_whitelist": list(cfg.subtitle_skip_whitelist),
        "auto_skip_domestic": cfg.auto_skip_domestic,
        "watch_enabled": cfg.watch_enabled,
        "watch_interval_seconds": cfg.watch_interval_seconds,
        "subtitle_langs": list(cfg.subtitle_langs),
        "primary_provider": providers[0] if providers else "",
        "backup_provider": providers[1] if len(providers) > 1 else "",
        "max_subs_per_item": cfg.max_subs_per_item,
        "ignore_unlabeled_subtitles": cfg.ignore_unlabeled_subtitles,
        "retry_no_result_hours": cfg.retry_no_result_hours,
        "retry_failed_minutes": cfg.retry_failed_minutes,
        "duration_tolerance": cfg.duration_tolerance,
        "xunlei_api_url": cfg.xunlei_api_url,
        "assrt_token_set": bool(cfg.assrt_token),
        "assrt_api_base": cfg.assrt_api_base,
        "assrt_requests_per_minute": cfg.assrt_requests_per_minute,
        "scan_interval_minutes": cfg.scan_interval_minutes,
        "web_username": cfg.web_username,
        "web_password_set": bool(cfg.web_password),
        "configured": cfg.is_configured(),
        "effective_providers": cfg.usable_provider_names(),
    }


class SettingsStore:
    """线程安全的运行期配置容器：启动时从环境取基础配置，数据库 settings 表有保存值时覆盖；页面保存后立即替换。"""

    def __init__(self, db_path: str, base_cfg: Config, logger: Optional[logging.Logger] = None):
        self.db_path = db_path
        self.logger = logger or logging.getLogger(__name__)
        self._base = copy.deepcopy(base_cfg)
        self._base.db_path = db_path
        self._lock = threading.RLock()
        self._ensure_table()
        self._config = self._load()

    def _connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        con = sqlite3.connect(self.db_path, timeout=10.0)
        return con

    def _ensure_table(self) -> None:
        con = self._connect()
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)"
            )
            con.commit()
        finally:
            con.close()

    def _load(self) -> Config:
        try:
            con = self._connect()
            try:
                row = con.execute("SELECT value FROM settings WHERE key=?", (_SETTINGS_KEY,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error as e:
            self.logger.warning("读取已保存设置失败，将使用启动配置: %s", e)
            return copy.deepcopy(self._base)
        if not row:
            return copy.deepcopy(self._base)
        try:
            data = json.loads(row[0])
            cfg = _build_config(self._base, data)
            return cfg
        except Exception as e:
            self.logger.warning("解析已保存设置失败，将使用启动配置: %s", e)
            return copy.deepcopy(self._base)

    def get(self) -> Config:
        with self._lock:
            return self._config

    def public(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._config
            return {
                "settings": public_settings(cfg),
                "bootstrap": {
                    "db_path": cfg.db_path,
                    "web_host": cfg.web_host,
                    "web_port": cfg.web_port,
                    "web_enabled": cfg.web_enabled,
                    "version": __version__,
                },
            }

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验并保存页面提交的设置；成功后立即替换运行期配置。失败抛 ConfigError，旧配置保持不变。"""
        if not isinstance(payload, dict):
            raise ConfigError("设置数据格式错误")
        with self._lock:
            new_cfg = _apply_payload(self._config, payload)
            stored = _config_to_stored(new_cfg)
            con = self._connect()
            try:
                with con:
                    con.execute(
                        "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (_SETTINGS_KEY, json.dumps(stored, ensure_ascii=False), time.time()),
                    )
                    # 修改伪射手 Token / API 地址后清除其熔断冻结状态（旧凭据导致的冻结不应拖累新配置）
                    if (self._config.assrt_token != new_cfg.assrt_token
                            or self._config.assrt_api_base != new_cfg.assrt_api_base):
                        try:
                            con.execute("DELETE FROM provider_state WHERE provider='assrt'")
                        except sqlite3.Error:
                            pass
            finally:
                con.close()
            self._config = new_cfg
            return public_settings(new_cfg)
