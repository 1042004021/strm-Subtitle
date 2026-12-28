"""Web 控制台 API / 媒体库快照 / 手动操作集成测试（本地假服务，不访问外网）。"""
from __future__ import annotations

import base64
import json
import logging
import sqlite3
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from app.config import Config
from app.main import run_sync
from app.models import RunStats
from app.settings import SettingsStore
from app.state import State
from app.web import LiveStatus, start_dashboard
from tests.helpers import FakeHttpServer, make_srt, xunlei_row

LOG = logging.getLogger("test.web")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=20) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read()


def get_json(url, headers=None):
    status, hdrs, body = http_get(url, headers)
    try:
        return status, hdrs, json.loads(body.decode("utf-8"))
    except Exception:
        return status, hdrs, body


def post_json(url, obj, headers=None):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with _OPENER.open(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body.decode("utf-8"))
        except Exception:
            return e.code, {"raw": body.decode("utf-8", "replace")}


def write_file(path: Path, content: bytes | str = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)


class WebCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-web-")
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

    def start_web(self, cfg: Config, status: LiveStatus | None = None):
        st = status or LiveStatus()
        srv = start_dashboard(cfg, st, LOG, port=0)
        self.assertIsNotNone(srv, "dashboard server should start")
        self.addCleanup(srv.stop)
        return srv, st


class TestLiveStatus(unittest.TestCase):
    def test_state_transitions_and_copy(self):
        st = LiveStatus()
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "idle")
        self.assertEqual(snap["stats"]["downloaded"], 0)

        st.begin_run(["xunlei", "assrt"])
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "discovering")
        self.assertEqual(set(snap["providers"].keys()), {"xunlei", "assrt"})
        self.assertIsNotNone(snap["started_at"])
        self.assertEqual(snap["last_error"], "")

        st.set_total(10)
        stats = RunStats(downloaded=2, no_result=1, failed=1)
        st.progress(3, stats, "/media/a.mkv")
        st.disable_provider("assrt", "quota exceeded")
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "syncing")
        self.assertEqual((snap["total"], snap["processed"]), (10, 3))
        self.assertEqual(snap["stats"]["downloaded"], 2)
        self.assertEqual(snap["current_item"], "/media/a.mkv")
        self.assertEqual(snap["providers"]["assrt"], {"disabled": True, "reason": "quota exceeded"})
        self.assertFalse(snap["providers"]["xunlei"]["disabled"])

        # snapshot 是深拷贝
        snap["providers"]["xunlei"]["disabled"] = True
        snap["stats"]["downloaded"] = 999
        self.assertFalse(st.snapshot()["providers"]["xunlei"]["disabled"])
        self.assertEqual(st.snapshot()["stats"]["downloaded"], 2)

        st.finish_run(stats)
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "idle")
        self.assertEqual(snap["processed"], 10)
        self.assertEqual(snap["current_item"], "")
        self.assertIsNotNone(snap["finished_at"])

        st.set_sleeping(12345.0)
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "sleeping")
        self.assertEqual(snap["next_run_at"], 12345.0)

        st.begin_run(["xunlei"])
        st.set_error("emby down")
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "error")
        self.assertEqual(snap["last_error"], "emby down")
        st.set_sleeping(999.0)  # 保留 error 状态直到下一轮开始，但记录下次运行时间
        snap = st.snapshot()
        self.assertEqual(snap["phase"], "error")
        self.assertEqual(snap["next_run_at"], 999.0)


class TestWebBasics(WebCase):
    def _cfg(self, **extra) -> Config:
        env = {
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_PROVIDERS": "xunlei,assrt",
            "ASSRT_TOKEN": "SECRET-TOKEN-XYZ",
            "DB_PATH": str(self.tmp / "state.db"),
            "WEB_ENABLED": "true",
        }
        env.update(extra)
        return Config.from_env(env)

    def test_html_health_status_and_no_secret_leak(self):
        cfg = self._cfg()
        cfg.emby_api_key = "SECRET-EMBY-KEY"
        status = LiveStatus()
        srv, _ = self.start_web(cfg, status)
        status.begin_run(["xunlei", "assrt"])
        status.set_total(5)
        status.progress(2, RunStats(scanned_items=5, downloaded=1, no_result=1), "/media/x.mkv")

        code, hdrs, body = http_get(srv.url + "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        html = body.decode("utf-8")
        self.assertIn("Emby 字幕补全", html)
        self.assertIn("媒体库", html)
        self.assertIn("手动搜索并下载", html)
        self.assertNotIn("SECRET-TOKEN-XYZ", html)

        code, _, data = get_json(srv.url + "/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        code, _, raw = http_get(srv.url + "/api/status")
        self.assertEqual(code, 200)
        text = raw.decode("utf-8")
        self.assertNotIn("SECRET-TOKEN-XYZ", text)
        self.assertNotIn("SECRET-EMBY-KEY", text)
        data = json.loads(text)
        self.assertEqual(data["live"]["phase"], "syncing")
        self.assertEqual(data["live"]["processed"], 2)
        self.assertEqual(data["config"]["subtitle_langs"], ["zh-cn", "zh-tw"])
        self.assertEqual(data["config"]["providers_available"], ["xunlei", "assrt"])
        self.assertEqual(data["library"]["total"], 0)
        self.assertEqual(data["totals"], {"downloads": 0, "attempts": 0})
        self.assertTrue(data["config"]["web_auth"] is False)

        # 未知路由
        code, _, _ = get_json(srv.url + "/api/nope")
        self.assertEqual(code, 404)

    def test_trigger_endpoint(self):
        cfg = self._cfg()
        status = LiveStatus()
        srv, _ = self.start_web(cfg, status)
        # 空闲：可触发
        code, j = post_json(srv.url + "/api/trigger", {})
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"])
        self.assertTrue(status.trigger_event.is_set())
        status.trigger_event.clear()
        # 同步中：拒绝触发
        status.begin_run(["xunlei"])
        code, j = post_json(srv.url + "/api/trigger", {})
        self.assertEqual(code, 200)
        self.assertFalse(j["ok"])
        self.assertIn("正在同步中", j["message"])
        self.assertFalse(status.trigger_event.is_set())
        # 等待下一轮：可触发
        status.finish_run(RunStats())
        status.set_sleeping(time.time() + 500)
        code, j = post_json(srv.url + "/api/trigger", {})
        self.assertTrue(j["ok"])
        # 非法 JSON
        req = urllib.request.Request(srv.url + "/api/trigger", data=b"{bad", headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            _OPENER.open(req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_config_exposes_path_mapping_without_secrets(self):
        cfg = Config.from_env({
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_PROVIDERS": "xunlei",
            "EMBY_URL": "http://emby:8096",
            "EMBY_API_KEY": "secret-emby-key",
            "EMBY_PATH_MAPPING": f"/emby-strm={self.media}",
            "DB_PATH": str(self.tmp / "state2.db"),
            "WEB_ENABLED": "true",
        })
        srv, _ = self.start_web(cfg)
        code, _, raw = http_get(srv.url + "/api/status")
        self.assertEqual(code, 200)
        text = raw.decode("utf-8")
        self.assertNotIn("secret-emby-key", text)
        data = json.loads(text)
        self.assertEqual(data["config"]["emby_path_mapping"], [f"/emby-strm={self.media}"])
        self.assertEqual(data["config"]["media_paths"], [str(self.media)])

    def test_basic_auth(self):
        cfg = self._cfg(WEB_USERNAME="admin", WEB_PASSWORD="pw-123")
        srv, _ = self.start_web(cfg)
        code, hdrs, _ = get_json(srv.url + "/api/status")
        self.assertEqual(code, 401)
        self.assertIn("Basic", hdrs.get("www-authenticate", ""))
        code, _, _ = http_get(srv.url + "/")
        self.assertEqual(code, 401)
        bad = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode()}
        code, _, _ = get_json(srv.url + "/api/status", bad)
        self.assertEqual(code, 401)
        good = {"Authorization": "Basic " + base64.b64encode(b"admin:pw-123").decode()}
        code, _, data = get_json(srv.url + "/api/status", good)
        self.assertEqual(code, 200)
        self.assertTrue(data["config"]["web_auth"])
        # POST 同样受保护
        code, _ = post_json(srv.url + "/api/trigger", {})
        self.assertEqual(code, 401)


class TestLibraryData(WebCase):
    def setUp(self):
        super().setUp()
        self.cfg = Config.from_env({
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_PROVIDERS": "xunlei",
            "DB_PATH": str(self.tmp / "state.db"),
            "WEB_ENABLED": "true",
        })
        # 真实文件 + 外挂字幕（用于 /api/item 的 subtitle_files）
        self.pa = self.media / "movies/A (2020)/A (2020).mkv"
        self.pb = self.media / "movies/B (2021)/B (2021).mkv"
        self.pe1 = self.media / "tv/Show/Season 1/Show.S01E01.mkv"
        self.pe2 = self.media / "tv/Show/Season 1/Show.S01E02.mkv"
        for p in (self.pa, self.pb, self.pe1, self.pe2):
            write_file(p)
        write_file(self.pb.with_name("B (2021).zh-CN.srt"), b"sub")
        write_file(self.pe2.with_name("Show.S01E02.zh-CN.srt"), b"sub")
        write_file(self.pe2.with_name("Show.S01E02.en.srt"), b"sub")
        # 本地海报图：电影 A 同目录 poster.jpg；剧集 Show 在剧集目录放 cover.png
        write_file(self.pa.with_name("poster.jpg"), b"\xff\xd8\xffJPEG-POSTER-A")
        write_file(self.media / "tv/Show/cover.png", b"\x89PNG-COVER-SHOW")
        self.now = 1_700_000_000.0
        st = State(self.cfg.db_path).init()
        rows = [
            {"path": str(self.pa), "kind": "movie", "title": "Alpha A", "year": 2020, "existing_langs": "", "missing_langs": "zh-cn,zh-tw", "unlabeled": False},
            {"path": str(self.pb), "kind": "movie", "title": "Beta B", "year": 2021, "existing_langs": "zh-cn", "missing_langs": "zh-tw", "unlabeled": False},
            {"path": str(self.pe1), "kind": "episode", "title": "Show", "season": 1, "episode": 1, "existing_langs": "", "missing_langs": "zh-cn,zh-tw", "unlabeled": False},
            {"path": str(self.pe2), "kind": "episode", "title": "Show", "season": 1, "episode": 2, "existing_langs": "zh-cn,en", "missing_langs": "", "unlabeled": False},
        ]
        st.replace_media_snapshot(rows, 111, self.now)
        st.record_no_result(str(self.pa), "zh-cn", self.now + 10, provider="xunlei")
        st.record_failed(str(self.pa), "zh-tw", self.now + 30, provider="assrt", error="quota boom")
        st.record_no_result(str(self.pe1), "zh-cn", self.now + 5, provider="xunlei")
        st.record_downloaded(str(self.pb), "zh-cn", self.now + 20, subtitle_path=str(self.pb.with_name("B (2021).zh-CN.srt")), provider="xunlei", source_id="B1", release="Beta.chs.srt", size=1234)
        st.record_downloaded(str(self.pe2), "zh-cn", self.now + 40, subtitle_path=str(self.pe2.with_name("Show.S01E02.zh-CN.srt")), provider="assrt", source_id="E2", release="Show.S01E02.zip", size=2222)
        st.record_run(self.now, self.now + 60, RunStats(scanned_items=4, missing_items=3, skipped_existing=1, downloaded=2, no_result=2, failed=1, duration_s=60, emby_items=0))
        st.close()
        self.status = LiveStatus()
        self.srv, _ = self.start_web(self.cfg, self.status)

    def test_status_overview(self):
        code, _, data = get_json(self.srv.url + "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(data["totals"]["downloads"], 2)
        self.assertEqual(data["by_status"], {"downloaded": 2, "no_result": 2, "failed": 1})
        self.assertEqual({p["provider"]: p["count"] for p in data["by_provider"]}, {"xunlei": 1, "assrt": 1})
        lib = data["library"]
        # B 已有简体字幕（中文简繁互为替代），因此只有 A 和 Show E01 缺字幕
        self.assertEqual((lib["total"], lib["missing"], lib["have"], lib["movies"], lib["episodes"]), (4, 2, 2, 2, 2))
        self.assertEqual(lib["missing_by_lang"], {"zh-cn": 2, "zh-tw": 2})
        self.assertEqual(len(data["runs"]), 1)
        self.assertEqual(data["runs"][0]["downloaded"], 2)
        self.assertEqual(data["runs"][0]["scanned_items"], 4)
        self.assertEqual(data["runs"][0]["emby_items"], 0)
        self.assertEqual(data["config"]["emby_path_mapping"], [])

    def test_library_card_skip_toggle(self):
        base = self.srv.url + "/api/library"
        code, _, data = get_json(base + "?status=all&kind=episode")
        self.assertEqual(code, 200)
        show = next(it for it in data["items"] if it["title"] == "Show")
        self.assertFalse(show["skipped"])
        card_id = show["card_id"]

        code, resp = post_json(self.srv.url + "/api/library/skip", {"card_id": card_id, "skip": True})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["skipped"])
        self.assertEqual(resp["rule"], str(self.media / "tv/Show"))
        code, _, data = get_json(base + "?status=all&kind=episode")
        show = next(it for it in data["items"] if it["card_id"] == card_id)
        self.assertTrue(show["skipped"])
        self.assertTrue(show["episodes"][0]["skipped"])
        code, _, settings = get_json(self.srv.url + "/api/settings")
        self.assertIn(str(self.media / "tv/Show"), settings["settings"]["subtitle_skip_whitelist"])
        code, _, detail = get_json(self.srv.url + "/api/item?path=" + urllib.request.quote(str(self.pe1)))
        self.assertEqual(code, 200)
        self.assertTrue(detail["item"]["skipped"])

        code, resp = post_json(self.srv.url + "/api/library/skip", {"card_id": card_id, "skip": False})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertFalse(resp["skipped"])
        code, _, data = get_json(base + "?status=all&kind=episode")
        show = next(it for it in data["items"] if it["card_id"] == card_id)
        self.assertFalse(show["skipped"])

        # 电影卡片：写入完整文件路径规则
        code, resp = post_json(self.srv.url + "/api/library/skip", {"card_id": str(self.pa), "skip": True})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["rule"], str(self.pa))

    def test_skipped_not_counted_in_missing_summary_and_filter(self):
        base = self.srv.url + "/api/library"
        code, _, data = get_json(base + "?status=all&kind=episode")
        show = next(it for it in data["items"] if it["title"] == "Show")
        card_id = show["card_id"]

        code, _, status = get_json(self.srv.url + "/api/status")
        self.assertEqual((status["library"]["missing"], status["library"]["skipped"]), (2, 0))

        # 跳过整部剧：缺失字幕统计/按语言统计/仅缺失列表都不再包含该剧
        code, resp = post_json(self.srv.url + "/api/library/skip", {"card_id": card_id, "skip": True})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        code, _, status = get_json(self.srv.url + "/api/status")
        lib = status["library"]
        self.assertEqual((lib["missing"], lib["have"], lib["skipped"]), (1, 2, 1))
        self.assertEqual(lib["missing_by_lang"], {"zh-cn": 1, "zh-tw": 1})
        code, _, data = get_json(base + "?status=missing")
        self.assertEqual(data["total"], 1)
        self.assertEqual([it["title"] for it in data["items"]], ["Alpha A"])
        self.assertEqual(data["summary"]["missing"], 1)
        self.assertEqual(data["summary"]["skipped"], 1)

        # 恢复搜索后重新计入缺失
        code, _ = post_json(self.srv.url + "/api/library/skip", {"card_id": card_id, "skip": False})
        self.assertEqual(code, 200)
        code, _, status = get_json(self.srv.url + "/api/status")
        self.assertEqual((status["library"]["missing"], status["library"]["skipped"]), (2, 0))

        # 国内影视自动跳过同样不计入缺失统计（依赖扫描快照的 domestic 标记 + 设置开关）
        con = sqlite3.connect(self.cfg.db_path)
        con.execute("UPDATE media SET domestic=1 WHERE path=?", (str(self.pa),))
        con.commit()
        con.close()
        code, resp = post_json(self.srv.url + "/api/settings", {"auto_skip_domestic": True})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        code, _, status = get_json(self.srv.url + "/api/status")
        self.assertEqual((status["library"]["missing"], status["library"]["skipped"]), (1, 1))
        code, _, data = get_json(base + "?status=missing")
        self.assertEqual([it["title"] for it in data["items"]], ["Show"])

    def test_poster_endpoint(self):
        # 电影同目录 poster.jpg
        code, hdrs, body = http_get(self.srv.url + "/api/poster?path=" + urllib.request.quote(str(self.pa)))
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "image/jpeg")
        self.assertEqual(body, b"\xff\xd8\xffJPEG-POSTER-A")
        self.assertIn("max-age=3600", hdrs.get("cache-control", ""))
        # 剧集：向上找到剧集目录的 cover.png
        code, hdrs, body = http_get(self.srv.url + "/api/poster?path=" + urllib.request.quote(str(self.pe1)))
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(body, b"\x89PNG-COVER-SHOW")
        code, _, body = http_get(self.srv.url + "/api/poster?path=" + urllib.request.quote(str(self.pe2)))
        self.assertEqual(code, 200)
        self.assertEqual(body, b"\x89PNG-COVER-SHOW")
        # 没有海报的条目 → 404（前端显示占位卡片）
        code, _, _ = http_get(self.srv.url + "/api/poster?path=" + urllib.request.quote(str(self.pb)))
        self.assertEqual(code, 404)
        # 不在媒体库快照里的路径 / 任意文件 → 404
        code, _, _ = http_get(self.srv.url + "/api/poster?path=" + urllib.request.quote("/etc/passwd"))
        self.assertEqual(code, 404)
        code, _, _ = http_get(self.srv.url + "/api/poster")
        self.assertEqual(code, 404)

    def test_library_filters_and_pagination(self):
        base = self.srv.url + "/api/library"
        code, _, data = get_json(base)
        self.assertEqual(code, 200)
        # 卡片：Alpha A(缺简繁)、Show(剧集按剧聚合，E01 缺简繁 / E02 已有字幕)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["media_total"], 3)
        self.assertEqual([it["title"] for it in data["items"]], ["Alpha A", "Show"])
        a = data["items"][0]
        self.assertEqual(a["kind"], "movie")
        self.assertEqual(a["card_id"], a["path"])
        self.assertEqual(a["missing"], ["zh-cn", "zh-tw"])
        self.assertEqual(a["existing"], [])
        self.assertEqual(a["attempt_state"], "failed")
        show = data["items"][1]
        self.assertEqual((show["kind"], show["is_series"]), ("series", True))
        self.assertEqual(show["path"], str(self.pe1))  # 首集路径用于海报/跳转
        self.assertIsNone(show["season"])
        self.assertIsNone(show["episode"])
        self.assertEqual(show["episode_total"], 2)
        self.assertEqual((show["missing_episodes"], show["have_episodes"]), (1, 1))
        self.assertEqual(show["seasons"], [1])
        self.assertEqual(show["missing"], ["zh-cn", "zh-tw"])
        self.assertEqual(show["existing"], ["en", "zh-cn"])
        self.assertEqual(show["missing_by_lang"], {"zh-cn": 1, "zh-tw": 1})
        self.assertEqual(show["existing_by_lang"], {"zh-cn": 1, "en": 1})
        # 卡片包含该剧全部集数（缺失的 E01 + 已有字幕的 E02），逐集详情可单独操作
        eps = show["episodes"]
        self.assertEqual([(e["season"], e["episode"], e["path"]) for e in eps],
                         [(1, 1, str(self.pe1)), (1, 2, str(self.pe2))])
        self.assertEqual((eps[0]["missing"], eps[0]["existing"], eps[0]["attempt_state"]),
                         (["zh-cn", "zh-tw"], [], "pending"))
        self.assertEqual((eps[1]["missing"], eps[1]["existing"], eps[1]["attempt_state"]),
                         ([], ["en", "zh-cn"], "ok"))
        # 只尝试过 zh-cn（no_result），zh-tw 还没尝试过 → 仍算待处理
        self.assertEqual(show["attempt_state"], "pending")

        # 分页按卡片计数：2 张卡片一页；缺失卡片在前（Alpha A、Show），已有字幕的 Beta B 在后
        code, _, data = get_json(base + "?status=all&limit=2&offset=0")
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["media_total"], 4)
        self.assertEqual([it["title"] for it in data["items"]], ["Alpha A", "Show"])
        code, _, data = get_json(base + "?status=all&limit=2&offset=2")
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual((data["items"][0]["title"], data["items"][0]["kind"]), ("Beta B", "movie"))
        self.assertEqual((data["items"][0]["missing"], data["items"][0]["existing"]), ([], ["zh-cn"]))

        # Beta B 已有简体字幕 → 简体/繁体两个中文目标都满足，归入“已有字幕”
        code, _, data = get_json(base + "?status=have")
        self.assertEqual(data["total"], 1)
        self.assertEqual([it["title"] for it in data["items"]], ["Beta B"])
        self.assertEqual(data["items"][0]["attempt_state"], "ok")

        code, _, data = get_json(base + "?status=all&kind=movie")
        self.assertEqual({it["title"] for it in data["items"]}, {"Alpha A", "Beta B"})
        self.assertEqual(data["total"], 2)
        code, _, data = get_json(base + "?status=all&kind=episode")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["media_total"], 2)
        self.assertEqual(data["items"][0]["kind"], "series")

        # 语言筛选：只要该剧有一集缺这个语言，整张卡片（含全部集数）就命中
        code, _, data = get_json(base + "?lang=zh-cn")
        self.assertEqual({it["title"] for it in data["items"]}, {"Alpha A", "Show"})
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["media_total"], 3)
        self.assertEqual(len(next(it for it in data["items"] if it["title"] == "Show")["episodes"]), 2)
        code, _, data = get_json(base + "?lang=zh-tw")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["media_total"], 3)
        code, _, data = get_json(base + "?status=all&q=beta")
        self.assertEqual([it["title"] for it in data["items"]], ["Beta B"])
        code, _, data = get_json(base + "?status=missing&limit=9999")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 2)

    def test_series_grouping_multiseason_and_filters(self):
        base = self.srv.url + "/api/library"
        con = sqlite3.connect(self.cfg.db_path)
        rows = []
        ts = self.now

        def ep(series, year, path, season, episode, existing, missing):
            rows.append((path, "episode", series, None, year, season, episode, existing, missing, 0, 111, ts))

        # Drama（两季 4 集）：S01E01 缺繁体；S01E02 简繁都缺；S02 两集齐全
        for s, e, ex, mi in [
            (1, 1, "zh-cn", "zh-tw"),
            (1, 2, "", "zh-cn,zh-tw"),
            (2, 1, "zh-cn,zh-tw", ""),
            (2, 2, "zh-cn,zh-tw", ""),
        ]:
            ep("Drama", 2022, f"/tv/Drama/Season {s}/Drama.S0{s}E0{e}.mkv", s, e, ex, mi)
        # Done（2 集齐全）
        ep("Done", 2023, "/tv/Done/Season 1/Done.S01E01.mkv", 1, 1, "zh-cn,zh-tw", "")
        ep("Done", 2023, "/tv/Done/Season 1/Done.S01E02.mkv", 1, 2, "zh-cn,zh-tw", "")
        # Show 同名不同年份（夹具 Show 无年份 + 这里 2022 年）应合并为同一张剧集卡片，年份取最早非空年份
        ep("Show", 2022, "/tv/Show (2022)/Season 1/Show.S01E01.mkv", 1, 1, "zh-cn", "zh-tw")
        # 完整电影
        rows.append(("/movies/Complete (2024).mkv", "movie", "Complete", None, 2024, None, None, "zh-cn,zh-tw", "", 0, 111, ts))
        con.executemany(
            "INSERT INTO media(path, kind, title, original_title, year, season, episode, existing_langs, missing_langs, unlabeled, scan_id, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.commit()
        con.close()

        # --- 全部剧集卡片（按剧名聚合整部剧，不按年份拆卡；缺失优先、再按标题排序） ---
        code, _, data = get_json(base + "?status=all&kind=episode&limit=50")
        self.assertEqual(data["total"], 3)  # Drama / Show（合并夹具 2 集 + 2022 年 1 集）/ Done
        self.assertEqual(data["media_total"], 4 + 3 + 2)
        cards = {it["card_id"]: it for it in data["items"]}
        self.assertEqual([it["card_id"] for it in data["items"]],
                         ["series:drama", "series:show", "series:done"])
        drama = cards["series:drama"]
        self.assertEqual(drama["kind"], "series")
        self.assertEqual(drama["title"], "Drama")
        self.assertEqual(drama["year"], 2022)
        self.assertEqual(drama["episode_total"], 4)
        self.assertEqual((drama["missing_episodes"], drama["have_episodes"]), (2, 2))
        self.assertEqual(drama["seasons"], [1, 2])
        self.assertEqual([(e["season"], e["episode"]) for e in drama["episodes"]], [(1, 1), (1, 2), (2, 1), (2, 2)])
        self.assertEqual(drama["missing_by_lang"], {"zh-tw": 2, "zh-cn": 1})
        self.assertEqual(drama["existing_by_lang"], {"zh-cn": 3, "zh-tw": 2})
        self.assertEqual(drama["missing"], ["zh-tw", "zh-cn"])
        self.assertEqual(drama["existing"], ["zh-cn", "zh-tw"])
        # S01E01 只查过 zh-tw 无结果；S01E02 还没尝试 → 整剧仍为“待搜”
        self.assertEqual(drama["attempt_state"], "pending")
        done = cards["series:done"]
        self.assertEqual((done["episode_total"], done["missing_episodes"], done["attempt_state"]), (2, 0, "ok"))
        self.assertEqual((done["missing"], done["existing"]), ([], ["zh-cn", "zh-tw"]))
        self.assertEqual(done["existing_by_lang"], {"zh-cn": 2, "zh-tw": 2})
        show = cards["series:show"]
        self.assertEqual((show["title"], show["year"]), ("Show", 2022))
        self.assertEqual((show["episode_total"], show["missing_episodes"], show["have_episodes"]), (3, 2, 1))
        self.assertEqual(show["seasons"], [1])
        self.assertEqual(show["missing_by_lang"], {"zh-cn": 1, "zh-tw": 2})
        self.assertEqual(show["existing_by_lang"], {"zh-cn": 2, "en": 1})
        self.assertEqual(show["missing"], ["zh-cn", "zh-tw"])
        self.assertEqual(set(show["existing"]), {"zh-cn", "en"})
        self.assertEqual(show["attempt_state"], "pending")
        self.assertEqual(sorted(e["path"] for e in show["episodes"]),
                         sorted([str(self.pe1), str(self.pe2), "/tv/Show (2022)/Season 1/Show.S01E01.mkv"]))
        # 剧名大小写/首尾空格差异也合并到同一张卡片
        con = sqlite3.connect(self.cfg.db_path)
        con.execute(
            "INSERT INTO media(path, kind, title, original_title, year, season, episode, existing_langs, missing_langs, unlabeled, scan_id, updated_at) "
            "VALUES ('/tv/Drama/Season 1/Drama.S01E03.mkv', 'episode', ' drama ', NULL, 2022, 1, 3, '', 'zh-cn,zh-tw', 0, 111, ?)",
            (ts,),
        )
        con.commit()
        con.close()
        code, _, data = get_json(base + "?status=all&kind=episode&q=drama")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["card_id"], "series:drama")
        self.assertEqual(data["items"][0]["episode_total"], 5)

        # --- 已有字幕筛选：整部剧全部集齐全的 Done 才算；部分缺失的 Drama/Show 不算；Beta B 已有简体也算已有 ---
        code, _, data = get_json(base + "?status=have")
        self.assertEqual({it["card_id"] for it in data["items"]},
                         {"series:done", "/movies/Complete (2024).mkv", str(self.pb)})
        self.assertEqual(data["total"], 3)
        done_card = next(it for it in data["items"] if it.get("is_series"))
        self.assertEqual(len(done_card["episodes"]), 2)
        code, _, data = get_json(base + "?status=have&kind=movie")
        self.assertEqual([it["title"] for it in data["items"]], ["Beta B", "Complete"])

        # --- 语言筛选：只要有一集缺该语言，整张剧集卡片命中并包含全部集数/统计 ---
        code, _, data = get_json(base + "?status=all&kind=episode&lang=zh-cn")
        self.assertEqual({it["card_id"] for it in data["items"]},
                         {"series:drama", "series:show"})
        drama_lang = next(it for it in data["items"] if it["card_id"] == "series:drama")
        self.assertEqual(len(drama_lang["episodes"]), 5)  # 包含齐全的集数

        # --- 剧集尝试状态聚合：pending → no_result → failed ---
        def series_state():
            _, _, d = get_json(base + "?status=all&kind=episode&q=Drama&limit=10")
            return d["items"][0]["attempt_state"]

        s1e1 = "/tv/Drama/Season 1/Drama.S01E01.mkv"
        s1e2 = "/tv/Drama/Season 1/Drama.S01E02.mkv"
        s1e3 = "/tv/Drama/Season 1/Drama.S01E03.mkv"
        st = State(self.cfg.db_path).init()
        self.assertEqual(series_state(), "pending")
        st.record_no_result(s1e2, "zh-cn", ts + 1, provider="xunlei")
        st.record_no_result(s1e2, "zh-tw", ts + 2, provider="xunlei")
        st.record_no_result(s1e3, "zh-cn", ts + 2.2, provider="xunlei")
        st.record_no_result(s1e3, "zh-tw", ts + 2.4, provider="xunlei")
        st.record_no_result(s1e1, "zh-tw", ts + 3, provider="xunlei")
        self.assertEqual(series_state(), "no_result")
        st.record_failed(s1e2, "zh-tw", ts + 4, provider="assrt", error="boom")
        self.assertEqual(series_state(), "failed")
        # 单集状态仍分别保存在卡片 episodes 里（失败优先于无结果/待搜）
        _, _, d = get_json(base + "?status=all&kind=episode&q=Drama&limit=10")
        eps = {e["path"]: e for e in d["items"][0]["episodes"]}
        self.assertEqual(eps[s1e2]["attempt_state"], "failed")
        self.assertEqual(eps["/tv/Drama/Season 2/Drama.S02E01.mkv"]["attempt_state"], "ok")
        self.assertEqual(d["items"][0]["last_attempt_at"], ts + 4)
        st.close()

        # 分页按卡片数切分：order = Drama, Show, Done
        code, _, data = get_json(base + "?status=all&kind=episode&limit=2&offset=2")
        self.assertEqual(data["total"], 3)
        self.assertEqual([it["card_id"] for it in data["items"]], ["series:done"])
        code, _, data = get_json(base + "?status=all&kind=episode&limit=2&offset=1")
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual([it["card_id"] for it in data["items"]], ["series:show", "series:done"])

    def test_item_detail(self):
        code, _, data = get_json(self.srv.url + "/api/item?path=" + urllib.request.quote(str(self.pa)))
        self.assertEqual(code, 200)
        it = data["item"]
        self.assertEqual((it["title"], it["path"], it["attempt_state"]), ("Alpha A", str(self.pa), "failed"))
        self.assertEqual(len(data["attempts"]), 2)
        self.assertEqual({a["language"] for a in data["attempts"]}, {"zh-cn", "zh-tw"})
        self.assertEqual(data["downloads"], [])
        self.assertEqual(data["subtitle_files"], [])

        code, _, data = get_json(self.srv.url + "/api/item?path=" + urllib.request.quote(str(self.pe2)))
        self.assertEqual(code, 200)
        self.assertEqual([f["name"] for f in data["subtitle_files"]], ["Show.S01E02.en.srt", "Show.S01E02.zh-CN.srt"])
        self.assertEqual(len(data["downloads"]), 1)
        self.assertEqual(data["downloads"][0]["provider"], "assrt")

        code, _, data = get_json(self.srv.url + "/api/item?path=/no/such/file.mkv")
        self.assertEqual(code, 404)

    def test_downloads_and_attempts_endpoints(self):
        code, _, data = get_json(self.srv.url + "/api/downloads")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 2)
        self.assertEqual([d["language"] for d in data["items"]], ["zh-cn", "zh-cn"])  # id 倒序：E02 先于 B
        self.assertEqual(data["items"][0]["provider"], "assrt")
        self.assertEqual(data["items"][1]["provider"], "xunlei")

        code, _, data = get_json(self.srv.url + "/api/downloads?provider=xunlei")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["source_id"], "B1")
        code, _, data = get_json(self.srv.url + "/api/downloads?q=Beta")
        self.assertEqual(data["total"], 1)
        code, _, data = get_json(self.srv.url + "/api/downloads?limit=1&offset=1")
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["provider"], "xunlei")
        code, _, data = get_json(self.srv.url + "/api/downloads?language=en")
        self.assertEqual(data["total"], 0)

        code, _, data = get_json(self.srv.url + "/api/attempts")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 3)  # 默认不含 downloaded
        self.assertEqual({it["language"] for it in data["items"]}, {"zh-cn", "zh-tw"})
        code, _, data = get_json(self.srv.url + "/api/attempts?status=failed")
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["media_path"], str(self.pa))
        code, _, data = get_json(self.srv.url + "/api/attempts?q=" + urllib.request.quote("quota boom"))
        self.assertEqual(data["total"], 1)
        code, _, data = get_json(self.srv.url + "/api/attempts?language=zh-cn")
        self.assertEqual(data["total"], 2)
        code, _, data = get_json(self.srv.url + "/api/attempts?status=all")
        self.assertEqual(data["total"], 5)
        code, _, data = get_json(self.srv.url + "/api/attempts?status=downloaded")
        self.assertEqual(data["total"], 2)
        code, _, data = get_json(self.srv.url + "/api/attempts?limit=1&offset=0")
        self.assertEqual(len(data["items"]), 1)


class TestManualOps(WebCase):
    def setUp(self):
        super().setUp()
        self.media_file = self.media / "movies/测试电影 (2020)/测试电影 (2020).strm"
        write_file(self.media_file, "http://example.invalid/test.mkv")
        self.xl_base: dict = {}

        def xunlei_handler(req):
            b = self.xl_base["url"]
            if req["path"] == "/oracle/subtitle":
                name = req["params"].get("name", "")
                if "手动关键词" in name:
                    return 200, {}, {"code": 0, "data": [
                        xunlei_row(name="手动关键词.chs.srt", simple_name="简体[SRT]手动关键词(2020)", url=b + "/xl/kw.srt", languages=["简体"], duration=0, cid="KW1"),
                    ]}
                if "活死人之夜" in name:
                    return 200, {}, {"code": 0, "data": [
                        xunlei_row(name="Night.of.the.Living.Dead.1968.chs.srt", simple_name="简体[SRT]活死人之夜(1968)", url=b + "/xl/notld.srt", languages=["简体"], duration=0, cid="NOTLD1"),
                    ]}
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="测试电影.chs.srt", simple_name="简体[SRT]测试电影(2020)", url=b + "/xl/ok.srt", languages=["简体"], duration=0, cid="XL1"),
                    xunlei_row(name="测试电影.cht.srt", simple_name="繁体[SRT]测试电影(2020)", url=b + "/xl/tw.srt", languages=["繁体"], duration=0, cid="XL2"),
                    xunlei_row(name="测试电影.eng.srt", simple_name="英语[SRT]测试电影(2020)", url=b + "/xl/eng.srt", languages=["英语"], duration=0, cid="EN1"),
                ]}
            if req["path"] == "/xl/ok.srt":
                return 200, {}, make_srt(["迅雷简体字幕"], encoding="gbk")
            if req["path"] == "/xl/tw.srt":
                return 200, {}, make_srt(["迅雷繁體字幕"], encoding="gbk")
            if req["path"] == "/xl/eng.srt":
                return 200, {}, make_srt(["迅雷英语字幕"], encoding="gbk")
            if req["path"] == "/xl/kw.srt":
                return 200, {}, make_srt(["关键词字幕"])
            if req["path"] == "/xl/notld.srt":
                return 200, {}, make_srt(["活死人之夜字幕"], encoding="gbk")
            return 404, {}, "not found"

        self.xl = self.add_server(xunlei_handler)
        self.xl_base["url"] = self.xl.url

        self.ar = self.add_server(lambda req: (200, {}, {"status": 0, "sub": {"subs": []}}) if req["path"] == "/v1/sub/search" else (404, {}, "nf"))

        self.emby_state = {"refresh": 0}

        def emby_handler(req):
            if req["path"] == "/emby/Library/VirtualFolders":
                return 200, {}, [{"Name": "Movies", "ItemId": "lib-movies", "CollectionType": "movies", "Locations": ["/strm"]}]
            if req["path"] == "/emby/Items":
                # 模拟 LiMe：不返回本地 Path
                return 200, {}, {"Items": [{
                    "Id": "x", "Type": "Movie", "Name": "测试电影", "ProductionYear": 2020, "Path": None,
                    "MediaSources": [{"Path": "http://127.0.0.1:8096/Videos/x/stream", "MediaStreams": []}],
                }], "TotalRecordCount": 1}
            if req["path"] == "/emby/Library/Refresh" and req["method"] == "POST":
                self.emby_state["refresh"] += 1
                return 204, {}, b""
            return 404, {}, "nf"

        self.emby = self.add_server(emby_handler)
        self.cfg = Config.from_env({
            "MEDIA_PATHS": str(self.media),
            # 用 zh-cn + en：中文简繁互为替代后，仍保留一个真正缺失的英文用来自动重试/手动流程
            "SUBTITLE_LANGS": "zh-cn,en",
            "SUBTITLE_PROVIDERS": "xunlei,assrt",
            "XUNLEI_API_URL": self.xl.url + "/oracle/subtitle",
            "ASSRT_TOKEN": "tok-manual",
            "ASSRT_API_BASE": self.ar.url + "/v1",
            "ASSRT_REQUESTS_PER_MINUTE": "6000",
            "EMBY_URL": self.emby.url,
            "EMBY_API_KEY": "k",
            "EMBY_LIBRARIES": "Movies",
            "EMBY_REFRESH": "true",
            "DB_PATH": str(self.tmp / "state.db"),
            "WEB_ENABLED": "true",
        })
        self.media_str = str(self.media_file)

    def test_keyword_search_relaxes_item_constraints(self):
        ep = self.media / "tv/Show/Season 1/Show.S01E01.mkv"
        write_file(ep)
        run_sync(self.cfg, LOG)
        srv, _ = self.start_web(self.cfg)

        # 不填关键词：按剧集 S01E01 搜索，Xunlei 只返回无关结果（被标题/集数校验过滤）→ 无候选
        code, j = post_json(srv.url + "/api/item/search", {"path": str(ep), "language": "zh-cn"})
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["candidates"], [])

        # 填关键词：把关键词当独立影片标题搜索，不再被当前条目的剧集/季/集限制挡住
        code, j = post_json(srv.url + "/api/item/search", {"path": str(ep), "language": "zh-cn", "keyword": "活死人之夜"})
        self.assertTrue(j["ok"], j)
        self.assertEqual([c["candidate_id"] for c in j["candidates"]], ["NOTLD1"])
        self.assertEqual(j["keyword"], "活死人之夜")
        self.assertIn("活死人之夜", j["candidates"][0]["title"])

        # 下载该候选（带 keyword）：按关键词重新找到候选并保存为当前剧集媒体的字幕文件
        code, j = post_json(srv.url + "/api/item/download", {
            "path": str(ep), "language": "zh-cn", "provider": "xunlei", "candidate_id": "NOTLD1", "keyword": "活死人之夜",
        })
        self.assertTrue(j["ok"], j)
        out = ep.with_name("Show.S01E01.zh-CN.srt")
        self.assertTrue(out.is_file())
        self.assertIn("活死人之夜字幕", out.read_text(encoding="utf-8"))

        # 不带 keyword 下载同一 candidate_id 应按正常剧集搜索，找不到 → 提示失效
        code, j = post_json(srv.url + "/api/item/download", {
            "path": str(ep), "language": "zh-cn", "provider": "xunlei", "candidate_id": "NOTLD1",
        })
        self.assertFalse(j["ok"])
        self.assertIn("失效", j["message"])

        # 媒体快照已更新：已有 zh-cn，仍缺 en（剧集卡片聚合全部集数）
        code, _, data = get_json(srv.url + "/api/library?status=all&q=" + urllib.request.quote("Show"))
        card = next(it for it in data["items"] if it["is_series"] and it["title"] == "Show")
        self.assertEqual((card["missing_episodes"], card["episode_total"]), (1, 1))
        row = next(e for e in card["episodes"] if e["path"] == str(ep))
        self.assertEqual(row["existing"], ["zh-cn"])
        self.assertEqual(row["missing"], ["en"])

    def test_full_manual_flow(self):
        cfg = self.cfg
        # 1) 首轮自动同步：补到 zh-cn（每媒体上限 1），快照记录 en 缺失
        stats = run_sync(cfg, LOG)
        self.assertEqual(stats.downloaded, 1)
        self.assertEqual(stats.emby_items, 0)
        self.assertEqual(self.emby_state["refresh"], 1)
        zh_cn = self.media_file.with_name("测试电影 (2020).zh-CN.srt")
        zh_tw = self.media_file.with_name("测试电影 (2020).zh-TW.srt")
        en_srt = self.media_file.with_name("测试电影 (2020).en.srt")
        self.assertTrue(zh_cn.is_file())
        self.assertIn("迅雷简体字幕", zh_cn.read_text(encoding="utf-8"))
        self.assertFalse(zh_tw.exists())
        self.assertFalse(en_srt.exists())

        # 模拟之前 en 搜索无结果（处于 24h 重试等待期）
        st = State(cfg.db_path).init()
        row = st.get_media_row(str(self.media_file))
        self.assertEqual(row["missing_langs"], "en")
        self.assertEqual(row["existing_langs"], "zh-cn")
        st.record_no_result(str(self.media_file), "en", time.time(), provider="xunlei")
        st.close()

        srv, _ = self.start_web(cfg)

        # 2) 媒体库：1 条缺失 en，尝试状态为“未找到”
        code, _, data = get_json(srv.url + "/api/library?status=missing")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 1)
        it = data["items"][0]
        self.assertEqual(it["missing"], ["en"])
        self.assertEqual(it["existing"], ["zh-cn"])
        self.assertEqual(it["attempt_state"], "no_result")

        # 3) 单条重试：强制忽略重试等待期，补到 en
        code, j = post_json(srv.url + "/api/item/retry", {"path": self.media_str})
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["outcome"], "downloaded")
        self.assertIn("重试成功", j["message"])
        self.assertTrue(en_srt.is_file())
        self.assertIn("迅雷英语字幕", en_srt.read_text(encoding="utf-8"))
        self.assertFalse(zh_tw.exists())
        self.assertEqual(self.emby_state["refresh"], 2)

        code, _, data = get_json(srv.url + "/api/library?status=missing")
        self.assertEqual(data["total"], 0)
        code, _, data = get_json(srv.url + "/api/library?status=have&q=" + urllib.request.quote("测试电影"))
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["items"][0]["missing"], [])
        self.assertEqual(data["items"][0]["attempt_state"], "ok")

        # 再次重试：已有字幕，不重复下载/不刷新 Emby
        code, j = post_json(srv.url + "/api/item/retry", {"path": self.media_str})
        self.assertTrue(j["ok"])
        self.assertEqual(j["outcome"], "existing")
        self.assertIn("已有字幕", j["message"])
        self.assertEqual(self.emby_state["refresh"], 2)

        # 4) 手动搜索（按媒体信息）
        code, j = post_json(srv.url + "/api/item/search", {"path": self.media_str, "language": "zh-cn"})
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["errors"], [])
        self.assertEqual([c["candidate_id"] for c in j["candidates"]], ["XL1"])
        cand = j["candidates"][0]
        self.assertEqual((cand["provider"], cand["format"], cand["language"]), ("xunlei", "srt", "zh-cn"))
        self.assertIn("测试电影", cand["title"])
        self.assertIn("简体", cand["note"])

        # 手动搜索（自定义关键词，中文别名）
        code, j = post_json(srv.url + "/api/item/search", {"path": self.media_str, "language": "zh-cn", "keyword": "手动关键词"})
        self.assertTrue(j["ok"], j)
        self.assertEqual([c["candidate_id"] for c in j["candidates"]], ["KW1"])
        self.assertIn("手动关键词", j["candidates"][0]["title"])

        # 5) 手动下载候选（覆盖已有 zh-CN 字幕）
        code, j = post_json(srv.url + "/api/item/download", {"path": self.media_str, "language": "zh-cn", "provider": "xunlei", "candidate_id": "XL1"})
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"], j)
        self.assertIn("已覆盖同名文件", j["message"])
        self.assertEqual(j["ext"], "srt")
        self.assertEqual(self.emby_state["refresh"], 3)
        self.assertIn("迅雷简体字幕", zh_cn.read_text(encoding="utf-8"))

        # 候选失效
        code, j = post_json(srv.url + "/api/item/download", {"path": self.media_str, "language": "zh-cn", "provider": "xunlei", "candidate_id": "NOPE"})
        self.assertFalse(j["ok"])
        self.assertIn("失效", j["message"])
        # 未启用的来源
        code, j = post_json(srv.url + "/api/item/download", {"path": self.media_str, "language": "zh-cn", "provider": "unknown", "candidate_id": "X"})
        self.assertFalse(j["ok"])
        self.assertIn("未启用", j["message"])
        # 缺少参数
        code, j = post_json(srv.url + "/api/item/download", {"path": self.media_str})
        self.assertFalse(j["ok"])
        self.assertIn("缺少", j["message"])

        # 6) 手动上传录入：GBK 字幕 → UTF-8 保存并覆盖同名 zh-TW
        upload_raw = make_srt(["手动上传字幕"], encoding="gbk")
        code, j = post_json(srv.url + "/api/item/upload", {
            "path": self.media_str, "language": "zh-tw", "filename": "我的字幕.srt",
            "content_base64": base64.b64encode(upload_raw).decode("ascii"),
        })
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"], j)
        self.assertTrue(zh_tw.is_file())
        self.assertIn("手动上传字幕", zh_tw.read_text(encoding="utf-8"))
        self.assertEqual(self.emby_state["refresh"], 4)

        # 上传校验失败 / 非法扩展名 / 空路径
        code, j = post_json(srv.url + "/api/item/upload", {
            "path": self.media_str, "language": "zh-cn", "filename": "bad.srt",
            "content_base64": base64.b64encode(b"<html><body>403</body></html>").decode("ascii"),
        })
        self.assertFalse(j["ok"])
        self.assertIn("校验失败", j["message"])
        code, j = post_json(srv.url + "/api/item/upload", {
            "path": self.media_str, "language": "zh-cn", "filename": "bad.exe",
            "content_base64": base64.b64encode(make_srt(["x"])).decode("ascii"),
        })
        self.assertFalse(j["ok"])
        self.assertIn("仅支持", j["message"])
        code, j = post_json(srv.url + "/api/item/search", {"path": "/not/in/library.mkv", "language": "zh-cn"})
        self.assertFalse(j["ok"])
        self.assertIn("不存在", j["message"])

        # 7) 详情接口：记录、下载历史、实际字幕文件
        code, _, data = get_json(srv.url + "/api/item?path=" + urllib.request.quote(self.media_str))
        self.assertEqual(code, 200)
        it = data["item"]
        self.assertEqual((it["missing"], it["attempt_state"]), ([], "ok"))
        self.assertIn("zh-cn", it["existing"])
        self.assertIn("zh-tw", it["existing"])
        self.assertEqual([f["name"] for f in data["subtitle_files"]],
                         ["测试电影 (2020).en.srt", "测试电影 (2020).zh-CN.srt", "测试电影 (2020).zh-TW.srt"])
        providers = [d["provider"] for d in data["downloads"]]
        # 初始同步(xunlei) + 重试 en(xunlei) + 手动下载(xunlei) + 手动上传(manual)
        self.assertEqual(len(providers), 4)
        self.assertEqual(providers[0], "manual")
        self.assertEqual(providers.count("manual"), 1)
        status_map = {a["language"]: a["status"] for a in data["attempts"]}
        self.assertEqual(status_map, {"zh-cn": "downloaded", "zh-tw": "downloaded", "en": "downloaded"})

        code, _, data = get_json(srv.url + "/api/status")
        self.assertGreaterEqual(data["totals"]["downloads"], 4)
        self.assertEqual(data["library"]["total"], 1)
        self.assertEqual(data["library"]["missing"], 0)

        # 8) 手动搜索遇到上游错误时把错误返回给前端，不崩溃
        err_srv = self.add_server(lambda req: (500, {}, "upstream boom") if req["path"] == "/v1/sub/search" else (404, {}, "nf"))
        # 关闭原有 ar 服务器，改配置指向报错服务
        self.ar.stop()
        cfg2 = Config.from_env({
            "MEDIA_PATHS": str(self.media), "SUBTITLE_LANGUAGES": "zh-cn",
            "SUBTITLE_LANGS": "zh-cn", "SUBTITLE_PROVIDERS": "assrt",
            "ASSRT_TOKEN": "tok", "ASSRT_API_BASE": err_srv.url + "/v1",
            "ASSRT_REQUESTS_PER_MINUTE": "6000",
            "DB_PATH": cfg.db_path, "WEB_ENABLED": "true",
        })
        srv2, _ = self.start_web(cfg2)
        code, j = post_json(srv2.url + "/api/item/search", {"path": self.media_str, "language": "zh-cn"})
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"])
        self.assertEqual(j["candidates"], [])
        self.assertTrue(j["errors"])
        self.assertEqual(j["errors"][0]["provider"], "assrt")


class TestSettingsWeb(WebCase):
    def setUp(self):
        super().setUp()
        self.base_cfg = Config.from_env({
            "DB_PATH": str(self.tmp / "state.db"),
            "WEB_ENABLED": "true",
        })
        self.store = SettingsStore(self.base_cfg.db_path, self.base_cfg, LOG)
        self.status = LiveStatus()
        self.srv, _ = self.start_web(self.store, self.status)

    def test_initial_save_live_reload(self):
        code, _, data = get_json(self.srv.url + "/api/settings")
        self.assertEqual(code, 200)
        s = data["settings"]
        self.assertFalse(s["configured"])
        self.assertEqual(s["primary_provider"], "xunlei")
        self.assertEqual(s["backup_provider"], "")
        self.assertNotIn("assrt_token", s)
        self.assertNotIn("emby_api_key", s)
        self.assertEqual(data["bootstrap"]["web_port"], 8090)
        code, _, st = get_json(self.srv.url + "/api/status")
        self.assertFalse(st["config"]["configured"])

        payload = {
            "media_paths": ["/strm"], "subtitle_langs": "zh-cn,zh-tw,en",
            "primary_provider": "xunlei", "backup_provider": "assrt",
            "assrt_token": "super-secret-token", "assrt_api_base": "http://api.makedie.me",
            "assrt_requests_per_minute": 12,
            "watch_enabled": True, "watch_interval_seconds": 20,
            "web_username": "admin",
        }
        code, j = post_json(self.srv.url + "/api/settings", payload)
        self.assertEqual(code, 200)
        self.assertTrue(j["ok"], j)
        self.assertTrue(j["settings"]["configured"])
        self.assertEqual(j["settings"]["primary_provider"], "xunlei")
        self.assertEqual(j["settings"]["backup_provider"], "assrt")
        self.assertTrue(j["settings"]["assrt_token_set"])
        self.assertEqual(j["settings"]["subtitle_langs"], ["zh-cn", "zh-tw", "en"])
        self.assertNotIn("super-secret-token", json.dumps(j, ensure_ascii=False))
        self.assertTrue(self.status.trigger_event.is_set())  # 保存后触发立即同步
        self.status.trigger_event.clear()

        # 无需重启：/api/status 立即反映新配置
        code, _, raw = http_get(self.srv.url + "/api/status")
        text = raw.decode("utf-8")
        self.assertNotIn("super-secret-token", text)
        st = json.loads(text)
        self.assertTrue(st["config"]["configured"])
        self.assertEqual(st["config"]["media_paths"], ["/strm"])
        self.assertEqual(st["config"]["subtitle_langs"], ["zh-cn", "zh-tw", "en"])
        self.assertEqual(st["config"]["primary_provider"], "xunlei")
        self.assertEqual(st["config"]["backup_provider"], "assrt")
        self.assertEqual(st["config"]["providers_available"], ["xunlei", "assrt"])
        self.assertEqual(st["config"]["watch_interval_seconds"], 20)

        code, _, data = get_json(self.srv.url + "/api/settings")
        self.assertTrue(data["settings"]["assrt_token_set"])
        self.assertNotIn("super-secret-token", json.dumps(data, ensure_ascii=False))

        # 校验失败：不保存、不触发同步、原配置不变
        code, j = post_json(self.srv.url + "/api/settings", {"backup_provider": "assrt", "clear_assrt_token": True})
        self.assertFalse(j["ok"])
        self.assertIn("Token", j["message"])
        self.assertFalse(self.status.trigger_event.is_set())
        self.assertEqual(self.store.get().assrt_token, "super-secret-token")

        # 非法 JSON
        req = urllib.request.Request(self.srv.url + "/api/settings", data=b"{bad", headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            _OPENER.open(req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_test_targets_endpoint(self):
        def xl_handler(req):
            if req["path"] == "/oracle/subtitle":
                return 200, {}, {"code": 0, "data": [
                    xunlei_row(name="Inception.chs.srt", simple_name="简体[SRT]盗梦空间", url="http://x/1", languages=["简体"], duration=0, cid="C1"),
                ]}
            return 404, {}, "nf"

        xl = self.add_server(xl_handler)
        ar = self.add_server(lambda req: (200, {}, {"status": 0, "sub": {"subs": [{"id": 1, "native_name": "x"}]}}) if req["path"] == "/v1/sub/search" else (404, {}, "nf"))
        emby_srv = self.add_server(lambda req: (200, {}, [{"Name": "Movies", "ItemId": "lib-1", "CollectionType": "movies"}]) if req["path"] == "/emby/Library/VirtualFolders" else (404, {}, "nf"))

        # 尚未保存配置时测试：返回明确失败信息
        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "assrt"})
        self.assertFalse(j["ok"])
        self.assertIn("Token", j["message"])
        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "emby"})
        self.assertFalse(j["ok"])

        payload = {
            "media_paths": ["/strm"],
            "emby_url": emby_srv.url, "emby_api_key": "emby-key",
            "xunlei_api_url": xl.url + "/oracle/subtitle",
            "assrt_token": "tok", "assrt_api_base": ar.url + "/v1", "assrt_requests_per_minute": 60,
        }
        code, j = post_json(self.srv.url + "/api/settings", payload)
        self.assertTrue(j["ok"], j)

        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "xunlei"})
        self.assertTrue(j["ok"], j)
        self.assertIn("可用", j["message"])
        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "assrt"})
        self.assertTrue(j["ok"], j)
        self.assertIn("可用", j["message"])
        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "emby"})
        self.assertTrue(j["ok"], j)
        self.assertIn("Movies", j["message"])
        code, j = post_json(self.srv.url + "/api/settings/test", {"target": "unknown"})
        self.assertFalse(j["ok"])

    def test_password_set_via_settings_applies_immediately(self):
        payload = {
            "media_paths": ["/strm"], "primary_provider": "xunlei", "backup_provider": "",
            "web_username": "admin", "web_password": "new-pass-1",
        }
        code, j = post_json(self.srv.url + "/api/settings", payload)
        self.assertTrue(j["ok"], j)
        # 下一次请求必须带 Basic Auth
        code, _, _ = get_json(self.srv.url + "/api/settings")
        self.assertEqual(code, 401)
        bad = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode()}
        code, _, _ = get_json(self.srv.url + "/api/settings", bad)
        self.assertEqual(code, 401)
        good = {"Authorization": "Basic " + base64.b64encode(b"admin:new-pass-1").decode()}
        code, _, data = get_json(self.srv.url + "/api/settings", good)
        self.assertEqual(code, 200)
        self.assertTrue(data["settings"]["web_password_set"])
        # 清除密码（带已启用的凭据）
        code, j2 = post_json(self.srv.url + "/api/settings", {"clear_web_password": True}, headers=good)
        self.assertTrue(j2["ok"], j2)
        code, _, data = get_json(self.srv.url + "/api/settings")
        self.assertEqual(code, 200)
        self.assertFalse(data["settings"]["web_password_set"])


if __name__ == "__main__":
    unittest.main()
