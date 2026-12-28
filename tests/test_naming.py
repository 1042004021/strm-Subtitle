"""文件名解析 / 语言 / 字幕命名测试。"""
from __future__ import annotations

import os
import tempfile
import unittest

from app.naming import (
    detect_sidecar_subtitles,
    existing_tokens_satisfy,
    extract_season_episode,
    missing_target_languages,
    target_language_satisfied,
    is_meaningful_name,
    is_whitelisted_media,
    normalize_emby_stream_language,
    normalize_existing_language,
    normalize_target_language,
    output_language_tag,
    parse_media_filename,
    parse_target_languages,
    prefer_local_episode,
    subtitle_output_path,
    title_similarity,
)


class TestLanguage(unittest.TestCase):
    def test_target_normalization(self):
        cases = {
            "zh": "zh-cn", "ZH": "zh-cn", "zh-Hans": "zh-cn", "chs": "zh-cn", "zh_CN": "zh-cn",
            "zh-Hant": "zh-tw", "cht": "zh-tw", "zh-HK": "zh-tw", "zh-TW": "zh-tw",
            "zh-ca": "zh-ca", "ze": "ze",
            "eng": "en", "English": "en", "jpn": "ja", "kor": "ko",
            "pt-BR": "pt-br", "en-US": "en-us",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_target_language(raw), expected)

    def test_target_normalization_invalid(self):
        for bad in ("", "  ", "??", "中文语言", "z"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_target_language(bad)

    def test_parse_target_languages(self):
        self.assertEqual(parse_target_languages("zh-cn, zh-tw, en, CHS"), ["zh-cn", "zh-tw", "en"])
        self.assertEqual(parse_target_languages(""), [])

    def test_output_tags_and_paths(self):
        self.assertEqual(output_language_tag("zh-cn"), "zh-CN")
        self.assertEqual(output_language_tag("zh-tw"), "zh-TW")
        self.assertEqual(output_language_tag("en"), "en")
        self.assertEqual(output_language_tag("pt-br"), "pt-BR")
        self.assertEqual(output_language_tag("zh-ca"), "zh-HK")
        self.assertEqual(subtitle_output_path("/media/Inception (2010)/Inception (2010).mkv", "zh-cn"), "/media/Inception (2010)/Inception (2010).zh-CN.srt")
        self.assertEqual(subtitle_output_path("/media/Show/Show.S01E01.strm", "zh-tw", "ass"), "/media/Show/Show.S01E01.zh-TW.ass")
        self.assertEqual(subtitle_output_path("/media/Movie.2020.strm", "pt-br"), "/media/Movie.2020.pt-BR.srt")

    def test_existing_language_normalization(self):
        cases = {
            "zh": "zh", "zho": "zh", "chi": "zh", "Chinese": "zh", "中文": "zh", "双语": "zh",
            "zh-CN": "zh-cn", "zh-Hans": "zh-cn", "zh-Hans-CN": "zh-cn", "chs": "zh-cn",
            "Chinese (Simplified)": "zh-cn", "Chinese Simplified": "zh-cn",
            "zh-TW": "zh-tw", "zh-HK": "zh-tw", "zh-Hant": "zh-tw", "cht": "zh-tw",
            "Chinese (Traditional)": "zh-tw", "Cantonese": "zh-ca", "zh-yue": "zh-ca",
            "eng": "en", "English (US)": "en", "en-US": "en", "jpn": "ja", "Japanese": "ja",
            "kor": "ko", "pt-BR": "pt", "greek": "el", "zh_cn": "zh-cn",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_existing_language(raw), expected)
        for bad in ("", None, "unknown", "sdh", "default"):
            with self.subTest(bad=bad):
                self.assertIsNone(normalize_existing_language(bad))

    def test_chinese_targets_are_alternatives(self):
        # 单个具体目标仍保留原语义（供字幕源候选过滤用）
        self.assertFalse(existing_tokens_satisfy("zh-cn", {"zh-tw"}))
        # 已有字幕满足判定：简/繁/粤任意一种中文字幕即满足任意中文目标
        for target in ("zh-cn", "zh-tw", "zh-ca"):
            for toks in ({"zh-cn"}, {"zh-tw"}, {"zh-ca"}, {"zh"}, {"ze"}):
                self.assertTrue(target_language_satisfied(target, toks), (target, toks))
        self.assertFalse(target_language_satisfied("zh-cn", {"en"}))
        self.assertTrue(target_language_satisfied("en", {"en"}))
        self.assertFalse(target_language_satisfied("ja", {"zh-cn"}))
        # 目标语言列表：中文组整组满足，不残留另一种简繁
        self.assertEqual(missing_target_languages(["zh-cn", "zh-tw"], {"zh-cn"}), [])
        self.assertEqual(missing_target_languages(["zh-cn", "zh-tw"], {"zh-tw"}), [])
        self.assertEqual(missing_target_languages(["zh-cn", "zh-tw", "en"], {"zh-tw", "en"}), [])
        self.assertEqual(missing_target_languages(["zh-cn", "zh-tw"], set()), ["zh-cn", "zh-tw"])
        self.assertEqual(missing_target_languages(["zh-cn", "zh-tw", "en"], {"zh-cn"}), ["en"])
        self.assertEqual(missing_target_languages(["en", "ja"], {"zh-cn"}), ["en", "ja"])

    def test_existing_tokens_satisfy(self):
        self.assertTrue(existing_tokens_satisfy("zh-cn", {"zh-cn"}))
        self.assertTrue(existing_tokens_satisfy("zh-cn", {"zh"}))  # 语言未知的中文算满足
        self.assertFalse(existing_tokens_satisfy("zh-cn", {"zh-tw"}))
        self.assertTrue(existing_tokens_satisfy("zh-tw", {"zh-tw"}))
        self.assertTrue(existing_tokens_satisfy("zh-tw", {"zh-ca"}))
        self.assertTrue(existing_tokens_satisfy("zh-tw", {"zh"}))
        self.assertFalse(existing_tokens_satisfy("zh-tw", {"zh-cn"}))
        self.assertTrue(existing_tokens_satisfy("zh-ca", {"zh-tw"}))
        self.assertTrue(existing_tokens_satisfy("ze", {"zh-cn"}))
        self.assertTrue(existing_tokens_satisfy("en", {"en"}))
        self.assertFalse(existing_tokens_satisfy("en", {"fr"}))
        self.assertTrue(existing_tokens_satisfy("pt-br", {"pt"}))
        self.assertFalse(existing_tokens_satisfy("zh-cn", set()))

    def test_emby_stream_language(self):
        cases = [
            ({"Language": "eng"}, "en"),
            ({"Language": "zho"}, "zh"),
            ({"Language": "zh", "DisplayLanguage": "Chinese (Simplified)"}, "zh-cn"),
            ({"Language": "chi", "DisplayLanguage": "Chinese (Traditional)"}, "zh-tw"),
            ({"Language": "zh", "Title": "简体中文"}, "zh-cn"),
            ({"Language": "zh", "Title": "繁体中文"}, "zh-tw"),
            ({"Language": "zh-Hans"}, "zh-cn"),
            ({"Language": "", "Title": "Chinese"}, "zh"),
            ({"Language": "", "IsExternal": True, "Path": "/media/Movie.zh-CN.srt"}, "zh-cn"),
            ({"Language": "", "IsExternal": True, "Path": "/media/Movie.chs.forced.srt"}, "zh-cn"),
            ({"Language": "", "IsExternal": True, "Path": "/media/Movie.srt"}, None),
            ({"Language": "fra"}, "fr"),
        ]
        for stream, expected in cases:
            with self.subTest(stream=stream):
                self.assertEqual(normalize_emby_stream_language(stream), expected)


class TestFilenameParsing(unittest.TestCase):
    def test_movies(self):
        cases = [
            ("/media/movies/Inception (2010)/Inception (2010).mkv", ("Inception", 2010)),
            ("/media/movies/Inception (2010)/Inception (2010).strm", ("Inception", 2010)),
            ("/media/movies/流浪地球.2019.1080p.BluRay.x264.mkv", ("流浪地球", 2019)),
            ("/media/movies/Inception.2010.1080p.BluRay.x264-GROUP.mkv", ("Inception", 2010)),
            ("/media/movies/Blade.Runner.2049.2017.1080p.BluRay.mkv", ("Blade Runner 2049", 2017)),
            ("/media/movies/Blade Runner 2049/Blade Runner 2049.mkv", ("Blade Runner 2049", None)),
            ("/media/movies/1917.2019.1080p.mkv", ("1917", 2019)),
            ("/media/movies/1917 (2019)/1917 (2019).mkv", ("1917", 2019)),
            ("/media/movies/2012.mkv", ("2012", None)),
            ("/media/movies/Charlotte's Web (2006)/Charlotte's Web (2006).mkv", ("Charlotte's Web", 2006)),
            ("/media/movies/Charlotte's.Web.mkv", ("Charlotte's Web", None)),
            ("/media/movies/Se7en.mkv", ("Se7en", None)),
            ("/media/movies/Dune.Part.Two.2024.2160p.WEB-DL.mkv", ("Dune Part Two", 2024)),
            ("/media/movies/电影/盗梦空间 (2010)/盗梦空间.mkv", ("盗梦空间", 2010)),
            ("/media/movies/电影/盗梦空间 (2010)/movie.mkv", ("盗梦空间", 2010)),
            ("/media/movies/电影/流浪地球.mkv", ("流浪地球", None)),
            ("/media/movies/Ocean's Eleven (2001)/Ocean's Eleven.mkv", ("Ocean's Eleven", 2001)),
            ("/media/movies/Rocky (1976)/Rocky 2.mkv", ("Rocky", 1976)),
            ("/media/movies/Film (2020)/[01] Film.mkv", ("Film", 2020)),
        ]
        for path, (title, year) in cases:
            with self.subTest(path=path):
                parsed = parse_media_filename(path)
                self.assertEqual(parsed.kind, "movie")
                self.assertEqual(parsed.title, title)
                self.assertEqual(parsed.year, year)

    def test_episodes(self):
        cases = [
            ("/media/tv/Breaking.Bad.S01E02.720p.mkv", ("Breaking Bad", 1, 2)),
            ("/media/tv/Breaking.Bad/Season 1/Breaking.Bad.S01E02.1080p.mkv", ("Breaking Bad", 1, 2)),
            ("/media/tv/Breaking.Bad/Season 1/S01E02.mkv", ("Breaking Bad", 1, 2)),
            ("/media/tv/Breaking.Bad/Season 1/02.mkv", ("Breaking Bad", 1, 2)),
            ("/media/tv/Breaking.Bad/S02E03.mkv", ("Breaking Bad", 2, 3)),
            ("/media/tv/Breaking.Bad/Season 1/Breaking.Bad.S01.EP02.mkv", ("Breaking Bad", 1, 2)),
            ("/media/tv/庆余年/第二季/第05集.mkv", ("庆余年", 2, 5)),
            ("/media/tv/庆余年/第2季/庆余年.第05集.mkv", ("庆余年", 2, 5)),
            ("/media/tv/庆余年/庆余年.S01E01.2160p.mkv", ("庆余年", 1, 1)),
            ("/media/tv/庆余年/第二季/庆余年.第05集.strm", ("庆余年", 2, 5)),
            ("/media/tv/Show/Season 1/Show - E03.mkv", ("Show", 1, 3)),
            ("/media/tv/Show/Season 2/Show.E04.mkv", ("Show", 2, 4)),
            ("/media/tv/Show (2020) - S01E01.strm", ("Show", 1, 1)),
            ("/media/tv/The.Office.US.S02E01.mkv", ("The Office US", 2, 1)),
            ("/media/tv/Some.Show/Season 1/Some.Show.1x02.mkv", ("Some Show", 1, 2)),
            ("/media/Anime/名侦探柯南 (1996)/S01.国语/S01E772.国语.strm", ("名侦探柯南", 1, 772)),
            ("/media/tv/Show (2020)/Season 1 国语/S01E02.mkv", ("Show", 1, 2)),
            ("/media/tv/庆余年/第1季 国语/第05集.strm", ("庆余年", 1, 5)),
            ("/strm/TV/假面骑士 555 (2003)/[DBD-Raws][假面骑士555][01][1080P][BDRip].strm", ("假面骑士 555", 1, 1)),
            ("/strm/TV/假面骑士 BLACK (1987)/Kamen Rider Black 01 (BD).strm", ("假面骑士 BLACK", 1, 1)),
            ("/strm/TV/假面骑士 V3 (1973)/Season 01/V3 22 BD.strm", ("假面骑士 V3", 1, 22)),
            ("/strm/TV/假面骑士 Saber 圣刃 (2020)/Season 01/08.5.strm", ("假面骑士 Saber 圣刃", 1, 8)),
            ("/strm/TV/相爱穿梭千年 (2015)/01.strm", ("相爱穿梭千年", 1, 1)),
            ("/strm/Anime/JOJO的奇妙冒险 (2012) {tmdb-45790}/Season 01/[Kamigami] JoJo's Bizarre Adventure - 01 [BD x264 1920×1080 FLAC].strm", ("JOJO的奇妙冒险", 1, 1)),
            ("/strm/Anime/名侦探柯南 (1996)/S01_国语/S01E1000_国语.strm", ("名侦探柯南", 1, 1000)),
            # 压制组 hash 以 E+数字 开头时不能把 hash 当集号
            ("/strm/TV/假面骑士 Wizard 巫骑 (2012)/Season 01/[KRL][Kamen Rider Wizard][21][BDRip][1080p][x265_FLAC][HEVC][E2408BC6].strm", ("假面骑士 Wizard 巫骑", 1, 21)),
            ("/strm/TV/假面骑士OOO 欧兹 (2010)/Season 01/[KRL][Kamen Rider OOO][08][BDRip][1080P][x265_AC3][Main10][E4C9DA81].strm", ("假面骑士OOO 欧兹", 1, 8)),
            ("/strm/TV/假面骑士铠武 (2013)/Season 01/[KRL][Kamen Rider Gaim][39][BDRip][x265_FLAC][1920x1080][HEVC][E845B78A].strm", ("假面骑士铠武", 1, 39)),
            # 方括号合集编号按首集号解析
            ("/strm/Anime/辉夜大小姐想让我告白：天才们的恋爱头脑战 (2019)/Season 3/[KTXP+Team.Kaguya][Kaguya_Love_Is_War_3][12-13][GB_CN][HEVC_opus][1080p].strm", ("辉夜大小姐想让我告白：天才们的恋爱头脑战", 3, 12)),
        ]
        for path, (title, season, ep) in cases:
            with self.subTest(path=path):
                parsed = parse_media_filename(path)
                self.assertEqual(parsed.kind, "episode")
                self.assertEqual(parsed.title, title)
                self.assertEqual((parsed.season, parsed.episode), (season, ep))

    def test_extract_season_episode_candidates(self):
        cases = {
            "简体[SRT]绝命毒师S01E02": (1, 2),
            "庆余年(2019)S01E01": (1, 1),
            "Show.S01.EP02.mkv": (1, 2),
            "Show.1x02.mkv": (1, 2),
            "Show S01E02 720p": (1, 2),
            "庆余年第一季_4K_EP01": (None, 1),
            "庆余年 第2季 第05集": (2, 5),
            "Se7en": (None, None),
            "Movie.2013.1080p": (None, None),
            "绝命毒师 第一季 全13集": (None, None),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(extract_season_episode(text), expected)

    def test_meaningful_name(self):
        self.assertTrue(is_meaningful_name("Inception (2010)"))
        self.assertTrue(is_meaningful_name("Severance.S01E02.1080p.WEB-DL"))
        self.assertTrue(is_meaningful_name("流浪地球.2019.2160p"))
        self.assertTrue(is_meaningful_name("Arrival.2016"))
        self.assertFalse(is_meaningful_name("S01E01"))
        self.assertFalse(is_meaningful_name("01"))
        self.assertFalse(is_meaningful_name("E02.1080p"))
        self.assertFalse(is_meaningful_name("movie"))
        self.assertFalse(is_meaningful_name("Show.S01E02.1080p"[:0]))
        self.assertFalse(is_meaningful_name("S01E772.国语"))
        self.assertFalse(is_meaningful_name("S01E02.粤语.中字"))

    def test_title_similarity(self):
        self.assertEqual(title_similarity("Breaking Bad", "Breaking.Bad"), 1.0)
        self.assertEqual(title_similarity("盗梦空间", "盗梦空间"), 1.0)
        self.assertGreater(title_similarity("The Wandering Earth", "Wandering Earth 2019"), 0.7)
        self.assertLess(title_similarity("Inception", "Interstellar"), 0.5)
        self.assertEqual(title_similarity("", "x"), 0.0)

    def test_prefer_local_episode_fixes_emby_misparse(self):
        # Emby 把文件名中的 hash 误当季/集：本地 Season 01 + [13] 更可信
        path = "/strm/TV/假面骑士OOO 欧兹 (2010)/Season 01/[KRL][Kamen Rider OOO][13][BDRip][1080P][x265_AC3][Main10][4E257FAE].strm"
        self.assertTrue(prefer_local_episode(path, 4, 257))
        # Emby 把年份 2023 当成季号：本地 Season 02 + EP01 更可信
        path2 = "/strm/TV/假如…？ (2021) {tmdb-91363}/Season 02/假如…？.第二季.2023.EP01.HD1080P.X264.AAC.English.CHS-ENG.BDYS.strm"
        self.assertTrue(prefer_local_episode(path2, 2023, 1))
        # Emby 把年份 2019 当集号
        path3 = "/strm/TV/寻出个黎明 (2019)/Daybreak.S01.2019.E02.NF.WEB-DL.1080p.DD+5.1.H264-LeagueNF.strm"
        self.assertTrue(prefer_local_episode(path3, 1, 2019))
        # 正常一致的 Emby 元数据不被覆盖（含 hash 以 E 开头的文件名与合集集号）
        path4 = "/strm/TV/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.mkv"
        self.assertFalse(prefer_local_episode(path4, 1, 2))
        path5 = "/strm/TV/假面骑士 Wizard 巫骑 (2012)/Season 01/[KRL][Kamen Rider Wizard][21][BDRip][1080p][x265_FLAC][HEVC][E2408BC6].strm"
        self.assertFalse(prefer_local_episode(path5, 1, 21))
        path6 = "/strm/Anime/辉夜大小姐想让我告白：天才们的恋爱头脑战 (2019)/Season 3/[KTXP+Team.Kaguya][Kaguya_Love_Is_War_3][12-13][GB_CN][HEVC_opus][1080p].strm"
        self.assertFalse(prefer_local_episode(path6, 3, 12))

    def test_skip_whitelist_matching(self):
        patterns = ["国语", "/strm/TV/假面骑士 Saber 圣刃 (2020)", "Some Show"]
        self.assertFalse(is_whitelisted_media([], path="/strm/TV/其它 (2020)/01.strm", title="其它"))
        self.assertTrue(is_whitelisted_media(patterns, path="/strm/Anime/名侦探柯南 (1996)/S01.国语/S01E772.国语.strm", title="名侦探柯南"))
        self.assertTrue(is_whitelisted_media(patterns, path="/strm/TV/假面骑士 Saber 圣刃 (2020)/Season 01/01.strm", title="假面骑士 Saber 圣刃"))
        self.assertTrue(is_whitelisted_media(patterns, path="/strm/TV/Other/Season 1/01.strm", title="some show"))
        self.assertFalse(is_whitelisted_media(patterns, path="/strm/TV/另一个剧 (2020)/01.strm", title="另一个剧"))


class TestSidecarDetection(unittest.TestCase):
    def _make(self, files):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for f in files:
            with open(os.path.join(self.tmp.name, f), "wb") as fp:
                fp.write(b"x")
        return self.tmp.name

    def test_language_tagged_sidecars(self):
        d = self._make([
            "Movie.mkv", "Movie.zh-CN.srt", "Movie.en.forced.srt", "Movie.zh-Hans.sdh.ass",
            "Movie.cht.vtt", "Other.zh.srt",
        ])
        langs, unlabeled = detect_sidecar_subtitles(os.path.join(d, "Movie.mkv"), os.listdir(d))
        self.assertEqual(langs, {"zh-cn", "en", "zh-tw"})
        self.assertFalse(unlabeled)

    def test_unrecognized_token_counts_as_unlabeled(self):
        d = self._make(["Movie.mkv", "Movie.zh-CN.srt", "Movie.thirdlang.srt"])
        langs, unlabeled = detect_sidecar_subtitles(os.path.join(d, "Movie.mkv"), os.listdir(d))
        self.assertEqual(langs, {"zh-cn"})
        self.assertTrue(unlabeled)

        d2 = self._make(["Movie.mkv", "Movie.zh-CN&en.srt"])
        langs2, unlabeled2 = detect_sidecar_subtitles(os.path.join(d2, "Movie.mkv"), os.listdir(d2))
        self.assertEqual(langs2, {"zh"})  # 带中文的复合标记视为通用中文
        self.assertFalse(unlabeled2)
        self.assertNotIn("zh", langs)

    def test_unlabeled(self):
        d = self._make(["Movie.mkv", "Movie.srt"])
        langs, unlabeled = detect_sidecar_subtitles(os.path.join(d, "Movie.mkv"), os.listdir(d))
        self.assertEqual(langs, set())
        self.assertTrue(unlabeled)

        d2 = self._make(["Movie.mkv", "Movie.zh-CN.2.srt"])
        langs2, unlabeled2 = detect_sidecar_subtitles(os.path.join(d2, "Movie.mkv"), os.listdir(d2))
        self.assertEqual(langs2, {"zh-cn"})
        self.assertFalse(unlabeled2)

    def test_no_sidecar(self):
        d = self._make(["Movie.mkv", "Movie.zh-CN.srt.bak", "Movie.SRT"])
        langs, unlabeled = detect_sidecar_subtitles(os.path.join(d, "Movie.mkv"), os.listdir(d))
        self.assertEqual(langs, set())
        self.assertTrue(unlabeled)  # Movie.SRT 无语言标记

    def test_strm_sidecar(self):
        d = self._make(["Movie (2010).strm", "Movie (2010).zh-CN.srt"])
        langs, unlabeled = detect_sidecar_subtitles(os.path.join(d, "Movie (2010).strm"), os.listdir(d))
        self.assertEqual(langs, {"zh-cn"})
        self.assertFalse(unlabeled)


if __name__ == "__main__":
    unittest.main()
