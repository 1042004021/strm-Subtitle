"""文件名解析、字幕命名、语言代码规范化等纯函数。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Optional

# ---------------------------------------------------------------------------
# 扩展名
# ---------------------------------------------------------------------------
VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".mts",
    ".m4v", ".webm", ".mpg", ".mpeg", ".rmvb", ".rm", ".vob", ".ogm", ".asf",
    ".3gp", ".f4v",
}
STRM_EXTENSION = ".strm"
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | {STRM_EXTENSION}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}
ALLOWED_SUBTITLE_EXTS = {"srt", "ass", "ssa", "vtt", "sub"}
SUBTITLE_ROLE_TOKENS = {"default", "forced", "foreign", "sdh", "hi", "cc"}

# ---------------------------------------------------------------------------
# 语言
# ---------------------------------------------------------------------------
# ISO 639-2/3 -> 639-1（常见语言，用于归一化）
ISO3_TO_1 = {
    "eng": "en", "jpn": "ja", "jap": "ja", "kor": "ko", "fre": "fr", "fra": "fr",
    "ger": "de", "deu": "de", "spa": "es", "rus": "ru", "ita": "it", "por": "pt",
    "ara": "ar", "hin": "hi", "tha": "th", "vie": "vi", "ind": "id", "tur": "tr",
    "dut": "nl", "nld": "nl", "pol": "pl", "swe": "sv", "dan": "da", "nor": "no",
    "nno": "no", "nob": "no", "fin": "fi", "cze": "cs", "ces": "cs", "hun": "hu",
    "gre": "el", "ell": "el", "heb": "he", "rum": "ro", "ron": "ro", "ukr": "uk",
    "may": "ms", "msa": "ms", "tgl": "tl", "ben": "bn", "per": "fa", "fas": "fa",
    "urd": "ur", "chi": "zh", "zho": "zh",
}

# 常见语言名称（用于 Emby DisplayLanguage / 伪射手 desc 等）
LANGUAGE_NAME_ALIASES = {
    "chinese": "zh", "english": "en", "japanese": "ja", "korean": "ko",
    "french": "fr", "german": "de", "spanish": "es", "russian": "ru",
    "italian": "it", "portuguese": "pt", "arabic": "ar", "hindi": "hi",
    "thai": "th", "vietnamese": "vi", "indonesian": "id", "turkish": "tr",
    "dutch": "nl", "polish": "pl", "swedish": "sv", "danish": "da",
    "norwegian": "no", "finnish": "fi", "czech": "cs", "hungarian": "hu",
    "greek": "el", "hebrew": "he", "romanian": "ro", "ukrainian": "uk",
    "malay": "ms", "tagalog": "tl", "bengali": "bn", "persian": "fa",
    "urdu": "ur", "cantonese": "zh-ca",
    "中文": "zh", "汉语": "zh", "漢語": "zh", "英语": "en", "英文": "en",
    "日语": "ja", "日文": "ja", "韩语": "ko", "韩文": "ko", "法语": "fr",
    "德语": "de", "西班牙语": "es", "俄语": "ru", "意大利语": "it",
    "葡萄牙语": "pt", "阿拉伯语": "ar", "泰语": "th", "越南语": "vi",
    "印尼语": "id", "土耳其语": "tr", "荷兰语": "nl", "波兰语": "pl",
    "瑞典语": "sv", "丹麦语": "da", "挪威语": "no", "芬兰语": "fi",
    "捷克语": "cs", "匈牙利语": "hu", "希腊语": "el", "希伯来语": "he",
    "罗马尼亚语": "ro", "乌克兰语": "uk", "马来语": "ms", "菲律宾语": "tl",
    "孟加拉语": "bn", "波斯语": "fa", "乌尔都语": "ur", "粤语": "zh-ca",
    "粵語": "zh-ca", "简体中文": "zh-cn", "繁体中文": "zh-tw",
    "繁體中文": "zh-tw", "简体": "zh-cn", "繁体": "zh-tw", "繁體": "zh-tw",
    "简中": "zh-cn", "繁中": "zh-tw",
}

# 目标语言别名（用户配置 / 字幕源语言代码 -> 统一的目标语言代码）
_TARGET_ALIASES = {
    # 简体
    "zh": "zh-cn", "zho": "zh-cn", "chi": "zh-cn", "chs": "zh-cn",
    "zh-cn": "zh-cn", "zh-hans": "zh-cn", "zh-sg": "zh-cn", "zh-chs": "zh-cn",
    "cn": "zh-cn", "简": "zh-cn", "简中": "zh-cn", "简体": "zh-cn",
    "简体中文": "zh-cn", "中文简体": "zh-cn",
    # 繁体
    "cht": "zh-tw", "zh-tw": "zh-tw", "zh-hant": "zh-tw", "zh-hk": "zh-tw",
    "zh-mo": "zh-tw", "zh-cht": "zh-tw", "tw": "zh-tw", "hk": "zh-tw",
    "繁": "zh-tw", "繁中": "zh-tw", "繁体": "zh-tw", "繁體": "zh-tw",
    "繁体中文": "zh-tw", "繁體中文": "zh-tw", "中文繁体": "zh-tw",
    # 粤语 / 双语
    "zh-ca": "zh-ca", "zh-yue": "zh-ca", "yue": "zh-ca", "cantonese": "zh-ca",
    "粤语": "zh-ca", "粵語": "zh-ca",
    "ze": "ze", "bilingual": "ze",
}
for _name, _code in LANGUAGE_NAME_ALIASES.items():
    _TARGET_ALIASES.setdefault(_name, _code)

# 已存在字幕（文件名 / Emby）语言 -> 规范化 token
_EXISTING_ZH = {
    "zh": "zh", "zho": "zh", "chi": "zh", "chinese": "zh", "中文": "zh",
    "汉语": "zh", "漢語": "zh", "中": "zh", "双语": "zh", "雙語": "zh",
    "zh-cn": "zh-cn", "zh-hans": "zh-cn", "zh-sg": "zh-cn", "chs": "zh-cn",
    "zh-chs": "zh-cn", "sc": "zh-cn", "gb": "zh-cn", "简体": "zh-cn",
    "简中": "zh-cn", "简体中文": "zh-cn", "中文简体": "zh-cn",
    "zh-tw": "zh-tw", "zh-hant": "zh-tw", "zh-hk": "zh-tw", "zh-mo": "zh-tw",
    "cht": "zh-tw", "zh-cht": "zh-tw", "tc": "zh-tw", "big5": "zh-tw",
    "繁体": "zh-tw", "繁體": "zh-tw", "繁中": "zh-tw", "繁体中文": "zh-tw",
    "繁體中文": "zh-tw", "中文繁体": "zh-tw",
    "zh-ca": "zh-ca", "zh-yue": "zh-ca", "yue": "zh-ca", "cantonese": "zh-ca",
    "粤语": "zh-ca", "粵語": "zh-ca",
    "ze": "ze",
}


def normalize_target_language(raw: str) -> str:
    """把用户配置的语言代码规范化为统一的“目标语言”代码。

    例如 zh / zh-Hans / chs -> zh-cn；zh-Hant / cht / zh-HK -> zh-tw。
    非法值抛出 ValueError。
    """
    s = (raw or "").strip().lower().replace("_", "-")
    if not s:
        raise ValueError("空的语言代码")
    if s in _TARGET_ALIASES:
        return _TARGET_ALIASES[s]
    if s.startswith("zh-"):
        if "hans" in s or s.endswith("-cn") or s.endswith("-sg") or s.endswith("-chs"):
            return "zh-cn"
        if "hant" in s or s.endswith("-tw") or s.endswith("-hk") or s.endswith("-mo") or s.endswith("-cht"):
            return "zh-tw"
        if "yue" in s or "ca" in s.split("-"):
            return "zh-ca"
    parts = s.split("-")
    base = parts[0]
    base = ISO3_TO_1.get(base, base)
    if len(base) not in (2, 3) or not base.isalpha():
        raise ValueError(f"无法识别的语言代码: {raw!r}")
    if len(parts) > 1:
        region = "-".join(parts[1:])
        if not re.fullmatch(r"[a-z0-9]{2,4}", region):
            raise ValueError(f"无法识别的语言代码: {raw!r}")
        return f"{base}-{region}"
    return base


def parse_target_languages(raw: str) -> list[str]:
    """解析 SUBTITLE_LANGS 配置（逗号/分号/空白分隔），去重保序。"""
    langs: list[str] = []
    for part in re.split(r"[,;，；\s]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        code = normalize_target_language(part)
        if code not in langs:
            langs.append(code)
    return langs


def normalize_existing_language(raw: object) -> Optional[str]:
    """把已存在字幕的语言标记规范化为 token；无法识别返回 None。

    与 normalize_target_language 不同，generic 中文 `zh` 单独保留，
    繁体/简体保留区分，以便判断“已有字幕是否满足目标语言”。
    """
    if raw is None:
        return None
    s = str(raw).strip().lower().replace("_", "-")
    if not s:
        return None
    # 常见描述，如 "Chinese (Simplified)" / "Chinese Traditional"
    hint = s
    compact = re.sub(r"\s*[\(（][^)）]*[\)）]\s*", " ", s).strip()
    if any(k in hint for k in ("chinese", "中文", "汉语", "漢語")):
        if any(k in hint for k in ("simplified", "hans", "简体", "简中", "chs", "zh-cn", "singapore")):
            return "zh-cn"
        if any(k in hint for k in ("traditional", "hant", "繁体", "繁體", "繁中", "cht", "zh-tw", "zh-hk", "hong kong", "taiwan")):
            return "zh-tw"
        if any(k in hint for k in ("cantonese", "yue", "粤", "粵")):
            return "zh-ca"
    if compact in _EXISTING_ZH:
        return _EXISTING_ZH[compact]
    if s in _EXISTING_ZH:
        return _EXISTING_ZH[s]
    if s.startswith("zh-"):
        if "hans" in s or s.endswith("-cn") or s.endswith("-sg"):
            return "zh-cn"
        if "hant" in s or s.endswith("-tw") or s.endswith("-hk") or s.endswith("-mo"):
            return "zh-tw"
        if "yue" in s:
            return "zh-ca"
        return "zh"
    # 其他语言：统一成基础 2 字母代码（如 en-US -> en, pt-BR -> pt, eng -> en）
    base = compact.split("-")[0].split(" ")[0]
    if base in LANGUAGE_NAME_ALIASES:
        val = LANGUAGE_NAME_ALIASES[base]
        return val.split("-")[0]
    if base in ISO3_TO_1:
        return ISO3_TO_1[base]
    if re.fullmatch(r"[a-z]{2}", base):
        return base
    return None


def existing_tokens_satisfy(target: str, tokens: Iterable[str]) -> bool:
    """已有字幕语言 token 集合是否满足目标语言（单个具体目标，不做简繁替代）。"""
    toks = set(tokens)
    if not toks:
        return False
    if target == "zh-cn":
        return bool(toks & {"zh-cn", "zh", "ze"})
    if target == "zh-tw":
        return bool(toks & {"zh-tw", "zh-ca", "zh", "ze"})
    if target == "zh-ca":
        return bool(toks & {"zh-ca", "zh-tw", "zh", "ze"})
    if target == "ze":
        return bool(toks & {"ze", "zh-cn", "zh-tw", "zh-ca", "zh"})
    if target in toks:
        return True
    base = target.split("-")[0]
    return base != target and base in toks


# 中文目标变体（简/繁/粤）互为替代：有一种中文字幕就算满足中文需求，
# 不再要求简体和繁体各下一份。
CHINESE_TARGET_LANGUAGES = ("zh-cn", "zh-tw", "zh-ca")


def target_language_satisfied(target: str, tokens: Iterable[str]) -> bool:
    """已有字幕是否满足目标语言；中文简/繁/粤只要存在任意一种即视为满足。"""
    toks = set(tokens)
    if not toks:
        return False
    if target in CHINESE_TARGET_LANGUAGES:
        return any(existing_tokens_satisfy(alt, toks) for alt in CHINESE_TARGET_LANGUAGES)
    return existing_tokens_satisfy(target, toks)


def missing_target_languages(target_langs: Iterable[str], tokens: Iterable[str]) -> list[str]:
    """按目标语言顺序返回缺失语言；中文目标组已有任意一种时整组视为满足。"""
    toks = set(tokens)
    return [lang for lang in target_langs if not target_language_satisfied(lang, toks)]


def is_chinese_target(lang: str) -> bool:
    return lang in CHINESE_TARGET_LANGUAGES


_OUTPUT_TAG_SPECIAL = {
    "zh-cn": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-ca": "zh-HK",
    "ze": "zh",
    "zh-hans": "zh-Hans",
    "zh-hant": "zh-Hant",
}


def output_language_tag(lang: str) -> str:
    """目标语言代码 -> Emby 可识别的字幕文件名语言标签。"""
    code = (lang or "").strip().lower().replace("_", "-")
    if code in _OUTPUT_TAG_SPECIAL:
        return _OUTPUT_TAG_SPECIAL[code]
    try:
        code = normalize_target_language(code)
    except ValueError:
        return code
    if code in _OUTPUT_TAG_SPECIAL:
        return _OUTPUT_TAG_SPECIAL[code]
    if "-" in code:
        base, region = code.split("-", 1)
        return f"{base}-{region.upper()}"
    return code


def subtitle_output_path(media_path: str, lang: str, ext: str = "srt") -> str:
    """根据媒体文件（视频或 .strm）计算外挂字幕路径。"""
    base = os.path.splitext(media_path)[0]
    ext = (ext or "srt").lstrip(".").lower()
    return f"{base}.{output_language_tag(lang)}.{ext}"


def normalize_emby_stream_language(stream: dict) -> Optional[str]:
    """从 Emby MediaStream 中解析字幕语言 token。"""
    lang = stream.get("Language")
    disp = stream.get("DisplayLanguage")
    title = stream.get("Title")
    path = stream.get("Path")
    text = " ".join(str(x) for x in (lang, disp, title, path) if x).lower()
    if any(k in text for k in ("zh-cn", "zh-hans", "zh-sg", "chs", "simplified", "简体", "简中")):
        return "zh-cn"
    if any(k in text for k in ("zh-tw", "zh-hant", "zh-hk", "zh-mo", "cht", "traditional", "繁体", "繁體", "繁中")):
        return "zh-tw"
    if any(k in text for k in ("zh-ca", "zh-yue", "yue", "cantonese", "粤语", "粵語")):
        return "zh-ca"
    for raw in (lang, disp, title):
        if not raw:
            continue
        tok = normalize_existing_language(raw)
        if tok:
            return tok
    if path:
        base = os.path.splitext(os.path.basename(str(path)))[0]
        segs = base.split(".")
        for seg in reversed(segs[1:]):
            low = seg.lower()
            if low in SUBTITLE_ROLE_TOKENS or low.isdigit():
                continue
            tok = normalize_existing_language(seg)
            if tok:
                return tok
    return None


# ---------------------------------------------------------------------------
# 已经存在的同名字幕文件
# ---------------------------------------------------------------------------
def _parse_sidecar_entry(base: str, entry: str) -> Optional[tuple[set[str], bool]]:
    """解析一个候选字幕文件名是否是该媒体的外挂字幕，返回 (语言 tokens, 是否无语言标记)。"""
    name, ext = os.path.splitext(entry)
    if ext.lower() not in SUBTITLE_EXTENSIONS:
        return None
    if name == base:
        return set(), True
    prefix = base + "."
    if not name.startswith(prefix):
        return None
    tail = name[len(prefix):]
    parts = [p for p in tail.split(".") if p]
    lang_parts = [
        p for p in parts
        if p.lower() not in SUBTITLE_ROLE_TOKENS and not p.isdigit()
    ]
    if not lang_parts:
        return set(), True
    norm = normalize_existing_language("-".join(lang_parts))
    if norm is None:
        for p in lang_parts:
            norm = normalize_existing_language(p)
            if norm:
                break
    if norm:
        return {norm}, False
    # 有额外标记但完全无法识别语言（例如 chs&eng），视为“有字幕但语言未知”
    return set(), True


def detect_sidecar_subtitles(media_path: str, dir_entries: Iterable[str]) -> tuple[set[str], bool]:
    """扫描同目录文件名，找出与媒体同名的已有外挂字幕。

    返回 (语言 token 集合, 是否存在无语言标记的字幕)。
    例如 Movie.zh-CN.srt / Movie.chs.forced.ass / Movie.srt
    """
    langs: set[str] = set()
    unlabeled = False
    base = os.path.splitext(os.path.basename(media_path))[0]
    for entry in dir_entries:
        parsed = _parse_sidecar_entry(base, entry)
        if parsed is None:
            continue
        toks, is_unlabeled = parsed
        langs |= toks
        if is_unlabeled:
            unlabeled = True
    return langs, unlabeled


def find_sidecar_file_for_language(media_path: str, dir_entries: Iterable[str], lang: str) -> Optional[str]:
    """在同目录里找一条能满足目标语言的外挂字幕文件（返回完整路径）；找不到返回 None。

    优先返回带语言标记且满足目标的文件；没有时再返回“无语言标记”的字幕（与缺失判定规则一致）。
    """
    base = os.path.splitext(os.path.basename(media_path))[0]
    directory = os.path.dirname(media_path) or "."
    unlabeled_file: Optional[str] = None
    for entry in dir_entries:
        parsed = _parse_sidecar_entry(base, entry)
        if parsed is None:
            continue
        toks, is_unlabeled = parsed
        if toks and target_language_satisfied(lang, toks):
            return os.path.join(directory, entry)
        if is_unlabeled and unlabeled_file is None:
            unlabeled_file = os.path.join(directory, entry)
    return unlabeled_file


# ---------------------------------------------------------------------------
# 标题相似度 / 年份
# ---------------------------------------------------------------------------
_YEAR_RE = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")


def _is_plausible_year(year: int) -> bool:
    """片名年份的合理范围：1900 ~ 明年（避免把 Blade Runner 2049 误当成年份）。"""
    import datetime

    return 1900 <= year <= datetime.date.today().year + 1


def extract_year(text: str) -> Optional[int]:
    """取文本中最后一个合理的四位年份。"""
    years = [int(y) for y in _YEAR_RE.findall(text or "") if _is_plausible_year(int(y))]
    if not years:
        return None
    return years[-1]


def extract_years(text: str) -> list[int]:
    return [int(y) for y in _YEAR_RE.findall(text or "")]


def normalize_title(text: str) -> str:
    if not text:
        return ""
    return "".join(ch for ch in str(text).casefold() if ch.isalnum())


def title_similarity(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb or na in nb or nb in na:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


def is_whitelisted_media(patterns: Iterable[str], *, path: str = "", title: str = "", original_title: str = "") -> bool:
    """判断媒体是否命中跳过字幕白名单（片名关键词或路径片段，不区分大小写，包含即命中）。"""
    needles = [str(p or "").strip().casefold() for p in (patterns or [])]
    needles = [n for n in needles if n]
    if not needles:
        return False
    haystacks = [
        str(path or "").casefold(),
        str(path or "").replace("\\", "/").casefold(),
        str(title or "").casefold(),
        str(original_title or "").casefold(),
        os.path.basename(str(path or "")).casefold(),
    ]
    for needle in needles:
        variants = {needle, needle.replace("\\", "/")}
        for variant in variants:
            if variant and any(variant in hay for hay in haystacks):
                return True
    return False


# ---------------------------------------------------------------------------
# 文件名解析
# ---------------------------------------------------------------------------
QUALITY_RE = re.compile(
    r"(?i)(?<![a-z0-9])(?:"
    r"2160p|1080p|1080i|720p|576p|480p|4k|8k|uhd|"
    r"bluray|blu-ray|brrip|bdrip|bdremux|remux|web-dl|webdl|webrip|hdtv|"
    r"dvdrip|hdrip|hdcam|camrip|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|xvid|divx|av1|vp9|"
    r"10bit|8bit|hdr10\+?|hdr10|hdr|dolby[ ._]?vision|dovi|"
    r"atmos|dts(?:-hd)?|truehd|ddp?[ ._]?(?:5[ ._]?1|7[ ._]?1|2[ ._]?0)|"
    r"aac(?:[ ._]?(?:5[ ._]?1|2[ ._]?0))?|ac3|eac3|flac|mp3|opus|"
    r"proper|repack|extended|unrated|remastered|imax|internal|multi|"
    r"dual[ ._-]?audio|nf|amzn|dsnp|hmax|atvp"
    r")(?![a-z0-9])"
)

# 剧集：S01E02 / S01.E02 / S01E02 / 1x02 / 第1季第2集 / 第2集 / EP02
_EP_SE_RE = re.compile(r"(?i)s(\d{1,2})[ ._-]*e[px]?(\d{1,4})(?![0-9])")
_EP_X_RE = re.compile(r"(?i)(?<!\d)(\d{1,2})x(\d{1,4})(?!\d)")
_EP_CN_BOTH_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百]{1,4})\s*季\s*[. _\-]*第\s*([0-9一二三四五六七八九十百]{1,4})\s*[集话話]")
_EP_CN_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百]{1,4})\s*[集话話]")
_EP_BARE_RE = re.compile(r"^\d{1,4}$")
# 独立的 EP02 / E02 token（前面不能紧跟字母数字，避免把 Se7en 之类误判为集数）
_EP_TOKEN_RE = re.compile(r"(?i)(?<![a-z0-9])(?:episode|ep|e)[ ._-]?(\d{1,4})(?![0-9])")
# 方括号/书名号包住的集数：如 [01]、【02】、[03v2]、[12-13]（合集按首集号）
_EP_BRACKET_RE = re.compile(r"[\[【]\s*(\d{1,4})(?:\s*[vV]\d+)?(?:\s*[-–—~～]\s*\d{1,4})?\s*[\]】]")
# 压制组方括号 hash（如 [E2408BC6]），不能把其中的 E2408 当集数
_BRACKET_HASH_RE = re.compile(r"\[[0-9A-Fa-f]{6,12}\]")
# 半集/特别篇编号，如 08.5.strm、13.5.strm、假面骑士零一 35.5 新创华版.strm
_EP_HALF_RE = re.compile(r"(?<![0-9A-Za-z])(\d{1,4})\.5(?![0-9])")
# 文件名中的独立数字（前后不是字母/数字/中文），如 "Kamen Rider Black 01 (BD)"
_EP_STANDALONE_RE = re.compile(r"(?<![A-Za-z0-9\u4e00-\u9fff])(\d{1,4})(?![0-9A-Za-z\u4e00-\u9fff])")
_NON_EPISODE_NUMBERS = {480, 576, 720, 1080, 2160}
_SPECIAL_MARKERS_RE = re.compile(
    r"(?i)(剧场版|劇場版|特别篇|特別篇|超战斗|超電王|超电王|三部曲|导演剪辑|导演剪接|总集篇|花絮|预告"
    r"|(?<![a-z])(?:movie|ova|oav|sp\d*|hyper[ ._-]?battle)(?![a-z]))"
)
_NUMBER_RANGE_NEIGHBORS = "-–—~～×"
_TV_CONTEXT_DIR_NAMES = {
    "tv", "tv shows", "tvshows", "tv series", "series", "shows",
    "anime", "动漫", "動漫", "动画", "動畫", "番剧", "番劇",
    "剧集", "电视剧", "连续剧", "剧集库",
}


def _is_episode_number(num: int, *, allow_four_digit: bool = False) -> bool:
    if num <= 0 or num in _NON_EPISODE_NUMBERS:
        return False
    if not allow_four_digit and num > 999:
        return False
    # 四位数字可能是年份，不作为集数
    import datetime

    if 1900 <= num <= datetime.date.today().year + 1:
        return False
    return True

_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(text: str) -> Optional[int]:
    """解析 1~999 的中文数字（一、十二、二十三、一百零五）。"""
    if not text:
        return None
    if text.isdigit():
        return int(text)
    total, current = 0, 0
    for ch in text:
        if ch in _CN_NUM:
            current = _CN_NUM[ch]
        elif ch == "十":
            total += (current or 1) * 10
            current = 0
        elif ch == "百":
            total += (current or 1) * 100
            current = 0
        else:
            return None
    return total + current


def extract_season_episode(text: str) -> tuple[Optional[int], Optional[int]]:
    """从任意文本（文件名 / 字幕候选名）中提取 (季, 集)，找不到为 None。

    - S01E02 / S01.E02 / 1x02 -> (1, 2)
    - 第1季第2集 / 第一季第二集 -> (1, 2)
    - 第2集 -> (None, 2)
    - EP02 / E02（独立 token）-> (None, 2)
    """
    if not text:
        return None, None
    m = _EP_SE_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _EP_X_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = _EP_CN_BOTH_RE.search(text)
    if m:
        return _cn_to_int(m.group(1)), _cn_to_int(m.group(2))
    m = _EP_CN_RE.search(text)
    if m:
        return None, _cn_to_int(m.group(1))
    m = _EP_TOKEN_RE.search(text)
    if m:
        return None, int(m.group(1))
    return None, None


def _clean_title(text: str) -> str:
    if not text:
        return ""
    s = text.replace("_", " ")
    s = re.sub(r"[\.]+", " ", s)
    s = re.sub(r"\s+", " ", s)
    s = s.strip()
    # 去掉尾部残留的分隔符/括号/引号
    s = s.rstrip(" \t-–—:|·,，;；~～([【（{《\"'")
    s = s.lstrip(" \t-–—:|·,，;；~～")
    return s.strip()


def _parse_movie_text(text: str) -> tuple[str, Optional[int]]:
    """从文件名/目录名中解析 (标题, 年份)。"""
    if not text:
        return "", None
    qm = QUALITY_RE.search(text)
    cut = qm.start() if qm else len(text)
    head = text[:cut]
    years = [m for m in _YEAR_RE.finditer(head) if _is_plausible_year(int(m.group(1)))]
    if years:
        ym = years[-1]
        title = _clean_title(head[:ym.start()])
        if title:
            return title, int(ym.group(1))
        # 标题本身就是年份数字（如 1917、2012），不算年份
        return _clean_title(head), None
    return _clean_title(head), None


def _parse_folder_title(name: str) -> tuple[str, Optional[int]]:
    if not name:
        return "", None
    years = [m for m in _YEAR_RE.finditer(name) if _is_plausible_year(int(m.group(1)))]
    if years:
        ym = years[-1]
        title = _clean_title(name[:ym.start()])
        if title:
            return title, int(ym.group(1))
    return _clean_title(name), None


GENERIC_DIR_NAMES = {
    "movies", "movie", "film", "films", "video", "videos", "media", "downloads",
    "download", "movie library", "电影", "影片", "电影库", "影视", "下载", "4k",
    "1080p", "720p", "2160p", "uhd", "bluray", "blu-ray", "anime", "动漫",
    "动画", "番剧", "tv", "tv shows", "tvshows", "tv series", "series", "shows",
    "剧集", "电视剧", "连续剧", "剧集库", "国产剧", "欧美剧", "日韩剧",
    "mnt", "media root", "root",
}
GENERIC_FILE_STEMS = {"movie", "video", "index", "main", "film", "title", "media", "play"}


def _is_generic_dir(name: str) -> bool:
    s = (name or "").strip().lower()
    if not s:
        return True
    if s in GENERIC_DIR_NAMES:
        return True
    if re.fullmatch(r"(?:disc|disk|cd)[ ._-]*\d+", s):
        return True
    # 季目录允许带语言/版本后缀，如 S01.国语、Season 1 中字、第1季 国语
    if re.match(r"(?i)^(?:season|series|s)[ ._-]*\d{1,2}(?=$|[ ._-]|[\u4e00-\u9fff])", s):
        return True
    if re.match(r"^第\s*[0-9一二三四五六七八九十百]+\s*季(?=$|[ ._-]|[\u4e00-\u9fff])", s):
        return True
    return False


def _season_from_dir(name: str) -> Optional[int]:
    s = (name or "").strip()
    if not s:
        return None
    m = re.match(r"(?i)^(?:season|series|s)[ ._-]*(\d{1,2})(?=$|[ ._-]|[\u4e00-\u9fff])", s)
    if m:
        return int(m.group(1))
    m = re.match(r"^第\s*([0-9一二三四五六七八九十百]{1,4})\s*季(?=$|[ ._-]|[\u4e00-\u9fff])", s)
    if m:
        return _cn_to_int(m.group(1))
    if s.lower() in ("specials", "special", "sp", "特别篇", "番外"):
        return 0
    return None


@dataclass
class ParsedMedia:
    kind: str  # "movie" | "episode"
    title: str
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None


def _is_tv_context(path: str) -> bool:
    """路径里是否包含 TV/剧集/动漫 等剧集根目录标识（用于判断无标准标记的文件是否按剧集解析）。"""
    try:
        parts = Path(path).parts
    except Exception:
        parts = path.replace("\\", "/").split("/")
    return any(str(part).strip().lower() in _TV_CONTEXT_DIR_NAMES for part in parts)


def parse_media_filename(path: str) -> ParsedMedia:
    """仅根据文件路径/文件名推断影片信息（无 Emby 元数据时的兜底）。"""
    p = Path(path)
    stem = p.stem
    # 方括号 hash 可能含 E+数字（如 [E2408BC6]），先剔除再解析集数，避免把 hash 当集号
    parse_stem = _BRACKET_HASH_RE.sub("", stem)
    parent = p.parent.name
    grand = p.parent.parent.name
    tv_context = _is_tv_context(path)

    # ---------------- 剧集 ----------------
    season: Optional[int] = None
    episode: Optional[int] = None
    prefix: Optional[str] = None
    m = None
    pat = None
    for pat in (_EP_SE_RE, _EP_X_RE, _EP_CN_BOTH_RE):
        m = pat.search(parse_stem)
        if m:
            break
    if m:
        if pat is _EP_CN_BOTH_RE:
            season = _cn_to_int(m.group(1))
            episode = _cn_to_int(m.group(2))
        else:
            season = int(m.group(1))
            episode = int(m.group(2))
        prefix = parse_stem[:m.start()]
    else:
        cm = _EP_CN_RE.search(parse_stem)
        if cm:
            episode = _cn_to_int(cm.group(1))
            prefix = parse_stem[:cm.start()]
        else:
            em = _EP_TOKEN_RE.search(parse_stem)
            if em:
                episode = int(em.group(1))
                prefix = parse_stem[:em.start()]

    parent_season = _season_from_dir(parent)
    # 剧集目录下的常见非标准命名：
    #   [字幕组][剧名][01][1080P].strm / 【字幕组】【剧名】【01】...
    #   Kamen Rider Black 01 (BD).strm / 假面骑士零一 01 新创华版.strm
    #   01.strm / 08.5.strm
    if episode is None and (tv_context or parent_season is not None):
        for bm in _EP_BRACKET_RE.finditer(parse_stem):
            num = int(bm.group(1))
            if _is_episode_number(num, allow_four_digit=True):
                episode = num
                prefix = parse_stem[:bm.start()]
                break
        if episode is None:
            half_m = _EP_HALF_RE.search(parse_stem)
            if half_m and _is_episode_number(int(half_m.group(1)), allow_four_digit=True):
                episode = int(half_m.group(1))
                prefix = parse_stem[:half_m.start()]
        if episode is None and _EP_BARE_RE.match(parse_stem):
            num = int(parse_stem)
            if _is_episode_number(num, allow_four_digit=True):
                episode = num
                prefix = ""
        if episode is None and not _SPECIAL_MARKERS_RE.search(parse_stem):
            # 排除剧名目录里的数字（如 "假面骑士 555 (2003)" 中的 555）
            show_dir = parent if parent_season is None else grand
            show_nums = {int(x) for x in re.findall(r"\d+", show_dir)}
            candidates: list[tuple[int, re.Match]] = []
            for sm in _EP_STANDALONE_RE.finditer(parse_stem):
                num = int(sm.group(1))
                if num in show_nums or not _is_episode_number(num, allow_four_digit=True):
                    continue
                before = parse_stem[sm.start() - 1] if sm.start() > 0 else ""
                after = parse_stem[sm.end()] if sm.end() < len(parse_stem) else ""
                if (before and before in _NUMBER_RANGE_NEIGHBORS) or (after and after in _NUMBER_RANGE_NEIGHBORS):
                    continue
                # 排除 5.1 这类版本号/声道号
                if (before == "." and sm.start() >= 2 and parse_stem[sm.start() - 2].isdigit()) or (
                    after == "." and sm.end() + 1 < len(parse_stem) and parse_stem[sm.end() + 1].isdigit()
                ):
                    continue
                candidates.append((num, sm))
            if candidates:
                episode, sm = candidates[-1]
                prefix = parse_stem[:sm.start()]

    if episode is not None:
        if season is None:
            if parent_season is not None:
                season = parent_season
            elif parent.lower() in ("specials", "special", "sp", "特别篇", "番外"):
                season = 0
            else:
                season = 1
        # 剧集目录优先级高于文件名前缀：如 假面骑士 V3 (1973)/Season 01/V3 22 BD.strm
        # 避免把 "V3" 当成完整剧名；无剧集目录时再用文件名前缀解析。
        parent_is_season = parent_season is not None or parent.lower() in ("specials", "special", "sp", "特别篇", "番外")
        series_dir = grand if parent_is_season else parent
        if (not series_dir or _is_generic_dir(series_dir)) and grand and not _is_generic_dir(grand):
            series_dir = grand
        folder_title, folder_year = "", None
        if series_dir and not _is_generic_dir(series_dir):
            folder_title, folder_year = _parse_folder_title(series_dir)
        prefix_title, prefix_year = "", None
        if prefix and prefix.strip():
            prefix_title, prefix_year = _parse_movie_text(prefix)
        title, year = "", None
        if folder_title:
            title, year = folder_title, folder_year
        elif prefix_title:
            title, year = prefix_title, prefix_year
        if not title:
            title = _clean_title(stem)
        if year is None:
            for text in (prefix or "", grand, parent):
                y = extract_year(text)
                if y is not None:
                    year = y
                    break
        return ParsedMedia("episode", title or _clean_title(stem), year=year, season=season, episode=episode)

    # ---------------- 电影 ----------------
    folder_title, folder_year = _parse_folder_title(parent)
    folder_ok = bool(folder_title) and not _is_generic_dir(parent)
    file_title, file_year = _parse_movie_text(stem)
    file_is_generic = (not file_title) or file_title.lower() in GENERIC_FILE_STEMS

    if folder_ok and folder_year is not None:
        return ParsedMedia("movie", folder_title, year=folder_year)
    if file_year is not None:
        title = folder_title if (file_is_generic and folder_ok) else (file_title or folder_title)
        return ParsedMedia("movie", title or _clean_title(stem), year=file_year)
    # 无年份
    if folder_ok and (file_is_generic or not file_title):
        return ParsedMedia("movie", folder_title)
    return ParsedMedia("movie", file_title or (folder_title if folder_ok else "") or _clean_title(stem))


def prefer_local_episode(
    path: str,
    season: Optional[int],
    episode: Optional[int],
    parsed: Optional[ParsedMedia] = None,
) -> bool:
    """判断是否应使用本地路径解析出的季/集覆盖 Emby 元数据。

    仅修正明显异常的 Emby 解析（年份被当成季/集、超大编号）或本地路径存在明确
    季目录 / 标准 SxxExx 标记且与 Emby 冲突的情况，避免误改正常的剧集编号。
    """
    parsed = parsed or parse_media_filename(path)
    if parsed.kind != "episode" or parsed.season is None or parsed.episode is None:
        return False
    if season == parsed.season and episode == parsed.episode:
        return False

    def implausible(value: Optional[int], *, is_season: bool) -> bool:
        if value is None or value < 0:
            return True
        if value >= 1900:
            return True
        if is_season and value > 99:
            return True
        if not is_season and (value > 999 or value == 0):
            return True
        return False

    if implausible(season, is_season=True) or implausible(episode, is_season=False):
        return True
    p = Path(path)
    parent_season = _season_from_dir(p.parent.name)
    if parent_season is not None and parent_season == parsed.season:
        return True
    m = _EP_SE_RE.search(p.stem)
    if m and int(m.group(1)) == parsed.season and int(m.group(2)) == parsed.episode:
        return True
    return False


def is_meaningful_name(stem: str) -> bool:
    """去掉集数、年份、压制参数后，文件名是否还包含足够的标题信息。"""
    text = stem or ""
    text = _EP_SE_RE.sub(" ", text)
    text = _EP_X_RE.sub(" ", text)
    text = _EP_CN_BOTH_RE.sub(" ", text)
    text = _EP_CN_RE.sub(" ", text)
    text = _YEAR_RE.sub(" ", text)
    text = QUALITY_RE.sub(" ", text)
    # 语言/字幕标记不算标题信息，如 "S01E772.国语" 去掉后没有片名
    text = re.sub(r"(国语|國語|粤语|粵語|双语|雙語|中字|中文字幕|中英字幕|简繁|繁简|简体|繁体|繁體|简中|繁中)", " ", text)
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin_text = "".join(re.findall(r"[A-Za-z]+", text)).lower()
    if cjk < 2 and latin_text in {"movie", "video", "film", "index", "main", "media", "play", "title", "episode", "show"}:
        return False
    latin = len(re.findall(r"[A-Za-z]", text))
    return cjk >= 2 or latin >= 3
