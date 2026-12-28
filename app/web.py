"""内置 Web 可视化面板（标准库 http.server，无第三方依赖）。

- 与同步进程在同一容器/进程内运行（后台线程），实时展示当前轮进度与统计
- 读取 SQLite 的下载历史 / 缺失记录 / 历史轮次，支持搜索、筛选、分页
- POST /api/trigger 可让常驻模式立即开始下一轮同步
- 可选 HTTP Basic Auth（设置 WEB_PASSWORD 即启用，用户名默认 admin）
"""
from __future__ import annotations

import base64
import copy
import dataclasses
import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from . import __version__, manual
from .config import Config
from .models import ConfigError, RunStats
from .naming import SUBTITLE_EXTENSIONS, _season_from_dir, is_whitelisted_media
from .settings import SettingsStore, public_settings

_WEBUI_PATH = Path(__file__).with_name("webui.html")
_MAX_LIMIT = 200


# ---------------------------------------------------------------------------
# 实时状态（同步线程写，Web 线程读）
# ---------------------------------------------------------------------------
class LiveStatus:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.trigger_event = threading.Event()
        self._state: dict[str, Any] = {
            "phase": "idle",  # idle | sleeping | discovering | syncing | error
            "started_at": None,
            "finished_at": None,
            "total": 0,
            "processed": 0,
            "current_item": "",
            "stats": dataclasses.asdict(RunStats()),
            "providers": {},  # name -> {"disabled": bool, "reason": str}
            "next_run_at": None,
            "last_error": "",
            "watch": {"last_event_at": None, "last_event": ""},
        }

    def watch_event(self, description: str) -> None:
        """记录一次“新片入库监听”触发（面板展示用）。"""
        with self._lock:
            self._state["watch"] = {"last_event_at": time.time(), "last_event": str(description)[:300]}

    def begin_run(self, provider_names: list[str]) -> None:
        with self._lock:
            self._state.update({
                "phase": "discovering",
                "started_at": time.time(),
                "finished_at": None,
                "total": 0,
                "processed": 0,
                "current_item": "",
                "stats": dataclasses.asdict(RunStats()),
                "providers": {name: {"disabled": False, "reason": ""} for name in provider_names},
                "next_run_at": None,
                "last_error": "",
            })

    def set_total(self, total: int) -> None:
        with self._lock:
            self._state["total"] = int(total)
            if self._state["phase"] not in ("error",):
                self._state["phase"] = "syncing"

    def disable_provider(self, name: str, reason: str) -> None:
        with self._lock:
            providers = self._state.setdefault("providers", {})
            entry = providers.setdefault(name, {"disabled": False, "reason": ""})
            entry["disabled"] = True
            entry["reason"] = str(reason)[:300]

    def progress(self, processed: int, stats: RunStats, current_item: str = "") -> None:
        with self._lock:
            self._state["processed"] = int(processed)
            self._state["stats"] = dataclasses.asdict(stats)
            self._state["current_item"] = current_item

    def finish_run(self, stats: RunStats) -> None:
        with self._lock:
            self._state["stats"] = dataclasses.asdict(stats)
            if self._state.get("total"):
                self._state["processed"] = self._state["total"]
            self._state["current_item"] = ""
            self._state["finished_at"] = time.time()
            self._state["last_error"] = ""
            if self._state["phase"] != "error":
                self._state["phase"] = "idle"

    def set_sleeping(self, next_run_at: Optional[float]) -> None:
        with self._lock:
            self._state["next_run_at"] = next_run_at
            if self._state["phase"] not in ("error", "syncing", "discovering"):
                self._state["phase"] = "sleeping"

    def set_error(self, message: str) -> None:
        with self._lock:
            self._state["phase"] = "error"
            self._state["last_error"] = str(message)[:500]
            self._state["current_item"] = ""
            self._state["finished_at"] = time.time()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)


# ---------------------------------------------------------------------------
# SQLite 只读查询（每个请求独立连接，线程安全）
# ---------------------------------------------------------------------------
def _db_read(db_path: str, fn: Callable[[sqlite3.Connection], Any]) -> Any:
    if not db_path or not os.path.exists(db_path):
        return None
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(db_path, timeout=5.0)
        con.row_factory = sqlite3.Row
        return fn(con)
    except sqlite3.Error:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _read_overview(db_path: str) -> dict[str, Any]:
    def fn(con: sqlite3.Connection) -> dict[str, Any]:
        downloads = con.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        attempts = con.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
        by_status = {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM attempts GROUP BY status")}
        by_provider = [
            {"provider": r[0] or "?", "count": r[1]}
            for r in con.execute("SELECT provider, COUNT(*) AS c FROM downloads GROUP BY provider ORDER BY c DESC")
        ]
        by_language = [
            {"language": r[0] or "?", "count": r[1]}
            for r in con.execute("SELECT language, COUNT(*) AS c FROM downloads GROUP BY language ORDER BY c DESC")
        ]
        try:
            runs = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 12")]
        except sqlite3.Error:
            runs = []
        return {
            "totals": {"downloads": int(downloads), "attempts": int(attempts)},
            "by_status": by_status,
            "by_provider": by_provider,
            "by_language": by_language,
            "runs": runs,
        }

    result = _db_read(db_path, fn)
    return result or {
        "totals": {"downloads": 0, "attempts": 0},
        "by_status": {},
        "by_provider": [],
        "by_language": [],
        "runs": [],
    }


def _read_downloads(
    db_path: str, *, q: str = "", language: str = "", provider: str = "", limit: int = 30, offset: int = 0
) -> dict[str, Any]:
    def fn(con: sqlite3.Connection) -> dict[str, Any]:
        where: list[str] = []
        args: list[Any] = []
        if q:
            like = _like(q)
            where.append("(media_path LIKE ? ESCAPE '\\' OR subtitle_path LIKE ? ESCAPE '\\' OR release LIKE ? ESCAPE '\\')")
            args.extend([like, like, like])
        if language:
            where.append("language = ?")
            args.append(language)
        if provider:
            where.append("provider = ?")
            args.append(provider)
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = con.execute(f"SELECT COUNT(*) FROM downloads{wsql}", args).fetchone()[0]
        rows = con.execute(
            "SELECT id, media_path, language, provider, source_id, release, subtitle_path, size_bytes, downloaded_at "
            f"FROM downloads{wsql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()
        return {"total": int(total), "items": [dict(r) for r in rows]}

    return _db_read(db_path, fn) or {"total": 0, "items": []}


def _read_attempts(
    db_path: str,
    *,
    q: str = "",
    status: str = "",
    language: str = "",
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    def fn(con: sqlite3.Connection) -> dict[str, Any]:
        where: list[str] = []
        args: list[Any] = []
        if q:
            like = _like(q)
            where.append(
                "(media_path LIKE ? ESCAPE '\\' OR subtitle_path LIKE ? ESCAPE '\\' OR error LIKE ? ESCAPE '\\' OR provider LIKE ? ESCAPE '\\')"
            )
            args.extend([like, like, like, like])
        if status:
            if status != "all":
                where.append("status = ?")
                args.append(status)
        else:
            # 默认展示“缺失 / 失败”记录（不含已下载）
            where.append("status != 'downloaded'")
        if language:
            where.append("language = ?")
            args.append(language)
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        total = con.execute(f"SELECT COUNT(*) FROM attempts{wsql}", args).fetchone()[0]
        rows = con.execute(
            "SELECT media_path, language, status, attempts, last_attempt_at, subtitle_path, provider, error "
            f"FROM attempts{wsql} ORDER BY last_attempt_at DESC, media_path ASC LIMIT ? OFFSET ?",
            [*args, limit, offset],
        ).fetchall()
        return {"total": int(total), "items": [dict(r) for r in rows]}

    return _db_read(db_path, fn) or {"total": 0, "items": []}


def _split_csv(value: Any) -> list[str]:
    return [x for x in str(value or "").split(",") if x]


def _skip_variants(patterns: Any) -> list[str]:
    """预先规范化跳过名单，供批量统计/列表筛选复用，避免每行重复构造集合。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in patterns or []:
        needle = str(raw or "").strip().casefold()
        if not needle:
            continue
        for variant in (needle, needle.replace("\\", "/")):
            if variant and variant not in seen:
                seen.add(variant)
                out.append(variant)
    return out


def _matches_skip_variants(
    variants: list[str], *, path: Any = "", title: Any = "", original_title: Any = "",
) -> bool:
    if not variants:
        return False
    path_s = str(path or "").casefold()
    haystacks = [path_s, path_s.replace("\\", "/")]
    title_s = str(title or "").casefold()
    original_s = str(original_title or "").casefold()
    base_s = os.path.basename(path_s)
    if title_s:
        haystacks.append(title_s)
    if original_s:
        haystacks.append(original_s)
    if base_s:
        haystacks.append(base_s)
    return any(variant in hay for variant in variants for hay in haystacks)


def _library_summary(
    db_path: str, *, skip_patterns: Any = None, auto_skip_domestic: bool = False,
) -> dict[str, Any]:
    def fn(con: sqlite3.Connection) -> dict[str, Any]:
        row = con.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(CASE WHEN missing_langs = '' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN kind = 'movie' THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN kind = 'episode' THEN 1 ELSE 0 END), 0) FROM media"
        ).fetchone()
        total, have, movies, episodes = (int(x or 0) for x in row)
        missing = 0
        skipped = 0
        by_lang: dict[str, int] = {}
        variants = _skip_variants(skip_patterns)
        for r in con.execute(
            "SELECT path, title, original_title, missing_langs, domestic FROM media WHERE missing_langs != ''"
        ):
            is_skipped = _matches_skip_variants(
                variants, path=r["path"], title=r["title"], original_title=r["original_title"] or "",
            ) or bool(auto_skip_domestic and r["domestic"])
            if is_skipped:
                skipped += 1
                continue
            missing += 1
            for lang in _split_csv(r["missing_langs"]):
                by_lang[lang] = by_lang.get(lang, 0) + 1
        return {
            "total": total, "missing": missing, "have": have, "skipped": skipped,
            "movies": movies, "episodes": episodes, "missing_by_lang": by_lang,
        }

    return _db_read(db_path, fn) or {
        "total": 0, "missing": 0, "have": 0, "skipped": 0,
        "movies": 0, "episodes": 0, "missing_by_lang": {},
    }


def _attempts_by_path(con: sqlite3.Connection, media_path: str) -> dict[str, dict[str, Any]]:
    rows = con.execute(
        "SELECT language, status, attempts, last_attempt_at, provider, error, subtitle_path FROM attempts WHERE media_path=?",
        (media_path,),
    ).fetchall()
    return {r["language"]: dict(r) for r in rows}


def _attempt_state(missing: list[str], attempts: dict[str, dict[str, Any]]) -> tuple[str, Optional[float]]:
    if not missing:
        return "ok", None
    relevant = [attempts.get(lang) for lang in missing if attempts.get(lang)]
    last = max((float(a.get("last_attempt_at") or 0) for a in relevant if a), default=None)
    if any(a and a.get("status") == "failed" for a in relevant):
        return "failed", last
    if relevant and all(attempts.get(lang) and attempts[lang].get("status") == "no_result" for lang in missing):
        return "no_result", last
    return "pending", last


def _media_brief(
    row: sqlite3.Row, attempts: dict[str, dict[str, Any]], skip_patterns: Any = None,
    *, auto_skip_domestic: bool = False, skip_variants_list: Optional[list[str]] = None,
) -> dict[str, Any]:
    existing = _split_csv(row["existing_langs"])
    missing = _split_csv(row["missing_langs"])
    state, last = _attempt_state(missing, attempts)
    if skip_variants_list is not None:
        skipped = _matches_skip_variants(
            skip_variants_list,
            path=row["path"], title=row["title"], original_title=row["original_title"] or "",
        )
    else:
        skipped = is_whitelisted_media(
            skip_patterns or [],
            path=row["path"],
            title=row["title"],
            original_title=row["original_title"] or "",
        )
    keys = row.keys()
    auto_skipped = bool(auto_skip_domestic and ("domestic" in keys) and row["domestic"])
    return {
        "path": row["path"], "kind": row["kind"], "title": row["title"],
        "original_title": row["original_title"], "year": row["year"],
        "season": row["season"], "episode": row["episode"],
        "existing": existing, "missing": missing, "unlabeled": bool(row["unlabeled"]),
        "skipped": skipped, "auto_skipped": auto_skipped,
        "search_skipped": bool(skipped or auto_skipped),
        "updated_at": row["updated_at"], "attempt_state": state, "last_attempt_at": last,
    }


def _year_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _series_key(title: Any) -> str:
    """剧集分组键：剧名去首尾空白、压缩空白并忽略大小写。

    同一部剧各季/各集解析出的年份可能不一致（例如文件名里的年份），因此不把年份放进分组键，
    避免同一部剧被拆成多张卡片；年份仅用于展示（取最早的非空年份）。
    """
    return " ".join(str(title or "").split()).casefold()


def _series_card(key: str, episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """把同一部剧的全部集数聚合为一张卡片（episodes 需已按季/集排序）。"""
    missing_order: list[str] = []
    existing_order: list[str] = []
    missing_by_lang: dict[str, int] = {}
    existing_by_lang: dict[str, int] = {}
    states: list[str] = []
    last_attempt: Optional[float] = None
    updated_at = 0.0
    for ep in episodes:
        for lang in ep["existing"]:
            existing_by_lang[lang] = existing_by_lang.get(lang, 0) + 1
            if lang not in existing_order:
                existing_order.append(lang)
        for lang in ep["missing"]:
            missing_by_lang[lang] = missing_by_lang.get(lang, 0) + 1
            if lang not in missing_order:
                missing_order.append(lang)
        if ep["missing"]:
            states.append(ep["attempt_state"])
            if ep["last_attempt_at"] is not None:
                last_attempt = ep["last_attempt_at"] if last_attempt is None else max(last_attempt, ep["last_attempt_at"])
        updated_at = max(updated_at, float(ep.get("updated_at") or 0))
    if not states:
        state = "ok"
    elif any(s == "failed" for s in states):
        state = "failed"
    elif all(s == "no_result" for s in states):
        state = "no_result"
    else:
        state = "pending"
    first = episodes[0]
    title = next((ep.get("title") for ep in episodes if ep.get("title")), first.get("title") or "")
    original = next((ep.get("original_title") for ep in episodes if ep.get("original_title")), first.get("original_title"))
    years = [int(ep["year"]) for ep in episodes if ep.get("year") is not None]
    year = min(years) if years else None
    missing_eps = sum(1 for ep in episodes if ep["missing"])
    skipped_eps = sum(1 for ep in episodes if ep.get("skipped"))
    return {
        "card_id": "series:" + key,
        "kind": "series",
        "is_series": True,
        "path": first["path"],
        "title": title,
        "original_title": original,
        "year": year,
        "season": None,
        "episode": None,
        "episodes": episodes,
        "episode_total": len(episodes),
        "missing_episodes": missing_eps,
        "have_episodes": len(episodes) - missing_eps,
        "seasons": sorted({ep["season"] for ep in episodes if ep.get("season") is not None}),
        "existing": existing_order,
        "missing": missing_order,
        "missing_by_lang": missing_by_lang,
        "existing_by_lang": existing_by_lang,
        "unlabeled": any(bool(ep.get("unlabeled")) for ep in episodes),
        "skipped": skipped_eps == len(episodes),
        "skipped_episodes": skipped_eps,
        "updated_at": updated_at,
        "attempt_state": state,
        "last_attempt_at": last_attempt,
    }


def _card_matches(card: dict[str, Any], *, q: str, status: str, kind: str, lang: str) -> bool:
    """卡片级筛选：剧集卡片以其全部集数为整体判断。"""
    is_series = bool(card.get("is_series"))
    if kind == "movie" and is_series:
        return False
    if kind == "episode" and not is_series:
        return False
    members = card["episodes"] if is_series else [card]
    if status == "missing" and not any(m["missing"] and not m.get("search_skipped") for m in members):
        return False
    if status == "have" and any(m["missing"] for m in members):
        return False
    if lang and not any(
        lang in (m["missing"] or []) and not m.get("search_skipped") for m in members
    ):
        return False
    if q:
        hit = False
        for m in members:
            if (q in str(m.get("title") or "").casefold()
                    or q in str(m.get("original_title") or "").casefold()
                    or q in str(m.get("path") or "").casefold()):
                hit = True
                break
        if not hit:
            return False
    return True


def _read_library(
    db_path: str, *, q: str = "", status: str = "missing", kind: str = "", lang: str = "",
    limit: int = 20, offset: int = 0, skip_patterns: Any = None, auto_skip_domestic: bool = False,
) -> dict[str, Any]:
    """媒体库卡片数据：电影独立成卡；剧集按「剧名 + 年份」聚合为一张卡片。

    筛选条件（搜索词 / 缺失或已有 / 类型 / 缺失语言）以卡片内的全部成员为单位判断：
    - 电影：该影片自身；
    - 剧集：同一部剧的全部集数（只要有一集命中条件，卡片就包含该剧全部集数，统计口径一致）。
    返回 total 为卡片数，media_total 为这些卡片包含的媒体文件（集/影片）数。
    """
    q_norm = q.strip().casefold()

    def fn(con: sqlite3.Connection) -> dict[str, Any]:
        rows = con.execute(
            "SELECT path, kind, title, original_title, year, season, episode, existing_langs, missing_langs, unlabeled, updated_at, domestic "
            "FROM media"
        ).fetchall()
        attempts_map: dict[str, dict[str, dict[str, Any]]] = {}
        for r in con.execute(
            "SELECT media_path, language, status, attempts, last_attempt_at, provider, error, subtitle_path FROM attempts"
        ).fetchall():
            attempts_map.setdefault(r["media_path"], {})[r["language"]] = dict(r)

        movies: list[dict[str, Any]] = []
        series: dict[str, list[dict[str, Any]]] = {}
        variants = _skip_variants(skip_patterns)
        for r in rows:
            brief = _media_brief(
                r, attempts_map.get(r["path"], {}), skip_patterns,
                auto_skip_domestic=auto_skip_domestic, skip_variants_list=variants,
            )
            if r["kind"] == "episode":
                series.setdefault(_series_key(brief["title"]), []).append(brief)
            else:
                brief["card_id"] = r["path"]
                movies.append(brief)

        cards: list[dict[str, Any]] = []
        for card in movies:
            if _card_matches(card, q=q_norm, status=status, kind=kind, lang=lang):
                cards.append(card)
        for key, eps in series.items():
            eps.sort(key=lambda ep: (
                1 if ep["season"] is None else 0, ep["season"] if ep["season"] is not None else 0,
                1 if ep["episode"] is None else 0, ep["episode"] if ep["episode"] is not None else 0,
                ep["path"],
            ))
            card = _series_card(key, eps)
            if _card_matches(card, q=q_norm, status=status, kind=kind, lang=lang):
                cards.append(card)

        cards.sort(key=lambda c: (
            0 if c.get("missing") else 1,
            str(c.get("title") or "").casefold(),
            _year_int(c.get("year")),
            0 if c.get("is_series") else 1,
            str(c.get("card_id") or ""),
        ))
        total = len(cards)
        media_total = sum(len(c["episodes"]) if c.get("is_series") else 1 for c in cards)
        page = cards[offset: offset + limit] if limit and limit > 0 else []
        return {"total": total, "media_total": media_total, "items": page}

    return _db_read(db_path, fn) or {"total": 0, "media_total": 0, "items": []}


def _card_whitelist_members(db_path: str, card_id: str) -> list[dict[str, Any]]:
    """按卡片 ID 取成员媒体（电影=该路径；剧集=同剧名分组全部集数）用于操作跳过名单。"""
    def fn(con: sqlite3.Connection) -> list[dict[str, Any]]:
        if card_id.startswith("series:"):
            key = card_id[len("series:"):]
            rows = con.execute(
                "SELECT path, title, original_title FROM media WHERE kind='episode'"
            ).fetchall()
            return [dict(r) for r in rows if _series_key(r["title"]) == key]
        row = con.execute(
            "SELECT path, title, original_title FROM media WHERE path=?", (card_id,)
        ).fetchone()
        return [dict(row)] if row is not None else []

    return _db_read(db_path, fn) or []


def _card_skip_rule(card_id: str, members: list[dict[str, Any]], media_paths: list[str]) -> str:
    """计算卡片对应的跳过规则：电影用完整路径，剧集用剧集根目录（或片名兜底）。"""
    if not members:
        return ""
    if not card_id.startswith("series:"):
        return str(members[0]["path"])
    dirs = [os.path.dirname(str(m.get("path") or "")) for m in members if m.get("path")]
    common = ""
    try:
        if dirs:
            common = os.path.commonpath(dirs)
    except (ValueError, OSError):
        common = ""
    media_roots = {os.path.normpath(os.path.abspath(p)) for p in (media_paths or [])}
    if common:
        # 若集数都在同一季目录（Season 1 / S01 / 第1季 等），规则提到剧集根目录以跳过整部剧
        base_name = os.path.basename(common.rstrip(os.sep))
        if base_name and _season_from_dir(base_name) is not None:
            parent = os.path.dirname(common.rstrip(os.sep))
            if parent and parent != common:
                common = parent
    if common and common not in ("/", "") and os.path.normpath(os.path.abspath(common)) not in media_roots:
        return common
    return str(members[0].get("title") or "")


def _card_all_skipped(members: list[dict[str, Any]], patterns: list[str]) -> bool:
    return bool(members) and all(
        is_whitelisted_media(
            patterns,
            path=str(m.get("path") or ""),
            title=str(m.get("title") or ""),
            original_title=str(m.get("original_title") or ""),
        )
        for m in members
    )


def _read_item_detail(
    db_path: str, media_path: str, skip_patterns: Any = None, *, auto_skip_domestic: bool = False,
) -> Optional[dict[str, Any]]:
    def fn(con: sqlite3.Connection) -> Optional[dict[str, Any]]:
        row = con.execute("SELECT * FROM media WHERE path=?", (media_path,)).fetchone()
        if row is None:
            return None
        attempts = _attempts_by_path(con, media_path)
        detail_attempts = con.execute(
            "SELECT language, status, attempts, last_attempt_at, subtitle_path, provider, error "
            "FROM attempts WHERE media_path=? ORDER BY last_attempt_at DESC",
            (media_path,),
        ).fetchall()
        downloads = con.execute(
            "SELECT id, language, provider, source_id, release, subtitle_path, size_bytes, downloaded_at "
            "FROM downloads WHERE media_path=? ORDER BY id DESC LIMIT 20",
            (media_path,),
        ).fetchall()
        return {
            "item": _media_brief(
                row, attempts, skip_patterns, auto_skip_domestic=auto_skip_domestic,
            ),
            "attempts": [dict(r) for r in detail_attempts],
            "downloads": [dict(r) for r in downloads],
        }

    return _db_read(db_path, fn)


def _live_subtitle_files(media_path: str) -> list[dict[str, Any]]:
    directory = os.path.dirname(media_path) or "."
    base = os.path.splitext(os.path.basename(media_path))[0]
    prefix = base + "."
    try:
        entries = os.listdir(directory)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for name in entries:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in SUBTITLE_EXTENSIONS:
            continue
        if stem != base and not stem.startswith(prefix):
            continue
        try:
            size = os.path.getsize(os.path.join(directory, name))
        except OSError:
            size = 0
        out.append({"name": name, "size": size})
    out.sort(key=lambda x: x["name"])
    return out


_POSTER_EXT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_POSTER_DIR_NAMES = [
    "poster.jpg", "poster.jpeg", "poster.png", "poster.webp",
    "folder.jpg", "folder.jpeg", "folder.png", "folder.webp",
    "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
]
_MAX_POSTER_BYTES = 8 * 1024 * 1024


def _poster_allowed_roots(cfg: Config, media_path: str) -> list[str]:
    roots: list[str] = []
    for p in cfg.media_paths:
        try:
            roots.append(os.path.realpath(p))
        except OSError:
            pass
    try:
        roots.append(os.path.realpath(os.path.dirname(media_path)))
    except OSError:
        pass
    return roots


def _under_roots(real_path: str, roots: list[str]) -> bool:
    for root in roots:
        base = root.rstrip(os.sep)
        if real_path == base or real_path.startswith(base + os.sep):
            return True
    return False


def _find_poster(cfg: Config, db_path: str, media_path: str) -> Optional[str]:
    """为媒体条目查找本地海报图（poster.jpg/folder.jpg/cover.* 等），仅限媒体库快照内条目与合法目录。

    电影：同目录的 poster/folder/cover 或 `<文件名>-poster.*`；
    剧集：同目录 → 上一级（季目录/剧集子目录）→ 上两级（剧集根目录）依次查找 poster/folder/cover。
    """
    def fetch(con: sqlite3.Connection):
        return con.execute("SELECT path, kind FROM media WHERE path=?", (media_path,)).fetchone()

    row = _db_read(db_path, fetch)
    if row is None:
        return None
    kind = str(row["kind"] or "")
    real_media = os.path.realpath(media_path)
    stem = os.path.splitext(os.path.basename(real_media))[0]
    first_dir = os.path.dirname(real_media)
    dirs = [first_dir]
    if kind == "episode":
        parent = os.path.dirname(first_dir)
        if parent and parent != first_dir:
            dirs.append(parent)
        grand = os.path.dirname(parent)
        if grand and grand != parent:
            dirs.append(grand)
    roots = _poster_allowed_roots(cfg, media_path)
    for idx, base in enumerate(dirs):
        if not base or not os.path.isdir(base):
            continue
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        lower_map = {e.lower(): e for e in entries}
        candidates = []
        if idx == 0:
            candidates += [
                f"{stem}-poster.jpg", f"{stem}-poster.jpeg", f"{stem}-poster.png", f"{stem}-poster.webp",
                f"{stem}.jpg", f"{stem}.jpeg", f"{stem}.png", f"{stem}.webp",
            ]
        candidates += _POSTER_DIR_NAMES
        for name in candidates:
            actual = lower_map.get(name.lower())
            if not actual:
                continue
            real = os.path.realpath(os.path.join(base, actual))
            if not os.path.isfile(real) or not _under_roots(real, roots):
                continue
            if os.path.splitext(real)[1].lower() not in _POSTER_EXT_TYPES:
                continue
            try:
                size = os.path.getsize(real)
            except OSError:
                continue
            if 0 < size <= _MAX_POSTER_BYTES:
                return real
    return None


def _public_config(cfg: Config) -> dict[str, Any]:
    """给前端展示的配置摘要（绝不包含 Key / Token / 密码）。"""
    return {
        "version": __version__,
        "emby_url": cfg.emby_url,
        "emby_libraries": cfg.emby_libraries,
        "emby_path_mapping": [f"{src}={dst}" for src, dst in cfg.emby_path_mapping],
        "emby_refresh": cfg.emby_refresh,
        "emby_refresh_batch": cfg.emby_refresh_batch,
        "media_paths": cfg.media_paths,
        "subtitle_langs": cfg.subtitle_langs,
        "subtitle_providers": cfg.subtitle_providers,
        "providers_available": cfg.usable_provider_names(),
        "max_subs_per_item": cfg.max_subs_per_item,
        "scan_interval_minutes": cfg.scan_interval_minutes,
        "retry_no_result_hours": cfg.retry_no_result_hours,
        "retry_failed_minutes": cfg.retry_failed_minutes,
        "duration_tolerance": cfg.duration_tolerance,
        "ignore_unlabeled_subtitles": cfg.ignore_unlabeled_subtitles,
        "dry_run": cfg.dry_run,
        "db_path": cfg.db_path,
        "web_auth": bool(cfg.web_password),
        "configured": cfg.is_configured(),
        "watch_enabled": cfg.watch_enabled,
        "watch_interval_seconds": cfg.watch_interval_seconds,
        "primary_provider": cfg.subtitle_providers[0] if cfg.subtitle_providers else "",
        "backup_provider": cfg.subtitle_providers[1] if len(cfg.subtitle_providers) > 1 else "",
        "xunlei_api_url": cfg.xunlei_api_url,
        "assrt_api_base": cfg.assrt_api_base,
    }


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
def _test_target(cfg: Config, target: str, logger: logging.Logger) -> dict[str, Any]:
    """设置页的“测试连接”：用当前已保存配置测试 Emby / 迅雷 / 伪射手。"""
    from . import USER_AGENT
    from .emby import EmbyClient
    from .http import HttpClient
    from .providers.assrt import AssrtProvider
    from .providers.xunlei import XunleiProvider

    http = HttpClient(user_agent=USER_AGENT)
    try:
        if target == "emby":
            if not cfg.emby_url:
                return {"ok": False, "message": "未填写 Emby 地址"}
            if not cfg.emby_api_key:
                return {"ok": False, "message": "未填写 Emby API Key"}
            libs = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, logger).get_libraries()
            names = "、".join(str(l.get("Name") or l.get("ItemId")) for l in libs[:10]) or "无"
            return {"ok": True, "message": f"Emby 连接成功，媒体库: {names}"}
        if target == "xunlei":
            msg = XunleiProvider(http, logger, api_url=cfg.xunlei_api_url, duration_tolerance=cfg.duration_tolerance).check()
            return {"ok": True, "message": msg}
        if target == "assrt":
            if not cfg.assrt_token:
                return {"ok": False, "message": "未填写伪射手 Token"}
            msg = AssrtProvider(
                cfg.assrt_token, http, logger,
                api_base=cfg.assrt_api_base, requests_per_minute=cfg.assrt_requests_per_minute,
            ).check()
            return {"ok": True, "message": msg}
        return {"ok": False, "message": f"未知测试目标: {target}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def make_handler(store: SettingsStore, status: Optional[LiveStatus], logger: logging.Logger, op_lock: Optional[threading.Lock] = None):
    op_lock = op_lock or threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "EmbySubtitleDashboard/" + __version__
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            logger.debug("web: " + fmt, *args)

        def _authorized(self, cfg: Config) -> bool:
            if not cfg.web_password:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                raw = base64.b64decode(header[6:].strip()).decode("utf-8")
                user, _, pw = raw.partition(":")
            except Exception:
                return False
            return hmac.compare_digest(user, cfg.web_username) and hmac.compare_digest(pw, cfg.web_password)

        def _send(self, code: int, body: bytes, content_type: str, extra: Optional[dict[str, str]] = None, cache_control: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj: Any, code: int = 200) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _read_json(self) -> Optional[dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if length <= 0:
                return {}
            if length > 32 * 1024 * 1024:  # 上传字幕以 base64 传输，上限远大于 20MB 文件
                return None
            try:
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError, OSError):
                return None
            return data if isinstance(data, dict) else None

        def _route(self) -> None:
            cfg = store.get()  # 每次请求读取最新配置（页面保存设置后无需重启立即生效）
            if not self._authorized(cfg):
                self._send(401, b"Unauthorized", "text/plain; charset=utf-8",
                           {"WWW-Authenticate": 'Basic realm="emby-subtitle"'})
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=False)

            def p(name: str, default: str = "") -> str:
                vals = qs.get(name)
                return vals[0].strip() if vals else default

            def as_int(name: str, default: int, lo: int, hi: int) -> int:
                try:
                    val = int(p(name, str(default)))
                except ValueError:
                    val = default
                return max(lo, min(hi, val))

            if self.command in ("GET", "HEAD"):
                if path in ("/", "/index.html"):
                    try:
                        html = _WEBUI_PATH.read_bytes()
                    except OSError:
                        html = "<!doctype html><meta charset='utf-8'><h1>webui.html 缺失</h1>".encode("utf-8")
                    self._send(200, html, "text/html; charset=utf-8")
                    return
                if path == "/favicon.ico":
                    self._send(204, b"", "image/x-icon")
                    return
                if path == "/api/health":
                    self._json({"ok": True, "version": __version__})
                    return
                if path == "/api/poster":
                    poster = _find_poster(cfg, cfg.db_path, p("path"))
                    if poster is None:
                        self._send(404, b"", "image/jpeg")
                        return
                    try:
                        with open(poster, "rb") as f:
                            img = f.read(_MAX_POSTER_BYTES + 1)
                    except OSError:
                        self._send(404, b"", "image/jpeg")
                        return
                    if not img or len(img) > _MAX_POSTER_BYTES:
                        self._send(404, b"", "image/jpeg")
                        return
                    ctype = _POSTER_EXT_TYPES.get(os.path.splitext(poster)[1].lower(), "application/octet-stream")
                    self._send(200, img, ctype, cache_control="public, max-age=3600")
                    return
                if path == "/api/settings":
                    self._json(store.public())
                    return
                if path == "/api/status":
                    overview = _read_overview(cfg.db_path)
                    self._json({
                        "version": __version__,
                        "now": time.time(),
                        "live": status.snapshot() if status is not None else None,
                        "config": _public_config(cfg),
                        "totals": overview["totals"],
                        "by_status": overview["by_status"],
                        "by_provider": overview["by_provider"],
                        "by_language": overview["by_language"],
                        "runs": overview["runs"],
                        "library": _library_summary(
                            cfg.db_path, skip_patterns=cfg.subtitle_skip_whitelist,
                            auto_skip_domestic=cfg.auto_skip_domestic,
                        ),
                    })
                    return
                if path == "/api/library":
                    result = _read_library(
                        cfg.db_path, q=p("q"), status=p("status", "missing"), kind=p("kind"), lang=p("lang"),
                        limit=as_int("limit", 20, 1, _MAX_LIMIT), offset=as_int("offset", 0, 0, 10**9),
                        skip_patterns=cfg.subtitle_skip_whitelist,
                        auto_skip_domestic=cfg.auto_skip_domestic,
                    )
                    result["summary"] = _library_summary(
                        cfg.db_path, skip_patterns=cfg.subtitle_skip_whitelist,
                        auto_skip_domestic=cfg.auto_skip_domestic,
                    )
                    self._json(result)
                    return
                if path == "/api/item":
                    media_path = p("path")
                    detail = _read_item_detail(
                        cfg.db_path, media_path, cfg.subtitle_skip_whitelist,
                        auto_skip_domestic=cfg.auto_skip_domestic,
                    )
                    if detail is None:
                        self._json({"error": "not found", "message": "媒体条目不存在"}, 404)
                        return
                    detail["subtitle_files"] = _live_subtitle_files(media_path)
                    self._json(detail)
                    return
                if path == "/api/downloads":
                    self._json(_read_downloads(
                        cfg.db_path, q=p("q"), language=p("language"), provider=p("provider"),
                        limit=as_int("limit", 30, 1, _MAX_LIMIT), offset=as_int("offset", 0, 0, 10**9),
                    ))
                    return
                if path == "/api/attempts":
                    self._json(_read_attempts(
                        cfg.db_path, q=p("q"), status=p("status"), language=p("language"),
                        limit=as_int("limit", 30, 1, _MAX_LIMIT), offset=as_int("offset", 0, 0, 10**9),
                    ))
                    return
                self._json({"error": "not found"}, 404)
                return

            if self.command == "POST":
                if path == "/api/settings":
                    body = self._read_json()
                    if body is None:
                        self._json({"ok": False, "message": "请求体不是有效 JSON"}, 400)
                        return
                    with op_lock:
                        try:
                            saved = store.update(body)
                        except ConfigError as e:
                            self._json({"ok": False, "message": str(e)})
                            return
                    if status is not None:
                        status.trigger_event.set()  # 唤醒常驻循环：用新配置立即同步（并重启监听）
                    logger.info("设置已通过页面保存并立即生效")
                    self._json({"ok": True, "message": "设置已保存并立即生效，已触发同步", "settings": saved})
                    return
                if path == "/api/library/skip":
                    body = self._read_json()
                    if body is None:
                        self._json({"ok": False, "message": "请求体不是有效 JSON"}, 400)
                        return
                    card_id = str(body.get("card_id") or "").strip()
                    want_skip = bool(body.get("skip"))
                    if not card_id:
                        self._json({"ok": False, "message": "缺少 card_id"}, 400)
                        return
                    with op_lock:
                        cur = store.get()
                        members = _card_whitelist_members(cur.db_path, card_id)
                        if not members:
                            self._json({"ok": False, "message": "媒体条目不存在或已被移除"}, 404)
                            return
                        rule = _card_skip_rule(card_id, members, cur.media_paths)
                        patterns = list(cur.subtitle_skip_whitelist or [])
                        if want_skip:
                            if rule and rule not in patterns:
                                patterns.append(rule)
                        else:
                            patterns = [x for x in patterns if x != rule]
                        try:
                            saved = store.update({"subtitle_skip_whitelist": patterns})
                        except ConfigError as e:
                            self._json({"ok": False, "message": str(e)})
                            return
                        still_skipped = _card_all_skipped(members, patterns)
                        if want_skip:
                            msg = "已设置跳过字幕搜索（下次同步生效）"
                        elif still_skipped:
                            msg = "已移除卡片规则，但仍被设置页名单中的其它关键词命中"
                        else:
                            msg = "已恢复字幕搜索"
                        logger.info("媒体库卡片(%s) %s，规则: %s", card_id, "加入跳过名单" if want_skip else "移出跳过名单", rule)
                    self._json({"ok": True, "skipped": still_skipped, "rule": rule, "message": msg, "settings": saved})
                    return
                if path == "/api/settings/test":
                    body = self._read_json()
                    if body is None:
                        self._json({"ok": False, "message": "请求体不是有效 JSON"}, 400)
                        return
                    target = str(body.get("target") or "").strip().lower()
                    self._json(_test_target(cfg, target, logger))
                    return
                if path == "/api/trigger":
                    body = self._read_json()
                    if body is None:
                        self._json({"ok": False, "message": "请求体无效"}, 400)
                        return
                    if status is None:
                        self._json({"ok": False, "message": "当前进程未启用面板状态，无法触发"}, 400)
                        return
                    snap = status.snapshot()
                    if snap.get("phase") in ("discovering", "syncing"):
                        self._json({"ok": False, "message": "正在同步中，请等待本轮结束"})
                        return
                    status.trigger_event.set()
                    msg = "已请求立即同步" if snap.get("phase") == "sleeping" else "已请求同步，稍后开始"
                    self._json({"ok": True, "message": msg})
                    return
                if path in ("/api/item/retry", "/api/item/search", "/api/item/download", "/api/item/upload"):
                    body = self._read_json()
                    if body is None:
                        self._json({"ok": False, "message": "请求体不是有效 JSON"}, 400)
                        return
                    media_path = body.get("path")
                    if not isinstance(media_path, str) or not media_path.strip():
                        self._json({"ok": False, "message": "缺少媒体路径 path"}, 400)
                        return
                    media_path = media_path.strip()

                    def sval(key: str) -> str:
                        val = body.get(key)
                        return val.strip() if isinstance(val, str) else ""

                    try:
                        with op_lock:
                            if path == "/api/item/retry":
                                result = manual.retry_item(cfg, logger, media_path)
                            elif path == "/api/item/search":
                                language = sval("language")
                                if not language:
                                    result = {"ok": False, "message": "请选择搜索语言"}
                                else:
                                    result = manual.search_item(cfg, logger, media_path, language, sval("keyword") or None)
                            elif path == "/api/item/download":
                                language = sval("language")
                                provider_name = sval("provider")
                                candidate_id = sval("candidate_id")
                                if not language or not provider_name or not candidate_id:
                                    result = {"ok": False, "message": "缺少 language / provider / candidate_id 参数"}
                                else:
                                    result = manual.download_candidate(
                                        cfg, logger, media_path, language, provider_name, candidate_id,
                                        sval("keyword") or None,
                                    )
                            else:
                                language = sval("language")
                                filename = sval("filename")
                                content_b64 = body.get("content_base64") if isinstance(body.get("content_base64"), str) else ""
                                if not language or not filename or not content_b64:
                                    result = {"ok": False, "message": "缺少 language / filename / 字幕文件内容"}
                                else:
                                    result = manual.upload_subtitle(cfg, logger, media_path, language, filename, content_b64)
                    except Exception as e:  # 防御：任何异常都反馈给前端
                        logger.exception("手动操作异常: %s", path)
                        result = {"ok": False, "message": f"操作异常: {e}"}
                    self._json(result)
                    return
                self._json({"error": "not found"}, 404)
                return

            self._json({"error": "method not allowed"}, 405)

        do_GET = _route
        do_HEAD = _route
        do_POST = _route

    return Handler


class DashboardServer:
    def __init__(self, server: ThreadingHTTPServer, thread: threading.Thread):
        self._server = server
        self._thread = thread

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        host, port = self._server.server_address[0], self._server.server_address[1]
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        return f"http://{host}:{port}"

    def stop(self) -> None:
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        try:
            self._thread.join(timeout=3)
        except Exception:
            pass


def start_dashboard(
    store_or_cfg: Any,
    status: LiveStatus,
    logger: logging.Logger,
    *,
    port: Optional[int] = None,
) -> Optional[DashboardServer]:
    """启动后台 Web 面板。port 仅用于测试（传 0 取随机端口）；失败只记录日志并返回 None。

    store_or_cfg 可以是 SettingsStore（页面保存设置后即时生效）或 Config（自动包装为 SettingsStore）。
    """
    store = store_or_cfg if isinstance(store_or_cfg, SettingsStore) else SettingsStore(store_or_cfg.db_path, store_or_cfg)
    cfg = store.get()
    if not cfg.web_enabled and port is None:
        return None
    bind_port = cfg.web_port if port is None else port
    try:
        server = ThreadingHTTPServer((cfg.web_host, bind_port), make_handler(store, status, logger))
    except OSError as e:
        logger.error("Web 控制台启动失败（%s:%d）: %s", cfg.web_host, bind_port, e)
        return None
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.3}, name="dashboard", daemon=True)
    thread.start()
    dash = DashboardServer(server, thread)
    logger.info("Web 控制台已启动: %s%s", dash.url, "（已启用 Basic Auth，用户名: %s）" % cfg.web_username if cfg.web_password else "（未启用登录保护）")
    return dash
