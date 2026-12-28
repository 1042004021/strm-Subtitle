"""Emby 客户端与同步引擎集成测试（全部使用本地假服务，不访问外网）。"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.emby import EmbyClient
from app.engine import SyncEngine
from app.http import HttpClient
from app.models import EmbyError, MediaItem
from app.providers.assrt import AssrtProvider
from app.providers.xunlei import XunleiProvider
from app.state import State
from tests.helpers import FakeHttpServer, make_srt, xunlei_row

LOG = logging.getLogger("test.engine")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False
RUNTIME_TICKS = 10_000_000


def write_file(path: Path, content: bytes | str = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)


def http_client() -> HttpClient:
    return HttpClient(sleep=lambda s: None, backoff=0)


def make_emby_server(state: dict, movies: list[dict], episodes: list[dict], series: list[dict], page_size: int | None = None):
    """构造假 Emby 服务。state 用于记录 refresh 次数，可设置 state['token']。"""
    state.setdefault("refresh", 0)
    token = state.get("token", "EMBYKEY")

    def handler(req):
        if req["headers"].get("x-emby-token") != token:
            return 401, {}, {"error": "unauthorized"}
        path = req["path"]
        if path == "/emby/Library/VirtualFolders":
            return 200, {}, [
                {"Name": "电影", "ItemId": "lib-movies", "CollectionType": "movies", "Locations": ["/emby-media/movies"]},
                {"Name": "剧集", "ItemId": "lib-tv", "CollectionType": "tvshows", "Locations": ["/emby-media/tv"]},
                {"Name": "音乐", "ItemId": "lib-music", "CollectionType": "music", "Locations": ["/emby-media/music"]},
            ]
        if path == "/emby/Library/Refresh" and req["method"] == "POST":
            state["refresh"] += 1
            return 204, {}, b""
        if path == "/emby/Items":
            types = req["params"].get("IncludeItemTypes", "")
            parent = req["params"].get("ParentId")
            if types == "Series":
                dataset = series
            elif parent == "lib-movies":
                dataset = movies
            elif parent == "lib-tv":
                dataset = episodes
            elif parent is None:
                dataset = movies + episodes
            else:
                dataset = []
            start = int(req["params"].get("StartIndex", 0))
            if page_size:
                page = dataset[start:start + page_size]
            else:
                page = dataset[start:]
            return 200, {}, {"Items": page, "TotalRecordCount": len(dataset)}
        return 404, {}, {"error": "not found"}

    return FakeHttpServer(handler)


def movie_raw(item_id: str, name: str, path: str, year: int, runtime_s: float, *, original: str | None = None, streams: list[dict] | None = None) -> dict:
    return {
        "Id": item_id, "Name": name, "Type": "Movie", "Path": path, "ProductionYear": year,
        "RunTimeTicks": int(runtime_s * RUNTIME_TICKS), "OriginalTitle": original or name,
        "ProviderIds": {"Tmdb": "27205", "Imdb": "tt1375666"},
        "MediaSources": [{"Path": path, "MediaStreams": streams or []}],
    }


def episode_raw(item_id: str, series_name: str, series_id: str, path: str, season: int, ep: int, runtime_s: float, *, streams: list[dict] | None = None) -> dict:
    return {
        "Id": item_id, "Name": f"Episode {ep}", "Type": "Episode", "Path": path,
        "SeriesName": series_name, "SeriesId": series_id, "ParentIndexNumber": season, "IndexNumber": ep,
        "RunTimeTicks": int(runtime_s * RUNTIME_TICKS),
        "MediaSources": [{"Path": path, "MediaStreams": streams or []}],
        "MediaStreams": streams or [],
    }


def make_xunlei_handler(base: dict, routes):
    """routes: 函数(name) -> 行列表 或 None；路径 /xl/* 由 routes 里的 dict 处理。"""
    def handler(req):
        if req["path"] == "/oracle/subtitle":
            name = req["params"].get("name", "")
            rows = routes(name)
            return 200, {}, {"code": 0, "result": "ok", "data": rows or []}
        return 404, {}, "not found"
    return handler


class EngineCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.media = self.tmp / "media"
        self.media.mkdir(parents=True)
        self.servers: list[FakeHttpServer] = []

    def add_server(self, handler) -> FakeHttpServer:
        srv = handler if isinstance(handler, FakeHttpServer) else FakeHttpServer(handler)
        self.servers.append(srv)
        self.addCleanup(srv.stop)
        return srv

    def make_cfg(self, **extra) -> Config:
        env = {
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_LANGS": "zh-cn",
            "SUBTITLE_PROVIDERS": "xunlei,assrt",
            "ASSRT_TOKEN": "tok-test",
            "DB_PATH": str(self.tmp / "data" / "state.db"),
            "RUN_ONCE": "true",
            "LOG_LEVEL": "DEBUG",
        }
        env.update({k: str(v) for k, v in extra.items()})
        cfg = Config.from_env(env)
        return cfg

    def make_engine(self, cfg, providers, emby=None, state=None, now_fn=None):
        kwargs = {}
        if now_fn is not None:
            kwargs["now_fn"] = now_fn
        return SyncEngine(cfg, providers, emby, state, LOG, **kwargs)


class TestFullSync(EngineCase):
    def test_full_sync_with_emby_and_xunlei(self):
        # ---- 本地媒体文件 ----
        write_file(self.media / "movies/Inception (2010)/Inception (2010).strm", "http://example.invalid/inc.mkv")
        write_file(self.media / "movies/流浪地球 (2019)/流浪地球 (2019).mkv")
        write_file(self.media / "movies/流浪地球 (2019)/流浪地球 (2019).zh-CN.srt", b"existing-wandering")
        write_file(self.media / "movies/The Matrix (1999)/The Matrix (1999).strm", "http://example.invalid/matrix.mkv")
        write_file(self.media / "tv/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.mkv")
        write_file(self.media / "tv/Breaking Bad/Season 1/Breaking Bad.S01E03.1080p.mkv")
        write_file(self.media / "tv/Breaking Bad/Season 1/Breaking Bad.S01E03.1080p.zh-CN.srt", b"existing-e3")
        write_file(self.media / "movies/Arrival (2016)/Arrival (2016).mkv")

        # ---- 假 Emby ----
        emby_state: dict = {}
        movies = [
            movie_raw("m1", "盗梦空间", "/emby-media/movies/Inception (2010)/Inception (2010).strm", 2010, 8462.776, original="Inception"),
            movie_raw("m2", "流浪地球", "/emby-media/movies/流浪地球 (2019)/流浪地球 (2019).mkv", 2019, 7200, original="The Wandering Earth"),
            movie_raw("m3", "The Matrix", "/emby-media/movies/The Matrix (1999)/The Matrix (1999).strm", 1999, 8160, streams=[
                {"Type": "Subtitle", "Language": "zho", "DisplayLanguage": "Chinese (Simplified)", "IsExternal": True},
            ]),
        ]
        episodes = [
            episode_raw("e1", "Breaking Bad", "series-bb", "/emby-media/tv/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.mkv", 1, 2, 2787.089),
            episode_raw("e2", "Breaking Bad", "series-bb", "/emby-media/tv/Breaking Bad/Season 1/Breaking Bad.S01E03.1080p.mkv", 1, 3, 2787.089),
        ]
        series = [{"Id": "series-bb", "Name": "Breaking Bad", "OriginalTitle": "Breaking Bad", "ProviderIds": {"Tvdb": "81189"}}]
        emby_srv = self.add_server(make_emby_server(emby_state, movies, episodes, series, page_size=1))

        # ---- 假迅雷 ----
        xl_base: dict = {}

        def xl_routes(name: str):
            low = name.lower()
            if "inception" in low:
                return [
                    xunlei_row(name="盗梦空间.srt", simple_name="简体[SRT]盗梦空间", url=xl_base["url"] + "/xl/inc-zh.srt", languages=["简体"], duration=8462776, cid="I1"),
                    xunlei_row(name="Inception.cht.srt", simple_name="繁体[SRT]盗梦空间(2010)", url=xl_base["url"] + "/xl/inc-tw.srt", languages=["繁体"], duration=8462776, cid="I2"),
                    xunlei_row(name="Inception.jy.ass", simple_name="简英[ASS]盗梦空间(2010)", url=xl_base["url"] + "/xl/inc-jy.ass", ext="ass", languages=["简体&英语"], duration=8462776, cid="I3"),
                    xunlei_row(name="trailer.srt", simple_name="简体[SRT]盗梦空间花絮(2010)", url=xl_base["url"] + "/xl/trailer.srt", languages=["简体"], duration=2800836, cid="I4"),
                ]
            if "breaking bad" in low:
                return [
                    xunlei_row(name="breaking.bad.s01e02.chs.srt", simple_name="简体[SRT]绝命毒师S01E02", url=xl_base["url"] + "/xl/bb-e2.srt", languages=["简体"], duration=2787089, cid="B1"),
                    xunlei_row(name="breaking.bad.s01e03.chs.srt", simple_name="简体[SRT]绝命毒师S01E03", url=xl_base["url"] + "/xl/bb-e3.srt", languages=["简体"], duration=2787089, cid="B2"),
                ]
            if "arrival" in low:
                return [
                    xunlei_row(name="Arrival.2016.chs.srt", simple_name="简体[SRT]降临(2016)", url=xl_base["url"] + "/xl/arrival-zh.srt", languages=["简体"], duration=6960000, cid="A1"),
                ]
            if "wandering" in low or "流浪地球" in low:
                return [xunlei_row(name="w.srt", simple_name="简体[SRT]流浪地球(2019)", url=xl_base["url"] + "/xl/w.srt", languages=["简体"], duration=7200000, cid="W1")]
            if "matrix" in low:
                return [xunlei_row(name="m.srt", simple_name="简体[SRT]黑客帝国(1999)", url=xl_base["url"] + "/xl/m.srt", languages=["简体"], duration=8160000, cid="M1")]
            return []

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "result": "ok", "data": xl_routes(req["params"].get("name", ""))}
            if req["path"] == "/xl/inc-zh.srt":
                return 200, {}, make_srt(["中文字幕盗梦空间"], encoding="gbk")
            if req["path"] == "/xl/inc-tw.srt":
                return 200, {}, make_srt(["繁體字幕"], encoding="gbk")
            if req["path"] == "/xl/inc-jy.ass":
                return 200, {}, ("[Script Info]\nTitle: t\n\n[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,简英\n").encode("utf-8")
            if req["path"] == "/xl/bb-e2.srt":
                return 200, {}, make_srt(["第二集中文字幕"], encoding="gbk")
            if req["path"] == "/xl/bb-e3.srt":
                return 200, {}, make_srt(["第三集"], encoding="gbk")
            if req["path"] == "/xl/arrival-zh.srt":
                return 200, {}, make_srt(["降临中文字幕"], encoding="gbk")
            if req["path"] == "/xl/trailer.srt":
                return 200, {}, make_srt(["花絮"], encoding="gbk")
            return 404, {}, "not found"

        xl_srv = self.add_server(xl_handler)
        xl_base["url"] = xl_srv.url

        assrt_srv = self.add_server(lambda req: (500, {}, {"status": 500, "errmsg": "should not be called"}))

        cfg = self.make_cfg(
            EMBY_URL=emby_srv.url, EMBY_API_KEY="EMBYKEY",
            EMBY_PATH_MAPPING=f"/emby-media={self.media}",
            ASSRT_API_BASE=f"{assrt_srv.url}/v1",
            EMBY_REFRESH="true",
        )
        cfg.validate()
        http = http_client()
        providers = [
            XunleiProvider(http, LOG, api_url=xl_srv.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance),
            AssrtProvider("tok-test", http, LOG, api_base=assrt_srv.url + "/v1", requests_per_minute=0),
        ]
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, LOG)
        state = State(cfg.db_path).init()
        engine = self.make_engine(cfg, providers, emby, state)
        stats = engine.run()

        # ---- 统计 ----
        self.assertEqual(stats.scanned_items, 6)
        self.assertEqual(stats.skipped_existing, 3)  # 流浪地球、Matrix、S01E03
        self.assertEqual(stats.missing_items, 3)
        self.assertEqual(stats.downloaded, 3)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.no_result, 0)
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(stats.retry_later, 0)
        self.assertEqual(stats.skipped_missing_file, 0)
        self.assertEqual(stats.emby_items, 5)

        # ---- 输出文件 ----
        inc = self.media / "movies/Inception (2010)/Inception (2010).zh-CN.srt"
        self.assertTrue(inc.is_file())
        text = inc.read_text(encoding="utf-8")
        self.assertIn("中文字幕盗梦空间", text)
        self.assertIn("-->", text)
        self.assertFalse((self.media / "movies/Inception (2010)/Inception (2010).zh-TW.srt").exists())
        self.assertFalse((self.media / "movies/Inception (2010)/Inception (2010).zh-CN.ass").exists())

        bb = self.media / "tv/Breaking Bad/Season 1/Breaking Bad.S01E02.1080p.zh-CN.srt"
        self.assertTrue(bb.is_file())
        self.assertIn("第二集中文字幕", bb.read_text(encoding="utf-8"))

        arrival = self.media / "movies/Arrival (2016)/Arrival (2016).zh-CN.srt"
        self.assertTrue(arrival.is_file())
        self.assertIn("降临中文字幕", arrival.read_text(encoding="utf-8"))

        # 已有字幕不被覆盖
        self.assertEqual((self.media / "movies/流浪地球 (2019)/流浪地球 (2019).zh-CN.srt").read_bytes(), b"existing-wandering")
        self.assertEqual((self.media / "tv/Breaking Bad/Season 1/Breaking Bad.S01E03.1080p.zh-CN.srt").read_bytes(), b"existing-e3")
        self.assertFalse((self.media / "movies/The Matrix (1999)/The Matrix (1999).zh-CN.srt").exists())
        self.assertEqual(sorted(p.name for p in (self.media / "movies/The Matrix (1999)").iterdir()), ["The Matrix (1999).strm"])

        # ---- Emby 交互 ----
        self.assertEqual(emby_state["refresh"], 1)
        item_reqs = emby_srv.requests_for("/emby/Items")
        self.assertTrue(all(r["headers"].get("x-emby-token") == "EMBYKEY" for r in item_reqs))
        self.assertEqual([r for r in item_reqs if r["params"].get("ParentId") == "lib-music"], [])
        movie_reqs = [r for r in item_reqs if r["params"].get("ParentId") == "lib-movies" and r["params"].get("IncludeItemTypes") == "Movie,Episode"]
        paged_movie_reqs = [r for r in movie_reqs if r["params"].get("Limit") == "200"]
        self.assertEqual(sorted(int(r["params"]["StartIndex"]) for r in paged_movie_reqs), [0, 1, 2])
        # 每个媒体库列表请求前会先用 Limit=20 探测第一页是否返回本地路径
        self.assertEqual(len([r for r in movie_reqs if r["params"].get("Limit") == "20"]), 1)
        ep_reqs = [r for r in item_reqs if r["params"].get("ParentId") == "lib-tv" and r["params"].get("IncludeItemTypes") == "Movie,Episode"]
        self.assertEqual(sorted(int(r["params"]["StartIndex"]) for r in ep_reqs), [0, 1])
        series_reqs = [r for r in item_reqs if r["params"].get("IncludeItemTypes") == "Series"]
        self.assertEqual(len(series_reqs), 1)
        movies_req_fields = paged_movie_reqs[0]["params"].get("Fields", "")
        self.assertIn("MediaStreams", movies_req_fields)
        self.assertIn("RunTimeTicks", movies_req_fields)

        # ---- 迅雷 / 伪射手 请求 ----
        xl_names = [r["params"].get("name") for r in xl_srv.requests_for("/oracle/subtitle")]
        self.assertEqual(xl_names, ["Arrival (2016).mkv", "Inception (2010).strm", "Breaking Bad.S01E02.1080p.mkv"])
        self.assertEqual(assrt_srv.requests, [])
        self.assertEqual(stats.provider_errors, 0)

        # ---- 状态库 ----
        totals = state.totals()
        self.assertEqual(totals["downloads"], 3)
        self.assertEqual(totals["attempts"], 3)
        strm_path = str(inc.with_suffix("").with_suffix(".strm"))
        row = state._db().execute(
            "SELECT a.language, a.provider, d.source_id, a.status FROM attempts a JOIN downloads d "
            "ON d.media_path=a.media_path AND d.language=a.language WHERE a.media_path=?",
            (strm_path,),
        ).fetchone()
        self.assertEqual(tuple(row), ("zh-cn", "xunlei", "I1", "downloaded"))
        dl_row = state._db().execute(
            "SELECT provider, source_id, size_bytes, subtitle_path FROM downloads WHERE media_path=?", (strm_path,)
        ).fetchone()
        self.assertEqual((dl_row[0], dl_row[1]), ("xunlei", "I1"))
        self.assertGreater(dl_row[2], 10)
        self.assertTrue(dl_row[3].endswith("Inception (2010).zh-CN.srt"))
        # 媒体库快照：6 个条目，下载/已有后 missing 全部清零；Inception 的已有语言包含 zh-cn
        media_rows = state._db().execute("SELECT existing_langs, missing_langs FROM media").fetchall()
        self.assertEqual(len(media_rows), 6)
        self.assertTrue(all(r[1] == "" for r in media_rows))
        inc_row = state._db().execute("SELECT existing_langs, missing_langs FROM media WHERE path=?", (strm_path,)).fetchone()
        self.assertIn("zh-cn", inc_row[0].split(","))
        # 历史轮次
        run_rows = state._db().execute("SELECT scanned_items, skipped_existing, downloaded, no_result, failed FROM runs").fetchall()
        self.assertEqual([tuple(r) for r in run_rows], [(6, 3, 3, 0, 0)])
        state.close()

        # ---- 第二轮：全部跳过、不再请求迅雷/伪射手、不再刷新 Emby ----
        xl_count = len(xl_srv.requests)
        providers2 = [
            XunleiProvider(http, LOG, api_url=xl_srv.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance),
            AssrtProvider("tok-test", http, LOG, api_base=assrt_srv.url + "/v1", requests_per_minute=0),
        ]
        state2 = State(cfg.db_path).init()
        engine2 = self.make_engine(cfg, providers2, EmbyClient(cfg.emby_url, cfg.emby_api_key, http, LOG), state2)
        stats2 = engine2.run()
        self.assertEqual(stats2.scanned_items, 6)
        self.assertEqual(stats2.skipped_existing, 6)
        self.assertEqual(stats2.missing_items, 0)
        self.assertEqual(stats2.downloaded, 0)
        self.assertEqual(len(xl_srv.requests), xl_count)
        self.assertEqual(assrt_srv.requests, [])
        self.assertEqual(emby_state["refresh"], 1)
        runs2 = state2._db().execute("SELECT scanned_items, skipped_existing, downloaded FROM runs ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in runs2], [(6, 3, 3), (6, 6, 0)])
        self.assertEqual(state2._db().execute("SELECT COUNT(*) FROM media").fetchone()[0], 6)
        state2.close()


class TestEngineModes(EngineCase):
    def test_dry_run_no_writes(self):
        write_file(self.media / "movies/Dune (2021)/Dune (2021).strm", "http://example.invalid/dune.mkv")
        base: dict = {}

        def handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Dune.chs.srt", simple_name="简体[SRT]沙丘(2021)", url=base["url"] + "/xl/dune.srt", languages=["简体"], duration=0, cid="D1"),
                ]}
            if req["path"] == "/xl/dune.srt":
                return 200, {}, make_srt(["沙丘"])
            return 404, {}, "not found"

        xl = self.add_server(handler)
        base["url"] = xl.url
        cfg = self.make_cfg(DRY_RUN="true", SUBTITLE_PROVIDERS="xunlei")
        http = http_client()
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        engine = self.make_engine(cfg, [p], None, None)
        stats = engine.run()
        self.assertEqual(stats.missing_items, 1)
        self.assertEqual(stats.would_download, 1)
        self.assertEqual(stats.downloaded, 0)
        self.assertFalse((self.media / "movies/Dune (2021)/Dune (2021).zh-CN.srt").exists())
        self.assertFalse((self.tmp / "data" / "state.db").exists())
        self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 1)
        self.assertEqual(xl.requests_for("/xl/dune.srt"), [])

    def test_assrt_fallback_after_xunlei_download_failure(self):
        media_file = self.media / "movies/Dune (2021)/Dune (2021).strm"
        write_file(media_file, "http://example.invalid/dune.mkv")
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                name = req["params"].get("name", "").lower()
                if "dune" in name:
                    return 200, {}, {"code": 0, "data": [
                        xunlei_row(name="Dune.chs.srt", simple_name="简体[SRT]沙丘(2021)", url=xl_base["url"] + "/xl/missing.srt", languages=["简体"], duration=0, cid="D1"),
                    ]}
                return 200, {}, {"code": 0, "data": []}
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url

        ar_base: dict = {}

        def ar_handler(req):
            path = req["path"]
            if path == "/v1/sub/search":
                q = req["params"].get("q")
                if q == "Dune 2021":
                    return 200, {}, {"status": 0, "sub": {"subs": []}}
                if q == "Dune":
                    return 200, {}, {"status": 0, "sub": {"subs": [{
                        "id": 9001, "native_name": "沙丘 Dune 2021", "videoname": "Dune.2021.1080p.BluRay",
                        "subtype": "Subrip(srt)", "vote_score": 20,
                        "lang": {"desc": "简体 双语", "langlist": {"langchs": True, "langdou": True}},
                    }]}}
                return 200, {}, {"status": 0, "sub": {"subs": []}}
            if path == "/v1/sub/detail":
                return 200, {}, {"status": 0, "sub": {"subs": [{
                    "id": 9001, "filename": "Dune.2021.zip", "url": ar_base["url"] + "/arch/dune.zip",
                    "filelist": [{"f": "Dune.2021.chs.srt", "url": ar_base["url"] + "/files/dune.chs.srt"}],
                }]}}
            if path == "/files/dune.chs.srt":
                return 200, {}, make_srt(["沙丘中文字幕"], encoding="gbk")
            return 404, {}, "not found"

        ar = self.add_server(ar_handler)
        ar_base["url"] = ar.url

        cfg = self.make_cfg(ASSRT_API_BASE=f"{ar.url}/v1")
        http = http_client()
        providers = [
            XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance),
            AssrtProvider("tok-test", http, LOG, api_base=ar.url + "/v1", requests_per_minute=0),
        ]
        state = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, state).run()
        self.assertEqual(stats.downloaded, 1)
        self.assertEqual(stats.failed, 0)
        out = self.media / "movies/Dune (2021)/Dune (2021).zh-CN.srt"
        self.assertTrue(out.is_file())
        self.assertIn("沙丘中文字幕", out.read_text(encoding="utf-8"))

        # 迅雷候选下载失败一次，然后回退伪射手
        self.assertEqual(len(xl.requests_for("/xl/missing.srt")), 1)
        ar_search = ar.requests_for("/v1/sub/search")
        self.assertEqual([r["params"]["q"] for r in ar_search], ["Dune 2021", "Dune"])
        for r in ar_search:
            self.assertEqual(r["headers"].get("authorization"), "Bearer tok-test")
            self.assertNotIn("token", r["params"])
        detail = ar.requests_for("/v1/sub/detail")
        self.assertEqual(len(detail), 1)
        self.assertEqual(detail[0]["params"], {"id": "9001"})
        self.assertEqual(detail[0]["headers"].get("authorization"), "Bearer tok-test")
        file_req = ar.requests_for("/files/dune.chs.srt")[0]
        self.assertNotIn("authorization", file_req["headers"])
        self.assertEqual(ar.requests_for("/arch/dune.zip"), [])
        row = state._db().execute(
            "SELECT a.status, a.provider, d.source_id FROM attempts a JOIN downloads d "
            "ON d.media_path=a.media_path AND d.language=a.language WHERE a.media_path=? AND a.language=?",
            (str(media_file), "zh-cn"),
        ).fetchone()
        self.assertEqual(tuple(row), ("downloaded", "assrt", "9001"))
        state.close()

    def test_download_mislabeled_ass_saved_with_ass_ext(self):
        media_file = self.media / "movies/Dune (2021)/Dune (2021).strm"
        write_file(media_file, "http://example.invalid/dune.mkv")
        base: dict = {}
        ass = ("[Script Info]\nTitle: t\n\n[Events]\n"
               "Dialogue: 0,0:00:01.00,0:00:02.00,Default,0,0,0,,沙丘字幕\n").encode("utf-8")

        def handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Dune.chs.srt", simple_name="简体[SRT]沙丘(2021)", url=base["url"] + "/xl/dune.srt", languages=["简体"], duration=0, cid="D1"),
                ]}
            if req["path"] == "/xl/dune.srt":
                return 200, {}, ass
            return 404, {}, "not found"

        xl = self.add_server(handler)
        base["url"] = xl.url
        cfg = self.make_cfg(SUBTITLE_PROVIDERS="xunlei")
        http = http_client()
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        state = State(cfg.db_path).init()
        stats = self.make_engine(cfg, [p], None, state).run()
        self.assertEqual(stats.downloaded, 1)
        out = self.media / "movies/Dune (2021)/Dune (2021).zh-CN.ass"
        self.assertTrue(out.is_file())
        self.assertIn("沙丘字幕", out.read_text(encoding="utf-8"))
        self.assertFalse((self.media / "movies/Dune (2021)/Dune (2021).zh-CN.srt").exists())
        state.close()

    def test_fill_missing_reconciles_emby_metadata_and_adds_alias(self):
        item = MediaItem(
            path="/strm/TV/假面骑士 Zi-O 时王 (2018)/Season 01/02.strm",
            kind="episode", title="假面骑士时王", original_title="仮面ライダージオウ",
            season=1, episode=2, meta_source="emby",
        )
        SyncEngine._fill_missing(item)
        self.assertIn("假面骑士 Zi-O 时王", item.title_aliases)
        # Emby 把 hash 误当季/集时用本地解析修正
        item2 = MediaItem(
            path="/strm/TV/假面骑士OOO 欧兹 (2010)/Season 01/[KRL][Kamen Rider OOO][13][BDRip][1080P][x265_AC3][Main10][4E257FAE].strm",
            kind="episode", title="假面骑士欧兹", original_title="仮面ライダーOOO",
            season=4, episode=257, meta_source="emby",
        )
        SyncEngine._fill_missing(item2)
        self.assertEqual((item2.season, item2.episode), (1, 13))

    def test_quota_disables_provider_and_defers(self):
        write_file(self.media / "movies/Q1 (2020)/Q1 (2020).mkv")
        write_file(self.media / "movies/Q2 (2020)/Q2 (2020).mkv")

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": []}
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        ar = self.add_server(lambda req: (200, {}, {"status": 30900, "errmsg": "you are exceeding request limits"}))
        cfg = self.make_cfg(ASSRT_API_BASE=f"{ar.url}/v1")
        http = http_client()
        providers = [
            XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance, max_queries=1),
            AssrtProvider("tok-test", http, LOG, api_base=ar.url + "/v1", requests_per_minute=0),
        ]
        state = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, state).run()
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(stats.no_result, 2)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.provider_errors, 1)
        self.assertEqual(stats.downloaded, 0)
        # 伪射手配额超限只被调用一次后即停用；迅雷两次无结果仍要记录 no_result（进入 24h 重试等待期）
        self.assertEqual(len(ar.requests_for("/v1/sub/search")), 1)
        self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 2)
        self.assertEqual(state.totals()["attempts"], 2)
        state.close()

    def test_auth_error_disables_provider_and_defers(self):
        write_file(self.media / "movies/Q1 (2020)/Q1 (2020).mkv")
        xl = self.add_server(lambda req: (200, {}, {"code": 0, "data": []}))
        ar = self.add_server(lambda req: (400, {}, {"status": 20001, "errmsg": "invalid token"}))
        cfg = self.make_cfg(ASSRT_API_BASE=f"{ar.url}/v1")
        http = http_client()
        providers = [
            XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance),
            AssrtProvider("bad-token", http, LOG, api_base=ar.url + "/v1", requests_per_minute=0),
        ]
        state = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, state).run()
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(stats.no_result, 1)
        self.assertEqual(stats.provider_errors, 1)
        self.assertEqual(len(ar.requests_for("/v1/sub/search")), 1)
        self.assertEqual(state.totals()["attempts"], 1)
        state.close()

    def test_no_result_retry_window(self):
        media_file = self.media / "movies/Old Movie (2000)/Old Movie (2000).mkv"
        write_file(media_file)
        flag = {"ok": False}
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                if not flag["ok"]:
                    return 200, {}, {"code": 0, "data": []}
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Old.Movie.chs.srt", simple_name="简体[SRT]老电影(2000)", url=xl_base["url"] + "/xl/old.srt", languages=["简体"], duration=0, cid="O1"),
                ]}
            if req["path"] == "/xl/old.srt":
                return 200, {}, make_srt(["老电影字幕"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url
        cfg = self.make_cfg(SUBTITLE_PROVIDERS="xunlei", SUBTITLE_LANGS="zh-cn", RETRY_NO_RESULT_HOURS="24")
        http = http_client()
        clock = {"t": 1_000_000.0}
        out = self.media / "movies/Old Movie (2000)/Old Movie (2000).zh-CN.srt"

        def run_once():
            p = XunleiProvider(
                http, LOG, api_url=xl.url + "/oracle/subtitle",
                duration_tolerance=cfg.duration_tolerance, max_queries=1,
            )
            st = State(cfg.db_path).init()
            return self.make_engine(cfg, [p], None, st, now_fn=lambda: clock["t"]).run(), st

        stats1, st1 = run_once()
        self.assertEqual(stats1.no_result, 1)
        self.assertEqual(stats1.downloaded, 0)
        self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 1)
        self.assertFalse(out.exists())
        row = st1._db().execute("SELECT status, attempts FROM attempts WHERE media_path=?", (str(media_file),)).fetchone()
        self.assertEqual(tuple(row), ("no_result", 1))
        st1.close()

        # 1 小时后仍在重试等待期：不发请求
        flag["ok"] = True
        clock["t"] += 3600
        stats2, st2 = run_once()
        self.assertEqual(stats2.retry_later, 1)
        self.assertEqual(stats2.no_result, 0)
        self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 1)
        st2.close()

        # 超过 24 小时后重试并成功
        clock["t"] += 24 * 3600
        stats3, st3 = run_once()
        self.assertEqual(stats3.downloaded, 1)
        self.assertTrue(out.is_file())
        self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 2)
        row = st3._db().execute("SELECT status, attempts, provider, subtitle_path FROM attempts WHERE media_path=?", (str(media_file),)).fetchone()
        self.assertEqual((row[0], row[1], row[2]), ("downloaded", 2, "xunlei"))
        self.assertTrue(row[3].endswith("Old Movie (2000).zh-CN.srt"))
        st3.close()

    def test_unlabeled_sidecar_behaviour(self):
        write_file(self.media / "movies/Movie (2020)/Movie (2020).mkv")
        write_file(self.media / "movies/Movie (2020)/Movie (2020).srt", b"unlabeled")
        xl_base: dict = {}

        def handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Movie.chs.srt", simple_name="简体[SRT]电影(2020)", url=xl_base["url"] + "/xl/movie.srt", languages=["简体"], duration=0, cid="MV1"),
                ]}
            if req["path"] == "/xl/movie.srt":
                return 200, {}, make_srt(["电影字幕"])
            return 404, {}, "not found"

        xl = self.add_server(handler)
        xl_base["url"] = xl.url
        http = http_client()

        # 默认：无语言标记的字幕也算已有字幕
        cfg = self.make_cfg(SUBTITLE_PROVIDERS="xunlei")
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, [p], None, st).run()
        self.assertEqual(stats.skipped_existing, 1)
        self.assertEqual(stats.missing_items, 0)
        self.assertEqual(xl.requests, [])
        st.close()

        # IGNORE_UNLABELED_SUBTITLES=true：忽略无标记字幕，补下载中文
        cfg2 = self.make_cfg(SUBTITLE_PROVIDERS="xunlei", IGNORE_UNLABELED_SUBTITLES="true")
        p2 = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg2.duration_tolerance)
        st2 = State(cfg2.db_path).init()
        stats2 = self.make_engine(cfg2, [p2], None, st2).run()
        self.assertEqual(stats2.downloaded, 1)
        out = self.media / "movies/Movie (2020)/Movie (2020).zh-CN.srt"
        self.assertTrue(out.is_file())
        self.assertEqual((self.media / "movies/Movie (2020)/Movie (2020).srt").read_bytes(), b"unlabeled")
        st2.close()

    def test_emby_only_mode_and_missing_local_file(self):
        write_file(self.media / "movies/Exists (2020)/Exists (2020).mkv")
        emby_state: dict = {}
        movies = [
            movie_raw("m1", "Exists", "/emby-media/movies/Exists (2020)/Exists (2020).mkv", 2020, 6000),
            movie_raw("m2", "Ghost", "/emby-media/movies/Ghost (2021)/Ghost (2021).mkv", 2021, 6000),
        ]
        emby_srv = self.add_server(make_emby_server(emby_state, movies, [], []))
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                name = req["params"].get("name", "").lower()
                if "exists" in name:
                    return 200, {}, {"code": 0, "data": [
                        xunlei_row(name="Exists.chs.srt", simple_name="简体[SRT]存在(2020)", url=xl_base["url"] + "/xl/exists.srt", languages=["简体"], duration=6000000, cid="EX1"),
                    ]}
                return 200, {}, {"code": 0, "data": []}
            if req["path"] == "/xl/exists.srt":
                return 200, {}, make_srt(["存在字幕"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url
        cfg = self.make_cfg(
            MEDIA_PATHS="",
            SUBTITLE_PROVIDERS="xunlei",
            EMBY_URL=emby_srv.url, EMBY_API_KEY="EMBYKEY",
            EMBY_PATH_MAPPING=f"/emby-media={self.media}",
        )
        cfg.validate()
        http = http_client()
        providers = [XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)]
        st = State(cfg.db_path).init()
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, LOG)
        stats = self.make_engine(cfg, providers, emby, st).run()
        self.assertEqual(stats.emby_items, 2)
        self.assertEqual(stats.scanned_items, 1)
        self.assertEqual(stats.skipped_missing_file, 1)
        self.assertEqual(stats.downloaded, 1)
        self.assertTrue((self.media / "movies/Exists (2020)/Exists (2020).zh-CN.srt").is_file())
        self.assertEqual(emby_state["refresh"], 1)
        self.assertEqual([r["params"]["name"] for r in xl.requests_for("/oracle/subtitle")], ["Exists (2020).mkv"])
        st.close()

    def test_live_status_and_snapshot_progress(self):
        from app.web import LiveStatus
        write_file(self.media / "movies/状态片 (2020)/状态片 (2020).mkv")
        base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="状态片.chs.srt", simple_name="简体[SRT]状态片(2020)", url=base["url"] + "/xl/st.srt", languages=["简体"], duration=0, cid="LIVE1"),
                ]}
            if req["path"] == "/xl/st.srt":
                return 200, {}, make_srt(["状态字幕"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        base["url"] = xl.url
        cfg = self.make_cfg(SUBTITLE_PROVIDERS="xunlei")
        http = http_client()
        status = LiveStatus()
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        st = State(cfg.db_path).init()
        stats = SyncEngine(cfg, [p], None, st, LOG, status=status).run()
        self.assertEqual(stats.downloaded, 1)
        snap = status.snapshot()
        self.assertEqual(snap["phase"], "idle")
        self.assertEqual((snap["total"], snap["processed"]), (1, 1))
        self.assertEqual(snap["stats"]["downloaded"], 1)
        self.assertIn("xunlei", snap["providers"])
        self.assertFalse(snap["providers"]["xunlei"]["disabled"])
        self.assertEqual(snap["last_error"], "")
        media_file = self.media / "movies/状态片 (2020)/状态片 (2020).mkv"
        self.assertTrue(media_file.with_name("状态片 (2020).zh-CN.srt").is_file())
        media_row = st._db().execute("SELECT existing_langs, missing_langs FROM media WHERE path=?", (str(media_file),)).fetchone()
        self.assertEqual(media_row[1], "")
        self.assertIn("zh-cn", media_row[0].split(","))
        st.close()

    def test_primary_provider_tries_all_languages_before_fallback(self):
        media_file = self.media / "movies/Both (2020)/Both (2020).mkv"
        write_file(media_file)
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Both.cht.srt", simple_name="繁體[SRT]两者(2020)", url=xl_base["url"] + "/xl/both.cht.srt", languages=["繁体"], duration=0, cid="TW1"),
                ]}
            if req["path"] == "/xl/both.cht.srt":
                return 200, {}, make_srt(["繁體字幕"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url
        # 伪射手一旦被调用就返回 500，用于断言主源能覆盖所有缺失语言时不会提前消耗备用源
        ar = self.add_server(lambda req: (500, {}, {"status": 500, "errmsg": "should not be called"}))
        cfg = self.make_cfg(
            SUBTITLE_LANGS="zh-cn,zh-tw", MAX_SUBS_PER_ITEM="1",
            ASSRT_API_BASE=f"{ar.url}/v1",
        )
        http = http_client()
        providers = [
            XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance),
            AssrtProvider("tok-test", http, LOG, api_base=ar.url + "/v1", requests_per_minute=0),
        ]
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, st).run()
        self.assertEqual(stats.downloaded, 1)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.no_result, 0)
        self.assertEqual(stats.deferred, 0)
        self.assertEqual(ar.requests, [])
        self.assertTrue((self.media / "movies/Both (2020)/Both (2020).zh-TW.srt").is_file())
        self.assertFalse((self.media / "movies/Both (2020)/Both (2020).zh-CN.srt").exists())
        # 已达 MAX_SUBS_PER_ITEM：未处理的 zh-cn 不写 no_result 状态
        rows = st._db().execute("SELECT status, language FROM attempts WHERE media_path=?", (str(media_file),)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("downloaded", "zh-tw")])
        st.close()

    def test_refresh_batch(self):
        movies = []
        for i in range(1, 4):
            rel = f"movies/M{i} (200{i})/M{i} (200{i}).mkv"
            write_file(self.media / rel)
            movies.append(movie_raw(f"m{i}", "M", "/emby-media/" + rel, 2000 + i, 3600))
        emby_state: dict = {}
        emby_srv = self.add_server(make_emby_server(emby_state, movies, [], []))
        base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="M.chs.srt", simple_name="简体[SRT]M", url=base["url"] + "/xl/m.srt", languages=["简体"], duration=3600000, cid="BATCH"),
                ]}
            if req["path"] == "/xl/m.srt":
                return 200, {}, make_srt(["批量刷新"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        base["url"] = xl.url
        cfg = self.make_cfg(
            SUBTITLE_PROVIDERS="xunlei",
            EMBY_URL=emby_srv.url, EMBY_API_KEY="EMBYKEY",
            EMBY_PATH_MAPPING=f"/emby-media={self.media}",
            EMBY_REFRESH="true", EMBY_REFRESH_BATCH="2",
        )
        cfg.validate()
        http = http_client()
        providers = [XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)]
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, LOG)
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, emby, st).run()
        self.assertEqual(stats.downloaded, 3)
        self.assertEqual(emby_state["refresh"], 2)  # 第 2 条后刷新一次 + 本轮结束再刷新一次
        for i in range(1, 4):
            self.assertTrue((self.media / f"movies/M{i} (200{i})/M{i} (200{i}).zh-CN.srt").is_file())
        st.close()

    def test_max_subs_per_item(self):
        # 简体和繁体互为替代：即使把上限调到 2，已有/下载到一种中文后也不会再下另一种
        for max_subs in (1, 2):
            with self.subTest(max_subs=max_subs):
                root = self.tmp / f"case{max_subs}"
                write_file(root / "media/movies/Both (2020)/Both (2020).mkv")
                xl_base: dict = {}

                def xl_handler(req):
                    if req["path"] == "/oracle/subtitle":
                        return 200, {}, {"code": 0, "data": [
                            xunlei_row(name="both.chs.srt", simple_name="简体[SRT]两者(2020)", url=xl_base["url"] + "/xl/both-chs.srt", languages=["简体"], duration=0, cid="X1"),
                            xunlei_row(name="both.cht.srt", simple_name="繁体[SRT]两者(2020)", url=xl_base["url"] + "/xl/both-cht.srt", languages=["繁体"], duration=0, cid="X2"),
                        ]}
                    if req["path"] == "/xl/both-chs.srt":
                        return 200, {}, make_srt(["简体字幕"])
                    if req["path"] == "/xl/both-cht.srt":
                        return 200, {}, make_srt(["繁體字幕"])
                    return 404, {}, "not found"

                xl = self.add_server(xl_handler)
                xl_base["url"] = xl.url
                env = {
                    "MEDIA_PATHS": str(root / "media"),
                    "SUBTITLE_LANGS": "zh-cn,zh-tw",
                    "MAX_SUBS_PER_ITEM": str(max_subs),
                    "SUBTITLE_PROVIDERS": "xunlei",
                    "DB_PATH": str(root / "state.db"),
                }
                cfg = Config.from_env(env)
                http = http_client()
                p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
                st = State(cfg.db_path).init()
                stats = self.make_engine(cfg, [p], None, st).run()
                self.assertEqual(stats.downloaded, 1)
                zh_file = root / "media/movies/Both (2020)/Both (2020).zh-CN.srt"
                tw_file = root / "media/movies/Both (2020)/Both (2020).zh-TW.srt"
                self.assertTrue(zh_file.is_file())
                self.assertFalse(tw_file.exists())
                # 下载到简体后不再搜索/下载繁体
                self.assertEqual(len(xl.requests_for("/oracle/subtitle")), 1)
                # 媒体快照也视为中文已满足（不残留 zh-tw 缺失）
                row = st._db().execute(
                    "SELECT existing_langs, missing_langs FROM media WHERE path=?",
                    (str(root / "media/movies/Both (2020)/Both (2020).mkv"),),
                ).fetchone()
                self.assertEqual(tuple(row), ("zh-cn", ""))
                st.close()


    def test_existing_chinese_variant_satisfies_all_chinese_targets(self):
        # 已有简体：目标 zh-cn,zh-tw 都不再缺失；已有繁体：目标只有 zh-cn 时也不下载简体
        write_file(self.media / "movies/HaveCN (2020)/HaveCN (2020).mkv")
        write_file(self.media / "movies/HaveCN (2020)/HaveCN (2020).zh-CN.srt", b"cn")
        write_file(self.media / "movies/HaveTW (2021)/HaveTW (2021).mkv")
        write_file(self.media / "movies/HaveTW (2021)/HaveTW (2021).zh-TW.srt", b"tw")
        xl = self.add_server(lambda req: (200, {}, {"code": 0, "data": []}))
        cfg = self.make_cfg(SUBTITLE_LANGS="zh-cn,zh-tw", SUBTITLE_PROVIDERS="xunlei")
        http = http_client()
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, [p], None, st).run()
        self.assertEqual(stats.scanned_items, 2)
        self.assertEqual(stats.skipped_existing, 2)
        self.assertEqual(stats.missing_items, 0)
        self.assertEqual(stats.downloaded, 0)
        self.assertEqual(xl.requests_for("/oracle/subtitle"), [])
        rows = {
            Path(r[0]).name: (r[1], r[2])
            for r in st._db().execute("SELECT path, existing_langs, missing_langs FROM media").fetchall()
        }
        self.assertEqual(rows["HaveCN (2020).mkv"], ("zh-cn", ""))
        self.assertEqual(rows["HaveTW (2021).mkv"], ("zh-tw", ""))
        st.close()

        # 目标只有 zh-cn 时，已有繁体也算满足
        cfg2 = self.make_cfg(SUBTITLE_LANGS="zh-cn", SUBTITLE_PROVIDERS="xunlei", DB_PATH=str(self.tmp / "data2/state.db"))
        st2 = State(cfg2.db_path).init()
        stats2 = self.make_engine(cfg2, [p], None, st2).run()
        self.assertEqual(stats2.skipped_existing, 2)
        self.assertEqual(stats2.missing_items, 0)
        st2.close()

    def test_chinese_variant_and_other_language_both_filled(self):
        # 目标 zh-cn,zh-tw,en、上限 2：下载到简体后不再下繁体，但仍继续补英语
        media_file = self.media / "movies/Tri (2020)/Tri (2020).mkv"
        write_file(media_file)
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Tri.chs.srt", simple_name="简体[SRT]三语(2020)", url=xl_base["url"] + "/xl/tri-chs.srt", languages=["简体"], duration=0, cid="C1"),
                    xunlei_row(name="Tri.cht.srt", simple_name="繁体[SRT]三语(2020)", url=xl_base["url"] + "/xl/tri-cht.srt", languages=["繁体"], duration=0, cid="C2"),
                    xunlei_row(name="Tri.eng.srt", simple_name="英语[SRT]三语(2020)", url=xl_base["url"] + "/xl/tri-eng.srt", languages=["英语"], duration=0, cid="E1"),
                ]}
            if req["path"] == "/xl/tri-chs.srt":
                return 200, {}, make_srt(["简体"])
            if req["path"] == "/xl/tri-cht.srt":
                return 200, {}, make_srt(["繁體"])
            if req["path"] == "/xl/tri-eng.srt":
                return 200, {}, make_srt(["English"])
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url
        cfg = self.make_cfg(
            SUBTITLE_LANGS="zh-cn,zh-tw,en", MAX_SUBS_PER_ITEM="2", SUBTITLE_PROVIDERS="xunlei",
        )
        http = http_client()
        p = XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, [p], None, st).run()
        self.assertEqual(stats.downloaded, 2)
        self.assertTrue(media_file.with_name("Tri (2020).zh-CN.srt").is_file())
        self.assertTrue(media_file.with_name("Tri (2020).en.srt").is_file())
        self.assertFalse(media_file.with_name("Tri (2020).zh-TW.srt").exists())
        row = st._db().execute("SELECT existing_langs, missing_langs FROM media WHERE path=?", (str(media_file),)).fetchone()
        self.assertEqual(row[1], "")
        self.assertEqual(set(row[0].split(",")), {"zh-cn", "en"})
        st.close()


class TestEmbyClient(EngineCase):
    def test_auth_error_and_library_filter(self):
        emby_state = {"token": "GOODKEY"}
        movies = [movie_raw("m1", "Inception", "/emby-media/movies/Inception (2010)/Inception (2010).mkv", 2010, 8462)]
        episodes = [episode_raw("e1", "Breaking Bad", "s1", "/emby-media/tv/Breaking Bad/Season 1/E01.mkv", 1, 1, 2800)]
        emby_srv = self.add_server(make_emby_server(emby_state, movies, episodes, [{"Id": "s1", "Name": "Breaking Bad", "OriginalTitle": "Breaking Bad", "ProviderIds": {}}]))

        http = http_client()
        # 错误 Key -> 401 -> EmbyError
        bad = EmbyClient(emby_srv.url, "BADKEY", http, LOG)
        with self.assertRaises(EmbyError) as ctx:
            bad.get_media_items()
        self.assertIn("401", str(ctx.exception))

        good = EmbyClient(emby_srv.url, "GOODKEY", http, LOG)
        # 自动补 /emby 前缀
        self.assertEqual(good.base_url, emby_srv.url + "/emby")
        # 只选电影库：不应查询剧集/音乐库，也不应请求 Series
        before = len(emby_srv.requests)
        items = good.get_media_items(["电影"])
        self.assertEqual([(it.kind, it.title) for it in items], [("movie", "Inception")])
        new_reqs = emby_srv.requests[before:]
        self.assertTrue(all(r["params"].get("ParentId") == "lib-movies" for r in new_reqs if r["path"] == "/emby/Items"))
        self.assertFalse(any(r["params"].get("IncludeItemTypes") == "Series" for r in new_reqs if r["path"] == "/emby/Items"))

        # 按 ID 选库
        items_all = good.get_media_items(["lib-tv"])
        self.assertEqual([it.kind for it in items_all], ["episode"])
        ep = items_all[0]
        self.assertEqual((ep.title, ep.season, ep.episode, ep.duration_ms), ("Breaking Bad", 1, 1, 2800_000))
        # 不存在的库
        with self.assertRaises(EmbyError) as ctx2:
            good.get_media_items(["不存在"])
        self.assertIn("不存在", str(ctx2.exception))
        self.assertIn("电影", str(ctx2.exception))

    def test_media_stream_parsing(self):
        emby_state = {"token": "GOODKEY"}
        movies = [movie_raw("m1", "M", "/emby-media/movies/M/M.mkv", 2020, 6000, streams=[
            {"Type": "Video", "Language": "eng"},
            {"Type": "Subtitle", "Language": "eng", "IsExternal": False},
            {"Type": "Subtitle", "Language": "zh", "DisplayLanguage": "Chinese (Traditional)", "IsExternal": False},
            {"Type": "Subtitle", "Language": "", "IsExternal": True, "Path": "/x/M.foo.srt"},
            {"Type": "Subtitle", "Language": "", "IsExternal": True, "Path": "/x/M.srt"},
        ])]
        emby_srv = self.add_server(make_emby_server(emby_state, movies, [], []))
        client = EmbyClient(emby_srv.url, "GOODKEY", http_client(), LOG)
        items = client.get_media_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].emby_existing, {"en", "zh-tw"})
        self.assertTrue(items[0].emby_unlabeled)
        self.assertEqual(items[0].duration_ms, 6000_000)


class TestSkipWhitelist(EngineCase):
    def test_whitelisted_media_skipped_from_sync_and_snapshot(self):
        write_file(self.media / "TV/假面骑士 Saber 圣刃 (2020)/Season 01/01.strm", "http://example.invalid/1.mkv")
        write_file(self.media / "TV/别的剧 (2020)/Season 01/01.strm", "http://example.invalid/2.mkv")

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": []}
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        cfg = self.make_cfg(
            MEDIA_PATHS=str(self.media),
            SUBTITLE_PROVIDERS="xunlei",
            SUBTITLE_SKIP_WHITELIST="假面骑士",
            XUNLEI_API_URL=xl.url + "/oracle/subtitle",
        )
        cfg.validate()
        http = http_client()
        providers = [XunleiProvider(http, LOG, api_url=cfg.xunlei_api_url, duration_tolerance=cfg.duration_tolerance)]
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, st).run()

        self.assertEqual(stats.scanned_items, 2)
        self.assertEqual(stats.skipped_whitelist, 1)
        self.assertEqual(stats.missing_items, 1)
        con = sqlite3.connect(cfg.db_path)
        rows = list(con.execute("SELECT path, missing_langs FROM media ORDER BY path"))
        attempt_rows = list(con.execute("SELECT media_path FROM attempts"))
        con.close()
        st.close()
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("假面骑士" in r[0] for r in rows))
        self.assertTrue(any("别的剧" in r[0] for r in rows))
        self.assertFalse(any("假面骑士" in r[0] for r in attempt_rows))
        self.assertFalse((self.media / "TV/假面骑士 Saber 圣刃 (2020)/Season 01/01.zh-CN.srt").exists())


class TestAutoSkipDomestic(EngineCase):
    def test_domestic_movie_and_series_skipped(self):
        # 国内剧：tvshow.nfo 中文原名
        cn_show = self.media / "TV" / "山河令 (2021)"
        write_file(cn_show / "Season 01" / "01.strm", "http://example.invalid/1")
        write_file(cn_show / "tvshow.nfo", "<tvshow><title>山河令</title><originaltitle>山河令</originaltitle></tvshow>")
        # 美剧：英文原名
        us_show = self.media / "TV" / "生活大爆炸 (2007)"
        write_file(us_show / "Season 01" / "01.strm", "http://example.invalid/2")
        write_file(us_show / "tvshow.nfo", "<tvshow><title>生活大爆炸</title><originaltitle>The Big Bang Theory</originaltitle></tvshow>")
        # 国内电影：country=China
        cn_movie = self.media / "Movies" / "流浪地球 (2019)"
        write_file(cn_movie / "流浪地球 (2019).strm", "http://example.invalid/3")
        write_file(cn_movie / "流浪地球 (2019).nfo", "<movie><title>流浪地球</title><country>China</country></movie>")
        # 美国电影：country=United States
        us_movie = self.media / "Movies" / "Arrival (2016)"
        write_file(us_movie / "Arrival (2016).strm", "http://example.invalid/4")
        write_file(us_movie / "Arrival (2016).nfo", "<movie><title>Arrival</title><country>United States</country></movie>")

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": []}
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        cfg = self.make_cfg(
            MEDIA_PATHS=str(self.media),
            SUBTITLE_PROVIDERS="xunlei",
            AUTO_SKIP_DOMESTIC="true",
            XUNLEI_API_URL=xl.url + "/oracle/subtitle",
        )
        cfg.validate()
        http = http_client()
        providers = [XunleiProvider(http, LOG, api_url=cfg.xunlei_api_url, duration_tolerance=cfg.duration_tolerance)]
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, None, st).run()

        self.assertEqual(stats.scanned_items, 4)
        self.assertEqual(stats.skipped_domestic, 2)
        self.assertEqual(stats.missing_items, 2)
        con = sqlite3.connect(cfg.db_path)
        attempts = [r[0] for r in con.execute("SELECT media_path FROM attempts")]
        domestic = dict(con.execute("SELECT path, domestic FROM media"))
        con.close()
        st.close()
        self.assertFalse(any("山河令" in p for p in attempts))
        self.assertFalse(any("流浪地球" in p for p in attempts))
        self.assertTrue(any("生活大爆炸" in p for p in attempts))
        self.assertTrue(any("Arrival" in p for p in attempts))
        self.assertEqual(domestic[str(cn_show / "Season 01" / "01.strm")], 1)
        self.assertEqual(domestic[str(cn_movie / "流浪地球 (2019).strm")], 1)
        self.assertEqual(domestic[str(us_show / "Season 01" / "01.strm")], 0)
        self.assertEqual(domestic[str(us_movie / "Arrival (2016).strm")], 0)


class TestLimeCompat(EngineCase):
    """LiMe 等兼容服务器：Emby API 不返回本地 Path（MediaSources 只有 http 流地址）。"""

    def test_pathless_emby_falls_back_to_local_scan_and_refresh(self):
        media_file = self.media / "movies/测试电影 (2020)/测试电影 (2020).strm"
        write_file(media_file, "http://example.invalid/x.mkv")
        state = {"refresh": 0, "items_calls": 0, "refresh_calls": 0}

        def lime_handler(req):
            if req["path"] == "/emby/Library/VirtualFolders":
                return 200, {}, [{"Name": "Movies", "ItemId": "lib-movies", "CollectionType": "movies", "Locations": ["/strm/Movies"]}]
            if req["path"] == "/emby/Items":
                state["items_calls"] += 1
                return 200, {}, {"Items": [{
                    "Id": "abc", "Type": "Movie", "Name": "测试电影", "ProductionYear": 2020,
                    "Path": None,
                    "MediaSources": [{"Path": "http://127.0.0.1:8096/Videos/abc/stream?static=true", "MediaStreams": []}],
                }], "TotalRecordCount": 1}
            if req["path"] == "/emby/Library/Refresh" and req["method"] == "POST":
                state["refresh_calls"] += 1
                return 204, {}, b""
            return 404, {}, "not found"

        lime = self.add_server(lime_handler)
        xl_base: dict = {}

        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="movie.chs.srt", simple_name="简体[SRT]测试电影(2020)", url=xl_base["url"] + "/xl/movie.srt", languages=["简体"], duration=0, cid="L1"),
                ]}
            if req["path"] == "/xl/movie.srt":
                return 200, {}, make_srt(["测试中文字幕"], encoding="gbk")
            return 404, {}, "not found"

        xl = self.add_server(xl_handler)
        xl_base["url"] = xl.url
        cfg = self.make_cfg(
            MEDIA_PATHS=str(self.media),
            SUBTITLE_PROVIDERS="xunlei",
            EMBY_URL=lime.url, EMBY_API_KEY="lime-ish-key",
            EMBY_LIBRARIES="Movies", EMBY_REFRESH="true",
        )
        cfg.validate()
        http = http_client()
        emby = EmbyClient(cfg.emby_url, cfg.emby_api_key, http, LOG)
        providers = [XunleiProvider(http, LOG, api_url=xl.url + "/oracle/subtitle", duration_tolerance=cfg.duration_tolerance)]
        st = State(cfg.db_path).init()
        stats = self.make_engine(cfg, providers, emby, st).run()

        self.assertEqual(stats.emby_items, 0)
        self.assertEqual(stats.scanned_items, 1)
        self.assertEqual(stats.downloaded, 1)
        out = media_file.with_name("测试电影 (2020).zh-CN.srt")
        self.assertTrue(out.is_file())
        self.assertIn("测试中文字幕", out.read_text(encoding="utf-8"))
        # 只探测一页即回退本地扫描，不拉取全库；下载后仍调用 Emby 刷新
        self.assertEqual(state["items_calls"], 1)
        self.assertEqual(state["refresh_calls"], 1)
        st.close()


if __name__ == "__main__":
    unittest.main()
