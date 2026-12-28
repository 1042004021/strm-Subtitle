"""手动操作：单条重试、手动搜索、手动下载候选、手动上传录入字幕。"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import time
from typing import Any, Optional

from . import USER_AGENT
from .config import Config
from .emby import EmbyClient
from .engine import SyncEngine
from .http import HttpClient
from .models import (
    DownloadError,
    EmbyError,
    MediaItem,
    ProviderAuthError,
    QuotaExceededError,
    SubtitleProviderError,
)
from .naming import (
    ALLOWED_SUBTITLE_EXTS,
    normalize_target_language,
    parse_media_filename,
    subtitle_output_path,
)
from .providers import create_providers
from .providers.base import SubtitleProvider
from .state import State
from .subtitles import prepare_subtitle_ex, resolve_ext

MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def media_item_from_row(row: dict) -> MediaItem:
    """从 media 表快照行还原 MediaItem（已有语言作为 emby_existing 参与缺失判断）。"""
    existing = {x for x in (row.get("existing_langs") or "").split(",") if x}
    item = MediaItem(
        path=row["path"],
        kind=row["kind"],
        title=row["title"],
        year=row.get("year"),
        season=row.get("season"),
        episode=row.get("episode"),
        original_title=row.get("original_title"),
        duration_ms=row.get("duration_ms"),
        emby_id=row.get("emby_id"),
        emby_existing=existing,
        emby_unlabeled=bool(row.get("unlabeled")),
        meta_source=row.get("meta_source") or "local",
    )
    SyncEngine._fill_missing(item)
    return item


def _within_media_paths(cfg: Config, path: str) -> bool:
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    for root in cfg.media_paths:
        try:
            base = os.path.realpath(root)
        except OSError:
            continue
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            return True
    return False


def _load_item(state: State, cfg: Config, media_path: str) -> Optional[MediaItem]:
    media_path = (media_path or "").strip()
    if not media_path:
        return None
    row = state.get_media_row(media_path)
    if row:
        return media_item_from_row(row)
    # 快照里没有时，仅允许操作 MEDIA_PATHS 目录内真实存在的媒体文件
    if os.path.isfile(media_path) and _within_media_paths(cfg, media_path):
        parsed = parse_media_filename(media_path)
        return MediaItem(
            path=media_path, kind=parsed.kind, title=parsed.title, year=parsed.year,
            season=parsed.season, episode=parsed.episode, meta_source="local",
        )
    return None


def _close_providers(providers: list[SubtitleProvider]) -> None:
    for p in providers:
        try:
            p.close()
        except Exception:
            pass


def _refresh_emby(cfg: Config, emby: Optional[EmbyClient], logger: logging.Logger) -> None:
    if emby is None or not cfg.emby_refresh:
        return
    try:
        emby.refresh_library()
        logger.info("手动操作后已通知 Emby 刷新媒体库")
    except EmbyError as e:
        logger.warning("通知 Emby 刷新媒体库失败: %s", e)


def _keyword_item(item: MediaItem, keyword: str) -> MediaItem:
    """手动关键词搜索：把关键词当作独立影片标题来搜。

    不继承当前媒体的剧集/季集/年份限制，这样在任意媒体页输入别名或其它片名都能看到候选
    （下载下来的字幕仍保存为当前媒体对应的字幕文件，由用户手动确认选择）。
    """
    kw = keyword.strip()
    directory = os.path.dirname(item.path) or "."
    return MediaItem(
        path=os.path.join(directory, kw + ".mkv"),
        kind="movie",
        title=kw,
        original_title=None,
        year=None,
        season=None,
        episode=None,
        meta_source="manual",
    )


def _fmt_ms(ms: Any) -> str:
    try:
        sec = int(float(ms) // 1000)
    except (TypeError, ValueError):
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _candidate_note(cand: Any) -> str:
    parts: list[str] = []
    meta = getattr(cand, "meta", {}) or {}
    if cand.provider == "xunlei":
        dur = _fmt_ms(meta.get("duration"))
        if dur:
            parts.append("时长 " + dur)
        langs = meta.get("languages") or []
        if langs:
            parts.append(" / ".join(str(x) for x in langs)[:40])
    elif cand.provider == "assrt":
        if meta.get("is_pack"):
            parts.append("整季包")
        if meta.get("subtype"):
            parts.append(str(meta.get("subtype"))[:30])
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# 手动操作入口（供 Web API 调用）
# ---------------------------------------------------------------------------
def retry_item(cfg: Config, logger: logging.Logger, media_path: str) -> dict[str, Any]:
    """手动重试单个媒体：忽略重试等待期，立即重新搜索并下载。"""
    providers: list[SubtitleProvider] = []
    state: Optional[State] = None
    try:
        http = HttpClient(user_agent=USER_AGENT)
        state = State(cfg.db_path).init()
        providers = create_providers(cfg, http, logger, state=state)
        if not providers:
            return {"ok": False, "message": "没有可用的字幕源（请检查 SUBTITLE_PROVIDERS / ASSRT_TOKEN）"}
        item = _load_item(state, cfg, media_path)
        if item is None:
            return {"ok": False, "message": "媒体条目不存在（请先完成一次媒体库同步）"}
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger) if cfg.emby_url else None
        engine = SyncEngine(cfg, providers, emby, state, logger)
        stats = engine.run_single(item, force=True)
        if stats.downloaded:
            outcome, ok, msg = "downloaded", True, f"重试成功：已下载 {stats.downloaded} 条字幕"
        elif stats.skipped_existing:
            outcome, ok, msg = "existing", True, "已有字幕，无需重试"
        elif stats.no_result:
            outcome, ok, msg = "no_result", True, "重试完成：仍未找到匹配字幕"
        elif stats.deferred:
            outcome, ok, msg = "deferred", False, "字幕源暂不可用（配额/认证受限或已冻结），已延后"
        else:
            outcome, ok, msg = "failed", False, "重试失败，请查看失败记录中的错误信息"
        return {
            "ok": ok, "message": msg, "outcome": outcome,
            "downloaded": stats.downloaded, "no_result": stats.no_result,
            "failed": stats.failed, "deferred": stats.deferred,
        }
    except Exception as e:  # 网络/Emby/配置异常都返回给前端
        logger.exception("手动重试失败: %s", media_path)
        return {"ok": False, "message": f"重试失败: {e}"}
    finally:
        if state is not None:
            state.close()
        _close_providers(providers)


def search_item(
    cfg: Config, logger: logging.Logger, media_path: str, language: str, keyword: Optional[str] = None
) -> dict[str, Any]:
    """手动搜索候选字幕（可选用自定义关键词覆盖片名）。"""
    providers: list[SubtitleProvider] = []
    state: Optional[State] = None
    try:
        try:
            lang = normalize_target_language(language)
        except ValueError as e:
            return {"ok": False, "message": f"语言代码无效: {e}"}
        http = HttpClient(user_agent=USER_AGENT)
        state = State(cfg.db_path).init()
        providers = create_providers(cfg, http, logger, state=state)
        if not providers:
            return {"ok": False, "message": "没有可用的字幕源"}
        item = _load_item(state, cfg, media_path)
        if item is None:
            return {"ok": False, "message": "媒体条目不存在（请先完成一次媒体库同步）"}
        kw = (keyword or "").strip()
        # 填写了关键词：按关键词作为独立影片标题搜索任意字幕；留空则按当前媒体信息搜索
        search_obj = _keyword_item(item, kw) if kw else item

        candidates: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for provider in providers:
            try:
                found = provider.search(search_obj, lang)
            except (QuotaExceededError, ProviderAuthError, SubtitleProviderError) as e:
                errors.append({"provider": provider.name, "message": str(e)})
                continue
            except Exception as e:  # 防御
                errors.append({"provider": provider.name, "message": str(e)})
                continue
            for cand in found[:8]:
                key = (cand.provider, cand.candidate_id)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({
                    "provider": cand.provider,
                    "candidate_id": cand.candidate_id,
                    "language": lang,
                    "title": cand.title,
                    "release": cand.release,
                    "format": cand.format or "",
                    "score": round(float(cand.score), 2),
                    "note": _candidate_note(cand),
                })
        return {"ok": True, "candidates": candidates, "errors": errors, "count": len(candidates), "keyword": kw}
    except Exception as e:
        logger.exception("手动搜索失败: %s", media_path)
        return {"ok": False, "message": f"搜索失败: {e}", "candidates": [], "errors": []}
    finally:
        if state is not None:
            state.close()
        _close_providers(providers)


def download_candidate(
    cfg: Config, logger: logging.Logger, media_path: str, language: str,
    provider_name: str, candidate_id: str, keyword: Optional[str] = None,
) -> dict[str, Any]:
    """按手动选择的候选下载字幕并保存（覆盖同名目标文件）。"""
    providers: list[SubtitleProvider] = []
    state: Optional[State] = None
    try:
        try:
            lang = normalize_target_language(language)
        except ValueError as e:
            return {"ok": False, "message": f"语言代码无效: {e}"}
        http = HttpClient(user_agent=USER_AGENT)
        state = State(cfg.db_path).init()
        providers = create_providers(cfg, http, logger, state=state)
        provider = next((p for p in providers if p.name == provider_name), None)
        if provider is None:
            return {"ok": False, "message": f"字幕源 {provider_name!r} 未启用或不可用"}
        item = _load_item(state, cfg, media_path)
        if item is None:
            return {"ok": False, "message": "媒体条目不存在（请先完成一次媒体库同步）"}

        kw = (keyword or "").strip()
        search_obj = _keyword_item(item, kw) if kw else item
        candidates = provider.search(search_obj, lang)
        cand = next((c for c in candidates if c.candidate_id == str(candidate_id)), None)
        if cand is None:
            return {"ok": False, "message": "候选字幕已失效（源站结果可能已变化），请重新搜索"}
        downloaded = provider.download(cand)
        ext = resolve_ext(candidate_format=cand.format, downloaded_ext=downloaded.ext, file_name=downloaded.file_name)
        data, ext = prepare_subtitle_ex(downloaded.content, ext)
        out_path = subtitle_output_path(item.path, lang, ext)
        existed = os.path.exists(out_path)
        SyncEngine._atomic_write(out_path, data)
        now = time.time()
        state.record_downloaded(
            item.path, lang, now,
            subtitle_path=out_path, provider=provider.name, source_id=cand.candidate_id,
            release=cand.release or cand.title, size=len(data),
        )
        logger.info("手动下载字幕 [%s] %s <- %s | %s -> %s", lang, item.label, provider.name, cand.title or cand.release, out_path)
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger) if cfg.emby_url else None
        _refresh_emby(cfg, emby, logger)
        return {
            "ok": True,
            "message": f"已下载并保存为 {os.path.basename(out_path)}" + ("（已覆盖同名文件）" if existed else ""),
            "subtitle_path": out_path,
            "size": len(data),
            "ext": ext,
        }
    except (QuotaExceededError, ProviderAuthError, SubtitleProviderError, DownloadError) as e:
        return {"ok": False, "message": str(e)}
    except OSError as e:
        return {"ok": False, "message": f"保存字幕失败: {e}"}
    except Exception as e:
        logger.exception("手动下载失败: %s", media_path)
        return {"ok": False, "message": f"下载失败: {e}"}
    finally:
        if state is not None:
            state.close()
        _close_providers(providers)


def upload_subtitle(
    cfg: Config, logger: logging.Logger, media_path: str, language: str,
    filename: str, content_base64: str, *, overwrite: bool = True,
) -> dict[str, Any]:
    """手动上传本地字幕文件并保存为媒体对应的外挂字幕（自动转 UTF-8 / 校验）。"""
    providers: list[SubtitleProvider] = []
    state: Optional[State] = None
    try:
        try:
            lang = normalize_target_language(language)
        except ValueError as e:
            return {"ok": False, "message": f"语言代码无效: {e}"}
        filename = os.path.basename((filename or "").replace("\\", "/")).strip()
        ext = os.path.splitext(filename)[1].lower().lstrip(".")
        if ext not in ALLOWED_SUBTITLE_EXTS:
            return {"ok": False, "message": f"仅支持 {' / '.join(sorted(ALLOWED_SUBTITLE_EXTS))} 字幕文件，当前: {ext or '未知'}"}
        try:
            raw = base64.b64decode(content_base64 or "", validate=True)
        except (binascii.Error, ValueError):
            return {"ok": False, "message": "上传文件内容解码失败"}
        if not raw:
            return {"ok": False, "message": "上传的字幕文件为空"}
        if len(raw) > MAX_UPLOAD_BYTES:
            return {"ok": False, "message": "字幕文件过大（上限 20MB）"}

        state = State(cfg.db_path).init()
        item = _load_item(state, cfg, media_path)
        if item is None:
            return {"ok": False, "message": "媒体条目不存在（请先完成一次媒体库同步）"}
        try:
            data, ext = prepare_subtitle_ex(raw, ext)
        except DownloadError as e:
            return {"ok": False, "message": f"字幕校验失败：{e}"}
        out_path = subtitle_output_path(item.path, lang, ext)
        if os.path.exists(out_path) and not overwrite:
            return {"ok": False, "message": f"目标字幕已存在: {os.path.basename(out_path)}"}
        existed = os.path.exists(out_path)
        SyncEngine._atomic_write(out_path, data)
        now = time.time()
        state.record_downloaded(
            item.path, lang, now,
            subtitle_path=out_path, provider="manual", source_id="",
            release=filename[:200], size=len(data),
        )
        logger.info("手动录入字幕 [%s] %s <- %s (%d 字节) -> %s", lang, item.label, filename, len(data), out_path)
        http = HttpClient(user_agent=USER_AGENT)
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger) if cfg.emby_url else None
        _refresh_emby(cfg, emby, logger)
        return {
            "ok": True,
            "message": f"已保存上传字幕为 {os.path.basename(out_path)}" + ("（已覆盖同名文件）" if existed else ""),
            "subtitle_path": out_path,
            "size": len(data),
            "ext": ext,
        }
    except OSError as e:
        return {"ok": False, "message": f"保存字幕失败: {e}"}
    except Exception as e:
        logger.exception("手动录入失败: %s", media_path)
        return {"ok": False, "message": f"录入失败: {e}"}
    finally:
        if state is not None:
            state.close()
        _close_providers(providers)
