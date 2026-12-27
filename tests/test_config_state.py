"""配置解析、状态库、媒体扫描测试。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from app.config import Config, parse_path_mapping
from app.models import ConfigError
from app.scanner import apply_path_mapping, looks_like_sample, scan_media_dir
from app.state import State


def base_env(**over):
    env = {"MEDIA_PATHS": "/media", "SUBTITLE_PROVIDERS": "xunlei", "DB_PATH": "/tmp/emsub-test.db"}
    env.update(over)
    return env


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.subtitle_langs, ["zh-cn", "zh-tw"])
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])
        self.assertEqual(cfg.usable_provider_names(), ["xunlei"])
        self.assertEqual(cfg.max_subs_per_item, 1)
        self.assertEqual(cfg.retry_no_result_hours, 24.0)
        self.assertEqual(cfg.retry_failed_minutes, 30.0)
        self.assertAlmostEqual(cfg.duration_tolerance, 0.15)
        self.assertEqual(cfg.assrt_api_base, "https://api.assrt.net/v1")
        self.assertEqual(cfg.assrt_requests_per_minute, 18)
        self.assertEqual(cfg.scan_interval_minutes, 720)
        self.assertEqual(cfg.log_level, "INFO")
        self.assertTrue(cfg.emby_refresh)
        self.assertEqual(cfg.emby_refresh_batch, 100)
        self.assertTrue(cfg.skip_sample_files)
        self.assertTrue(cfg.web_enabled)
        self.assertEqual(cfg.web_host, "0.0.0.0")
        self.assertEqual(cfg.web_port, 8090)
        self.assertEqual(cfg.web_username, "admin")
        self.assertEqual(cfg.web_password, "")
        self.assertTrue(cfg.watch_enabled)
        self.assertEqual(cfg.watch_interval_seconds, 15)
        self.assertFalse(cfg.dry_run)
        self.assertFalse(cfg.ignore_unlabeled_subtitles)

    def test_validate_media_source(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"SUBTITLE_PROVIDERS": "xunlei"}).validate()
        self.assertIn("MEDIA_PATHS", str(ctx.exception))

        cfg = Config.from_env({"MEDIA_PATHS": "/media", "SUBTITLE_PROVIDERS": "xunlei"})
        cfg.validate()

        cfg = Config.from_env({"EMBY_URL": "http://emby:8096", "EMBY_API_KEY": "k", "SUBTITLE_PROVIDERS": "xunlei"})
        cfg.validate()

        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"EMBY_URL": "http://emby:8096", "SUBTITLE_PROVIDERS": "xunlei"}).validate()
        self.assertIn("EMBY_API_KEY", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"EMBY_API_KEY": "k", "SUBTITLE_PROVIDERS": "xunlei"}).validate()
        self.assertIn("EMBY_URL", str(ctx.exception))

        with self.assertRaises(ConfigError):
            Config.from_env({"EMBY_URL": "ftp://x", "EMBY_API_KEY": "k", "SUBTITLE_PROVIDERS": "xunlei"}).validate()

    def test_providers(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(base_env(SUBTITLE_PROVIDERS="xunlei,unknown")).validate()
        self.assertIn("未知字幕源", str(ctx.exception))

        with self.assertRaises(ConfigError) as ctx:
            Config.from_env(base_env(SUBTITLE_PROVIDERS="assrt")).validate()
        self.assertIn("ASSRT_TOKEN", str(ctx.exception))

        cfg = Config.from_env(base_env(SUBTITLE_PROVIDERS="xunlei,assrt"))
        cfg.validate()
        self.assertEqual(cfg.usable_provider_names(), ["xunlei"])

        cfg = Config.from_env(base_env(SUBTITLE_PROVIDERS="xunlei,assrt", ASSRT_TOKEN="abc"))
        cfg.validate()
        self.assertEqual(cfg.usable_provider_names(), ["xunlei", "assrt"])

        cfg = Config.from_env(base_env(SUBTITLE_PROVIDERS="XunLei; XUNLEI"))
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])

    def test_languages(self):
        cfg = Config.from_env(base_env(SUBTITLE_LANGS="CHS, zh-Hant, eng, en"))
        self.assertEqual(cfg.subtitle_langs, ["zh-cn", "zh-tw", "en"])
        cfg.validate()
        with self.assertRaises(ConfigError):
            Config.from_env(base_env(SUBTITLE_LANGS="zh-cn,??"))

    def test_api_base_and_mapping(self):
        cfg = Config.from_env(base_env(ASSRT_API_BASE="http://api.makedie.me"))
        self.assertEqual(cfg.assrt_api_base, "http://api.makedie.me/v1")
        cfg = Config.from_env(base_env(ASSRT_API_BASE="https://api.assrt.net/v1/"))
        self.assertEqual(cfg.assrt_api_base, "https://api.assrt.net/v1")

        mapping = parse_path_mapping(" /emby-media=/media ; D:\\Media=/media2")
        self.assertEqual(mapping, [("/emby-media", "/media"), ("D:\\Media", "/media2")])
        with self.assertRaises(ConfigError):
            parse_path_mapping("/emby-media")
        with self.assertRaises(ConfigError):
            parse_path_mapping("/emby-media=")
        with self.assertRaises(ConfigError):
            Config.from_env(base_env(EMBY_PATH_MAPPING="a=b;bad"))

        cfg = Config.from_env(base_env(EMBY_LIBRARIES="电影;剧集\n动漫"))
        self.assertEqual(cfg.emby_libraries, ["电影", "剧集", "动漫"])

    def test_env_parsing_errors_and_ranges(self):
        with self.assertRaises(ConfigError):
            Config.from_env(base_env(DRY_RUN="maybe"))
        with self.assertRaises(ConfigError):
            Config.from_env(base_env(MAX_SUBS_PER_ITEM="abc"))
        for key, val in (
            ("MAX_SUBS_PER_ITEM", "0"), ("MAX_SUBS_PER_ITEM", "11"),
            ("EMBY_REFRESH_BATCH", "-1"), ("EMBY_REFRESH_BATCH", "10001"),
            ("WEB_PORT", "0"), ("WEB_PORT", "65536"),
            ("WATCH_INTERVAL_SECONDS", "1"), ("WATCH_INTERVAL_SECONDS", "3601"),
            ("RETRY_NO_RESULT_HOURS", "-1"), ("RETRY_FAILED_MINUTES", "-1"),
            ("SUBTITLE_DURATION_TOLERANCE", "0.9"), ("SUBTITLE_DURATION_TOLERANCE", "-0.1"),
            ("ASSRT_REQUESTS_PER_MINUTE", "0"), ("ASSRT_REQUESTS_PER_MINUTE", "61"),
            ("SCAN_INTERVAL_MINUTES", "0"), ("LOG_LEVEL", "TRACE"),
            ("XUNLEI_API_URL", "ftp://x"), ("ASSRT_API_BASE", "ftp://x"),
        ):
            with self.subTest(key=key, val=val):
                with self.assertRaises(ConfigError):
                    Config.from_env(base_env(**{key: val})).validate()

        cfg = Config.from_env(base_env(
            DRY_RUN="TRUE", EMBY_REFRESH="no", IGNORE_UNLABELED_SUBTITLES="yes", SKIP_SAMPLE_FILES="0",
            RUN_ONCE="1", RETRY_NO_RESULT_HOURS="1.5", SUBTITLE_DURATION_TOLERANCE="0",
        ))
        self.assertTrue(cfg.dry_run)
        self.assertFalse(cfg.emby_refresh)
        self.assertTrue(cfg.ignore_unlabeled_subtitles)
        self.assertFalse(cfg.skip_sample_files)
        self.assertTrue(cfg.run_once)
        self.assertEqual(cfg.retry_no_result_hours, 1.5)
        self.assertEqual(cfg.duration_tolerance, 0.0)
        cfg.validate()


class TestState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "sub" / "state.db")

    def test_no_result_and_failed_retry_windows(self):
        st = State(self.db).init()
        self.addCleanup(st.close)
        path = "/media/movie.mkv"
        self.assertTrue(st.should_attempt(path, "zh-cn", 1000.0, no_result_age_s=3600, failed_age_s=600))

        st.record_no_result(path, "zh-cn", 1000.0, provider="xunlei")
        self.assertFalse(st.should_attempt(path, "zh-cn", 4599.0, no_result_age_s=3600, failed_age_s=600))
        self.assertTrue(st.should_attempt(path, "zh-cn", 4600.0, no_result_age_s=3600, failed_age_s=600))

        st.record_failed(path, "zh-cn", 5000.0, provider="assrt", error="boom" * 300)
        self.assertFalse(st.should_attempt(path, "zh-cn", 5599.0, no_result_age_s=3600, failed_age_s=600))
        self.assertTrue(st.should_attempt(path, "zh-cn", 5600.0, no_result_age_s=3600, failed_age_s=600))
        row = st._db().execute("SELECT status, attempts, provider, error FROM attempts WHERE media_path=? AND language=?", (path, "zh-cn")).fetchone()
        self.assertEqual(row[0], "failed")
        self.assertEqual(row[1], 2)
        self.assertEqual(row[2], "assrt")
        self.assertLessEqual(len(row[3]), 500)
        # 其他语言互不影响
        self.assertTrue(st.should_attempt(path, "zh-tw", 5000.0, no_result_age_s=3600, failed_age_s=600))
        self.assertEqual(st.totals(), {"downloads": 0, "attempts": 1})

    def test_downloaded_lifecycle(self):
        st = State(self.db).init()
        self.addCleanup(st.close)
        path = "/media/movie.strm"
        sub = str(self.tmp / "movie.zh-CN.srt")
        self.assertTrue(st.should_attempt(path, "zh-cn", 100.0, no_result_age_s=0, failed_age_s=0))

        st.record_downloaded(path, "zh-cn", 100.0, subtitle_path=sub, provider="xunlei", source_id="cid1", release="rel", size=123)
        self.assertTrue(st.should_attempt(path, "zh-cn", 100.0, no_result_age_s=0, failed_age_s=0))  # 文件还没真正写入
        Path(sub).write_text("x", encoding="utf-8")
        self.assertFalse(st.should_attempt(path, "zh-cn", 100.0, no_result_age_s=0, failed_age_s=0))
        os.unlink(sub)
        self.assertTrue(st.should_attempt(path, "zh-cn", 100.0, no_result_age_s=0, failed_age_s=0))

        st.record_downloaded(path, "zh-cn", 200.0, subtitle_path=sub, provider="assrt", source_id="42", release="r2", size=456)
        totals = st.totals()
        self.assertEqual(totals, {"downloads": 2, "attempts": 1})
        row = st._db().execute("SELECT status, attempts, provider, subtitle_path, error FROM attempts WHERE media_path=?", (path,)).fetchone()
        self.assertEqual(row[0], "downloaded")
        self.assertEqual(row[1], 2)
        self.assertEqual(row[2], "assrt")
        self.assertEqual(row[3], sub)
        self.assertIsNone(row[4])
        rows = st._db().execute("SELECT provider, source_id, release, size_bytes FROM downloads WHERE media_path=? ORDER BY id", (path,)).fetchall()
        self.assertEqual(rows, [("xunlei", "cid1", "rel", 123), ("assrt", "42", "r2", 456)])

    def test_reopen_persists(self):
        st = State(self.db).init()
        st.record_no_result("/a.mkv", "en", 10.0)
        st.close()
        st2 = State(self.db).init()
        self.addCleanup(st2.close)
        self.assertFalse(st2.should_attempt("/a.mkv", "en", 20.0, no_result_age_s=3600, failed_age_s=60))


class TestScanner(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _touch(self, rel: str, data: bytes = b"x"):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def test_scan_filters_and_strm(self):
        self._touch("movies/Movie (2020)/Movie (2020).mkv")
        self._touch("movies/Movie (2020)/Movie (2020).zh-CN.srt")
        self._touch("movies/Movie (2020)/Movie (2020).strm")
        self._touch("tv/Show/Season 1/Show.S01E01.strm")
        self._touch("tv/Show/Season 1/Show.S01E01.sample.mkv")
        self._touch("tv/Show/Season 1/Show.S01E01-trailer.mkv")
        self._touch("tv/Show/Extras/behind.mkv")
        self._touch("tv/Show/Season 1/Sample/clip.mkv")
        self._touch(".hidden/secret.mkv")
        self._touch("@eaDir/thumb.mkv")
        self._touch("notes.txt")
        self._touch("loose.MP4")
        found = scan_media_dir(str(self.root))
        rels = sorted(str(Path(p).relative_to(self.root)) for p in found)
        self.assertEqual(rels, [
            "loose.MP4",
            "movies/Movie (2020)/Movie (2020).mkv",
            "movies/Movie (2020)/Movie (2020).strm",
            "tv/Show/Season 1/Show.S01E01.strm",
        ])
        # 不过滤 sample 时只多出 sample 文件（trailer 仍被视为正常? 不，skip_sample_files 关闭后全部不过滤）
        found_all = scan_media_dir(str(self.root), skip_sample_files=False)
        names = {Path(p).name for p in found_all}
        self.assertIn("Show.S01E01.sample.mkv", names)
        self.assertIn("Show.S01E01-trailer.mkv", names)
        self.assertNotIn("behind.mkv", names)  # Extras 目录始终跳过
        self.assertIn("Show.S01E01.strm", names)

    def test_symlink_loop_safe(self):
        self._touch("a/Movie.mkv")
        link = self.root / "a" / "loop"
        try:
            os.symlink(self.root, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        found = scan_media_dir(str(self.root))
        self.assertEqual([Path(p).name for p in found], ["Movie.mkv"])

    def test_looks_like_sample(self):
        self.assertTrue(looks_like_sample("Movie.2020.sample"))
        self.assertTrue(looks_like_sample("Movie.2020.sample.1080p"))
        self.assertTrue(looks_like_sample("Movie.2020.trailer.1080p"))
        self.assertTrue(looks_like_sample("sample"))
        self.assertTrue(looks_like_sample("sample.1080p"))
        self.assertTrue(looks_like_sample("trailer"))
        self.assertFalse(looks_like_sample("Sample This (2012)"))
        self.assertFalse(looks_like_sample("Trailer.Park.Boys.S01E01.1080p"))


class TestPathMapping(unittest.TestCase):
    def test_apply(self):
        m = [("/mnt/media", "/media"), ("/mnt/media/movies", "/movies"), ("D:\\Media", "/win")]
        self.assertEqual(apply_path_mapping("/mnt/media/tv/a.mkv", m), "/media/tv/a.mkv")
        self.assertEqual(apply_path_mapping("/mnt/media/movies/a.mkv", m), "/movies/a.mkv")  # 最长前缀
        self.assertEqual(apply_path_mapping("/mnt/media2/a.mkv", m), "/mnt/media2/a.mkv")  # 非路径边界不匹配
        self.assertEqual(apply_path_mapping("/other/a.mkv", m), "/other/a.mkv")
        self.assertEqual(apply_path_mapping("D:\\Media\\Movies\\a.mkv", m), "/win/Movies/a.mkv")
        self.assertEqual(apply_path_mapping("D:\\Media", m), "/win")
        self.assertEqual(apply_path_mapping("/mnt/media", []), "/mnt/media")


if __name__ == "__main__":
    unittest.main()
