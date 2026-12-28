"""迅雷字幕源（迅雷看看公开接口，无需账号）。

接口：GET https://api-shoulei-ssl.xunlei.com/oracle/subtitle?gcid=&cid=&name=<片名或文件名>
返回 code=0 时 data 为字幕列表：name / simple_name / ext / url / languages / duration(ms) ...
按标题/文件名检索，天然支持 .strm 文件（无需读取视频内容计算 CID）。
"""
from __future__ import annotations

import logging
import os
import re
from collections import OrderedDict
from typing import Any, Optional

from ..http import HttpClient, HttpError
from ..models import (
    DownloadedSubtitle,
    DownloadError,
    MediaItem,
    SubtitleCandidate,
    SubtitleProviderError,
)
from ..naming import (
    ALLOWED_SUBTITLE_EXTS,
    extract_season_episode,
    extract_years,
    existing_tokens_satisfy,
    is_meaningful_name,
    normalize_existing_language,
    normalize_title,
)
from .base import SubtitleProvider

XUNLEI_API_URL = "https://api-shoulei-ssl.xunlei.com/oracle/subtitle"
MAX_SUBTITLE_BYTES = 20 * 1024 * 1024
_CACHE_MAX = 512
_FORMAT_BONUS = {"srt": 3.0, "vtt": 2.0, "ass": 1.5, "ssa": 1.0, "sub": 0.5}
_UNKNOWN_LANG_MARKERS = ("未知", "其他", "其它", "unknown", "other")
_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+", re.IGNORECASE)


def _simple_title(simple_name: str) -> str:
    """simple_name 形如 '简体[SRT]盗梦空间(2010)'，去掉开头语言/格式标签。"""
    s = str(simple_name or "")
    if "[" in s and "]" in s:
        s = s.split("]", 1)[1]
    return s


def _title_match(item: MediaItem, texts: tuple[str, ...]) -> bool:
    """校验候选是否真的对应目标影片/剧集。

    迅雷按片名搜索不到时可能返回同集数的其它剧集（例如任意剧的 S01E10），
    所以用标题 token 覆盖率做一次校验（标题的 60% 词元需出现在候选的
    simple_name / name 中；中西文混合标题也能处理）。
    """
    targets = [
        t for t in (item.title, item.original_title, *(getattr(item, "title_aliases", []) or []))
        if t and t.strip()
    ]
    if not targets:
        return True
    cand_text = " ".join(x for x in texts if x)
    if not cand_text:
        return False
    cand_norm = normalize_title(cand_text)
    cand_tokens = set(tok.lower() for tok in _TITLE_TOKEN_RE.findall(cand_text))
    for target in targets:
        t_norm = normalize_title(target)
        if t_norm and t_norm in cand_norm:
            return True
        toks = [tok.lower() for tok in _TITLE_TOKEN_RE.findall(target)]
        if not toks:
            continue
        hit = 0
        for tok in toks:
            if tok in cand_tokens:
                hit += 1
            elif len(tok) >= 3 and tok in cand_norm:
                hit += 1
            elif len(tok) >= 2 and any("\u4e00" <= ch <= "\u9fff" for ch in tok) and tok in cand_norm:
                hit += 1
        if hit / len(toks) >= 0.6:
            return True
    return False


def _tag_tokens(tag: str) -> set[str]:
    """解析单个语言标签，如 '简体'、'英语'、'简英'、'简体&英语' -> 规范化 token 集合。"""
    p = str(tag or "").strip().lower()
    out: set[str] = set()
    if not p:
        return out
    if any(marker in p for marker in _UNKNOWN_LANG_MARKERS):
        return out
    if "简" in p or p in ("chs", "zh-cn", "zh-hans", "hans", "sc", "cn"):
        out.add("zh-cn")
    if "繁" in p or p in ("cht", "zh-tw", "zh-hant", "hant", "tc", "tw"):
        out.add("zh-tw")
    if "粤" in p or "粵" in p or p in ("zh-ca", "yue", "cantonese"):
        out.add("zh-ca")
    if "双" in p or "雙" in p:
        out.add("zh")
    if "英" in p or p in ("en", "eng", "english"):
        out.add("en")
    if "日" in p or p in ("ja", "jp", "jpn", "japanese"):
        out.add("ja")
    if "韩" in p or "韓" in p or p in ("ko", "kr", "kor", "korean"):
        out.add("ko")
    if not out:
        tok = normalize_existing_language(p)
        if tok and tok != "zh":
            out.add(tok)
    return out


def parse_xunlei_languages(languages: Any, simple_name: str = "", name: str = "") -> set[str]:
    """解析迅雷返回的语言信息（languages 数组 + simple_name 前缀 + 文件名兜底）。"""
    tokens: set[str] = set()
    if isinstance(languages, (list, tuple)):
        for entry in languages:
            for piece in re.split(r"[&＆+/|,，、\s]+", str(entry or "")):
                tokens |= _tag_tokens(piece)
    elif isinstance(languages, str):
        for piece in re.split(r"[&＆+/|,，、\s]+", languages):
            tokens |= _tag_tokens(piece)
    if not tokens:
        simple = str(simple_name or "")
        if "[" in simple:
            prefix = simple.split("[", 1)[0]
            for piece in re.split(r"[&＆+/|,，、\s]+", prefix):
                tokens |= _tag_tokens(piece)
    if not tokens and name:
        # 最后兜底：从文件名中识别常见语言标记（chs/cht/eng/简体/繁体/简英...）
        low = str(name).lower()
        if re.search(r"(?<![a-z])(?:chs|zhs|zh-cn|zh-hans)(?![a-z])", low) or "简体" in low or "简中" in low:
            tokens.add("zh-cn")
        if re.search(r"(?<![a-z])(?:cht|zht|zh-tw|zh-hant)(?![a-z])", low) or "繁体" in low or "繁體" in low or "繁中" in low:
            tokens.add("zh-tw")
        if "简英" in low or "繁英" in low or any(k in low for k in ("英文", "英语", "英語")):
            tokens.add("en")
        if re.search(r"(?<![a-z])(?:eng|english)(?![a-z])", low):
            tokens.add("en")
        if any(k in low for k in ("日文", "日语", "日語")):
            tokens.add("ja")
        if any(k in low for k in ("韩文", "韩语", "韓文", "韓語")):
            tokens.add("ko")
    return tokens


def _to_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


class XunleiProvider(SubtitleProvider):
    name = "xunlei"

    def __init__(
        self,
        http: HttpClient,
        logger: logging.Logger,
        *,
        api_url: str = XUNLEI_API_URL,
        duration_tolerance: float = 0.15,
        max_queries: int = 3,
    ):
        self.http = http
        self.logger = logger
        self.api_url = api_url
        self.duration_tolerance = duration_tolerance
        self.max_queries = max_queries
        self._cache: "OrderedDict[str, list[dict]]" = OrderedDict()

    # ------------------------------------------------------------------
    def check(self) -> str:
        rows = self._fetch("Inception.2010.1080p.BluRay.x264.mkv", use_cache=False)
        if not rows:
            raise SubtitleProviderError("迅雷字幕接口返回空数据")
        return f"迅雷字幕接口可用（测试查询返回 {len(rows)} 条）"

    def _fetch(self, query: str, *, use_cache: bool = True) -> list[dict]:
        query = (query or "").strip()
        if not query:
            return []
        if use_cache and query in self._cache:
            self._cache.move_to_end(query)
            return self._cache[query]
        try:
            resp = self.http.request(
                "GET",
                self.api_url,
                params={"gcid": "", "cid": "", "name": query},
                headers={"Accept": "application/json"},
                retries=2,
            )
        except HttpError as e:
            raise SubtitleProviderError(f"迅雷接口请求失败: {e}") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise SubtitleProviderError("迅雷接口返回非 JSON 数据") from e
        if not isinstance(data, dict):
            raise SubtitleProviderError("迅雷接口返回格式异常")
        code = data.get("code", 0)
        if code not in (0, "0"):
            raise SubtitleProviderError(f"迅雷接口返回错误 code={code!r} result={data.get('result')!r}")
        raw_rows = data.get("data") or []
        rows = [
            row for row in raw_rows
            if isinstance(row, dict) and isinstance(row.get("url"), str) and row.get("url")
        ] if isinstance(raw_rows, list) else []
        if use_cache:
            self._cache[query] = rows
            while len(self._cache) > _CACHE_MAX:
                self._cache.popitem(last=False)
        return rows

    def _queries(self, item: MediaItem) -> list[str]:
        queries: list[str] = []

        def add(q: str) -> None:
            q = (q or "").strip()
            if q and q not in queries:
                queries.append(q)

        base = os.path.basename(item.path)
        stem = os.path.splitext(base)[0]
        # 文件名包含足够标题信息时优先用完整文件名（保留压制组/集数，匹配更准）
        if is_meaningful_name(stem):
            add(base)
        if item.kind == "episode" and item.season is not None and item.episode is not None:
            se = f"S{item.season:02d}E{item.episode:02d}"
            for title in (item.title, item.original_title):
                if title:
                    add(f"{title} {se}")
        else:
            for title in (item.title, item.original_title):
                if not title:
                    continue
                if item.year:
                    add(f"{title} {item.year}")
                add(title)
        return queries[: self.max_queries]

    # ------------------------------------------------------------------
    def search(self, item: MediaItem, language: str) -> list[SubtitleCandidate]:
        last_err: Optional[SubtitleProviderError] = None
        for query in self._queries(item):
            try:
                rows = self._fetch(query)
            except SubtitleProviderError as e:
                last_err = e
                break
            candidates = self._build_candidates(rows, item, language)
            if candidates:
                self.logger.debug("迅雷查询 %r 命中 %d 条候选 [%s] %s", query, len(candidates), language, item.label)
                return candidates
            self.logger.debug("迅雷查询 %r 无符合条件候选 [%s] %s（原始 %d 条）", query, language, item.label, len(rows))
        if last_err is not None:
            raise last_err
        return []

    def _build_candidates(self, rows: list[dict], item: MediaItem, language: str) -> list[SubtitleCandidate]:
        total = len(rows)
        tolerance = self.duration_tolerance
        out: list[SubtitleCandidate] = []
        seen: set[str] = set()
        for idx, row in enumerate(rows):
            url = str(row.get("url") or "")
            if not url or url in seen:
                continue
            name = str(row.get("name") or row.get("sname") or "")
            simple = str(row.get("simple_name") or "")
            ext = str(row.get("ext") or "").strip().lower().lstrip(".")
            if not ext:
                ext = os.path.splitext(name)[1].lower().lstrip(".") or os.path.splitext(url.split("?", 1)[0])[1].lower().lstrip(".")
            if ext not in ALLOWED_SUBTITLE_EXTS:
                continue

            tokens = parse_xunlei_languages(row.get("languages"), simple, name)
            if not tokens:
                continue  # 语言未知，无法确认是目标语言，不冒险下载
            if not existing_tokens_satisfy(language, tokens):
                continue

            # 标题校验：防止宽泛查询 / 无结果时迅雷返回同集数的其它剧集或无关影片
            if not _title_match(item, (_simple_title(simple), name)):
                continue

            # 电影：simple_name 中明确标注了年份且与目标不一致时剔除
            if item.kind == "movie" and item.year:
                years = extract_years(simple)
                if years and all(abs(y - item.year) > 1 for y in years):
                    continue

            # 剧集：必须能从候选名称确认集数一致（防止“Show”这类宽泛查询串集）
            if item.kind == "episode":
                cs, ce = extract_season_episode(f"{simple} {name}")
                if ce is None:
                    continue
                if item.episode is not None and ce != item.episode:
                    continue
                if item.season is not None and cs is not None and cs != item.season:
                    continue

            # 时长校验（过滤预告、花絮、错配版本）
            duration = _to_int(row.get("duration"))
            closeness = 0.0
            if tolerance > 0 and item.duration_ms and duration and duration > 0:
                diff = abs(duration - item.duration_ms) / item.duration_ms
                limit = max(90_000 / item.duration_ms, tolerance)
                if diff > limit:
                    continue
                closeness = max(0.0, 1.0 - diff / limit)

            bilingual = bool(tokens & {"zh-cn", "zh-tw", "zh", "zh-ca"}) and bool(tokens & {"en", "ja", "ko"})
            score = 10.0 * (1.0 - idx / max(total, 1))
            score += _FORMAT_BONUS.get(ext, 0.0)
            if bilingual and language.startswith("zh"):
                score += 1.5
            score += closeness * 3.0

            seen.add(url)
            out.append(
                SubtitleCandidate(
                    provider=self.name,
                    candidate_id=str(row.get("gcid") or row.get("cid") or url),
                    language=language,
                    title=simple or name,
                    format=ext,
                    score=score,
                    release=name,
                    meta={
                        "url": url,
                        "gcid": str(row.get("gcid") or ""),
                        "cid": str(row.get("cid") or ""),
                        "duration": duration,
                        "languages": list(row.get("languages") or []) if isinstance(row.get("languages"), (list, tuple)) else [],
                    },
                )
            )
        out.sort(key=lambda c: c.score, reverse=True)
        return out

    # ------------------------------------------------------------------
    def download(self, candidate: SubtitleCandidate) -> DownloadedSubtitle:
        url = str(candidate.meta.get("url") or "")
        if not url.lower().startswith(("http://", "https://")):
            raise DownloadError("迅雷候选缺少有效的下载地址")
        try:
            resp = self.http.request("GET", url, headers={"Accept": "*/*"}, retries=2)
        except HttpError as e:
            raise DownloadError(f"迅雷字幕下载失败: {e}") from e
        if not resp.body:
            raise DownloadError("迅雷字幕下载内容为空")
        if len(resp.body) > MAX_SUBTITLE_BYTES:
            raise DownloadError("迅雷字幕文件过大")
        return DownloadedSubtitle(content=resp.body, file_name=candidate.release or candidate.title, ext=candidate.format)
