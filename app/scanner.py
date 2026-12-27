"""本地媒体目录扫描与路径映射。"""
from __future__ import annotations

import os
import re
from typing import Iterable, Optional

from .naming import MEDIA_EXTENSIONS

SKIP_DIR_NAMES = {
    "extras", "extra", "featurettes", "behind the scenes", "deleted scenes",
    "interviews", "scenes", "shorts", "trailers", "trailer", "samples", "sample",
    "bonus", "bonus features", "花絮", "预告片", "预告", "片花", "彩蛋",
    "#recycle", "$recycle.bin", "lost+found", "system volume information",
    "recycle.bin",
}
_SAMPLE_RE = re.compile(r"(?i)(?:^|[ ._\-\[\(])(sample|trailer|preview)(?:[ ._\-\]\)]|$)")
_SAMPLE_FOLLOW_RE = re.compile(r"(?i)^(?:\d{3,4}p|\d{4}|4k|8k|uhd|bluray|blu-ray|web|webrip|web-dl|hdtv|hdrip|dvdrip|x26[45]|h\.?26[45]|hevc|avc|aac|ac3|dts)")


def normalize_key(path: str) -> str:
    """用于比较/去重的规范路径（不解析符号链接）。"""
    return os.path.normpath(os.path.abspath(path))


def apply_path_mapping(path: str, mappings: Iterable[tuple[str, str]]) -> str:
    """把 Emby 中的路径按最长前缀映射为容器内可访问路径。

    mappings 为空或没有前缀匹配时返回原路径。
    兼容 Windows 风格路径（反斜杠统一为 / 再比较）。
    """
    mappings = list(mappings or [])
    if not mappings or not path:
        return path
    p = path.replace("\\", "/")
    for src, dst in sorted(mappings, key=lambda kv: len(kv[0]), reverse=True):
        s = src.replace("\\", "/").rstrip("/")
        if not s:
            continue
        if p == s:
            return dst
        if p.startswith(s + "/"):
            rest = p[len(s) + 1:]
            return os.path.join(dst, rest)
    return path


def looks_like_sample(stem: str) -> bool:
    """判断文件名是否为 sample / 预告片；标题本身以 Sample/Trailer 开头时不误判。"""
    s = (stem or "").lower()
    m = _SAMPLE_RE.search(s)
    if not m:
        return False
    if m.start() == 0:
        rest = s[m.end():].strip(" ._-)]}")
        if not rest:
            return True
        return bool(_SAMPLE_FOLLOW_RE.match(rest))
    return True


def scan_media_dir(root: str, *, skip_sample_files: bool = True) -> list[str]:
    """递归扫描目录下的视频与 .strm 文件，跳过隐藏目录、花絮目录与 sample。"""
    root = os.path.abspath(root)
    results: list[str] = []
    visited: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        real_here = os.path.realpath(dirpath)
        if real_here in visited:
            dirnames[:] = []
            continue
        visited.add(real_here)
        kept: list[str] = []
        for d in dirnames:
            low = d.lower()
            if d.startswith(".") or d.startswith("@") or low in SKIP_DIR_NAMES:
                continue
            if os.path.realpath(os.path.join(dirpath, d)) in visited:
                continue
            kept.append(d)
        dirnames[:] = sorted(kept)
        for fn in filenames:
            if fn.startswith("."):
                continue
            stem, ext = os.path.splitext(fn)
            if ext.lower() not in MEDIA_EXTENSIONS or not stem:
                continue
            if skip_sample_files and looks_like_sample(stem):
                continue
            results.append(os.path.normpath(os.path.join(dirpath, fn)))
    results.sort()
    return results
