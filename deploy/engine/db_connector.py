"""Database connector abstraction with SQLite execution timeouts and future MySQL/PostgreSQL adapters."""

import sqlite3
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


class DatabaseConnector(ABC):
    db_type: str = "unknown"

    @abstractmethod
    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        raise NotImplementedError


class SQLiteConnector(DatabaseConnector):
    db_type = "sqlite"

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        deadline = t0 + timeout_sec
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.set_progress_handler(lambda: 1 if time.perf_counter() > deadline else 0, 10000)
        try:
            cur = conn.cursor()
            cur.execute(sql.rstrip(";"))
            fetched = cur.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            if truncated:
                fetched = fetched[:max_rows]
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(r) for r in fetched]
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()

        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # Verify table name exists before interpolating identifier
            valid = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            if table_name not in valid:
                raise ValueError(f"Table '{table_name}' does not exist.")
            total = int(conn.execute(f'SELECT COUNT(*) FROM "{table_name}"').fetchone()[0])
            cur = conn.execute(f'SELECT * FROM "{table_name}" LIMIT ? OFFSET ?', (limit, offset))
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
        return {"table": table_name, "columns": columns, "rows": rows, "total_rows": total}


class PostgresConnectorAdapter(DatabaseConnector):
    """Prepared adapter interface for future PostgreSQL support."""

    db_type = "postgresql"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        raise NotImplementedError("PostgreSQL driver (psycopg) is not configured in this local build.")

    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        raise NotImplementedError("PostgreSQL driver (psycopg) is not configured in this local build.")


class MySQLConnectorAdapter(DatabaseConnector):
    """Prepared adapter interface for future MySQL support."""

    db_type = "mysql"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        raise NotImplementedError("MySQL driver (pymysql) is not configured in this local build.")

    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        raise NotImplementedError("MySQL driver (pymysql) is not configured in this local build.")
