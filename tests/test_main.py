"""命令行入口测试：--check、--once、RUN_ONCE、--dry-run、错误退出码。"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from app.main import main
from tests.helpers import FakeHttpServer, make_srt

CHECK_QUERY = "Inception.2010.1080p.BluRay.x264.mkv"


def fake_xunlei_handler(base: dict):
    def handler(req):
        if req["path"] == "/oracle/subtitle":
            q = req["params"].get("name", "movie")
            stem = q.rsplit(".", 1)[0] if "." in q else q
            return 200, {}, {"code": 0, "result": "ok", "data": [{
                "gcid": "C1", "cid": "C1", "url": base["url"] + "/files/movie.chs.srt",
                "ext": "srt", "name": stem + ".chs.srt", "simple_name": "简体[SRT]" + stem,
                "duration": 0, "languages": ["简体"], "source": 0, "score": 0, "mt": 5,
            }]}
        if req["path"] == "/files/movie.chs.srt":
            return 200, {}, make_srt(["测试中文字幕"], encoding="gbk")
        return 404, {}, "not found"
    return handler


class TestMain(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-main-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.media = self.tmp / "media"
        self.media.mkdir()
        self.base: dict = {}
        self.srv = FakeHttpServer(fake_xunlei_handler(self.base))
        self.base["url"] = self.srv.url
        self.addCleanup(self.srv.stop)

    def _env(self, **extra):
        env = {
            "MEDIA_PATHS": str(self.media),
            "SUBTITLE_LANGS": "zh-cn",
            "SUBTITLE_PROVIDERS": "xunlei",
            "XUNLEI_API_URL": self.srv.url + "/oracle/subtitle",
            "DB_PATH": str(self.tmp / "data" / "state.db"),
            "RUN_ONCE": "true",
            "WEB_ENABLED": "false",
        }
        env.update(extra)
        return env

    def test_check_then_once_then_idempotent(self):
        media_file = self.media / "movies/测试电影 (2020)/测试电影 (2020).strm"
        media_file.parent.mkdir(parents=True)
        media_file.write_text("http://example.invalid/x.mkv\n", encoding="utf-8")
        out_file = media_file.with_name("测试电影 (2020).zh-CN.srt")

        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), redirect_stdout(buf):
            self.assertEqual(main(["--check"]), 0)
        self.assertIn("自检全部通过", buf.getvalue())
        self.assertIn("迅雷字幕接口可用", buf.getvalue())
        self.assertFalse(out_file.exists())

        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), redirect_stdout(buf):
            self.assertEqual(main(["--once"]), 0)
        self.assertTrue(out_file.is_file())
        self.assertIn("测试中文字幕", out_file.read_text(encoding="utf-8"))
        self.assertIn("已下载字幕 [zh-cn]", buf.getvalue())
        self.assertTrue((self.tmp / "data" / "state.db").is_file())

        # 第二次运行（不带参数，RUN_ONCE=true）：已有字幕跳过，不再搜索/下载
        oracle_before = len([r for r in self.srv.requests if r["path"] == "/oracle/subtitle"])
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._env(), clear=True), redirect_stdout(buf):
            self.assertEqual(main([]), 0)
        oracle_after = len([r for r in self.srv.requests if r["path"] == "/oracle/subtitle"])
        self.assertEqual(oracle_after, oracle_before)
        self.assertIn("已有字幕跳过 1", buf.getvalue())

    def test_dry_run_cli(self):
        media_file = self.media / "movies/新电影 (2021)/新电影 (2021).mkv"
        media_file.parent.mkdir(parents=True)
        media_file.write_bytes(b"x")
        out_file = media_file.with_name("新电影 (2021).zh-CN.srt")
        buf = io.StringIO()
        with mock.patch.dict(os.environ, self._env(DRY_RUN="true"), clear=True), redirect_stdout(buf):
            self.assertEqual(main(["--once"]), 0)
        text = buf.getvalue()
        self.assertIn("DRY-RUN", text)
        self.assertIn("[DRY-RUN] 缺失 [zh-cn] 新电影 (2021)", text)
        self.assertFalse(out_file.exists())
        # 启动后会在数据库创建设置表（页面配置用），但 dry-run 不写任何任务/媒体/下载数据
        import sqlite3
        con = sqlite3.connect(self.tmp / "data" / "state.db")
        tables = sorted(r[0] for r in con.execute("select name from sqlite_master where type='table'"))
        con.close()
        self.assertEqual(tables, ["settings"])
        self.assertEqual([r for r in self.srv.requests if r["path"] == "/files/movie.chs.srt"], [])

    def test_invalid_config_exit_code(self):
        buf = io.StringIO()
        env = {"WEB_ENABLED": "false", "LOG_LEVEL": "NOT_A_LEVEL", "DB_PATH": str(self.tmp / "bad.db")}
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf):
            self.assertEqual(main(["--once"]), 2)
        self.assertIn("配置错误", buf.getvalue())

    def test_unconfigured_starts_waits_for_settings(self):
        # 全新数据库 + 无任何媒体配置：不再直接报错退出，而是启动 Web 控制台等待在「设置」页配置
        buf = io.StringIO()
        env = {"WEB_ENABLED": "false", "RUN_ONCE": "true", "DB_PATH": str(self.tmp / "fresh" / "state.db")}
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf):
            rc = main(["--once"])
        self.assertEqual(rc, 0)
        self.assertIn("没有找到可处理的媒体文件", buf.getvalue())

    def test_emby_failure_exit_code(self):
        media_file = self.media / "movies/测试电影 (2020)/测试电影 (2020).mkv"
        media_file.parent.mkdir(parents=True)
        media_file.write_bytes(b"x")
        emby_bad = FakeHttpServer(lambda req: (401, {}, {"error": "unauthorized"}))
        self.addCleanup(emby_bad.stop)
        env = self._env(EMBY_URL=emby_bad.url, EMBY_API_KEY="bad")
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf):
            self.assertEqual(main(["--once"]), 1)
        self.assertIn("Emby 认证失败（401）", buf.getvalue())
        self.assertFalse(media_file.with_name("测试电影 (2020).zh-CN.srt").exists())


if __name__ == "__main__":
    unittest.main()
