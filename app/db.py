"""SQLite storage layer for Instapaper backlog picker."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT UNIQUE,
    source TEXT NOT NULL DEFAULT 'demo',
    account_id INTEGER,
    account_label TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL DEFAULT '',
    content_html TEXT NOT NULL DEFAULT '',
    word_count INTEGER,
    reading_minutes REAL,
    folder TEXT NOT NULL DEFAULT 'unread',
    tags TEXT NOT NULL DEFAULT '[]',
    progress REAL NOT NULL DEFAULT 0.0,
    saved_at INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unread', -- unread | archived | snoozed
    snoozed_until INTEGER NOT NULL DEFAULT 0,
    last_recommended_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_reading_minutes ON articles(reading_minutes);
CREATE INDEX IF NOT EXISTS idx_articles_url ON articles(url);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id INTEGER,
    action TEXT NOT NULL, -- recommended | opened | archived | snoozed
    created_at INTEGER NOT NULL,
    FOREIGN KEY(article_id) REFERENCES articles(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'api_v2',
    credential TEXT NOT NULL,
    last_sync_at INTEGER NOT NULL DEFAULT 0,
    last_sync_status TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT 0
);
"""

DEFAULT_SETTINGS = {
    "open_mode": "ask_time",          # "ask_time" | "instant"
    "default_minutes": "15",
    "wpm": "230",
    "source_type": "demo",            # "demo" | "api_v2" | "rss" | "csv"
    "api_token": "",
    "rss_url": "",
    "last_sync_at": "0",
    "last_sync_status": "Never synced",
    "theme": "paper",                 # "paper" | "sepia" | "night"
}


class Database:
    """Thread-safe lightweight SQLite wrapper for low-RAM deployments."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe migrations for existing databases
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(articles)").fetchall()
            }
            if "account_id" not in cols:
                conn.execute("ALTER TABLE articles ADD COLUMN account_id INTEGER")
            if "account_label" not in cols:
                conn.execute("ALTER TABLE articles ADD COLUMN account_label TEXT NOT NULL DEFAULT ''")
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (key, value),
                )
            # Migrate legacy single api_token into accounts table once
            acc_count = conn.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()["c"]
            tok_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'api_token'"
            ).fetchone()
            if acc_count == 0 and tok_row and tok_row["value"]:
                now = int(time.time())
                cur = conn.execute(
                    "INSERT INTO accounts (label, source_type, credential, last_sync_at, last_sync_status, created_at) "
                    "VALUES (?, 'api_v2', ?, ?, 'Migrated existing token', ?)",
                    ("Account 1", tok_row["value"], now, now),
                )
                conn.execute(
                    "UPDATE articles SET account_id = ?, account_label = ? "
                    "WHERE source = 'api_v2' AND account_id IS NULL",
                    (int(cur.lastrowid), "Account 1"),
                )
            conn.commit()

    def get_settings(self) -> dict[str, str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        result = dict(DEFAULT_SETTINGS)
        for row in rows:
            result[row["key"]] = row["value"]
        return result

    def update_settings(self, updates: dict[str, Any]) -> dict[str, str]:
        with self._lock, self._connect() as conn:
            for key, value in updates.items():
                if key in DEFAULT_SETTINGS:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(value)),
                    )
            conn.commit()
        return self.get_settings()

    def upsert_article(self, item: dict[str, Any]) -> int:
        now = int(time.time())
        external_id = item.get("external_id") or f"url:{item['url']}"
        account_id = item.get("account_id")
        account_label = item.get("account_label") or ""
        tags_json = json.dumps(item.get("tags") or [])
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, status, word_count, reading_minutes, content_html "
                "FROM articles WHERE external_id = ? OR (url = ? AND (account_id IS ? OR account_id IS NULL))",
                (external_id, item["url"], account_id),
            ).fetchone()

            if existing:
                word_count = item.get("word_count") or existing["word_count"]
                reading_minutes = item.get("reading_minutes") or existing["reading_minutes"]
                content_html = item.get("content_html") or existing["content_html"]
                status = item.get("status") or existing["status"]
                conn.execute(
                    """
                    UPDATE articles SET
                        external_id = COALESCE(?, external_id),
                        source = ?,
                        account_id = COALESCE(?, account_id),
                        account_label = CASE WHEN ? != '' THEN ? ELSE account_label END,
                        title = ?,
                        domain = ?,
                        excerpt = CASE WHEN ? != '' THEN ? ELSE excerpt END,
                        content_html = ?,
                        word_count = ?,
                        reading_minutes = ?,
                        folder = ?,
                        tags = ?,
                        progress = COALESCE(?, progress),
                        saved_at = CASE WHEN ? > 0 THEN ? ELSE saved_at END,
                        status = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        external_id,
                        item.get("source", "manual"),
                        account_id,
                        account_label,
                        account_label,
                        item["title"],
                        item.get("domain", ""),
                        item.get("excerpt", ""),
                        item.get("excerpt", ""),
                        content_html,
                        word_count,
                        reading_minutes,
                        item.get("folder", "unread"),
                        tags_json,
                        item.get("progress"),
                        item.get("saved_at", 0),
                        item.get("saved_at", 0),
                        status,
                        now,
                        existing["id"],
                    ),
                )
                conn.commit()
                return int(existing["id"])

            cur = conn.execute(
                """
                INSERT INTO articles (
                    external_id, source, account_id, account_label, url, title, domain, excerpt,
                    content_html, word_count, reading_minutes, folder,
                    tags, progress, saved_at, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    external_id,
                    item.get("source", "manual"),
                    account_id,
                    account_label,
                    item["url"],
                    item["title"],
                    item.get("domain", ""),
                    item.get("excerpt", ""),
                    item.get("content_html", ""),
                    item.get("word_count"),
                    item.get("reading_minutes"),
                    item.get("folder", "unread"),
                    tags_json,
                    float(item.get("progress") or 0.0),
                    int(item.get("saved_at") or now),
                    item.get("status", "unread"),
                    now,
                    now,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def get_article(self, article_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM articles WHERE id = ?", (article_id,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_articles(
        self,
        status: str | None = "unread",
        search: str = "",
        max_minutes: float | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        now = int(time.time())
        clauses: list[str] = []
        params: list[Any] = []

        if status == "unread":
            clauses.append("(status = 'unread' OR (status = 'snoozed' AND snoozed_until <= ?))")
            params.append(now)
        elif status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if search:
            clauses.append("(LOWER(title) LIKE ? OR LOWER(domain) LIKE ? OR LOWER(excerpt) LIKE ?)")
            q = f"%{search.lower()}%"
            params.extend([q, q, q])

        if max_minutes is not None:
            clauses.append("(reading_minutes IS NOT NULL AND reading_minutes <= ?)")
            params.append(max_minutes)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM articles {where} ORDER BY saved_at DESC, id DESC LIMIT ?"
        params.append(limit)

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def list_articles_missing_estimate(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM articles
                WHERE status = 'unread' AND reading_minutes IS NULL
                ORDER BY saved_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def update_article_content(
        self,
        article_id: int,
        content_html: str,
        excerpt: str,
        word_count: int,
        reading_minutes: float,
    ) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE articles SET
                    content_html = CASE WHEN ? != '' THEN ? ELSE content_html END,
                    excerpt = CASE WHEN ? != '' THEN ? ELSE excerpt END,
                    word_count = ?,
                    reading_minutes = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    content_html,
                    content_html,
                    excerpt,
                    excerpt,
                    word_count,
                    reading_minutes,
                    now,
                    article_id,
                ),
            )
            conn.commit()

    def mark_status(
        self, article_id: int, status: str, snoozed_until: int = 0
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE articles SET status = ?, snoozed_until = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, snoozed_until, now, article_id),
            )
            conn.execute(
                "INSERT INTO reading_log (article_id, action, created_at) VALUES (?, ?, ?)",
                (article_id, status, now),
            )
            conn.commit()
        return self.get_article(article_id)

    def mark_recommended(self, article_id: int) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE articles SET last_recommended_at = ? WHERE id = ?",
                (now, article_id),
            )
            conn.execute(
                "INSERT INTO reading_log (article_id, action, created_at) VALUES (?, 'recommended', ?)",
                (article_id, now),
            )
            conn.commit()

    def clear_source(self, source: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM articles WHERE source = ?", (source,))
            conn.commit()

    def get_stats(self) -> dict[str, Any]:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            unread_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS count,
                    COALESCE(SUM(reading_minutes), 0) AS known_minutes,
                    SUM(CASE WHEN reading_minutes IS NULL THEN 1 ELSE 0 END) AS unknown_count,
                    SUM(CASE WHEN reading_minutes <= 6 THEN 1 ELSE 0 END) AS quick_count,
                    SUM(CASE WHEN reading_minutes > 6 AND reading_minutes <= 16 THEN 1 ELSE 0 END) AS medium_count,
                    SUM(CASE WHEN reading_minutes > 16 THEN 1 ELSE 0 END) AS deep_count
                FROM articles
                WHERE status = 'unread' OR (status = 'snoozed' AND snoozed_until <= ?)
                """,
                (now,),
            ).fetchone()
            archived_count = conn.execute(
                "SELECT COUNT(*) AS count FROM articles WHERE status = 'archived'"
            ).fetchone()["count"]
            read_week = conn.execute(
                "SELECT COUNT(*) AS count FROM reading_log WHERE action = 'archived' AND created_at >= ?",
                (now - 7 * 86400,),
            ).fetchone()["count"]

        return {
            "unread_count": int(unread_row["count"] or 0),
            "known_minutes": round(float(unread_row["known_minutes"] or 0), 1),
            "unknown_count": int(unread_row["unknown_count"] or 0),
            "quick_count": int(unread_row["quick_count"] or 0),
            "medium_count": int(unread_row["medium_count"] or 0),
            "deep_count": int(unread_row["deep_count"] or 0),
            "archived_count": int(archived_count or 0),
            "read_this_week": int(read_week or 0),
        }

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.label, a.source_type, a.credential, a.last_sync_at, a.last_sync_status,
                       COUNT(CASE WHEN art.status = 'unread' THEN 1 END) AS unread_count
                FROM accounts a
                LEFT JOIN articles art ON art.account_id = a.id
                GROUP BY a.id
                ORDER BY a.id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_account(
        self,
        label: str,
        credential: str,
        source_type: str = "api_v2",
        account_id: int | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        clean_label = label.strip() or "Instapaper"
        clean_cred = credential.strip()
        with self._lock, self._connect() as conn:
            existing = None
            if account_id is not None:
                existing = conn.execute(
                    "SELECT id FROM accounts WHERE id = ?", (account_id,)
                ).fetchone()
            if not existing:
                existing = conn.execute(
                    "SELECT id FROM accounts WHERE credential = ? OR LOWER(label) = LOWER(?)",
                    (clean_cred, clean_label),
                ).fetchone()

            if existing:
                acc_id = int(existing["id"])
                conn.execute(
                    "UPDATE accounts SET label = ?, credential = ?, source_type = ? WHERE id = ?",
                    (clean_label, clean_cred, source_type, acc_id),
                )
                conn.execute(
                    "UPDATE articles SET account_label = ? WHERE account_id = ?",
                    (clean_label, acc_id),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO accounts (label, source_type, credential, created_at) VALUES (?, ?, ?, ?)",
                    (clean_label, source_type, clean_cred, now),
                )
                acc_id = int(cur.lastrowid)
            conn.commit()
        return self.get_account(acc_id)  # type: ignore[return-value]

    def update_account_sync(self, account_id: int, status_msg: str) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE accounts SET last_sync_at = ?, last_sync_status = ? WHERE id = ?",
                (now, status_msg, account_id),
            )
            conn.commit()

    def delete_account(self, account_id: int, remove_articles: bool = True) -> None:
        with self._lock, self._connect() as conn:
            if remove_articles:
                conn.execute("DELETE FROM articles WHERE account_id = ?", (account_id,))
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            conn.commit()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except json.JSONDecodeError:
            d["tags"] = []
        return d
