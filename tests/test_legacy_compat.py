"""兼容旧版本（已推送 GitHub / 服务器旧容器）测试：旧 .env + 旧 SQLite 数据库可直接升级。"""
from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.models import RunStats
from app.settings import SettingsStore
from app.state import State
from app.web import _read_overview

LOG = logging.getLogger("test.legacy")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False

# 旧版（b38abbb，之前推送到 GitHub / 部署到 192.168.2.229 的版本）的 SQLite 结构：只有 attempts + downloads
OLD_SCHEMA = """
CREATE TABLE attempts (
    media_path      TEXT NOT NULL,
    language        TEXT NOT NULL,
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at REAL NOT NULL,
    subtitle_path   TEXT,
    provider        TEXT,
    error           TEXT,
    PRIMARY KEY (media_path, language)
);
CREATE TABLE downloads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    media_path      TEXT NOT NULL,
    language        TEXT NOT NULL,
    provider        TEXT NOT NULL,
    source_id       TEXT,
    release         TEXT,
    subtitle_path   TEXT NOT NULL,
    size_bytes      INTEGER,
    downloaded_at   REAL NOT NULL
);
CREATE INDEX idx_downloads_path ON downloads(media_path, language);
"""

# 旧版服务器上使用的 .env 业务变量（部署时实际配置）
OLD_SERVER_ENV = {
    "TZ": "Asia/Shanghai",
    "EMBY_URL": "http://192.168.2.229:8096",
    "EMBY_API_KEY": "old-emby-key",
    "EMBY_LIBRARIES": "Movies;TV;Anime",
    "EMBY_REFRESH": "true",
    "EMBY_REFRESH_BATCH": "100",
    "MEDIA_PATHS": "/strm",
    "SUBTITLE_LANGS": "zh-cn,zh-tw",
    "SUBTITLE_PROVIDERS": "xunlei",
    "ASSRT_TOKEN": "old-assrt-token",
    "ASSRT_API_BASE": "http://api.makedie.me/v1",
    "ASSRT_REQUESTS_PER_MINUTE": "10",
    "RUN_ONCE": "false",
    "SCAN_INTERVAL_MINUTES": "720",
    "LOG_LEVEL": "INFO",
}


class TestLegacyUpgrade(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-legacy-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_dir = self.tmp / "data"
        self.db_dir.mkdir()
        self.db = str(self.db_dir / "state.db")
        # 模拟旧版运行过的数据库（旧表 + 旧数据）
        con = sqlite3.connect(self.db)
        con.executescript(OLD_SCHEMA)
        con.execute(
            "INSERT INTO attempts(media_path, language, status, attempts, last_attempt_at, subtitle_path, provider, error) "
            "VALUES (?, 'zh-cn', 'downloaded', 1, 1000.0, ?, 'xunlei', NULL)",
            ("/strm/Movies/A (2020)/A (2020).strm", "/strm/Movies/A (2020)/A (2020).zh-CN.srt"),
        )
        con.execute(
            "INSERT INTO attempts(media_path, language, status, attempts, last_attempt_at, subtitle_path, provider, error) "
            "VALUES ('/strm/Movies/B (2021)/B (2021).strm', 'zh-tw', 'no_result', 2, 1500.0, NULL, 'xunlei', NULL)"
        )
        con.execute(
            "INSERT INTO downloads(media_path, language, provider, source_id, release, subtitle_path, size_bytes, downloaded_at) "
            "VALUES ('/strm/Movies/A (2020)/A (2020).strm', 'zh-cn', 'xunlei', 'OLD1', 'A.chs.srt', "
            "'/strm/Movies/A (2020)/A (2020).zh-CN.srt', 1234, 1000.0)"
        )
        con.commit()
        con.close()
        self.env = dict(OLD_SERVER_ENV)
        self.env["DB_PATH"] = self.db

    def test_upgrade_old_env_and_db(self):
        base = Config.from_env(self.env)

        # 1) 新启动校验不再强制要求来源（旧配置也当然通过）
        base.validate(require_source=False)
        self.assertTrue(base.is_configured())

        # 2) 新设置仓库：数据库没有 settings 记录时，旧 .env 业务变量继续作为生效配置（原有部署升级后行为不变）
        store = SettingsStore(self.db, base, LOG)
        cfg = store.get()
        self.assertEqual(cfg.subtitle_providers, ["xunlei"])
        self.assertEqual(cfg.subtitle_langs, ["zh-cn", "zh-tw"])
        self.assertEqual(cfg.media_paths, ["/strm"])
        self.assertEqual(cfg.emby_url, "http://192.168.2.229:8096")
        self.assertEqual(cfg.emby_api_key, "old-emby-key")
        self.assertEqual(cfg.emby_libraries, ["Movies", "TV", "Anime"])
        self.assertEqual(cfg.emby_path_mapping, [])
        self.assertEqual(cfg.assrt_token, "old-assrt-token")
        self.assertEqual(cfg.assrt_api_base, "http://api.makedie.me/v1")
        self.assertEqual(cfg.assrt_requests_per_minute, 10)
        self.assertTrue(cfg.emby_refresh)
        self.assertEqual(cfg.emby_refresh_batch, 100)
        self.assertEqual(cfg.scan_interval_minutes, 720)
        self.assertTrue(cfg.web_enabled)  # 新功能默认开启
        self.assertTrue(cfg.watch_enabled)  # 新片监听默认开启
        # 页面设置预填旧配置，且密钥只显示已设置
        pub = store.public()["settings"]
        self.assertEqual(pub["primary_provider"], "xunlei")
        self.assertEqual(pub["backup_provider"], "")
        self.assertTrue(pub["assrt_token_set"])
        self.assertTrue(pub["emby_api_key_set"])
        self.assertTrue(pub["configured"])
        self.assertEqual(pub["emby_libraries"], ["Movies", "TV", "Anime"])

        # 3) 旧数据库自动补建新表/索引，旧 attempts/downloads 数据完整保留
        st = State(self.db).init()
        tables = {r[0] for r in st._db().execute("select name from sqlite_master where type='table'")}
        for name in ("attempts", "downloads", "runs", "media", "settings"):
            self.assertIn(name, tables)
        self.assertEqual(st._db().execute("select count(*) from downloads").fetchone()[0], 1)
        self.assertEqual(st._db().execute("select count(*) from attempts").fetchone()[0], 2)
        row = st._db().execute("select status, subtitle_path, provider from attempts where language='zh-cn'").fetchone()
        self.assertEqual(tuple(row), ("downloaded", "/strm/Movies/A (2020)/A (2020).zh-CN.srt", "xunlei"))
        row = st._db().execute("select status, attempts from attempts where media_path like '%B (2021)%'").fetchone()
        self.assertEqual(tuple(row), ("no_result", 2))
        # 旧版状态仍控制重试节奏（no_result 未满 24h 跳过）
        self.assertFalse(st.should_attempt(
            "/strm/Movies/B (2021)/B (2021).strm", "zh-tw", 1500.0 + 3600,
            no_result_age_s=24 * 3600, failed_age_s=1800,
        ))
        # 新版写入（record_downloaded 会顺手更新新增的 media 表；没有该行时也安全）与轮次记录
        st.record_downloaded(
            "/strm/Movies/B (2021)/B (2021).strm", "zh-cn", 2000.0,
            subtitle_path="/strm/Movies/B (2021)/B (2021).zh-CN.srt", provider="xunlei",
            source_id="NEW1", release="B.chs.srt", size=100,
        )
        st.record_run(1000.0, 1060.0, RunStats(scanned_items=2, downloaded=1, skipped_existing=1))
        self.assertEqual(st._db().execute("select count(*) from downloads").fetchone()[0], 2)
        self.assertEqual(st._db().execute("select count(*) from runs").fetchone()[0], 1)
        st.close()

        # 4) 旧下载历史在新版 Web API 里仍可读（面板/统计不丢历史；media 快照待首轮同步产生）
        ov = _read_overview(self.db)
        self.assertEqual(ov["totals"], {"downloads": 2, "attempts": 3})
        self.assertEqual(ov["by_status"], {"downloaded": 2, "no_result": 1})
        # runs 表为新增，旧库自动建表后记录的轮次可读取
        self.assertEqual(ov["runs"][0]["downloaded"], 1)
        self.assertEqual(ov["runs"][0]["skipped_existing"], 1)

    def test_old_two_providers_env_becomes_primary_and_backup(self):
        env = dict(self.env)
        env["SUBTITLE_PROVIDERS"] = "xunlei,assrt"
        store = SettingsStore(self.db, Config.from_env(env), LOG)
        pub = store.public()["settings"]
        self.assertEqual(pub["primary_provider"], "xunlei")
        self.assertEqual(pub["backup_provider"], "assrt")
        self.assertEqual(pub["effective_providers"], ["xunlei", "assrt"])

        # 升级后在页面保存一次（只改语言，不重填 token/API Key）→ 旧密钥/地址自动沿用并持久化到数据库
        saved = store.update({"subtitle_langs": "zh-cn,zh-tw,en"})
        self.assertEqual(saved["subtitle_langs"], ["zh-cn", "zh-tw", "en"])
        self.assertEqual(saved["primary_provider"], "xunlei")
        self.assertEqual(saved["backup_provider"], "assrt")
        self.assertTrue(saved["assrt_token_set"])
        self.assertTrue(saved["emby_api_key_set"])

        # 模拟重启：之后只用 DB_PATH 启动（不再提供旧业务环境变量）也能恢复全部配置
        store2 = SettingsStore(self.db, Config.from_env({"DB_PATH": self.db}), LOG)
        cfg = store2.get()
        self.assertEqual(cfg.subtitle_langs, ["zh-cn", "zh-tw", "en"])
        self.assertEqual(cfg.subtitle_providers, ["xunlei", "assrt"])
        self.assertEqual(cfg.assrt_token, "old-assrt-token")
        self.assertEqual(cfg.emby_api_key, "old-emby-key")
        self.assertEqual(cfg.emby_url, "http://192.168.2.229:8096")
        self.assertEqual(cfg.media_paths, ["/strm"])
        self.assertEqual(cfg.scan_interval_minutes, 720)
        self.assertTrue(cfg.watch_enabled)

    def test_rollback_safety_old_image_still_reads_old_tables(self):
        # 新版保存过页面设置后，旧版镜像（只认环境变量、只读写 attempts/downloads）仍可继续工作，数据表结构未破坏
        env = dict(self.env)
        env["SUBTITLE_PROVIDERS"] = "xunlei,assrt"
        store = SettingsStore(self.db, Config.from_env(env), LOG)
        store.update({"subtitle_langs": "en", "web_password": "p", "backup_provider": "assrt"})
        # 旧版启动逻辑：只按 env 构建配置
        old_cfg = Config.from_env(env)
        self.assertEqual(old_cfg.subtitle_langs, ["zh-cn", "zh-tw"])
        self.assertEqual(old_cfg.subtitle_providers, ["xunlei", "assrt"])
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("select count(*) from downloads").fetchone()[0], 1)
        self.assertEqual(con.execute("select count(*) from attempts").fetchone()[0], 2)
        con.close()


class TestOldDownloadedReconcile(unittest.TestCase):
    """老版本（或其它工具）已经下载了一批字幕：升级后首轮扫描自动识别为已有，并校正旧的无结果/失败记录。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="emsub-reconcile-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.media = self.tmp / "media"
        self.media.mkdir()
        self.db = str(self.tmp / "state.db")
        self.details: dict[str, str] = {}
        specs = [
            ("A (2020).strm", "A (2020).zh-CN.srt"),   # 老版本已下载并正确记录
            ("B (2021).strm", "B (2021).zh-CN.srt"),   # 字幕文件已存在，但旧记录还是 no_result
            ("C (2022).strm", None),                    # 确实没有字幕，旧记录 failed
            ("D (2023).mkv", "D (2023).srt"),           # 无语言标记字幕（其它工具放入），默认算已有
            ("E (2024).strm", "E (2024).chs.srt"),      # 字幕组风格 .chs.srt；旧记录 no_result zh-cn / failed zh-tw
        ]
        for media_name, sub_name in specs:
            mp = self.media / media_name
            mp.write_text("x", encoding="utf-8")
            if sub_name:
                (self.media / sub_name).write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nsub\n")
            self.details[media_name[0]] = str(mp)
        con = sqlite3.connect(self.db)
        con.executescript(OLD_SCHEMA)

        def att(letter: str, lang: str, status: str, path: str | None = None, error: str | None = None):
            con.execute(
                "INSERT INTO attempts(media_path, language, status, attempts, last_attempt_at, subtitle_path, provider, error) "
                "VALUES (?, ?, ?, 1, 1000.0, ?, 'xunlei', ?)",
                (self.details[letter], lang, status, path, error),
            )

        att("A", "zh-cn", "downloaded", str(self.media / "A (2020).zh-CN.srt"))
        att("B", "zh-cn", "no_result")
        att("B", "zh-tw", "no_result")
        att("C", "zh-cn", "failed", error="old network error")
        att("E", "zh-cn", "no_result")
        att("E", "zh-tw", "failed", error="old error")
        con.execute(
            "INSERT INTO downloads(media_path, language, provider, source_id, release, subtitle_path, size_bytes, downloaded_at) "
            "VALUES (?, 'zh-cn', 'xunlei', 'OLD1', 'A.chs.srt', ?, 10, 1000.0)",
            (self.details["A"], str(self.media / "A (2020).zh-CN.srt")),
        )
        con.commit()
        con.close()

    def test_old_downloads_recognized_and_stale_attempts_reconciled(self):
        from app.engine import SyncEngine
        from app.models import MediaItem
        from app.web import _library_summary, _read_library

        cfg = Config.from_env({
            "MEDIA_PATHS": str(self.media), "SUBTITLE_LANGS": "zh-cn,zh-tw",
            "SUBTITLE_PROVIDERS": "xunlei", "DB_PATH": self.db,
        })
        st = State(self.db).init()
        items = [
            MediaItem(path=self.details["A"], kind="movie", title="A", year=2020),
            MediaItem(path=self.details["B"], kind="movie", title="B", year=2021),
            MediaItem(path=self.details["C"], kind="movie", title="C", year=2022),
            MediaItem(path=self.details["D"], kind="movie", title="D", year=2023),
            MediaItem(path=self.details["E"], kind="movie", title="E", year=2024),
        ]
        engine = SyncEngine(cfg, [], None, st, LOG)
        engine._snapshot_media(items)

        # 1) media 快照：磁盘上已有的字幕（含 .chs.srt / 无标记 .srt）全部被认出来
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in st._db().execute("SELECT path, existing_langs, missing_langs, unlabeled FROM media").fetchall()
        }
        # 已有任意一种中文字幕（zh-CN / zh-TW / chs）即视为简繁两个目标都已满足
        self.assertEqual(rows[self.details["A"]], ("zh-cn", "", 0))
        self.assertEqual(rows[self.details["B"]], ("zh-cn", "", 0))
        self.assertEqual(rows[self.details["C"]], ("", "zh-cn,zh-tw", 0))
        self.assertEqual(rows[self.details["D"]], ("", "", 1))
        self.assertEqual(rows[self.details["E"]], ("zh-cn", "", 0))

        # 2) attempts 状态校对：已有对应字幕的旧 no_result 记录 → downloaded（subtitle_path 指向实际文件）
        def att(letter: str, lang: str):
            return st._db().execute(
                "SELECT status, subtitle_path, error FROM attempts WHERE media_path=? AND language=?",
                (self.details[letter], lang),
            ).fetchone()

        self.assertEqual(att("A", "zh-cn"), ("downloaded", str(self.media / "A (2020).zh-CN.srt"), None))
        b_zh = att("B", "zh-cn")
        self.assertEqual(b_zh[0], "downloaded")
        self.assertTrue(b_zh[1].endswith("B (2021).zh-CN.srt"))
        self.assertIsNone(b_zh[2])
        # 已有简体字幕时，旧的 zh-tw no_result/failed 记录也视为已满足（指向实际中文字幕文件）
        b_tw = att("B", "zh-tw")
        self.assertEqual(b_tw[0], "downloaded")
        self.assertTrue(b_tw[1].endswith("B (2021).zh-CN.srt"))
        self.assertIsNone(b_tw[2])
        self.assertEqual(att("C", "zh-cn")[0], "failed")             # 确实无字幕，保持 failed/原错误
        self.assertEqual(att("C", "zh-cn")[2], "old network error")
        e_zh = att("E", "zh-cn")
        self.assertEqual(e_zh[0], "downloaded")
        self.assertTrue(e_zh[1].endswith("E (2024).chs.srt"))
        e_tw = att("E", "zh-tw")
        self.assertEqual(e_tw[0], "downloaded")
        self.assertTrue(e_tw[1].endswith("E (2024).chs.srt"))
        self.assertIsNone(e_tw[2])
        # 旧下载历史保留且不会重复写
        self.assertEqual(st._db().execute("SELECT COUNT(*) FROM downloads").fetchone()[0], 1)
        self.assertEqual(st._db().execute("SELECT source_id FROM downloads").fetchone()[0], "OLD1")

        # 3) 面板/统计：有中文（简/繁/粤任一）即不算缺失，缺失列表只剩真正没字幕的 C
        summ = _library_summary(self.db)
        self.assertEqual((summ["total"], summ["missing"], summ["have"]), (5, 1, 4))
        self.assertEqual(summ["missing_by_lang"], {"zh-cn": 1, "zh-tw": 1})
        lib = _read_library(self.db, status="missing", limit=10, offset=0)
        by_name = {Path(it["path"]).name: (it["missing"], it["existing"], it["attempt_state"]) for it in lib["items"]}
        self.assertEqual(list(by_name.keys()), ["C (2022).strm"])
        self.assertEqual(by_name["C (2022).strm"], (["zh-cn", "zh-tw"], [], "failed"))

        # 4) 再跑一遍快照幂等：下载历史不变、状态不重复变化
        engine._snapshot_media(items)
        self.assertEqual(st._db().execute("SELECT COUNT(*) FROM downloads").fetchone()[0], 1)
        self.assertEqual(st._db().execute("SELECT status FROM attempts WHERE media_path=? AND language='zh-cn'", (self.details["B"],)).fetchone()[0], "downloaded")
        st.close()


if __name__ == "__main__":
    unittest.main()
