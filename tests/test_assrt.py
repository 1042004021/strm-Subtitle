"""伪射手（Assrt）字幕源测试（不访问外网）。"""
from __future__ import annotations

import io
import logging
import unittest
import zipfile

from app.http import HttpClient
from app.models import DownloadError, MediaItem, ProviderAuthError, QuotaExceededError, SubtitleCandidate, SubtitleProviderError
from app.providers.assrt import (
    AssrtProvider,
    choose_assrt_file,
    extract_file_episode,
    filename_language_tokens,
    parse_assrt_languages,
    subtype_to_ext,
)
from tests.helpers import FakeHttpServer, make_srt

LOG = logging.getLogger("test.assrt")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

TOKEN = "tok-test-1234567890"


def _provider(api_base: str = "http://127.0.0.1:1/v1", *, token: str = TOKEN, **kwargs) -> AssrtProvider:
    http = kwargs.pop("http", None) or HttpClient(sleep=lambda s: None, backoff=0)
    kwargs.setdefault("requests_per_minute", 0)
    return AssrtProvider(token, http, LOG, api_base=api_base, **kwargs)


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


MOVIE = MediaItem(
    path="/media/movies/Dune (2021)/Dune (2021).strm",
    kind="movie", title="Dune", original_title=None, year=2021, duration_ms=9_300_000,
)
EP = MediaItem(
    path="/media/tv/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.mkv",
    kind="episode", title="Breaking Bad", season=1, episode=2, duration_ms=2_787_089,
)


class TestParsing(unittest.TestCase):
    def test_parse_assrt_languages(self):
        cases = [
            ({"lang": {"desc": "简体 双语", "langlist": {"langchs": True, "langdou": True}}}, {"zh-cn"}),
            ({"lang": {"desc": "英 简 双语", "langlist": {"langeng": True, "langchs": True, "langdou": True}}}, {"zh-cn", "en"}),
            ({"lang": {"desc": "繁体", "langlist": {"langcht": True}}}, {"zh-tw"}),
            ({"lang": {"desc": "韩 双语", "langlist": {"langkor": True, "langdou": True}}}, {"ko", "zh"}),
            ({"lang": {"desc": "简体", "langlist": {"langchs": True, "langdou": False}}}, {"zh-cn"}),
            ({"lang": {"desc": "日语", "langlist": {"langjap": True}}}, {"ja"}),
            ({"lang": {"desc": "英语", "langlist": {"langeng": True}}}, {"en"}),
            ({"lang": {"desc": "双语", "langlist": {"langdou": True}}}, {"zh"}),
            ({"lang": {"langlist": {"langchs": True, "langger": True}}}, {"zh-cn", "de"}),
            ({"m_langn": ["langchs"], "m_lang": "简体中文"}, {"zh-cn"}),
            ({"m_langn": ["langcht"]}, {"zh-tw"}),
            ({"m_langn": ["langdou", "langeng"]}, {"zh", "en"}),
            ({"m_lang": "繁体中文"}, {"zh-tw"}),
            ({}, set()),
            ({"lang": {}}, set()),
        ]
        for sub, expected in cases:
            with self.subTest(sub=sub):
                self.assertEqual(parse_assrt_languages(sub), expected)

    def test_subtype_to_ext(self):
        cases = {
            "Subrip(srt)": "srt", "SRT": "srt", "ASS": "ass", "SSA": "ssa",
            "SubStation Alpha (ssa)": "ssa", "WebVTT": "vtt", "VobSub": None,
            "PGS": None, "sup": None, "": "", "MicroDVD": "",
        }
        for subtype, expected in cases.items():
            with self.subTest(subtype=subtype):
                self.assertEqual(subtype_to_ext(subtype), expected)

    def test_filename_language_tokens(self):
        cases = [
            ("Show.S01E02.chs.srt", {"zh-cn"}),
            ("Show.S01E02.cht.ass", {"zh-tw"}),
            ("Show.S01E02.简体&英文.ass", {"zh-cn", "en"}),
            ("Show.S01E02.简体.srt", {"zh-cn"}),
            ("Show.S01E02.繁體.srt", {"zh-tw"}),
            ("Show.S01E02.简英.srt", {"zh-cn", "en"}),
            ("Show.S01E02.繁英.ass", {"zh-tw", "en"}),
            ("Show.S01E02.eng.srt", {"en"}),
            ("Show.S01E02.zh-hans.srt", {"zh-cn"}),
            ("Show.S01E02.srt", set()),
            ("Movie.2020.1080p.srt", set()),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(filename_language_tokens(name), expected)

    def test_extract_file_episode(self):
        cases = {
            "Show.S01E02.chs.srt": (1, 2),
            "Show.第3集.srt": (None, 3),
            "Show.EP04.srt": (None, 4),
            "05.srt": (None, 5),
            "Show.第2季.第03集.srt": (2, 3),
            "Show.chs.srt": (None, None),
            "1080p.srt": (None, None),
            "dir/Show.S01E02/02.srt": (None, 2),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(extract_file_episode(name), expected)


class TestChooseFile(unittest.TestCase):
    def test_episode_and_language_selection(self):
        files = [
            ("Show.S01E01.chs.srt", b"e1-chs"),
            ("Show.S01E02.chs.srt", b"e2-chs"),
            ("Show.S01E02.cht.srt", b"e2-cht"),
            ("Show.S01E03.chs.srt", b"e3-chs"),
            ("fonts/font.ttf", b"font"),
            ("readme.txt", b"readme"),
        ]
        self.assertEqual(choose_assrt_file(files, "zh-cn", season=1, episode=2, is_pack=False)[1], b"e2-chs")
        self.assertEqual(choose_assrt_file(files, "zh-tw", season=1, episode=2, is_pack=False)[1], b"e2-cht")
        # 包内明确是其他集，目标集不存在 → None
        self.assertIsNone(choose_assrt_file(files, "zh-cn", season=1, episode=5, is_pack=False))
        self.assertIsNone(choose_assrt_file(files, "zh-tw", season=2, episode=2, is_pack=False))

    def test_bilingual_preferred(self):
        files = [
            ("Show.S01E02.chs.srt", make_srt(["简体"])),
            ("Show.S01E02.简体&英文.ass", make_srt(["简英"])),
            ("Show.S01E02.cht.srt", make_srt(["繁体"])),
        ]
        picked = choose_assrt_file(files, "zh-cn", season=1, episode=2)
        self.assertEqual(picked[0], "Show.S01E02.简体&英文.ass")
        picked_tw = choose_assrt_file(files, "zh-tw", season=1, episode=2)
        self.assertEqual(picked_tw[0], "Show.S01E02.cht.srt")

    def test_language_mismatch(self):
        files = [("Show.S01E02.cht.srt", b"cht"), ("Show.S01E02.eng.srt", b"eng")]
        self.assertIsNone(choose_assrt_file(files, "zh-cn", season=1, episode=2))

    def test_generic_filename_fallback(self):
        files = [("subtitle.srt", make_srt(["通用"]))]
        self.assertEqual(choose_assrt_file(files, "zh-cn")[0], "subtitle.srt")
        # 整季包必须有集数/集标记，否则无法确认对应集
        self.assertIsNone(choose_assrt_file(files, "zh-cn", season=1, episode=2, is_pack=True))

    def test_bare_number_pack(self):
        files = [("Show/01.srt", b"1"), ("Show/02.srt", b"2"), ("Show/03.srt", b"3")]
        self.assertEqual(choose_assrt_file(files, "zh-cn", season=1, episode=2, is_pack=True)[1], b"2")

    def test_pack_with_target_episode(self):
        files = [
            ("Show.S01E01.chs.srt", b"1"),
            ("Show.S01E02.chs.srt", b"2"),
            ("Show.S01E03.chs.srt", b"3"),
        ]
        self.assertEqual(choose_assrt_file(files, "zh-cn", season=1, episode=3, is_pack=True)[0], "Show.S01E03.chs.srt")

    def test_no_subtitle_files(self):
        self.assertIsNone(choose_assrt_file([("a.ttf", b"x"), ("b.txt", b"y")], "zh-cn"))


class TestQueries(unittest.TestCase):
    def test_movie_queries(self):
        p = _provider()
        self.assertEqual(
            p._queries(MOVIE),
            [("Dune 2021", False), ("Dune", False), ("Dune (2021)", True)],
        )

    def test_movie_localized_queries(self):
        p = _provider()
        item = MediaItem(path="/media/movies/流浪地球 (2019)/流浪地球 (2019).strm", kind="movie", title="流浪地球", original_title="The Wandering Earth", year=2019)
        self.assertEqual(
            p._queries(item),
            [("流浪地球 2019", False), ("流浪地球", False), ("The Wandering Earth 2019", False), ("The Wandering Earth", False)],
        )

    def test_short_title_with_year_and_file(self):
        p = _provider()
        item = MediaItem(path="/media/movies/活着 (1994)/活着 (1994).mkv", kind="movie", title="活着", year=1994)
        self.assertEqual(
            p._queries(item),
            [("活着 1994", False), ("活着 (1994)", True)],
        )

    def test_episode_queries(self):
        p = _provider()
        self.assertEqual(
            p._queries(EP),
            [("Breaking Bad S01E02", False), ("Breaking Bad.S01E02.1080p", True)],
        )

    def test_dedup(self):
        p = _provider()
        item = MediaItem(path="/media/movies/Dune 2021/Dune 2021.mkv", kind="movie", title="Dune", year=2021)
        queries = p._queries(item)
        self.assertEqual(len(queries), len(set(queries)))
        self.assertEqual(queries, [("Dune 2021", False), ("Dune", False), ("Dune 2021", True)])


class TestBuildCandidates(unittest.TestCase):
    def setUp(self):
        self.p = _provider()
        self.subs = [
            {"id": 1001, "native_name": "沙丘 Dune 2021", "videoname": "Dune.2021.1080p.BluRay", "subtype": "Subrip(srt)", "vote_score": 30, "lang": {"desc": "简体 双语", "langlist": {"langchs": True, "langdou": True}}},
            {"id": 1002, "native_name": "沙丘 Dune", "videoname": "Dune.2021.WEB-DL", "subtype": "ASS", "vote_score": 10, "lang": {"desc": "繁体", "langlist": {"langcht": True}}},
            {"id": 1003, "native_name": "沙丘 Dune 2021", "videoname": "Dune.2021.1080p", "subtype": "VobSub", "vote_score": 99, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 1004, "native_name": "沙丘2 Dune Part Two 2024", "videoname": "Dune.Part.Two.2024", "subtype": "Subrip(srt)", "vote_score": 50, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 1005, "native_name": "沙丘 Dune", "videoname": "Dune.2021", "subtype": "SRT", "vote_score": 0, "lang": {"desc": "英语", "langlist": {"langeng": True}}},
            {"id": 1006, "native_name": "沙丘 Dune 2021", "videoname": "Dune.2021.1080p", "subtype": "Subrip(srt)", "vote_score": 1},
        ]

    def test_movie_zh_cn(self):
        cands = self.p._build_candidates(self.subs, MOVIE, "zh-cn")
        self.assertEqual([c.candidate_id for c in cands], ["1001", "1006"])
        self.assertEqual(cands[0].format, "srt")
        self.assertEqual(cands[0].language, "zh-cn")
        self.assertEqual(cands[0].provider, "assrt")
        self.assertFalse(cands[0].meta["is_pack"])

    def test_movie_zh_tw(self):
        cands = self.p._build_candidates(self.subs, MOVIE, "zh-tw")
        self.assertEqual([c.candidate_id for c in cands], ["1002", "1006"])

    def test_movie_ja_none(self):
        self.assertEqual(self.p._build_candidates(self.subs, MOVIE, "ja"), [])

    def test_new_schema(self):
        subs = [{
            "fileid": 602333,
            "sub_name": "[收藏级] 后室 Backrooms.2026.匹配1小时50分WEB版.V2.zip",
            "m_lang": "简体中文", "m_langn": ["langchs"],
        }]
        item = MediaItem(path="/media/movies/Backrooms (2026)/Backrooms (2026).strm", kind="movie", title="后室", original_title="Backrooms", year=2026)
        cands = self.p._build_candidates(subs, item, "zh-cn")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].candidate_id, "602333")
        self.assertEqual(cands[0].title, "[收藏级] 后室 Backrooms.2026.匹配1小时50分WEB版.V2.zip")
        self.assertEqual(cands[0].format, "")

    def test_episode_and_pack(self):
        subs = [
            {"id": 2001, "native_name": "绝命毒师 第1季第2集/Breaking Bad S01E02", "videoname": "Breaking.Bad.S01E02.1080p", "subtype": "Subrip(srt)", "vote_score": 5, "lang": {"desc": "简体 双语", "langlist": {"langchs": True}}},
            {"id": 2002, "native_name": "绝命毒师 第1季第3集/Breaking Bad S01E03", "videoname": "Breaking.Bad.S01E03", "subtype": "Subrip(srt)", "vote_score": 50, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 2003, "native_name": "绝命毒师 第1季 全13集/Breaking Bad S01 Complete", "videoname": "", "subtype": "Subrip(srt)", "vote_score": 20, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 2004, "native_name": "绝命毒师 第2季 全13集", "videoname": "", "subtype": "Subrip(srt)", "vote_score": 20, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 2005, "native_name": "绝命毒师 第一季 全集", "videoname": "", "subtype": "Subrip(srt)", "vote_score": 20, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
            {"id": 2006, "native_name": "绝命毒师 Breaking Bad", "videoname": "", "subtype": "Subrip(srt)", "vote_score": 80, "lang": {"desc": "简体", "langlist": {"langchs": True}}},
        ]
        cands = self.p._build_candidates(subs, EP, "zh-cn")
        self.assertEqual([c.candidate_id for c in cands], ["2001", "2003", "2005"])
        self.assertFalse(cands[0].meta["is_pack"])
        self.assertTrue(cands[1].meta["is_pack"])
        self.assertEqual((cands[0].meta["season"], cands[0].meta["episode"]), (1, 2))

    def test_duplicate_ids_skipped(self):
        subs = [dict(self.subs[0]), dict(self.subs[0])]
        cands = self.p._build_candidates(subs, MOVIE, "zh-cn")
        self.assertEqual(len(cands), 1)


class TestSearchHttp(unittest.TestCase):
    def test_search_fallback_cache_and_headers(self):
        def handler(req):
            if req["path"] != "/v1/sub/search":
                return 404, {}, "not found"
            q = req["params"]["q"]
            if q == "Dune 2021":
                return 200, {}, {"status": 0, "sub": {"subs": [], "result": "succeed"}}
            if q == "Dune":
                return 200, {}, {"status": 0, "sub": {"subs": [
                    {"id": 1002, "native_name": "沙丘 Dune", "subtype": "Subrip(srt)", "vote_score": 0, "lang": {"desc": "繁体", "langlist": {"langcht": True}}},
                    {"id": 1001, "native_name": "沙丘 Dune 2021", "videoname": "Dune.2021.1080p", "subtype": "Subrip(srt)", "vote_score": 30, "lang": {"desc": "简体 双语", "langlist": {"langchs": True, "langdou": True}}},
                ]}}
            return 200, {}, {"status": 0, "sub": {"subs": []}}

        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            cands = p.search(MOVIE, "zh-cn")
            self.assertEqual([c.candidate_id for c in cands], ["1001"])
            reqs = srv.requests_for("/v1/sub/search")
            self.assertEqual([r["params"]["q"] for r in reqs], ["Dune 2021", "Dune"])
            first = reqs[0]
            self.assertEqual(first["method"], "GET")
            self.assertEqual(first["params"], {"cnt": "15", "pos": "0", "q": "Dune 2021"})
            self.assertNotIn("token", first["params"])
            self.assertEqual(first["headers"].get("authorization"), f"Bearer {TOKEN}")
            self.assertTrue(first["raw_query"].startswith("cnt=15&pos=0&q="))

            # 缓存：同一个 q 不再重复请求
            before = len(srv.requests)
            cands2 = p.search(MOVIE, "zh-tw")
            self.assertEqual([c.candidate_id for c in cands2], ["1002"])
            self.assertEqual(len(srv.requests), before)

    def test_status_101_treated_as_empty_then_next_query(self):
        calls = {"n": 0}

        def handler(req):
            calls["n"] += 1
            if calls["n"] == 1:
                return 200, {}, {"status": 101, "errmsg": "length of keyword must be longer than 3"}
            return 200, {}, {"status": 0, "sub": {"subs": [
                {"id": 1001, "native_name": "沙丘 Dune 2021", "subtype": "Subrip(srt)", "vote_score": 5, "lang": {"desc": "简体", "langlist": {"langchs": True}}}
            ]}}

        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            cands = p.search(MOVIE, "zh-cn")
            self.assertEqual([c.candidate_id for c in cands], ["1001"])
            self.assertEqual(calls["n"], 2)

    def test_invalid_token_http_400(self):
        def handler(req):
            return 400, {}, {"status": 20001, "errmsg": "invalid token"}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            with self.assertRaises(ProviderAuthError):
                p.search(MOVIE, "zh-cn")
            self.assertEqual(len(srv.requests), 1)  # 4xx 不重试

    def test_invalid_token_http_200(self):
        def handler(req):
            return 200, {}, {"status": 20001, "errmsg": "invalid token"}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            with self.assertRaises(ProviderAuthError):
                p.search(MOVIE, "zh-cn")

    def test_quota_status_30900(self):
        def handler(req):
            return 200, {}, {"status": 30900, "errmsg": "you are exceeding request limits"}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            with self.assertRaises(QuotaExceededError):
                p.search(MOVIE, "zh-cn")

    def test_quota_http_429(self):
        def handler(req):
            return 429, {}, {"status": 30900, "errmsg": "you are exceeding request limits"}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            with self.assertRaises(QuotaExceededError):
                p.search(MOVIE, "zh-cn")

    def test_other_api_error(self):
        def handler(req):
            return 200, {}, {"status": 30002, "errmsg": "search engine is unavailable"}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            with self.assertRaises(SubtitleProviderError):
                p.search(MOVIE, "zh-cn")

    def test_missing_token(self):
        p = _provider("http://127.0.0.1:1/v1", token="")
        with self.assertRaises(ProviderAuthError):
            p.search(MOVIE, "zh-cn")

    def test_api_base_normalization(self):
        self.assertEqual(_provider("https://api.assrt.net").api_base, "https://api.assrt.net/v1")
        self.assertEqual(_provider("https://api.assrt.net/v1/").api_base, "https://api.assrt.net/v1")
        self.assertEqual(_provider("http://api.makedie.me/v1").api_base, "http://api.makedie.me/v1")

    def test_throttle(self):
        now = {"t": 100.0}
        sleeps: list[float] = []

        def fake_sleep(s: float):
            sleeps.append(s)
            now["t"] += s

        p = AssrtProvider(TOKEN, HttpClient(), LOG, requests_per_minute=20, clock=lambda: now["t"], sleep=fake_sleep)
        p._throttle()
        self.assertEqual(sleeps, [])
        p._throttle()
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 3.0, places=6)
        p._throttle()
        self.assertEqual(len(sleeps), 2)
        self.assertAlmostEqual(sleeps[1], 3.0, places=6)

    def test_check(self):
        def handler(req):
            return 200, {}, {"status": 0, "sub": {"subs": [{"id": 1, "native_name": "x"}]}}
        with FakeHttpServer(handler) as srv:
            p = _provider(srv.url + "/v1")
            self.assertIn("可用", p.check())
            self.assertEqual(srv.requests[-1]["params"]["q"], "Inception")


class TestDownloadHttp(unittest.TestCase):
    def setUp(self):
        base: dict[str, str] = {}
        self.base = base

        def handler(req):
            b = base["url"]
            path = req["path"]
            if path == "/v1/sub/detail":
                sid = req["params"]["id"]
                if sid == "5001":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 5001, "filename": "Dune.2021.pack.zip", "url": b + "/arch/5001.zip",
                        "subtype": "Subrip(srt)",
                        "filelist": [
                            {"f": "Dune.2021.chs.srt", "url": b + "/files/chs.srt"},
                            {"f": "Dune.2021.cht.srt", "url": b + "/files/cht.srt"},
                        ],
                    }]}}
                if sid == "5002":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 5002, "filename": "Dune.2021.pack.zip", "url": b + "/arch/5002.zip",
                        "filelist": [{"f": "Dune.2021.chs.srt", "url": b + "/files/broken.srt"}],
                    }]}}
                if sid == "5003":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 5003, "filename": "Breaking.Bad.S01.pack.zip", "url": b + "/arch/5003.zip",
                    }]}}
                if sid == "5004":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 5004, "filename": "pack.zip", "url": b + "/arch/5004.zip",
                    }]}}
                if sid == "5005":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 5005, "filename": "Dune.2021.srt", "url": b + "/files/direct.srt",
                        "subtype": "Subrip(srt)",
                    }]}}
                if sid == "5006":
                    return 404, {}, {"status": 20900, "errmsg": "subtitle not found"}
                if sid == "5007":
                    return 200, {}, {"status": 30900, "errmsg": "exceeding request limits"}
                if sid == "5008":
                    return 200, {}, {"status": 0, "sub": {"subs": [{"id": 5008, "filename": "x.zip"}]}}
                return 200, {}, {"status": 0, "sub": {"subs": []}}
            if path == "/files/chs.srt":
                return 200, {}, make_srt(["CHS 简体"])
            if path == "/files/cht.srt":
                return 200, {}, make_srt(["CHT 繁體"])
            if path == "/files/broken.srt":
                return 493, {}, "blocked"
            if path == "/files/direct.srt":
                return 200, {}, make_srt(["DIRECT"])
            if path == "/arch/5001.zip":
                return 200, {}, make_zip({"Dune.2021.chs.srt": make_srt(["A"]), "Dune.2021.cht.srt": make_srt(["B"])})
            if path == "/arch/5002.zip":
                return 200, {}, make_zip({
                    "Dune.2021.chs.srt": make_srt(["ZIP-CHS"]),
                    "Dune.2021.cht.srt": make_srt(["ZIP-CHT"]),
                    "fonts/font.ttf": b"font",
                })
            if path == "/arch/5003.zip":
                return 200, {}, make_zip({
                    "Show.S01E01.chs.srt": make_srt(["E1"]),
                    "Show.S01E02.cht.srt": make_srt(["E2-CHT"]),
                    "Show.S01E02.chs.srt": make_srt(["E2-CHS"]),
                    "Show.S01E02.简英.ass": make_srt(["E2-JY"]),
                })
            if path == "/arch/5004.zip":
                return 200, {}, make_zip({
                    "Show.S01E01.chs.srt": make_srt(["E1"]),
                    "Show.S01E02.chs.srt": make_srt(["E2"]),
                })
            return 404, {}, "not found"

        self.server = FakeHttpServer(handler)
        self.base["url"] = self.server.url
        self.p = _provider(self.server.url + "/v1")
        self.addCleanup(self.server.stop)

    def _cand(self, sid: str, lang: str = "zh-cn", **meta) -> SubtitleCandidate:
        meta.setdefault("id", sid)
        return SubtitleCandidate(provider="assrt", candidate_id=sid, language=lang, meta=meta)

    def test_filelist_direct_download(self):
        dl = self.p.download(self._cand("5001"))
        self.assertIn("CHS 简体", dl.content.decode("utf-8"))
        self.assertEqual(dl.ext, "srt")
        self.assertEqual(dl.file_name, "Dune.2021.chs.srt")
        detail = self.server.requests_for("/v1/sub/detail")[0]
        self.assertEqual(detail["params"], {"id": "5001"})
        self.assertEqual(detail["headers"].get("authorization"), f"Bearer {TOKEN}")
        file_req = self.server.requests_for("/files/chs.srt")[0]
        self.assertNotIn("authorization", file_req["headers"])
        self.assertEqual(self.server.requests_for("/files/cht.srt"), [])
        self.assertEqual(self.server.requests_for("/arch/5001.zip"), [])

    def test_filelist_direct_fails_then_archive_fallback(self):
        dl = self.p.download(self._cand("5002"))
        self.assertIn("ZIP-CHS", dl.content.decode("utf-8"))
        self.assertEqual(dl.ext, "srt")
        self.assertEqual(len(self.server.requests_for("/files/broken.srt")), 1)
        self.assertEqual(len(self.server.requests_for("/arch/5002.zip")), 1)

    def test_archive_only_episode_pack(self):
        dl = self.p.download(self._cand("5003", "zh-cn", season=1, episode=2, is_pack=True))
        self.assertIn("E2-JY", dl.content.decode("utf-8"))  # 简英双语优先
        self.assertEqual(dl.file_name, "Show.S01E02.简英.ass")
        self.assertEqual(dl.ext, "ass")
        dl_tw = self.p.download(self._cand("5003", "zh-tw", season=1, episode=2, is_pack=False))
        self.assertIn("E2-CHT", dl_tw.content.decode("utf-8"))
        self.assertEqual(dl_tw.file_name, "Show.S01E02.cht.srt")

    def test_pack_missing_episode(self):
        with self.assertRaises(DownloadError):
            self.p.download(self._cand("5004", season=1, episode=5, is_pack=True))

    def test_archive_url_returns_raw_subtitle(self):
        dl = self.p.download(self._cand("5005"))
        self.assertIn("DIRECT", dl.content.decode("utf-8"))
        self.assertEqual(dl.ext, "srt")

    def test_detail_not_found(self):
        with self.assertRaises(DownloadError):
            self.p.download(self._cand("5006"))

    def test_detail_quota(self):
        with self.assertRaises(QuotaExceededError):
            self.p.download(self._cand("5007"))

    def test_detail_missing_download_url(self):
        with self.assertRaises(DownloadError):
            self.p.download(self._cand("5008"))


if __name__ == "__main__":
    unittest.main()
