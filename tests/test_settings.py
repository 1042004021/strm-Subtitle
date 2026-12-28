"""页面设置存储（SettingsStore）测试：持久化、密钥保护、主/备用字幕源、校验失败不改配置。"""
from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.models import ConfigError
from app.settings import SettingsStore, public_settings

LOG = logging.getLogger("test.settings")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


class TestSettingsStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-settings-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "data" / "state.db")
        # 纯默认基础配置（无媒体来源、无密钥）
        self.base = Config.from_env({"DB_PATH": self.db})
        self.store = SettingsStore(self.db, self.base, LOG)

    def _valid_payload(self) -> dict:
        return {
            "emby_url": "http://emby.local:8096/",
            "emby_api_key": "emby-secret-key",
            "emby_libraries": "Movies;TV\nAnime",
            "emby_path_mapping": ["/emby-strm=/strm", "D:\\Media=/media"],
            "emby_refresh": True,
            "emby_refresh_batch": 25,
            "media_paths": ["/strm", "/mnt/media"],
            "skip_sample_files": False,
            "subtitle_skip_whitelist": ["国语", "/strm/TV/假面骑士"],
            "auto_skip_domestic": True,
            "watch_enabled": True,
            "watch_interval_seconds": 20,
            "subtitle_langs": "zh-cn, zh-tw, en",
            "primary_provider": "assrt",
            "backup_provider": "xunlei",
            "assrt_token": "assrt-secret-token",
            "assrt_api_base": "http://api.makedie.me",
            "assrt_requests_per_minute": 12,
            "xunlei_api_url": "https://example.test/xl",
            "max_subs_per_item": 2,
            "ignore_unlabeled_subtitles": True,
            "retry_no_result_hours": 12.5,
            "retry_failed_minutes": 15,
            "duration_tolerance": 0.05,
            "scan_interval_minutes": 60,
            "web_username": "elder",
            "web_password": "pw-secret",
        }

    def test_defaults_and_masking(self):
        cfg = self.store.get()
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])
        self.assertFalse(cfg.is_configured())
        self.assertTrue(cfg.watch_enabled)
        self.assertEqual(cfg.watch_interval_seconds, 15)

        pub = self.store.public()
        s = pub["settings"]
        self.assertEqual(s["primary_provider"], "xunlei")
        self.assertEqual(s["backup_provider"], "")
        self.assertFalse(s["emby_api_key_set"])
        self.assertFalse(s["assrt_token_set"])
        self.assertFalse(s["web_password_set"])
        self.assertFalse(s["configured"])
        self.assertEqual(s["effective_providers"], ["xunlei"])
        self.assertEqual(pub["bootstrap"]["web_port"], 8090)
        self.assertEqual(pub["bootstrap"]["db_path"], self.db)
        # 公开设置中不包含任何密钥字段/值
        self.assertNotIn("assrt_token", s)
        self.assertNotIn("emby_api_key", s)
        self.assertNotIn("web_password", s)

    def test_update_persists_and_reloads(self):
        pub = self.store.update(self._valid_payload())
        self.assertEqual(pub["primary_provider"], "assrt")
        self.assertEqual(pub["backup_provider"], "xunlei")
        self.assertEqual(pub["subtitle_langs"], ["zh-cn", "zh-tw", "en"])
        self.assertEqual(pub["media_paths"], ["/strm", "/mnt/media"])
        self.assertEqual(pub["subtitle_skip_whitelist"], ["国语", "/strm/TV/假面骑士"])
        self.assertTrue(pub["auto_skip_domestic"])
        self.assertEqual(pub["emby_libraries"], ["Movies", "TV", "Anime"])
        self.assertEqual(pub["emby_path_mapping"], ["/emby-strm=/strm", "D:\\Media=/media"])
        self.assertEqual(pub["emby_url"], "http://emby.local:8096")
        self.assertEqual(pub["assrt_api_base"], "http://api.makedie.me/v1")
        self.assertTrue(pub["assrt_token_set"])
        self.assertTrue(pub["emby_api_key_set"])
        self.assertTrue(pub["web_password_set"])
        self.assertTrue(pub["configured"])
        self.assertEqual(pub["effective_providers"], ["assrt", "xunlei"])
        blob = json.dumps(pub, ensure_ascii=False)
        for secret in ("assrt-secret-token", "emby-secret-key", "pw-secret"):
            self.assertNotIn(secret, blob)

        cfg = self.store.get()
        self.assertEqual(cfg.subtitle_providers, ["assrt", "xunlei"])
        self.assertEqual(cfg.assrt_token, "assrt-secret-token")
        self.assertEqual(cfg.emby_api_key, "emby-secret-key")
        self.assertEqual(cfg.web_password, "pw-secret")
        self.assertEqual(cfg.web_username, "elder")
        self.assertEqual(cfg.emby_path_mapping, [("/emby-strm", "/strm"), ("D:\\Media", "/media")])
        self.assertEqual(cfg.retry_no_result_hours, 12.5)
        self.assertAlmostEqual(cfg.duration_tolerance, 0.05)
        self.assertFalse(cfg.skip_sample_files)
        self.assertEqual(cfg.subtitle_skip_whitelist, ["国语", "/strm/TV/假面骑士"])
        self.assertTrue(cfg.auto_skip_domestic)
        self.assertTrue(cfg.ignore_unlabeled_subtitles)
        self.assertEqual(cfg.watch_interval_seconds, 20)
        # 启动引导字段不被页面覆盖
        self.assertEqual(cfg.db_path, self.db)
        self.assertEqual(cfg.web_port, 8090)
        self.assertEqual(cfg.web_host, "0.0.0.0")
        # 原始基础配置对象未被修改
        self.assertEqual(self.base.subtitle_providers, ["xunlei"])
        self.assertEqual(self.base.media_paths, [])

        # 新实例（例如重启后）从数据库恢复相同配置
        store2 = SettingsStore(self.db, self.base, LOG)
        c2 = store2.get()
        self.assertEqual(c2.subtitle_providers, ["assrt", "xunlei"])
        self.assertEqual(c2.assrt_token, "assrt-secret-token")
        self.assertEqual(c2.media_paths, ["/strm", "/mnt/media"])
        self.assertEqual(c2.subtitle_langs, ["zh-cn", "zh-tw", "en"])
        self.assertEqual(c2.subtitle_skip_whitelist, ["国语", "/strm/TV/假面骑士"])
        self.assertTrue(store2.public()["settings"]["configured"])

    def test_secret_keep_clear_and_provider_dedupe(self):
        self.store.update(self._valid_payload())
        # 留空/不传密钥 → 保持原值
        pub = self.store.update({"assrt_token": "", "emby_api_key": "", "web_password": "", "backup_provider": "", "primary_provider": "xunlei"})
        self.assertEqual(pub["primary_provider"], "xunlei")
        self.assertEqual(pub["backup_provider"], "")
        self.assertEqual(pub["effective_providers"], ["xunlei"])
        cfg = self.store.get()
        self.assertEqual(cfg.assrt_token, "assrt-secret-token")
        self.assertEqual(cfg.emby_api_key, "emby-secret-key")
        self.assertEqual(cfg.web_password, "pw-secret")
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])

        # 备用源与主源相同 → 自动去重（只保留主源）
        pub = self.store.update({"primary_provider": "xunlei", "backup_provider": "xunlei"})
        self.assertEqual(pub["primary_provider"], "xunlei")
        self.assertEqual(pub["backup_provider"], "")
        self.assertEqual(self.store.get().subtitle_providers, ["xunlei"])

        # 显式清除密钥（先清空 emby_url 避免 EMBY_URL 无 Key 的校验错误）
        pub = self.store.update({
            "emby_url": "", "clear_emby_api_key": True,
            "clear_assrt_token": True, "clear_web_password": True,
            "backup_provider": "",
        })
        self.assertFalse(pub["emby_api_key_set"])
        self.assertFalse(pub["assrt_token_set"])
        self.assertFalse(pub["web_password_set"])
        cfg = self.store.get()
        self.assertEqual(cfg.emby_api_key, "")
        self.assertEqual(cfg.assrt_token, "")
        self.assertEqual(cfg.web_password, "")

    def test_invalid_updates_raise_and_keep_old_config(self):
        self.store.update(self._valid_payload())
        before = public_settings(self.store.get())

        bad_payloads = [
            ({"media_paths": [], "emby_url": "", "clear_emby_api_key": True}, "媒体来源"),
            ({"emby_url": "http://emby.local:8096", "clear_emby_api_key": True}, "EMBY_API_KEY"),
            ({"emby_url": "ftp://bad", "emby_api_key": "x"}, "http"),
            ({"primary_provider": "assrt", "clear_assrt_token": True, "backup_provider": ""}, "Token"),
            ({"primary_provider": "xunlei", "backup_provider": "assrt", "clear_assrt_token": True}, "Token"),
            ({"primary_provider": "unknown"}, "未知主字幕源"),
            ({"backup_provider": "other"}, "未知备用字幕源"),
            ({"subtitle_langs": "??"}, "语言"),
            ({"subtitle_langs": []}, "SUBTITLE_LANGS"),
            ({"emby_path_mapping": ["bad-entry"]}, "路径映射"),
            ({"max_subs_per_item": 0}, "MAX_SUBS_PER_ITEM"),
            ({"duration_tolerance": 0.9}, "SUBTITLE_DURATION_TOLERANCE"),
            ({"assrt_requests_per_minute": 0}, "ASSRT_REQUESTS_PER_MINUTE"),
            ({"watch_interval_seconds": 1}, "WATCH_INTERVAL_SECONDS"),
            ({"emby_refresh_batch": -1}, "EMBY_REFRESH_BATCH"),
            ({"scan_interval_minutes": 0}, "SCAN_INTERVAL_MINUTES"),
            ({"max_subs_per_item": "abc"}, "整数"),
            ({"emby_refresh": "maybe"}, "true/false"),
        ]
        for payload, needle in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ConfigError) as ctx:
                    self.store.update(payload)
                self.assertIn(needle, str(ctx.exception))
                self.assertEqual(public_settings(self.store.get()), before)

        # 数据库里的持久化值也保持不变
        store2 = SettingsStore(self.db, self.base, LOG)
        self.assertEqual(public_settings(store2.get()), before)

    def test_corrupted_db_falls_back_to_base(self):
        self.store.update(self._valid_payload())
        con = sqlite3.connect(self.db)
        con.execute("UPDATE settings SET value=? WHERE key='config'", ("{not-json",))
        con.commit()
        con.close()
        store2 = SettingsStore(self.db, self.base, LOG)
        cfg = store2.get()
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])
        self.assertEqual(cfg.media_paths, [])
        self.assertEqual(cfg.assrt_token, "")

    def test_parsing_variants(self):
        # 字符串/多行文本、映射用分号文本、provider 用 subtitle_providers 列表等
        pub = self.store.update({
            "media_paths": "/strm;/mnt/a\n/mnt/b",
            "emby_url": "http://emby:8096", "emby_api_key": "k",
            "emby_libraries": "电影;剧集",
            "emby_path_mapping": "/emby=/strm;/vol=/data",
            "subtitle_langs": ["zh", "zh-Hant", "eng", "EN"],
            "primary_provider": "xunlei", "backup_provider": "assrt",
            "assrt_token": "tok", "assrt_api_base": "https://api.assrt.net/v1/",
            "watch_interval_seconds": "30", "emby_refresh_batch": "0",
            "duration_tolerance": "0", "retry_no_result_hours": "0",
        })
        self.assertEqual(pub["media_paths"], ["/strm", "/mnt/a", "/mnt/b"])
        self.assertEqual(pub["emby_libraries"], ["电影", "剧集"])
        self.assertEqual(pub["emby_path_mapping"], ["/emby=/strm", "/vol=/data"])
        self.assertEqual(pub["subtitle_langs"], ["zh-cn", "zh-tw", "en"])
        self.assertEqual(pub["assrt_api_base"], "https://api.assrt.net/v1")
        self.assertEqual(pub["watch_interval_seconds"], 30)
        self.assertEqual(pub["emby_refresh_batch"], 0)
        self.assertEqual(pub["duration_tolerance"], 0.0)
        self.assertEqual(pub["retry_no_result_hours"], 0.0)

        pub2 = self.store.update({"subtitle_providers": ["assrt", "xunlei", "assrt"]})
        self.assertEqual(pub2["primary_provider"], "assrt")
        self.assertEqual(pub2["backup_provider"], "xunlei")


if __name__ == "__main__":
    unittest.main()
