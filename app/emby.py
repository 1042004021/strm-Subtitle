"""Emby API 客户端（仅标准库）。"""
from __future__ import annotations

import logging
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from .http import HttpClient, HttpError
from .models import EmbyError, MediaItem
from .naming import normalize_emby_stream_language

_ITEM_FIELDS = "Path,MediaSources,MediaStreams,ProviderIds,ProductionYear,OriginalTitle,RunTimeTicks"
_SERIES_FIELDS = "ProviderIds,OriginalTitle,Name"
_PAGE_SIZE = 200
_SKIP_COLLECTION_TYPES = {"music", "books", "boxsets", "playlists", "musicvideos", "homevideos", "trailers"}


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _norm_imdb(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s.startswith("tt"):
        s = s[2:]
    return str(int(s)) if s.isdigit() else None


def _norm_tmdb(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    return str(int(s)) if s.isdigit() else None


class EmbyClient:
    def __init__(self, base_url: str, api_key: str, http: HttpClient, logger: Optional[logging.Logger] = None):
        self.base_url = self._normalize_base(base_url)
        self.api_key = api_key
        self.http = http
        self.logger = logger or logging.getLogger(__name__)

    @staticmethod
    def _normalize_base(url: str) -> str:
        url = (url or "").strip().rstrip("/")
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        if not path:
            path = "/emby"
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    # ------------------------------------------------------------------
    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        headers = {"X-Emby-Token": self.api_key, "Accept": "application/json"}
        try:
            resp = self.http.request("GET", f"{self.base_url}{path}", params=params, headers=headers, retries=2)
        except HttpError as e:
            if e.status == 401:
                raise EmbyError("Emby 认证失败（401），请检查 EMBY_API_KEY") from e
            if e.status == 403:
                raise EmbyError("Emby 拒绝访问（403），请确认 API Key 权限") from e
            if e.status == 404:
                raise EmbyError(f"Emby 接口不存在（404）: {path}，请检查 EMBY_URL（例如 http://IP:8096）") from e
            detail = e.body[:200].decode("utf-8", "replace").strip() if e.body else ""
            raise EmbyError(f"Emby 请求失败（{e}）: {path}" + (f" - {detail}" if detail else "")) from e
        try:
            return resp.json()
        except ValueError as e:
            raise EmbyError("Emby 返回了非 JSON 数据，请检查 EMBY_URL 是否正确") from e

    def _post(self, path: str) -> None:
        headers = {"X-Emby-Token": self.api_key, "Accept": "application/json"}
        try:
            self.http.request("POST", f"{self.base_url}{path}", headers=headers, retries=1)
        except HttpError as e:
            raise EmbyError(f"Emby 请求失败（{e}）: {path}") from e

    # ------------------------------------------------------------------
    def get_libraries(self) -> list[dict]:
        data = self._get("/Library/VirtualFolders")
        if isinstance(data, dict):
            data = data.get("Items") or data.get("items") or []
        if not isinstance(data, list):
            raise EmbyError("Emby 媒体库列表格式异常")
        return [x for x in data if isinstance(x, dict)]

    def refresh_library(self) -> None:
        """触发 Emby 扫描媒体库（让新下载的外挂字幕被识别）。"""
        self._post("/Library/Refresh")

    def get_media_items(self, library_filter: Optional[list[str]] = None) -> list[MediaItem]:
        """获取电影/剧集条目（含 MediaStreams 中已有的字幕语言）。"""
        libraries = self.get_libraries()
        selected = self._select_libraries(libraries, library_filter or [])
        if self.logger:
            self.logger.debug("Emby 媒体库: %s", ", ".join(f"{lib.get('Name')}({lib.get('CollectionType') or 'mixed'})" for lib in selected) or "无")

        raw_items: list[dict] = []
        for lib in selected:
            ctype = str(lib.get("CollectionType") or "").lower()
            if ctype in _SKIP_COLLECTION_TYPES:
                continue
            parent_id = lib.get("ItemId") or lib.get("Id")
            if not parent_id:
                continue
            fetched = self._fetch_paged("Movie,Episode", str(parent_id), _ITEM_FIELDS)
            raw_items.extend(fetched)

        if not raw_items and selected and not library_filter:
            # 兜底：个别 Emby 版本按媒体库 ParentId 查询的返回为空，退回全局查询
            # （显式指定了 EMBY_LIBRARIES 时不回退，避免处理到未选择的媒体库）
            self.logger.debug("按媒体库查询无结果，尝试全局 /Items 查询")
            raw_items = self._fetch_paged("Movie,Episode", None, _ITEM_FIELDS)

        series_map: dict[str, dict] = {}
        has_episodes = any(str(it.get("Type") or "").lower() == "episode" for it in raw_items)
        if has_episodes:
            try:
                series_list = self._fetch_paged("Series", None, _SERIES_FIELDS)
                for s in series_list:
                    sid = str(s.get("Id") or "")
                    if sid:
                        series_map[sid] = s
            except EmbyError as e:
                self.logger.warning("获取 Emby 剧集系列信息失败（不影响主流程，剧集将仅用标题搜索）: %s", e)

        records: list[MediaItem] = []
        for raw in raw_items:
            item = self._to_media_item(raw, series_map)
            if item is not None:
                records.append(item)
        return records

    # ------------------------------------------------------------------
    @staticmethod
    def _select_libraries(libraries: list[dict], wanted: list[str]) -> list[dict]:
        wanted_clean = [w.strip() for w in wanted if w and w.strip()]
        if not wanted_clean:
            return libraries
        names = {w.lower() for w in wanted_clean}
        ids = set(wanted_clean)
        matched = [
            lib for lib in libraries
            if str(lib.get("Name") or "").lower() in names or str(lib.get("ItemId") or lib.get("Id") or "") in ids
        ]
        matched_names = {str(lib.get("Name") or "").lower() for lib in matched}
        matched_ids = {str(lib.get("ItemId") or lib.get("Id") or "") for lib in matched}
        missing = [w for w in wanted_clean if w.lower() not in matched_names and w not in matched_ids]
        if missing:
            available = ", ".join(str(lib.get("Name") or lib.get("ItemId") or "?") for lib in libraries) or "无"
            raise EmbyError(f"EMBY_LIBRARIES 指定的媒体库不存在: {', '.join(missing)}；可用媒体库: {available}")
        return matched

    def _fetch_paged(self, item_types: str, parent_id: Optional[str], fields: str) -> list[dict]:
        collected: list[dict] = []
        start = 0
        total: Optional[int] = None
        for _ in range(250):  # 最多 5 万条，防止异常分页导致死循环
            params: dict[str, Any] = {
                "Recursive": "true",
                "IncludeItemTypes": item_types,
                "Fields": fields,
                "Limit": _PAGE_SIZE,
                "StartIndex": start,
            }
            if parent_id:
                params["ParentId"] = parent_id
            data = self._get("/Items", params)
            if not isinstance(data, dict):
                raise EmbyError("Emby /Items 返回格式异常")
            items = data.get("Items") or []
            if not isinstance(items, list):
                break
            page = [x for x in items if isinstance(x, dict)]
            collected.extend(page)
            if total is None:
                total = _as_int(data.get("TotalRecordCount"))
            start += len(items)
            if not items:
                break
            if total is not None and start >= total:
                break
            if len(collected) >= 50000:
                self.logger.warning("Emby 条目数量超过 50000，已截断")
                break
        return collected

    def _to_media_item(self, raw: dict, series_map: dict[str, dict]) -> Optional[MediaItem]:
        itype = str(raw.get("Type") or "").lower()
        if itype not in ("movie", "episode"):
            return None
        path = raw.get("Path")
        if not isinstance(path, str) or not path.strip():
            path = None
            sources = raw.get("MediaSources")
            if isinstance(sources, list):
                for ms in sources:
                    if isinstance(ms, dict) and isinstance(ms.get("Path"), str) and ms.get("Path").strip():
                        path = ms["Path"]
                        break
        if not path:
            return None
        path = path.strip()

        provider_ids = raw.get("ProviderIds") if isinstance(raw.get("ProviderIds"), dict) else {}
        pid = {str(k).lower(): v for k, v in provider_ids.items() if v not in (None, "")}
        ticks = _as_int(raw.get("RunTimeTicks"))
        duration_ms = ticks // 10000 if ticks and ticks > 0 else None
        existing, unlabeled = self._parse_streams(raw)
        emby_id = str(raw.get("Id") or "") or None

        if itype == "movie":
            title = str(raw.get("Name") or "").strip()
            original = str(raw.get("OriginalTitle") or "").strip() or None
            if original == title:
                original = None
            return MediaItem(
                path=path,
                kind="movie",
                title=title,
                year=_as_int(raw.get("ProductionYear")),
                original_title=original,
                imdb_id=_norm_imdb(pid.get("imdb")),
                tmdb_id=_norm_tmdb(pid.get("tmdb")),
                duration_ms=duration_ms,
                emby_id=emby_id,
                emby_existing=existing,
                emby_unlabeled=unlabeled,
                meta_source="emby",
            )

        # episode
        series_id = str(raw.get("SeriesId") or "")
        srec = series_map.get(series_id) or {}
        s_pids_raw = srec.get("ProviderIds") if isinstance(srec.get("ProviderIds"), dict) else {}
        s_pid = {str(k).lower(): v for k, v in s_pids_raw.items() if v not in (None, "")}
        title = str(raw.get("SeriesName") or srec.get("Name") or "").strip()
        original = str(srec.get("OriginalTitle") or "").strip() or None
        if original == title:
            original = None
        return MediaItem(
            path=path,
            kind="episode",
            title=title,
            year=_as_int(raw.get("ProductionYear")),
            season=_as_int(raw.get("ParentIndexNumber")),
            episode=_as_int(raw.get("IndexNumber")),
            original_title=original,
            imdb_id=_norm_imdb(pid.get("imdb")),
            tmdb_id=_norm_tmdb(pid.get("tmdb")),
            duration_ms=duration_ms,
            emby_id=emby_id,
            emby_existing=existing,
            emby_unlabeled=unlabeled,
            meta_source="emby",
        )

    @staticmethod
    def _parse_streams(raw: dict) -> tuple[set[str], bool]:
        existing: set[str] = set()
        unlabeled = False
        streams: list[dict] = []
        top = raw.get("MediaStreams")
        if isinstance(top, list):
            streams.extend(x for x in top if isinstance(x, dict))
        for src in raw.get("MediaSources") or []:
            if isinstance(src, dict) and isinstance(src.get("MediaStreams"), list):
                streams.extend(x for x in src["MediaStreams"] if isinstance(x, dict))
        for st in streams:
            if str(st.get("Type") or "").lower() != "subtitle":
                continue
            tok = normalize_emby_stream_language(st)
            if tok:
                existing.add(tok)
            elif st.get("IsExternal"):
                unlabeled = True
        return existing, unlabeled
