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

    def totals(self) -> dict[str, int]:
        row = self._db().execute(
            "SELECT (SELECT COUNT(*) FROM downloads), (SELECT COUNT(*) FROM attempts)"
        ).fetchone()
        return {"downloads": int(row[0] or 0), "attempts": int(row[1] or 0)}
