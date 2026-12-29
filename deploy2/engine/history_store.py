"""Persistent SQLite storage for query history and dashboard analytics."""

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


class HistoryStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS query_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    question TEXT NOT NULL,
                    sql_query TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_message TEXT DEFAULT '',
                    execution_time_ms REAL DEFAULT 0.0,
                    row_count INTEGER DEFAULT 0,
                    db_id TEXT NOT NULL,
                    db_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS saved_queries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    tag TEXT DEFAULT '',
                    question TEXT DEFAULT '',
                    sql_query TEXT NOT NULL,
                    db_id TEXT NOT NULL,
                    db_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record(
        self,
        question: str,
        sql_query: str,
        status: str,
        execution_time_ms: float,
        row_count: int,
        db_id: str,
        db_name: str,
        error_message: str = "",
    ) -> int:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO query_history
                    (question, sql_query, status, error_message, execution_time_ms, row_count, db_id, db_name, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (question, sql_query, status, error_message, round(execution_time_ms, 2), row_count, db_id, db_name, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def list_entries(self, search: str = "", limit: int = 100) -> list[dict[str, Any]]:
        q = f"%{search.strip()}%"
        with self._connect() as conn:
            if search.strip():
                rows = conn.execute(
                    """
                    SELECT * FROM query_history
                    WHERE question LIKE ? OR sql_query LIKE ? OR db_name LIKE ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (q, q, q, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM query_history ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def delete_entry(self, entry_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM query_history WHERE id = ?", (entry_id,))
            conn.commit()
            return cur.rowcount > 0

    def clear_all(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM query_history")
            conn.commit()
            return cur.rowcount

    def get_analytics(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_queries,
                    SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS successful_queries,
                    SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS failed_queries,
                    ROUND(AVG(CASE WHEN status = 'success' THEN execution_time_ms END), 2) AS avg_execution_time_ms
                FROM query_history
                """
            ).fetchone()
            recent = conn.execute(
                "SELECT * FROM query_history ORDER BY id DESC LIMIT 10"
            ).fetchall()

        total = int(row["total_queries"] or 0)
        succ = int(row["successful_queries"] or 0)
        fail = int(row["failed_queries"] or 0)
        avg_ms = float(row["avg_execution_time_ms"] or 0.0)
        return {
            "total_queries": total,
            "successful_queries": succ,
            "failed_queries": fail,
            "success_rate_pct": round((succ / total) * 100.0, 1) if total else 0.0,
            "avg_execution_time_ms": avg_ms,
            "recent_queries": [dict(r) for r in recent],
        }

    def save_bookmark(
        self,
        title: str,
        sql_query: str,
        db_id: str,
        db_name: str,
        question: str = "",
        tag: str = "",
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO saved_queries (title, tag, question, sql_query, db_id, db_name, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (title.strip(), tag.strip(), question.strip(), sql_query.strip(), db_id, db_name, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM saved_queries WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_bookmarks(self, search: str = "") -> list[dict[str, Any]]:
        q = f"%{search.strip()}%"
        with self._connect() as conn:
            if search.strip():
                rows = conn.execute(
                    """
                    SELECT * FROM saved_queries
                    WHERE title LIKE ? OR tag LIKE ? OR question LIKE ? OR sql_query LIKE ?
                    ORDER BY id DESC
                    """,
                    (q, q, q, q),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM saved_queries ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def delete_bookmark(self, bookmark_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM saved_queries WHERE id = ?", (bookmark_id,))
            conn.commit()
            return cur.rowcount > 0
