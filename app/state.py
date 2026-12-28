"""SQLite 状态存储：记录尝试历史与下载记录，控制重试节奏。"""
from __future__ import annotations

import os
import sqlite3
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    media_path      TEXT NOT NULL,
    language        TEXT NOT NULL,
    status          TEXT NOT NULL,          -- downloaded | no_result | failed
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_attempt_at REAL NOT NULL,
    subtitle_path   TEXT,
    provider        TEXT,
    error           TEXT,
    PRIMARY KEY (media_path, language)
);
CREATE TABLE IF NOT EXISTS downloads (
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
CREATE INDEX IF NOT EXISTS idx_downloads_path ON downloads(media_path, language);
CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      REAL NOT NULL,
    finished_at     REAL NOT NULL,
    duration_s      REAL,
    scanned_items   INTEGER DEFAULT 0,
    skipped_existing INTEGER DEFAULT 0,
    missing_items   INTEGER DEFAULT 0,
    downloaded      INTEGER DEFAULT 0,
    no_result       INTEGER DEFAULT 0,
    failed          INTEGER DEFAULT 0,
    deferred        INTEGER DEFAULT 0,
    retry_later     INTEGER DEFAULT 0,
    skipped_invalid INTEGER DEFAULT 0,
    skipped_missing_file INTEGER DEFAULT 0,
    provider_errors INTEGER DEFAULT 0,
    emby_items      INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS media (
    path            TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,              -- movie | episode
    title           TEXT NOT NULL,
    original_title  TEXT,
    year            INTEGER,
    season          INTEGER,
    episode         INTEGER,
    duration_ms     INTEGER,
    emby_id         TEXT,
    meta_source     TEXT,
    existing_langs  TEXT NOT NULL DEFAULT '',   -- 已有字幕语言 token（逗号分隔）
    missing_langs   TEXT NOT NULL DEFAULT '',   -- 仍缺失的目标语言（逗号分隔）
    unlabeled       INTEGER NOT NULL DEFAULT 0, -- 是否存在无语言标记的字幕
    scan_id         INTEGER NOT NULL DEFAULT 0,
    updated_at      REAL NOT NULL,
    domestic        INTEGER NOT NULL DEFAULT 0  -- 是否国内影视（NFO 判定，供页面排除自动跳过统计）
);
CREATE INDEX IF NOT EXISTS idx_media_missing ON media(missing_langs);
CREATE INDEX IF NOT EXISTS idx_media_kind ON media(kind);
CREATE TABLE IF NOT EXISTS provider_state (
    provider             TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    frozen_until         REAL NOT NULL DEFAULT 0,
    last_error           TEXT NOT NULL DEFAULT '',
    updated_at           REAL NOT NULL DEFAULT 0
);
"""


class State:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None

    def init(self) -> "State":
        if self._conn is not None:
            return self
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass
        conn.executescript(_SCHEMA)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
        if cols and "domestic" not in cols:
            conn.execute("ALTER TABLE media ADD COLUMN domestic INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        self._conn = conn
        return self

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self.init()
        assert self._conn is not None
        return self._conn

    # ------------------------------------------------------------------
    def should_attempt(
        self,
        media_path: str,
        language: str,
        now: float,
        *,
        no_result_age_s: float,
        failed_age_s: float,
    ) -> bool:
        """根据历史状态决定当前是否应该再次尝试。"""
        row = self._db().execute(
            "SELECT status, last_attempt_at, subtitle_path FROM attempts WHERE media_path=? AND language=?",
            (media_path, language),
        ).fetchone()
        if not row:
            return True
        status, last_at, subtitle_path = row
        if status == "downloaded":
            # 文件还在就不再下载；被用户删除后允许补回
            return not (subtitle_path and os.path.exists(subtitle_path))
        elapsed = now - float(last_at or 0.0)
        if status == "no_result":
            return elapsed >= no_result_age_s
        if status == "failed":
            return elapsed >= failed_age_s
        return True

    # ------------------------------------------------------------------
    def _upsert_attempt(
        self,
        media_path: str,
        language: str,
        status: str,
        now: float,
        *,
        subtitle_path: Optional[str] = None,
        provider: str = "",
        error: Optional[str] = None,
    ) -> None:
        conn = self._db()
        with conn:
            conn.execute(
                """
                INSERT INTO attempts(media_path, language, status, attempts, last_attempt_at,
                                     subtitle_path, provider, error)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(media_path, language) DO UPDATE SET
                    status=excluded.status,
                    attempts=attempts + 1,
                    last_attempt_at=excluded.last_attempt_at,
                    subtitle_path=excluded.subtitle_path,
                    provider=excluded.provider,
                    error=excluded.error
                """,
                (media_path, language, status, now, subtitle_path, provider or "", (error or "")[:500] or None),
            )

    def record_no_result(self, media_path: str, language: str, now: float, *, provider: str = "") -> None:
        self._upsert_attempt(media_path, language, "no_result", now, provider=provider)

    def record_failed(self, media_path: str, language: str, now: float, *, provider: str = "", error: str = "") -> None:
        self._upsert_attempt(media_path, language, "failed", now, provider=provider, error=error)

    def record_downloaded(
        self,
        media_path: str,
        language: str,
        now: float,
        *,
        subtitle_path: str,
        provider: str,
        source_id: str = "",
        release: str = "",
        size: int = 0,
    ) -> None:
        conn = self._db()
        with conn:
            conn.execute(
                """
                INSERT INTO attempts(media_path, language, status, attempts, last_attempt_at,
                                     subtitle_path, provider, error)
                VALUES (?, ?, 'downloaded', 1, ?, ?, ?, NULL)
                ON CONFLICT(media_path, language) DO UPDATE SET
                    status='downloaded',
                    attempts=attempts + 1,
                    last_attempt_at=excluded.last_attempt_at,
                    subtitle_path=excluded.subtitle_path,
                    provider=excluded.provider,
                    error=NULL
                """,
                (media_path, language, now, subtitle_path, provider),
            )
            conn.execute(
                """
                INSERT INTO downloads(media_path, language, provider, source_id, release,
                                      subtitle_path, size_bytes, downloaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (media_path, language, provider, source_id or "", (release or "")[:500], subtitle_path, int(size), now),
            )
            self._mark_media_subtitle_conn(conn, media_path, language, now)

    @staticmethod
    def _mark_media_subtitle_conn(conn: sqlite3.Connection, media_path: str, language: str, now: float) -> None:
        """下载/录入字幕后更新媒体库快照：记录已有语言并移除对应缺失语言。"""
        row = conn.execute("SELECT existing_langs, missing_langs FROM media WHERE path=?", (media_path,)).fetchone()
        if not row:
            return
        existing = [x for x in (row[0] or "").split(",") if x]
        if language and language not in existing:
            existing.append(language)
        # 中文简/繁/粤互为替代：拿到任意一种后，其余中文目标语言一并不再缺失
        drop = {language}
        if language in ("zh-cn", "zh-tw", "zh-ca"):
            drop |= {"zh-cn", "zh-tw", "zh-ca"}
        missing = [x for x in (row[1] or "").split(",") if x and x not in drop]
        conn.execute(
            "UPDATE media SET existing_langs=?, missing_langs=?, updated_at=? WHERE path=?",
            (",".join(sorted(existing)), ",".join(missing), float(now), media_path),
        )

    # ------------------------------------------------------------------
    # 媒体库快照（供 Web 面板的“媒体库 / 缺失字幕”视图使用）
    # ------------------------------------------------------------------
    MEDIA_COLUMNS = [
        "path", "kind", "title", "original_title", "year", "season", "episode", "duration_ms",
        "emby_id", "meta_source", "existing_langs", "missing_langs", "unlabeled", "scan_id", "updated_at",
        "domestic",
    ]

    def replace_media_snapshot(self, rows: list[dict], scan_id: int, now: float) -> None:
        """用本次扫描结果刷新 media 表，并清理已不存在的旧条目（rows 为空时不清理，避免挂载异常清空快照）。"""
        if not rows:
            return
        payload = [
            (
                r["path"], r["kind"], r["title"], r.get("original_title"), r.get("year"), r.get("season"),
                r.get("episode"), r.get("duration_ms"), r.get("emby_id"), r.get("meta_source") or "local",
                r.get("existing_langs") or "", r.get("missing_langs") or "", 1 if r.get("unlabeled") else 0,
                int(scan_id), float(now), 1 if r.get("domestic") else 0,
            )
            for r in rows
        ]
        conn = self._db()
        with conn:
            conn.executemany(
                """
                INSERT INTO media(path, kind, title, original_title, year, season, episode, duration_ms,
                                  emby_id, meta_source, existing_langs, missing_langs, unlabeled, scan_id, updated_at, domestic)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    kind=excluded.kind, title=excluded.title, original_title=excluded.original_title,
                    year=excluded.year, season=excluded.season, episode=excluded.episode,
                    duration_ms=excluded.duration_ms, emby_id=excluded.emby_id, meta_source=excluded.meta_source,
                    existing_langs=excluded.existing_langs, missing_langs=excluded.missing_langs,
                    unlabeled=excluded.unlabeled, scan_id=excluded.scan_id, updated_at=excluded.updated_at,
                    domestic=excluded.domestic
                """,
                payload,
            )
            conn.execute("DELETE FROM media WHERE scan_id != ?", (int(scan_id),))

    def get_media_row(self, path: str) -> Optional[dict]:
        row = self._db().execute("SELECT * FROM media WHERE path=?", (path,)).fetchone()
        if not row:
            return None
        return dict(zip(self.MEDIA_COLUMNS, row))

    def record_run(self, started_at: float, finished_at: float, stats) -> None:
        """记录一轮同步的汇总，供 Web 面板查看历史（仅保留最近 200 轮）。"""
        conn = self._db()
        with conn:
            conn.execute(
                """
                INSERT INTO runs(started_at, finished_at, duration_s, scanned_items, skipped_existing,
                                 missing_items, downloaded, no_result, failed, deferred, retry_later,
                                 skipped_invalid, skipped_missing_file, provider_errors, emby_items)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(started_at), float(finished_at), float(getattr(stats, "duration_s", 0.0)),
                    int(stats.scanned_items), int(stats.skipped_existing), int(stats.missing_items),
                    int(stats.downloaded), int(stats.no_result), int(stats.failed), int(stats.deferred),
                    int(stats.retry_later), int(stats.skipped_invalid), int(stats.skipped_missing_file),
                    int(stats.provider_errors), int(stats.emby_items),
                ),
            )
            conn.execute(
                "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT 200)"
            )

    def recent_runs(self, limit: int = 20) -> list[dict]:
        rows = self._db().execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (max(1, min(int(limit), 200)),)
        ).fetchall()
        cols = [d[0] for d in self._db().execute("SELECT * FROM runs LIMIT 0").description or []]
        return [dict(zip(cols, r)) for r in rows]

    def list_attempt_keys_non_downloaded(self) -> set[tuple[str, str]]:
        rows = self._db().execute(
            "SELECT media_path, language FROM attempts WHERE status != 'downloaded'"
        ).fetchall()
        return {(r[0], r[1]) for r in rows}

    def reconcile_attempts(self, fulfilled: dict[tuple[str, str], Optional[str]]) -> int:
        """状态校对：把“无结果/失败”但当前已存在对应字幕的旧记录（升级前/其它工具写入）校正为 downloaded。

        fulfilled: {(media_path, language): 找到的字幕文件路径或 None}
        返回更新的记录数。不会改动下载历史与其它状态。
        """
        if not fulfilled:
            return 0
        conn = self._db()
        updated = 0
        with conn:
            rows = conn.execute(
                "SELECT media_path, language, subtitle_path FROM attempts WHERE status != 'downloaded'"
            ).fetchall()
            for media_path, language, old_path in rows:
                key = (media_path, language)
                if key not in fulfilled:
                    continue
                new_path = fulfilled[key] or old_path
                conn.execute(
                    "UPDATE attempts SET status='downloaded', subtitle_path=?, error=NULL "
                    "WHERE media_path=? AND language=?",
                    (new_path, media_path, language),
                )
                updated += 1
        return updated

    # ------------------------------------------------------------------
    # 字幕源熔断状态（如伪射手连续失败后冻结 24 小时）
    # ------------------------------------------------------------------
    def get_provider_state(self, provider: str) -> dict:
        row = self._db().execute(
            "SELECT consecutive_failures, frozen_until, last_error, updated_at FROM provider_state WHERE provider=?",
            (provider,),
        ).fetchone()
        if not row:
            return {"consecutive_failures": 0, "frozen_until": 0.0, "last_error": "", "updated_at": 0.0}
        return {
            "consecutive_failures": int(row[0] or 0),
            "frozen_until": float(row[1] or 0.0),
            "last_error": str(row[2] or ""),
            "updated_at": float(row[3] or 0.0),
        }

    def record_provider_failure(
        self, provider: str, now: float, error: str = "", *, threshold: int = 3, freeze_seconds: float = 24 * 3600.0
    ) -> dict:
        """记录一次字幕源失败；连续失败达到 threshold 后冻结 freeze_seconds 秒。"""
        conn = self._db()
        with conn:
            row = conn.execute(
                "SELECT consecutive_failures, frozen_until FROM provider_state WHERE provider=?",
                (provider,),
            ).fetchone()
            failures = int(row[0] or 0) + 1 if row else 1
            frozen_until = float(row[1] or 0.0) if row else 0.0
            if failures >= max(1, int(threshold)):
                frozen_until = float(now) + float(freeze_seconds)
            conn.execute(
                """
                INSERT INTO provider_state(provider, consecutive_failures, frozen_until, last_error, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    consecutive_failures=excluded.consecutive_failures,
                    frozen_until=excluded.frozen_until,
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at
                """,
                (provider, failures, frozen_until, (error or "")[:500], float(now)),
            )
        return {"consecutive_failures": failures, "frozen_until": frozen_until}

    def record_provider_success(self, provider: str, now: float) -> None:
        """字幕源调用成功：清零连续失败次数并解除冻结（没有失败记录时不写库）。"""
        conn = self._db()
        row = conn.execute(
            "SELECT consecutive_failures, frozen_until FROM provider_state WHERE provider=?",
            (provider,),
        ).fetchone()
        if not row or (int(row[0] or 0) == 0 and float(row[1] or 0.0) == 0.0):
            return
        with conn:
            conn.execute(
                "UPDATE provider_state SET consecutive_failures=0, frozen_until=0, last_error='', updated_at=? WHERE provider=?",
                (float(now), provider),
            )

    def reset_provider_state(self, provider: str) -> None:
        conn = self._db()
        with conn:
            conn.execute("DELETE FROM provider_state WHERE provider=?", (provider,))

    def totals(self) -> dict[str, int]:
        row = self._db().execute(
            "SELECT (SELECT COUNT(*) FROM downloads), (SELECT COUNT(*) FROM attempts)"
        ).fetchone()
        return {"downloads": int(row[0] or 0), "attempts": int(row[1] or 0)}
