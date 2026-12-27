"""伪射手（Assrt）字幕源。

API 文档: https://assrt.net/api/doc
- 搜索: GET {base}/sub/search?q=...&cnt=...   （Authorization: Bearer TOKEN）
- 详情: GET {base}/sub/detail?id=...           （获取下载地址 / 包内文件列表）
- 下载: 直接下载 detail 返回的 filelist[].url 或整包 url，再按目标语言/集数挑选文件

需要 ASSRT_TOKEN（在 assrt.net 用户面板获取）；官方配额为每分钟 20 次请求。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import OrderedDict
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse

from ..archives import extract_archive, detect_archive_kind
from ..breaker import ProviderBreaker
from ..http import HttpClient, HttpError
from ..models import (
    DownloadedSubtitle,
    DownloadError,
    MediaItem,
    ProviderAuthError,
    QuotaExceededError,
    SubtitleCandidate,
    SubtitleProviderError,
)
from ..naming import (
    ALLOWED_SUBTITLE_EXTS,
    extract_season_episode,
    extract_years,
    existing_tokens_satisfy,
    normalize_existing_language,
    title_similarity,
    _cn_to_int as cn_to_int,
)
from .base import SubtitleProvider

MAX_ARCHIVE_BYTES = 60 * 1024 * 1024
_CACHE_MAX = 256
_FORMAT_BONUS = {"srt": 3.0, "vtt": 2.0, "ass": 2.0, "ssa": 1.5, "sub": 0.5}
_SELECT_EXT_BONUS = {"srt": 1.5, "ass": 1.0, "ssa": 0.5, "vtt": 0.5, "sub": 0.0}
_UNSUPPORTED_SUBTYPE_MARKERS = ("vobsub", "vob sub", "pgs", "idx", "sup", "mpl", "dfxp", "picture", "dvdsub")
_PACK_KEYWORD_RE = re.compile(
    r"(?i)(全集|合集|全季|整季|完结|打包|complete|season[ ._-]*\d+|s\d{1,2}(?![0-9])"
    r"|第\s*[0-9一二三四五六七八九十百]+\s*季|全\s*\d+\s*集|共\s*\d+\s*集)"
)
_CN_SEASON_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百]{1,4})\s*季")
_SEASON_EN_RE = re.compile(r"(?i)season[ ._-]*(\d{1,2})")
_SEASON_S_RE = re.compile(r"(?i)(?:^|[^a-z0-9])s(\d{1,2})(?![0-9])")
_BARE_EP_RE = re.compile(r"^(?:episode|ep|e)?[ ._-]?(\d{1,3})(?=$|[ ._-])", re.IGNORECASE)


class _AssrtCodeError(SubtitleProviderError):
    """伪射手 API 返回 status != 0。"""

    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(f"伪射手 API 返回错误 {code}: {message}" if message else f"伪射手 API 返回错误 {code}")


# ---------------------------------------------------------------------------
# 响应解析辅助
# ---------------------------------------------------------------------------
def _extract_subs(data: Any) -> list[dict]:
    if not isinstance(data, dict):
        return []
    sub = data.get("sub")
    if isinstance(sub, dict):
        subs = sub.get("subs")
        if isinstance(subs, list):
            return [s for s in subs if isinstance(s, dict)]
    subs = data.get("subs")
    if isinstance(subs, list):
        return [s for s in subs if isinstance(s, dict)]
    if isinstance(sub, list):
        return [s for s in sub if isinstance(s, dict)]
    return []


def _sub_id(sub: dict) -> str:
    val = sub.get("id", sub.get("fileid"))
    if val is None or isinstance(val, bool):
        return ""
    s = str(val).strip()
    return s


def _sub_native(sub: dict) -> str:
    for key in ("native_name", "sub_name", "title"):
        val = sub.get(key)
        if val:
            return str(val)
    return ""


def _langlist_key_token(key: str) -> Optional[str]:
    k = str(key or "").strip().lower()
    if not k:
        return None
    if k in ("langdou", "langdual", "bilingual", "dual", "dou"):
        return "zh"  # 双语（通常为中英）→ 通用中文 token，满足任一中文目标
    if k.startswith("lang"):
        k = k[4:].lstrip("_-")
    if k in ("chs", "simplified", "zh-cn", "zh-hans"):
        return "zh-cn"
    if k in ("cht", "traditional", "zh-tw"):
        return "zh-tw"
    if k in ("eng", "english", "en"):
        return "en"
    if k in ("jpn", "jap", "japanese", "ja", "jp"):
        return "ja"
    if k in ("kor", "korean", "ko", "kr"):
        return "ko"
    return normalize_existing_language(k)


def _desc_tokens(desc: str) -> set[str]:
    d = (desc or "").lower()
    out: set[str] = set()
    if not d:
        return out
    if any(k in d for k in ("简", "chs", "zh-cn", "zh-hans")):
        out.add("zh-cn")
    if any(k in d for k in ("繁", "繁體", "cht", "zh-tw", "zh-hant")):
        out.add("zh-tw")
    if any(k in d for k in ("粤", "粵", "cantonese")):
        out.add("zh-ca")
    if any(k in d for k in ("中英", "双语", "雙語", "中字")):
        out.add("zh")
    if any(k in d for k in ("英", "english", "eng")):
        out.add("en")
    if any(k in d for k in ("日", "japanese", "jpn")):
        out.add("ja")
    if any(k in d for k in ("韩", "韓", "korean", "kor")):
        out.add("ko")
    for word, tok in (
        ("french", "fr"), ("法语", "fr"), ("german", "de"), ("德语", "de"),
        ("spanish", "es"), ("西班牙语", "es"), ("russian", "ru"), ("俄语", "ru"),
        ("italian", "it"), ("意大利语", "it"), ("portuguese", "pt"), ("葡萄牙语", "pt"),
        ("thai", "th"), ("泰语", "th"), ("vietnamese", "vi"), ("越南语", "vi"),
        ("indonesian", "id"), ("印尼语", "id"), ("turkish", "tr"), ("土耳其语", "tr"),
        ("arabic", "ar"), ("阿拉伯语", "ar"),
    ):
        if word in d:
            out.add(tok)
    return out


def parse_assrt_languages(sub: dict) -> set[str]:
    """解析伪射手字幕条目的语言（兼容旧版 lang.langlist/lang.desc 与新版 m_langn/m_lang）。"""
    tokens: set[str] = set()
    lang = sub.get("lang")
    desc_parts: list[str] = []
    if isinstance(lang, dict):
        if lang.get("desc"):
            desc_parts.append(str(lang.get("desc")))
        ll = lang.get("langlist")
        if isinstance(ll, dict):
            for key, val in ll.items():
                flag = val is True or val == 1 or (isinstance(val, str) and val.strip().lower() in ("1", "true", "yes"))
                if flag:
                    tok = _langlist_key_token(key)
                    if tok:
                        tokens.add(tok)
        elif isinstance(ll, (list, tuple)):
            for key in ll:
                tok = _langlist_key_token(str(key))
                if tok:
                    tokens.add(tok)
    m_langn = sub.get("m_langn")
    if isinstance(m_langn, (list, tuple)):
        for key in m_langn:
            tok = _langlist_key_token(str(key))
            if tok:
                tokens.add(tok)
    elif isinstance(m_langn, str) and m_langn.strip():
        for key in re.split(r"[,;，；\s]+", m_langn.strip()):
            tok = _langlist_key_token(key)
            if tok:
                tokens.add(tok)
    m_lang = sub.get("m_lang")
    if isinstance(m_lang, str) and m_lang.strip():
        desc_parts.append(m_lang)
    for part in desc_parts:
        tokens |= _desc_tokens(part)
    # “双语”只表示双语格式，不表示简体/繁体通用；若能确定简/繁/粤，就移除通用 zh
    if "zh" in tokens and tokens & {"zh-cn", "zh-tw", "zh-ca"}:
        tokens.discard("zh")
    return tokens


def subtype_to_ext(subtype: str) -> Optional[str]:
    """字幕格式描述 -> 扩展名；空字符串表示未知（交给文件内容判断），None 表示不支持（如 VobSub/PGS）。"""
    low = (subtype or "").strip().lower()
    if not low:
        return ""
    if any(bad in low for bad in _UNSUPPORTED_SUBTYPE_MARKERS):
        return None
    if "srt" in low or "subrip" in low:
        return "srt"
    if "vtt" in low:
        return "vtt"
    if "ssa" in low:
        return "ssa"
    if "ass" in low:
        return "ass"
    return ""


def filename_language_tokens(name: str) -> set[str]:
    """从压缩包内字幕文件名猜语言（用于选择目标语言的文件）。"""
    low = os.path.basename(str(name or "").replace("\\", "/")).lower()
    toks: set[str] = set()
    if not low:
        return toks
    if any(k in low for k in ("简体", "简中", "简英", "简体中文", "zh-cn", "zh-hans", "zh_cn")):
        toks.add("zh-cn")
    if any(k in low for k in ("繁体", "繁體", "繁中", "繁英", "繁体中文", "繁體中文", "zh-tw", "zh-hant", "zh_tw")):
        toks.add("zh-tw")
    if re.search(r"(?<![a-z])(?:chs|zhs|gb)(?![a-z])", low):
        toks.add("zh-cn")
    if re.search(r"(?<![a-z])(?:cht|zht|big5)(?![a-z])", low):
        toks.add("zh-tw")
    if any(k in low for k in ("中英", "双语", "雙語")):
        toks.add("zh")
    if re.search(r"(?<![a-z])(?:eng|english|en)(?![a-z])", low) or any(k in low for k in ("简英", "繁英", "中英", "英文", "英语", "英語")):
        toks.add("en")
    if re.search(r"(?<![a-z])(?:jpn|jap)(?![a-z])", low) or any(k in low for k in ("日文", "日语", "日語")):
        toks.add("ja")
    if re.search(r"(?<![a-z])(?:kor)(?![a-z])", low) or any(k in low for k in ("韩文", "韩语", "韓語", "韓文")):
        toks.add("ko")
    return toks


def _ext_of(name: str) -> str:
    return os.path.splitext(str(name or "").replace("\\", "/"))[1].lower().lstrip(".")


def extract_file_episode(name: str) -> tuple[Optional[int], Optional[int]]:
    """从包内文件名提取 (季, 集)，支持 S01E02 / 第2集 / EP02 / 02.srt 等。"""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    stem = os.path.splitext(base)[0]
    cs, ce = extract_season_episode(stem)
    if ce is not None:
        return cs, ce
    m = _BARE_EP_RE.match(stem.strip())
    if m:
        return None, int(m.group(1))
    return None, None


def _episode_matches(name: str, season: Optional[int], episode: Optional[int]) -> bool:
    if episode is None:
        return False
    cs, ce = extract_file_episode(name)
    if ce is None or ce != episode:
        return False
    if season is not None and cs is not None and cs != season:
        return False
    return True


def _season_markers(text: str) -> set[int]:
    found: set[int] = set()
    for m in _SEASON_S_RE.finditer(text or ""):
        found.add(int(m.group(1)))
    for m in _SEASON_EN_RE.finditer(text or ""):
        found.add(int(m.group(1)))
    for m in _CN_SEASON_RE.finditer(text or ""):
        val = cn_to_int(m.group(1))
        if val is not None:
            found.add(val)
    return found


def _looks_like_season_pack(text: str, item: MediaItem) -> bool:
    """候选名称没有任何集数信息时，判断它是否是（目标季的）整季包/合集。"""
    if not text or not _PACK_KEYWORD_RE.search(text):
        return False
    markers = _season_markers(text)
    if markers and item.season is not None and item.season not in markers:
        return False
    return True


def choose_assrt_file(
    files: list[tuple[str, bytes]],
    target_lang: str,
    *,
    season: Optional[int] = None,
    episode: Optional[int] = None,
    is_pack: bool = False,
) -> Optional[tuple[str, bytes]]:
    """从字幕包内文件中挑出最符合目标语言/集数的一个。

    返回 (文件名, 内容)，找不到合适文件返回 None。
    """
    idx_stems = {
        os.path.splitext(os.path.basename(str(n).replace("\\", "/")))[0].lower()
        for n, _ in files if _ext_of(n) == "idx"
    }

    def _usable(name: str) -> bool:
        clean = str(name).replace("\\", "/")
        base = os.path.basename(clean)
        if not base or base.startswith(".") or "__MACOSX" in clean.split("/"):
            return False
        ext = _ext_of(name)
        if ext not in ALLOWED_SUBTITLE_EXTS:
            return False
        # VobSub 的 .sub 是二进制图形字幕，需与 .idx 配套，这里跳过
        if ext == "sub" and os.path.splitext(base)[0].lower() in idx_stems:
            return False
        return True

    subs = [(name, content) for name, content in files if _usable(name)]
    if not subs:
        return None

    if episode is not None:
        ep_matches = [(n, c) for n, c in subs if _episode_matches(n, season, episode)]
        if ep_matches:
            subs = ep_matches
        else:
            if is_pack:
                return None
            has_any_ep_marker = any(extract_file_episode(n)[1] is not None for n, _ in subs)
            if has_any_ep_marker:
                # 包内文件明确标注了其他集数，但没有目标集
                return None
            # 包内字幕都没有集数标记：单集字幕的普通命名，允许继续按语言选择

    scored: list[tuple[float, int, str, bytes]] = []
    for idx, (name, content) in enumerate(subs):
        toks = filename_language_tokens(name)
        if toks:
            if not existing_tokens_satisfy(target_lang, toks):
                continue
            score = 3.0
            if (toks & {"zh-cn", "zh-tw", "zh", "zh-ca"}) and (toks & {"en", "ja", "ko"}):
                score += 1.0
        else:
            score = 0.5  # 文件名无语言标记，作为兜底
        score += _SELECT_EXT_BONUS.get(_ext_of(name), 0.0)
        scored.append((score, idx, name, content))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    _, _, name, content = scored[0]
    return name, content


def _parse_filelist(filelist: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(filelist, list):
        return out
    for item in filelist:
        if not isinstance(item, dict):
            continue
        name = item.get("f") or item.get("filename") or item.get("name") or ""
        url = item.get("url") or item.get("download_url") or ""
        name = str(name) if name else ""
        url = str(url) if url else ""
        if not name and url:
            name = os.path.basename(unquote(urlparse(url).path))
        if name or url:
            out.append({"name": name, "url": url})
    return out


def _parse_err_body(body: bytes) -> tuple[Optional[int], str]:
    text = (body or b"").decode("utf-8-sig", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        return None, text.strip()[:200]
    if isinstance(data, dict):
        code = data.get("status")
        msg = data.get("errmsg") or data.get("message") or data.get("error") or ""
        return (int(code) if isinstance(code, (int, str)) and str(code).lstrip("-").isdigit() else None), str(msg)
    return None, text.strip()[:200]


class AssrtProvider(SubtitleProvider):
    name = "assrt"

    def __init__(
        self,
        token: str,
        http: HttpClient,
        logger: logging.Logger,
        *,
        api_base: str = "https://api.assrt.net/v1",
        requests_per_minute: int = 18,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        max_queries: int = 4,
        breaker: Optional[ProviderBreaker] = None,
    ):
        self.token = (token or "").strip()
        self.http = http
        self.logger = logger
        self.breaker = breaker
        base = (api_base or "https://api.assrt.net/v1").rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        self.api_base = base
        self.min_interval = (60.0 / requests_per_minute) if requests_per_minute and requests_per_minute > 0 else 0.0
        self.max_queries = max_queries
        self._clock = clock
        self._sleep = sleep
        self._last_request: Optional[float] = None
        self._search_cache: "OrderedDict[tuple[str, bool], list[dict]]" = OrderedDict()

    # ------------------------------------------------------------------
    def freeze_reason(self) -> Optional[str]:
        """已冻结时返回原因（供引擎/面板展示）；未冻结返回 None。"""
        if self.breaker is None:
            return None
        return self.breaker.frozen_reason()

    def _ensure_available(self) -> None:
        if self.breaker is not None:
            self.breaker.ensure_available()

    def _breaker_success(self) -> None:
        if self.breaker is not None:
            self.breaker.record_success()

    def _breaker_failure(self, error: object) -> None:
        if self.breaker is not None:
            self.breaker.record_failure(error)

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        now = self._clock()
        if self._last_request is not None:
            wait = self.min_interval - (now - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _api_get(self, path: str, params: dict[str, Any], *, bypass_freeze: bool = False) -> dict:
        if not self.token:
            raise ProviderAuthError("未设置 ASSRT_TOKEN（在 assrt.net 用户面板获取 Token）")
        if not bypass_freeze:
            self._ensure_available()
        self._throttle()
        url = f"{self.api_base}{path}"
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        try:
            resp = self.http.request("GET", url, params=params, headers=headers, retries=2)
        except HttpError as e:
            code, msg = _parse_err_body(e.body)
            low = msg.lower()
            if e.status == 429 or code == 30900 or "exceed" in low or "rate limit" in low or "too many" in low:
                err = QuotaExceededError(f"伪射手 API 请求超出配额或频率限制（{msg or e.status}）")
                self._breaker_failure(err)
                raise err from e
            if code in (20001, 1) or e.status in (401, 403) or "invalid token" in low or "no such user" in low:
                err = ProviderAuthError(f"伪射手 Token 无效（{msg or e.status}），请检查 ASSRT_TOKEN")
                self._breaker_failure(err)
                raise err from e
            if code == 20900:
                # 正常的“未找到字幕”响应，说明服务本身可达
                self._breaker_success()
                raise _AssrtCodeError(20900, msg or "subtitle not found") from e
            err = SubtitleProviderError(f"伪射手 API 请求失败（HTTP {e.status}）: {msg or e}")
            self._breaker_failure(err)
            raise err from e
        try:
            data = resp.json()
        except ValueError as e:
            err = SubtitleProviderError("伪射手 API 返回非 JSON 数据")
            self._breaker_failure(err)
            raise err from e
        if not isinstance(data, dict):
            err = SubtitleProviderError("伪射手 API 返回格式异常")
            self._breaker_failure(err)
            raise err
        code = data.get("status", 0)
        if code not in (0, None, "0"):
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                code_int = -1
            msg = str(data.get("errmsg") or data.get("message") or "")
            if code_int == 30900:
                err = QuotaExceededError("伪射手 API 请求超出配额（30900），请降低请求频率或稍后重试")
                self._breaker_failure(err)
                raise err
            if code_int in (20001, 1):
                err = ProviderAuthError(f"伪射手 Token 无效（{msg or code_int}），请检查 ASSRT_TOKEN")
                self._breaker_failure(err)
                raise err
            if code_int in (101, 20900):
                # 关键词过短 / 没有匹配字幕属于正常响应，不计入服务失败
                self._breaker_success()
                raise _AssrtCodeError(code_int, msg)
            err = _AssrtCodeError(code_int, msg)
            self._breaker_failure(err)
            raise err
        self._breaker_success()
        return data

    def check(self) -> str:
        data = self._api_get("/sub/search", {"q": "Inception", "cnt": 1}, bypass_freeze=True)
        subs = _extract_subs(data)
        return f"伪射手 API 可用（测试搜索返回 {len(subs)} 条）"

    # ------------------------------------------------------------------
    def _queries(self, item: MediaItem) -> list[tuple[str, bool]]:
        queries: list[tuple[str, bool]] = []

        def add(q: str, is_file: bool = False) -> None:
            q = (q or "").strip()
            if len(q) < 3:
                return
            key = (q, bool(is_file))
            if key not in queries:
                queries.append(key)

        titles: list[str] = []
        for t in (item.title, item.original_title):
            if t and t not in titles:
                titles.append(t)

        if item.kind == "episode" and item.season is not None and item.episode is not None:
            se = f"S{item.season:02d}E{item.episode:02d}"
            for t in titles:
                add(f"{t} {se}")
        else:
            for t in titles:
                if item.year:
                    add(f"{t} {item.year}")
                add(t)

        # 文件/目录名检索作为补充（is_file=1 会去掉压制参数）
        base = os.path.basename(item.path)
        stem = os.path.splitext(base)[0]
        if stem and len(stem) >= 3:
            add(stem, True)
        return queries[: self.max_queries]

    def _search_raw(self, q: str, is_file: bool = False) -> list[dict]:
        key = (q, bool(is_file))
        if key in self._search_cache:
            self._search_cache.move_to_end(key)
            return self._search_cache[key]
        params: dict[str, Any] = {"q": q, "cnt": 15, "pos": 0}
        if is_file:
            params["is_file"] = 1
        try:
            data = self._api_get("/sub/search", params)
        except _AssrtCodeError as e:
            if e.code in (101, 20900):  # 关键词太短 / 没有匹配字幕
                subs: list[dict] = []
            else:
                raise
        else:
            subs = _extract_subs(data)
        self._search_cache[key] = subs
        while len(self._search_cache) > _CACHE_MAX:
            self._search_cache.popitem(last=False)
        return subs

    def search(self, item: MediaItem, language: str) -> list[SubtitleCandidate]:
        self._ensure_available()
        for q, is_file in self._queries(item):
            subs = self._search_raw(q, is_file)
            candidates = self._build_candidates(subs, item, language)
            if candidates:
                self.logger.debug("伪射手查询 %r 命中 %d 条候选 [%s] %s", q, len(candidates), language, item.label)
                return candidates
            self.logger.debug("伪射手查询 %r 无符合条件候选 [%s] %s（原始 %d 条）", q, language, item.label, len(subs))
        return []

    def _build_candidates(self, subs: list[dict], item: MediaItem, language: str) -> list[SubtitleCandidate]:
        total = len(subs)
        out: list[SubtitleCandidate] = []
        seen: set[str] = set()
        for idx, sub in enumerate(subs):
            sid = _sub_id(sub)
            if not sid or sid in seen:
                continue
            native = _sub_native(sub)
            videoname = str(sub.get("videoname") or "")
            title_field = str(sub.get("title") or "")
            subtype = str(sub.get("subtype") or "")
            fmt = subtype_to_ext(subtype)
            if fmt is None:
                continue
            text = " ".join(x for x in (native, videoname, title_field) if x)
            years = extract_years(text)

            if item.kind == "episode":
                if item.season is None or item.episode is None:
                    continue
                cs, ce = extract_season_episode(text)
                if ce is not None:
                    if ce != item.episode:
                        continue
                    if cs is not None and cs != item.season:
                        continue
                    is_pack = False
                else:
                    if not _looks_like_season_pack(text, item):
                        continue
                    is_pack = True
                year_ok = False
            else:
                year_ok = bool(item.year and any(abs(y - item.year) <= 1 for y in years))
                if item.year and years and not year_ok:
                    continue
                titles = [t for t in (item.title, item.original_title) if t]
                if not year_ok and titles:
                    best = 0.0
                    for t in titles:
                        for candidate_text in (native, videoname, title_field):
                            if candidate_text:
                                best = max(best, title_similarity(t, candidate_text))
                    if best < 0.35:
                        continue
                is_pack = False
                cs, ce = None, None

            tokens = parse_assrt_languages(sub)
            unknown_lang = not tokens
            if tokens and not existing_tokens_satisfy(language, tokens):
                continue
            if unknown_lang and not language.startswith("zh"):
                # 未知语言只对中文目标做兜底（伪射手是中文站），其他语言不冒风险
                continue

            score = 0.0
            try:
                vote = int(sub.get("vote_score") or 0)
            except (TypeError, ValueError):
                vote = 0
            score += min(max(vote, 0), 100) * 0.08
            score += 2.0 * (1.0 - idx / max(total, 1))
            score += _FORMAT_BONUS.get(fmt or "", 0.0)
            if year_ok:
                score += 2.0
            if videoname and item.basename:
                score += title_similarity(videoname, item.basename) * 2.0
            if unknown_lang:
                score -= 3.0

            seen.add(sid)
            out.append(
                SubtitleCandidate(
                    provider=self.name,
                    candidate_id=sid,
                    language=language,
                    title=native,
                    format=fmt,
                    score=score,
                    release=native,
                    meta={
                        "id": sid,
                        "subtype": subtype,
                        "season": item.season,
                        "episode": item.episode,
                        "is_pack": is_pack,
                        "tokens": sorted(tokens),
                    },
                )
            )
        out.sort(key=lambda c: c.score, reverse=True)
        return out

    # ------------------------------------------------------------------
    def _download_file(self, url: str) -> bytes:
        if not url.lower().startswith(("http://", "https://")):
            raise DownloadError("伪射手字幕下载地址无效")
        try:
            resp = self.http.request("GET", url, headers={"Accept": "*/*"}, retries=2)
        except HttpError as e:
            err = DownloadError(f"下载字幕文件失败（HTTP {e.status or '网络错误'}）: {e}")
            # 网络错误 / 限流 / 5xx 计入源服务失败；4xx 单文件失效不冻结整个源
            if e.status == 0 or e.status == 429 or e.status >= 500:
                self._breaker_failure(err)
            raise err from e
        if not resp.body:
            raise DownloadError("下载的字幕文件为空")
        if len(resp.body) > MAX_ARCHIVE_BYTES:
            raise DownloadError("下载的字幕包过大")
        self._breaker_success()
        return resp.body

    def download(self, candidate: SubtitleCandidate) -> DownloadedSubtitle:
        self._ensure_available()
        sid = str(candidate.meta.get("id") or candidate.candidate_id)
        try:
            detail = self._api_get("/sub/detail", {"id": sid})
        except (QuotaExceededError, ProviderAuthError):
            raise
        except SubtitleProviderError as e:
            raise DownloadError(f"获取伪射手字幕详情失败: {e}") from e
        subs = _extract_subs(detail)
        sub = next((s for s in subs if _sub_id(s) == sid), subs[0] if subs else None)
        if not sub:
            raise DownloadError("伪射手详情中没有该字幕条目")

        target_lang = candidate.language
        season = candidate.meta.get("season")
        episode = candidate.meta.get("episode")
        is_pack = bool(candidate.meta.get("is_pack"))
        select_kwargs = dict(season=season, episode=episode, is_pack=is_pack)
        archive_url = str(sub.get("url") or "")
        last_error: Optional[DownloadError] = None

        # 1) filelist 直链优先（单文件小、无需解压）
        entries = _parse_filelist(sub.get("filelist"))
        if entries:
            pairs = [(e["name"] or os.path.basename(unquote(urlparse(e["url"]).path)), b"") for e in entries]
            chosen = choose_assrt_file(pairs, target_lang, **select_kwargs)
            if chosen is not None:
                chosen_name = chosen[0]
                matched = next((e for e in entries if (e["name"] or os.path.basename(unquote(urlparse(e["url"]).path))) == chosen_name), None)
                url = (matched or {}).get("url") or ""
                if url:
                    try:
                        data = self._download_file(url)
                        return DownloadedSubtitle(content=data, file_name=os.path.basename(chosen_name), ext=_ext_of(chosen_name))
                    except DownloadError as e:
                        last_error = e
                        self.logger.debug("伪射手单文件直链下载失败，改用整包下载: %s (%s)", chosen_name, e)

        # 2) 整包下载后解压/挑选
        if not archive_url:
            if last_error is not None:
                raise last_error
            raise DownloadError("伪射手字幕条目缺少下载地址")
        data = self._download_file(archive_url)

        if detect_archive_kind(data):
            members = extract_archive(data, filename=str(sub.get("filename") or ""))
            picked = choose_assrt_file(members, target_lang, **select_kwargs)
            if picked is None:
                raise DownloadError("伪射手字幕包内没有符合目标语言/集数的字幕文件")
            name, content = picked
            return DownloadedSubtitle(content=content, file_name=os.path.basename(name.replace("\\", "/")), ext=_ext_of(name))

        # 3) 整包地址直接返回了单条字幕文本
        fmt = subtype_to_ext(str(sub.get("subtype") or "")) or "srt"
        single_name = f"subtitle.{fmt}"
        picked = choose_assrt_file([(single_name, data)], target_lang, **select_kwargs)
        if picked is None:
            raise DownloadError("伪射手返回的单条字幕与目标语言/集数不匹配")
        name, content = picked
        return DownloadedSubtitle(content=content, file_name=name, ext=_ext_of(name))
