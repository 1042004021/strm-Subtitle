"""根据本地 NFO 元数据判断是否为国内（华语）影视。

- 电影：读取同目录 .nfo（同名或目录内唯一 .nfo）的 <country>，含
  China / Hong Kong / Taiwan（含中文写法）即视为国内。
- 剧集：向上查找剧集根目录 tvshow.nfo，<originaltitle> 为中文原名即视为国内；
  <originaltitle> 缺失时退回用 <title> 是否为中文判断。
无法读取/解析 NFO 或不满足条件时返回 False（宁可不跳过，避免误跳过外国片）。
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from typing import Optional

_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_DOMESTIC_COUNTRY_HINTS = (
    "china", "hong kong", "taiwan", "中国", "中国大陆", "中国香港", "中国台湾",
    "香港", "台湾", "台灣", "澳門", "澳门",
)


def is_chinese_title(text: Optional[str]) -> bool:
    """文本是否为中文名称（含汉字且不含假名/韩文）。"""
    s = (text or "").strip()
    if not s:
        return False
    if _KANA_RE.search(s) or _HANGUL_RE.search(s):
        return False
    return bool(_HAN_RE.search(s))


def _parse_nfo(path: str) -> Optional[ET.Element]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            data = f.read(4 * 1024 * 1024)
        return ET.fromstring(data)
    except (OSError, ET.ParseError):
        return None


def _is_domestic_country(value: str) -> bool:
    s = " ".join(str(value or "").split()).casefold()
    if not s:
        return False
    return any(hint in s for hint in _DOMESTIC_COUNTRY_HINTS)


def _find_movie_nfo(media_path: str) -> Optional[str]:
    directory = os.path.dirname(os.path.abspath(media_path))
    stem = os.path.splitext(os.path.basename(media_path))[0]
    exact = os.path.join(directory, stem + ".nfo")
    if os.path.isfile(exact):
        return exact
    try:
        entries = os.listdir(directory)
    except OSError:
        return None
    nfos = sorted(
        e for e in entries
        if e.lower().endswith(".nfo") and os.path.isfile(os.path.join(directory, e))
    )
    if not nfos:
        return None
    for e in nfos:
        if os.path.splitext(e)[0].casefold() == stem.casefold() or e.casefold() == "movie.nfo":
            return os.path.join(directory, e)
    return os.path.join(directory, nfos[0])


def _is_domestic_movie(media_path: str) -> bool:
    nfo = _find_movie_nfo(media_path)
    if not nfo:
        return False
    root = _parse_nfo(nfo)
    if root is None:
        return False
    countries = []
    for tag in ("country", "countryoforigin"):
        countries.extend((el.text or "").strip() for el in root.findall(tag))
    return any(_is_domestic_country(c) for c in countries)


def _find_series_nfo(start_dir: str) -> Optional[str]:
    cur = start_dir
    for _ in range(8):
        nfo = os.path.join(cur, "tvshow.nfo")
        if os.path.isfile(nfo):
            return nfo
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def _is_domestic_series(media_path: str) -> bool:
    nfo = _find_series_nfo(os.path.dirname(os.path.abspath(media_path)))
    if not nfo:
        return False
    root = _parse_nfo(nfo)
    if root is None:
        return False
    original = (root.findtext("originaltitle") or "").strip()
    if original:
        return is_chinese_title(original)
    title = (root.findtext("title") or "").strip()
    return is_chinese_title(title)


def is_domestic_media(media_path: str, kind: str, cache: Optional[dict] = None) -> bool:
    """判断媒体是否为国内影视；cache 可复用于同一轮同步减少重复读取 NFO。"""
    if kind == "movie":
        key = "movie:" + os.path.abspath(media_path)
        if cache is not None and key in cache:
            return bool(cache[key])
        result = _is_domestic_movie(media_path)
        if cache is not None:
            cache[key] = result
        return result
    start = os.path.dirname(os.path.abspath(media_path))
    key = "series:" + start
    if cache is not None and key in cache:
        return bool(cache[key])
    result = _is_domestic_series(media_path)
    if cache is not None:
        cache[key] = result
    return result
