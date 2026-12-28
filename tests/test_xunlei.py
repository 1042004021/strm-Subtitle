"""迅雷字幕源测试（不访问外网）。"""
from __future__ import annotations

import logging
import unittest

from app.http import HttpClient
from app.models import DownloadError, MediaItem, SubtitleCandidate, SubtitleProviderError
from app.providers.xunlei import XunleiProvider, parse_xunlei_languages
from tests.helpers import FakeHttpServer, make_srt, xunlei_row

LOG = logging.getLogger("test.xunlei")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

MOVIE = MediaItem(
    path="/media/电影/盗梦空间 (2010)/盗梦空间 (2010).strm",
    kind="movie",
    title="Inception",
    original_title=None,
    year=2010,
    duration_ms=8_462_776,
)
EP = MediaItem(
    path="/media/tv/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.mkv",
    kind="episode",
    title="Breaking Bad",
    season=1,
    episode=2,
    duration_ms=2_787_089,
)


def _provider(api_url: str = "http://127.0.0.1:1/oracle/subtitle", **kwargs) -> XunleiProvider:
    http = HttpClient(sleep=lambda s: None, backoff=0)
    return XunleiProvider(http, LOG, api_url=api_url, **kwargs)


class TestParseLanguages(unittest.TestCase):
    def test_parse(self):
        cases = [
            (["简体"], "简体[SRT]盗梦空间", "", {"zh-cn"}),
            (["繁体&英语"], "繁英[SRT]盗梦空间", "", {"zh-tw", "en"}),
            (["英语&简体"], "", "", {"en", "zh-cn"}),
            (["简体", "英语"], "", "", {"zh-cn", "en"}),
            (["简体&日语"], "", "", {"zh-cn", "ja"}),
            (["韩语"], "", "", {"ko"}),
            (["English, 英文"], "", "", {"en"}),
            (["未知语言"], "未知语言[SRT]盗梦空间", "盗梦空间.srt", set()),
            (["其他"], "", "The.Wandering.Earth.2019.srt", set()),
            ([""], "", "movie.srt", set()),
            ([], "简体[SRT]盗梦空间", "盗梦空间.srt", {"zh-cn"}),
            ([], "", "movie.chs&eng.srt", {"zh-cn", "en"}),
            ([], "", "movie.cht.srt", {"zh-tw"}),
            ([], "", "movie.简体&英文.ass", {"zh-cn", "en"}),
            ([], "Se7en[SRT]Seven", "", set()),
            (["greek"], "", "", {"el"}),
        ]
        for languages, simple, name, expected in cases:
            with self.subTest(languages=languages, simple=simple, name=name):
                self.assertEqual(parse_xunlei_languages(languages, simple, name), expected)


class TestQueries(unittest.TestCase):
    def test_movie_queries(self):
        p = _provider()
        self.assertEqual(
            p._queries(MOVIE),
            ["盗梦空间 (2010).strm", "Inception 2010", "Inception"],
        )

    def test_movie_generic_filename(self):
        p = _provider()
        item = MediaItem(path="/media/movies/movie.mkv", kind="movie", title="Dune", year=2021)
        self.assertEqual(p._queries(item), ["Dune 2021", "Dune"])
        item2 = MediaItem(path="/media/movies/x.mkv", kind="movie", title="Dune", original_title="Dune Part One")
        self.assertEqual(p._queries(item2), ["Dune", "Dune Part One"])

    def test_episode_queries(self):
        p = _provider()
        self.assertEqual(
            p._queries(EP),
            [
                "Breaking Bad.S01E02.1080p.mkv",
                "Breaking Bad S01E02",
            ],
        )
        item = MediaItem(
            path="/media/tv/庆余年/第二季/03.strm", kind="episode", title="庆余年",
            original_title="Joy of Life", season=2, episode=5,
        )
        self.assertEqual(p._queries(item), ["庆余年 S02E05", "Joy of Life S02E05"])

    def test_config_default_api_url(self):
        from app.config import Config
        from app.providers.xunlei import XUNLEI_API_URL
        self.assertEqual(XUNLEI_API_URL, "https://api-shoulei-ssl.xunlei.com/oracle/subtitle")
        self.assertEqual(Config.from_env({}).xunlei_api_url, XUNLEI_API_URL)

    def test_title_match(self):
        from app.providers.xunlei import _title_match
        movie = MediaItem(path="/x/Inception (2010).strm", kind="movie", title="盗梦空间", original_title="Inception", year=2010)
        self.assertTrue(_title_match(movie, ("盗梦空间(2010)", "盗梦空间.srt")))
        self.assertTrue(_title_match(movie, ("Inception (2010) 1080p", "Inception.chs.srt")))
        self.assertFalse(_title_match(movie, ("夜间探员S01E10", "The.Night.Agent.S01E10.chs.srt")))
        office = MediaItem(path="/x/x.strm", kind="episode", title="The Office US", season=2, episode=1)
        self.assertTrue(_title_match(office, ("办公室S02E01", "The.Office.S02E01.720p.x264.chs.srt")))
        self.assertFalse(_title_match(office, ("夜间探员S02E01", "The.Night.Agent.S02E01.chs.srt")))
        kitti = MediaItem(path="/x/x.strm", kind="episode", title="Kitti Katz", season=1, episode=10)
        self.assertFalse(_title_match(kitti, ("夜间探员S01E10", "The.Night.Agent.S01E10.Fathers.1080p.WEB-DL.srt")))
        self.assertTrue(_title_match(kitti, ("喵喵女战士S01E10", "Kitti.Katz.S01E10.Monorail.Madness.1080p.NF.WEB-DL.srt")))
        zh = MediaItem(path="/x/x.strm", kind="episode", title="庆余年", original_title="Joy of Life", season=1, episode=1)
        self.assertTrue(_title_match(zh, ("庆余年(2019)S01E01", "Qing.Yu.Nian.2019.E01.WEB-DL.srt")))
        self.assertTrue(_title_match(zh, ("Joy of Life S01E01", "Joy.of.Life.S01E01.srt")))
        self.assertFalse(_title_match(zh, ("三体S01E01", "Three.Body.S01E01.srt")))
        # Emby 本地化标题与迅雷标题不同：通过路径别名 + 片名 token 匹配
        zio = MediaItem(
            path="/x/假面骑士 Zi-O 时王 (2018)/Season 01/02.strm", kind="episode",
            title="假面骑士时王", original_title="仮面ライダージオウ", season=1, episode=2,
            title_aliases=["假面骑士 Zi-O 时王"],
        )
        self.assertTrue(_title_match(zio, ("繁体[SRT]假面骑士Zi-O(2017)S01E02", "[OZC-Live]Kamen Rider Zi-O ... CHT-HK.srt")))
        wizard = MediaItem(
            path="/x/假面骑士 Wizard 巫骑 (2012)/Season 01/14.strm", kind="episode",
            title="假面骑士巫骑", original_title="仮面ライダーウィザード", season=1, episode=14,
            title_aliases=["假面骑士 Wizard 巫骑"],
        )
        self.assertTrue(_title_match(wizard, ("简体[SRT]假面骑士WizardS01E14", "假面騎士Wizard(仮面ライダーウィザード)  (14).srt")))
        self.assertFalse(_title_match(zio, ("简体[SRT]假面骑士OOOS01E02", "假面騎士OOO(仮面ライダーオーズ) 第02話.chs.srt")))
        self.assertFalse(_title_match(wizard, ("简体[SRT]假面骑士OOOS01E14", "假面騎士OOO(仮面ライダーオーズ) 第14話.chs.srt")))

    def test_queries_limited(self):
        p = _provider(max_queries=1)
        self.assertEqual(p._queries(MOVIE), ["盗梦空间 (2010).strm"])


class TestBuildCandidates(unittest.TestCase):
    def setUp(self):
        self.rows = [
            xunlei_row(name="Inception.盗梦空间.srt", simple_name="简体[SRT]盗梦空间", url="http://x/1", languages=["简体"], duration=8462776, cid="C1"),
            xunlei_row(name="Inception.cht.srt", simple_name="繁體[SRT]盗梦空间(2010)", url="http://x/2", languages=["繁体"], duration=8460000, cid="C2"),
            xunlei_row(name="Inception.简英.ass", simple_name="简英[ASS]盗梦空间(2010)", url="http://x/3", ext="ass", languages=["简体&英语"], duration=8450000, cid="C3"),
            xunlei_row(name="Inception.2015.srt", simple_name="简体[SRT]盗梦空间(2015)", url="http://x/4", languages=["简体"], duration=8462776, cid="C4"),
            xunlei_row(name="Inception.trailer.srt", simple_name="简体[SRT]盗梦空间(2010)", url="http://x/5", languages=["简体"], duration=2800836, cid="C5"),
            xunlei_row(name="unknown.srt", simple_name="unknown.srt", url="http://x/6", languages=["未知语言"], duration=8462776, cid="C6"),
            xunlei_row(name="other.smi", simple_name="简体[SMI]盗梦空间", url="http://x/7", ext="smi", languages=["简体"], duration=8462776, cid="C7"),
            xunlei_row(name="dup.srt", simple_name="简体[SRT]盗梦空间", url="http://x/1", languages=["简体"], duration=8462776, cid="C8"),
            xunlei_row(name="Inception.eng.srt", simple_name="英语[SRT]Inception", url="http://x/9", languages=["英语"], duration=8462776, cid="C9"),
            xunlei_row(name="The.Night.Agent.S01E10.chs.srt", simple_name="简体[SRT]夜间探员S01E10", url="http://x/10", languages=["简体"], duration=8462776, cid="C10"),
        ]
        self.provider = _provider()

    def test_movie_zh_cn(self):
        cands = self.provider._build_candidates(self.rows, MOVIE, "zh-cn")
        self.assertEqual([c.candidate_id for c in cands], ["C1", "C3"])
        self.assertEqual(cands[0].format, "srt")
        self.assertEqual(cands[1].format, "ass")
        self.assertEqual(cands[0].meta["url"], "http://x/1")
        self.assertEqual(cands[0].release, "Inception.盗梦空间.srt")
        self.assertEqual(cands[0].language, "zh-cn")
        self.assertGreater(cands[0].score, cands[1].score)

    def test_movie_zh_tw_and_en(self):
        cht = self.provider._build_candidates(self.rows, MOVIE, "zh-tw")
        self.assertEqual([c.candidate_id for c in cht], ["C2"])
        en = self.provider._build_candidates(self.rows, MOVIE, "en")
        self.assertEqual([c.candidate_id for c in en], ["C3", "C9"])

    def test_movie_ja_none(self):
        self.assertEqual(self.provider._build_candidates(self.rows, MOVIE, "ja"), [])

    def test_duration_tolerance_disabled(self):
        rows = [self.rows[4]]  # 花絮 46 分钟
        self.assertEqual(self.provider._build_candidates(rows, MOVIE, "zh-cn"), [])
        p2 = _provider(duration_tolerance=0)
        self.assertEqual([c.candidate_id for c in p2._build_candidates(rows, MOVIE, "zh-cn")], ["C5"])

    def test_duration_unknown_allows(self):
        rows = [xunlei_row(name="Inception.chs.srt", simple_name="简体[SRT]盗梦空间(2010)", url="http://x/nodur", duration=0, cid="N1")]
        self.assertEqual([c.candidate_id for c in self.provider._build_candidates(rows, MOVIE, "zh-cn")], ["N1"])

    def test_episode_filter(self):
        rows = [
            xunlei_row(name="breaking.bad.s01e02.chs.srt", simple_name="简体[SRT]绝命毒师S01E02", url="http://x/bb1", languages=["简体"], duration=2787089, cid="E1"),
            xunlei_row(name="breaking.bad.s01e03.chs.srt", simple_name="简体[SRT]绝命毒师S01E03", url="http://x/bb2", languages=["简体"], duration=2787089, cid="E2"),
            xunlei_row(name="breaking.bad.s01e02.short.srt", simple_name="简体[SRT]绝命毒师S01E02", url="http://x/bb3", languages=["简体"], duration=228540, cid="E3"),
            xunlei_row(name="breaking.bad.s01e02.cht.srt", simple_name="繁体[SRT]绝命毒师S01E02", url="http://x/bb4", languages=["繁体"], duration=2787089, cid="E4"),
            xunlei_row(name="breaking.bad.s01e02.jianying.ass", simple_name="简英[ASS]绝命毒师S01E02", url="http://x/bb5", ext="ass", languages=["简体&英语"], duration=2786000, cid="E5"),
            xunlei_row(name="breaking.bad.1080p.srt", simple_name="简体[SRT]绝命毒师", url="http://x/bb6", languages=["简体"], duration=2787089, cid="E6"),
            xunlei_row(name="breaking.bad.s02e02.chs.srt", simple_name="简体[SRT]绝命毒师S02E02", url="http://x/bb7", languages=["简体"], duration=2787089, cid="E7"),
            xunlei_row(name="the.night.agent.s01e02.chs.srt", simple_name="简体[SRT]夜间探员S01E02", url="http://x/bb8", languages=["简体"], duration=2787089, cid="E8"),
        ]
        zh = self.provider._build_candidates(rows, EP, "zh-cn")
        self.assertEqual([c.candidate_id for c in zh], ["E1", "E5"])
        self.assertEqual([c.candidate_id for c in self.provider._build_candidates(rows, EP, "zh-tw")], ["E4"])


class TestHttpSearchAndDownload(unittest.TestCase):
    def test_search_fallback_and_cache(self):
        def handler(req):
            name = req["params"].get("name")
            if name == "盗梦空间 (2010).strm":
                return 200, {}, {"code": 0, "result": "ok", "data": []}
            if name == "Inception 2010":
                return 200, {}, {
                    "code": 0, "result": "ok",
                    "data": [
                        xunlei_row(name="Inception.cht.srt", simple_name="繁体[SRT]盗梦空间(2010)", url="http://x/cht", languages=["繁体"], duration=8460000, cid="Z2"),
                        xunlei_row(name="Inception.chs.srt", simple_name="简体[SRT]盗梦空间(2010)", url="http://x/chs", languages=["简体"], duration=8462776, cid="Z1"),
                    ],
                }
            return 200, {}, {"code": 0, "data": []}

        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/oracle/subtitle")
            cands = p.search(MOVIE, "zh-cn")
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0].candidate_id, "Z1")
            names = [r["params"]["name"] for r in srv.requests_for("/oracle/subtitle")]
            self.assertEqual(names, ["盗梦空间 (2010).strm", "Inception 2010"])
            first = srv.requests_for("/oracle/subtitle")[0]
            self.assertEqual(first["method"], "GET")
            self.assertEqual(first["params"], {"cid": "", "gcid": "", "name": "盗梦空间 (2010).strm"})
            self.assertTrue(first["raw_query"].startswith("cid=&gcid=&name="))
            self.assertIn("EmbySubtitleFetcher", first["headers"].get("user-agent", ""))

            # 第二次请求别的语言：命中缓存，不再发 HTTP 请求
            before = len(srv.requests)
            cands_tw = p.search(MOVIE, "zh-tw")
            self.assertEqual([c.candidate_id for c in cands_tw], ["Z2"])
            self.assertEqual(len(srv.requests), before)

    def test_api_error_code(self):
        def handler(req):
            return 200, {}, {"code": 500, "result": "error", "data": []}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/oracle/subtitle")
            with self.assertRaises(SubtitleProviderError):
                p.search(MOVIE, "zh-cn")

    def test_http_500_retries_then_raises(self):
        def handler(req):
            return 500, {}, "server error"
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/oracle/subtitle")
            with self.assertRaises(SubtitleProviderError):
                p.search(MOVIE, "zh-cn")
            self.assertEqual(len(srv.requests), 3)  # 1 次 + 2 次重试

    def test_download(self):
        srt = make_srt(["迅雷下载字幕"], encoding="gbk")

        def handler(req):
            if req["path"] == "/files/ok.srt":
                return 200, {}, srt
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [xunlei_row(name="Inception.chs.srt", simple_name="简体[SRT]盗梦空间(2010)", url=srv_url + "/files/ok.srt", cid="D1")]}
            return 404, {}, "not found"

        with FakeHttpServer(handler) as srv:
            srv_url = srv.url
            p = _provider(srv.url + "/oracle/subtitle")
            cands = p.search(MOVIE, "zh-cn")
            self.assertEqual(len(cands), 1)
            dl = p.download(cands[0])
            self.assertEqual(dl.content, srt)
            self.assertEqual(dl.ext, "srt")
            self.assertEqual(dl.file_name, "Inception.chs.srt")

            bad = SubtitleCandidate(provider="xunlei", candidate_id="x", language="zh-cn", meta={"url": srv.url + "/files/missing.srt"})
            with self.assertRaises(DownloadError):
                p.download(bad)
            no_url = SubtitleCandidate(provider="xunlei", candidate_id="x", language="zh-cn", meta={})
            with self.assertRaises(DownloadError):
                p.download(no_url)

    def test_check(self):
        def handler(req):
            return 200, {}, {"code": 0, "data": [xunlei_row(url="http://x/1")]}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/oracle/subtitle")
            self.assertIn("可用", p.check())
        with FakeHttpServer(lambda req: (200, {}, {"code": 0, "data": []})) as srv:
            p = _provider(srv.url + "/oracle/subtitle")
            with self.assertRaises(SubtitleProviderError):
                p.check()


if __name__ == "__main__":
    unittest.main()
