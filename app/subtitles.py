"""字幕内容处理：识别格式、解包、编码转换（统一为 UTF-8）、有效性校验。"""
from __future__ import annotations

import gzip
import io
import os
import re
import zipfile
from typing import Iterable, Optional

from .models import DownloadError
from .naming import ALLOWED_SUBTITLE_EXTS

MAX_SUBTITLE_BYTES = 20 * 1024 * 1024  # 单条字幕上限 20MB


def resolve_ext(candidate_format: str = "", downloaded_ext: str = "", file_name: str = "") -> str:
    """确定最终字幕扩展名：下载结果 > 候选格式 > 文件名后缀 > srt。"""
    name_ext = os.path.splitext(file_name or "")[1]
    for val in (downloaded_ext, name_ext, candidate_format):
        v = (val or "").strip().lower().lstrip(".")
        if v in ALLOWED_SUBTITLE_EXTS:
            return v
    return "srt"


def _zip_name(info: zipfile.ZipInfo) -> str:
    """修正无 UTF-8 标记的 ZIP 中文文件名（Windows 压缩包通常是 GBK）。"""
    name = info.filename
    if not (info.flag_bits & 0x800):
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            return name
        for enc in ("utf-8", "gb18030"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    return name


def _try_unwrap(data: bytes) -> bytes:
    """若内容其实是 gzip / zip（CDN 有时会这样返回），先解包。"""
    if data.startswith(b"\x1f\x8b"):
        try:
            return gzip.decompress(data)
        except OSError as e:
            raise DownloadError(f"gzip 字幕解压失败: {e}") from e
    if data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names: list[tuple[str, zipfile.ZipInfo]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = _zip_name(info)
                    clean = name.replace("\\", "/")
                    if "__MACOSX" in clean.split("/"):
                        continue
                    base = os.path.basename(clean)
                    if not base or base.startswith("."):
                        continue
                    if os.path.splitext(base)[1].lower().lstrip(".") not in ALLOWED_SUBTITLE_EXTS:
                        continue
                    names.append((name, info))
                if len(names) == 1:
                    return zf.read(names[0][1])
                if len(names) > 1:
                    raise DownloadError("下载内容是包含多个字幕文件的压缩包，无法直接确定使用哪一个")
                raise DownloadError("压缩包内没有可用的字幕文件")
        except zipfile.BadZipFile as e:
            raise DownloadError(f"ZIP 字幕解压失败: {e}") from e
    if data.startswith(b"Rar!") or data.startswith(b"7z\xbc\xaf\x27\x1c"):
        raise DownloadError("下载内容是 RAR/7z 压缩包，无法直接作为字幕保存")
    return data


_COMMON_CJK = "的一是不了在人有我他这這个個们們中来來上大为為和国國地到以说說时要時就出会會可也你对對生能而子那得于於着下自之年过過发發后後作里裡用道行所然家种種事成方多经經么麼去法学學如都同现現当當没沒动動面起看定天分还還进進好小部其些主样樣理心她本前开開但因只从從想实實日军軍者意无力無它与與长長把机機十民第公此已工使情明性知全三又关關点點正业業外将將两兩高间間由问問很最重并並物手应應战戰向头頭文体體政美相见見被利什二等产產或新己制身果加西斯月话話合回特代内內信表化老给給世位次度门門任常先海通教儿兒原东東声聲提立及比员員解水名真论論处處走义義各入几幾口认認条條平系气氣题題活尔爾更别別打女变變四神总總何电電数數安少报報才结結反受目太量再感建务務做接必场場件计計管期市直德资資命山金指克许許统統区區保至队隊形社便空决決治展马馬科司五基眼书書非则則听聽白却卻界达達光放强強即像难難且权權思王象完设設式色路记記南品住告类類求据據程北边邊死张張该該交规規万萬取拉格望觉覺术術领領共确確認传傳师師观觀清今切院让讓识識候带帶导導争爭运運笑飞飛风風步改收根干幹造言联聯持组組每济濟车車亲親极極林服快办辦议議往元英士证證近失转轉夫令准準布始怎呢存未远遠叫台单單影具罗羅字爱愛击擊流备備兵连連调調深商算质質团團集百需价價花党黨华華城石级級整府离離况況亚亞请請技际際约約示复復病息究线線似官火断斷精满滿支视視消越器容照须須九增研写寫称稱企八功吗嗎包片史委乎查轻易輕早曾除农農找装裝广廣显顯吧阿李标標谈談吃图圖念六引历歷首医醫局突专專费費号號尽盡另周较較注语語仅僅考落青随隨选選列武红紅响響虽雖推势勢参參希古众眾构構房半节節土投某案黑维維革划劃敌敵致陈陳律足态態护護七兴興派孩验驗责責营營星够夠章音跟志底站严嚴巴例防族供效续續施留讲講型料终終答紧緊黄黃绝絕奇察母京段依批群项項故按河米围圍江织織害斗双雙境客纪紀采採举舉杀殺攻父苏蘇密低朝友诉訴止细細愿願千值仍男钱錢破网網热熱助倒育属屬坐帝限船脸臉职職速刻乐樂否刚剛威毛状狀率甚独獨球般普怕弹彈校苦创創假久错錯承印晚兰蘭试試股拿脑腦预預谁誰益阳陽若哪微尼继繼送急血惊驚伤傷素药藥适適波夜省初喜卫衛源食险險待述陆陸习習置居劳勞财財环環排福纳納欢歡雷警获獲模充负負云雲停木游龙龍树樹疑层層冷洲冲衝射略范範竟句室异異激汉漢村哈策演简簡卡罪判担擔州静退既衣您宗积積余餘痛检檢差富灵靈协協角占配征修皮挥揮胜勝降阶階审審沉坚堅善妈媽刘劉读讀啊超免压壓银銀买買皇养養伊怀懷执執副乱亂抗犯追帮幫宣佛岁歲航优優怪香著田铁鐵控税稅左右份穿艺藝背阵陣草脚腳概恶惡块塊顿頓敢守酒岛島托央户戶烈洋哥索胡款靠评評版宝寶座释釋景顾顧弟登货貨互付伯慢欧歐换換闻聞危忙核暗姐介坏壞讨討丽麗良序升监監临臨亮露永呼味野架域沙掉括舰艦鱼魚杂雜误誤湾灣吉减減编編楚肯测測败敗屋跑梦夢散温溫困剑劍渐漸封救贵貴枪槍缺楼樓县縣尚毫移娘朋画畫班智亦耳恩短掌恐遗遺固席松秘谢謝鲁魯遇康虑慮幸均销銷钟鐘诗詩藏赶趕剧劇票损損忽巨炮旧舊端探湖录錄叶葉春乡鄉附吸予礼禮港雨呀板庭妇婦归歸睛饭飯额額含顺順输輸摇搖招婚脱脫补補谓謂督毒油疗療旅泽澤材灭滅逐莫笔筆亡鲜鮮词詞圣聖择擇寻尋厂廠睡博勒烟煙授诺諾伦倫岸奥奧唐卖賣俄炸载載洛健堂旁宫宮喝借君禁阴陰园園谋謀避抓荣榮姑孙孫逃牙束跳顶頂玉镇鎮雪午练練迫爷爺篇肉嘴馆館遍凡础礎洞卷坦牛宁寧纸紙诸諸训訓私庄莊祖丝絲翻暴森塔默握戏戲隐隱熟骨访訪弱蒙歌店鬼软軟典欲萨薩伙遭盘盤爸扩擴盖蓋弄雄稳穩忘亿億刺拥擁徒姆杨楊齐齊赛賽趣曲刀床迎冰虚虛玩析窗醒妻透购購替塞努休虎扬揚途侵刑绿綠兄迅套贸貿毕畢唯谷轮輪库庫阵陣逐"
# 上面字符串包含常见简繁体字，仅用于编码猜测打分


_COMMON_SET = set(_COMMON_CJK) | {"，", "。"}


def _cjk_score(text: str) -> int:
    return sum(1 for ch in text if ch in _COMMON_SET)


_UTF16_LE_SCRIPT_INFO = b"[\x00S\x00c\x00r\x00i\x00p\x00t\x00 \x00I\x00n\x00f\x00o\x00]"
_UTF16_BE_SCRIPT_INFO = b"\x00[\x00S\x00c\x00r\x00i\x00p\x00t\x00 \x00I\x00n\x00f\x00o\x00]"
_UTF16_LE_SRT_HEAD = b"1\x00\r\x00\n\x00"
_UTF16_BE_SRT_HEAD = b"\x001\x00\r\x00\n\x00"


def _decode_utf16_body(body: bytes, encoding: str) -> str:
    if len(body) % 2:
        body = body[:-1]
    text = body.decode(encoding, errors="replace")
    # 某些字幕文件在 UTF-16 正文前残留少量损坏前缀，识别到头部后截掉
    for marker in ("[Script Info]", "[Events]", "1\r\n"):
        idx = text.find(marker)
        if 0 < idx <= 64 and not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in text[:idx]):
            return text[idx:]
    return text


def _decode_utf16_without_bom(data: bytes) -> Optional[str]:
    """识别没有 BOM（或 BOM 已损坏成 UTF-8 替换符）的 UTF-16 字幕。"""
    for sig, encoding in (
        (_UTF16_LE_SCRIPT_INFO, "utf-16-le"),
        (_UTF16_BE_SCRIPT_INFO, "utf-16-be"),
        (_UTF16_LE_SRT_HEAD, "utf-16-le"),
        (_UTF16_BE_SRT_HEAD, "utf-16-be"),
    ):
        pos = data.find(sig)
        if 0 <= pos <= 64:
            return _decode_utf16_body(data[pos:], encoding)
    sample = data[:4096]
    if len(sample) < 8:
        return None
    pairs = len(sample) // 2
    even_nulls = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
    odd_nulls = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
    min_nulls = max(4, pairs // 5)
    if odd_nulls >= min_nulls and even_nulls * 4 <= odd_nulls:
        return _decode_utf16_body(data, "utf-16-le")
    if even_nulls >= min_nulls and odd_nulls * 4 <= even_nulls:
        return _decode_utf16_body(data, "utf-16-be")
    return None


def _decode_to_utf8(data: bytes) -> str:
    """把字幕字节解码为字符串（优先 UTF-8，其次 UTF-16，再猜 GB18030 / Big5）。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        # 个别迅雷字幕是 UTF-16 BOM 但末尾多/少一个字节（长度为奇数），先对齐再解码
        body = data if len(data) % 2 == 0 else data[:-1]
        try:
            return body.decode("utf-16")
        except UnicodeDecodeError:
            return body.decode("utf-16", errors="replace")
    utf16 = _decode_utf16_without_bom(data)
    if utf16 is not None:
        return utf16
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    candidates: list[tuple[float, str]] = []
    for enc in ("gb18030", "big5"):
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        candidates.append((_cjk_score(text), text))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    for enc in ("cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


_MICRODVD_RE = re.compile(r"^\{\d+\}\{\d*\}")
_SRT_DASH_TIMELINE_RE = re.compile(
    r"(?m)^(\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*[-–—]\s*(\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*$"
)


def detect_subtitle_format(text: str, declared_ext: str = "") -> str:
    """根据实际内容识别字幕格式，修正源站把 ASS/SSA/VTT 标成 SRT 的情况。"""
    s = text.lstrip("\ufeff").strip()
    head = s[:8192].lower()
    declared = (declared_ext or "").strip().lower().lstrip(".")
    if not s:
        return declared if declared in ALLOWED_SUBTITLE_EXTS else "srt"
    if _MICRODVD_RE.match(s):
        return "sub"
    if head.startswith("webvtt"):
        return "vtt"
    if (
        "[script info]" in head
        or "[v4+ styles]" in head
        or "[v4 styles]" in head
        or re.search(r"(?m)^dialogue\s*:", s[:8192], re.IGNORECASE)
    ):
        if "[v4 styles]" in head and "[v4+ styles]" not in head:
            return "ssa"
        return "ass"
    if "-->" in s:
        return "vtt" if declared == "vtt" else "srt"
    if declared in ALLOWED_SUBTITLE_EXTS:
        return declared
    return "srt"


def _validate(text: str, ext: str) -> None:
    s = text.lstrip("\ufeff").strip()
    if "\x00" in s:
        raise DownloadError("字幕内容包含二进制数据，疑似不是文本字幕")
    if len(s) < 10:
        raise DownloadError("字幕内容过短，疑似无效")
    head = s[:2048].lower()
    if head.startswith("<!doctype") or head.startswith("<html"):
        raise DownloadError("返回内容像 HTML 页面，疑似下载失败")
    if head.startswith("{") and not _MICRODVD_RE.match(head):
        raise DownloadError("返回内容像 JSON / 错误信息，疑似下载失败")
    if ext == "srt":
        if "-->" not in s:
            raise DownloadError("不是有效的 SRT 字幕（缺少时间轴 -->）")
    elif ext in ("ass", "ssa"):
        if "[script info]" not in head and "dialogue:" not in s.lower():
            raise DownloadError("不是有效的 ASS/SSA 字幕")
    elif ext == "vtt":
        if "webvtt" not in head and "-->" not in s:
            raise DownloadError("不是有效的 VTT 字幕")
    elif ext == "sub":
        if "-->" not in s and not _MICRODVD_RE.match(s) and not any(ch.isalpha() for ch in s):
            raise DownloadError("不是有效的 SUB 字幕")


def prepare_subtitle_ex(data: bytes, ext: str) -> tuple[bytes, str]:
    """处理下载到的原始字幕，返回 (UTF-8 字节, 实际格式扩展名)。

    处理顺序：解包 -> 转 UTF-8 -> 去掉尾部 NUL 填充 -> 识别实际格式 -> 校验。
    """
    if not data:
        raise DownloadError("字幕内容为空")
    if len(data) > MAX_SUBTITLE_BYTES:
        raise DownloadError(f"字幕文件过大（>{MAX_SUBTITLE_BYTES // 1024 // 1024}MB）")
    ext = (ext or "srt").strip().lower().lstrip(".")
    if ext not in ALLOWED_SUBTITLE_EXTS:
        ext = "srt"
    raw = _try_unwrap(data)
    if len(raw) > MAX_SUBTITLE_BYTES:
        raise DownloadError("解包后的字幕文件过大")
    text = _decode_to_utf8(raw)
    # 个别 CDN 返回的 ASS/SRT 末尾带 NUL 填充（可能还夹杂末尾换行）；只清理尾部，
    # 正文中的 NUL 仍判为二进制。兼容把时间轴写成单个连字符的 SRT。
    if "\x00" in text:
        text = re.sub(r"[\x00 \t\r\n]+$", "", text)
    if "-->" not in text:
        text = _SRT_DASH_TIMELINE_RE.sub(r"\1 --> \2", text)
    actual_ext = detect_subtitle_format(text, ext)
    _validate(text, actual_ext)
    out = text.encode("utf-8")
    if len(out) > MAX_SUBTITLE_BYTES:
        raise DownloadError("转换后的字幕文件过大")
    return out, actual_ext


def prepare_subtitle(data: bytes, ext: str) -> bytes:
    """处理下载到的原始字幕：解包 -> 转 UTF-8 -> 校验 -> 返回 UTF-8 字节。"""
    return prepare_subtitle_ex(data, ext)[0]
