"""Database connector abstraction for SQLite, PostgreSQL, and MySQL."""

import importlib.util
import sqlite3
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


def available_drivers() -> dict[str, bool]:
    return {
        "sqlite": True,
        "postgresql": importlib.util.find_spec("psycopg") is not None or importlib.util.find_spec("psycopg2") is not None,
        "mysql": importlib.util.find_spec("pymysql") is not None,
    }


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
    """Read-only PostgreSQL connector (requires optional psycopg or psycopg2)."""

    db_type = "postgresql"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _connect(self):
        if importlib.util.find_spec("psycopg") is not None:
            import psycopg
            return psycopg.connect(self.dsn, autocommit=True)
        if importlib.util.find_spec("psycopg2") is not None:
            import psycopg2
            conn = psycopg2.connect(self.dsn)
            conn.set_session(readonly=True, autocommit=True)
            return conn
        raise RuntimeError("PostgreSQL driver not installed. Run: pip install psycopg[binary]")

    def test_connection(self) -> list[str]:
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name")
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(f"SET statement_timeout = {int(timeout_sec * 1000)}")
            cur.execute(sql.rstrip(";"))
            fetched = cur.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            if truncated:
                fetched = fetched[:max_rows]
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(columns, r)) for r in fetched]
        finally:
            conn.close()
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
            valid = {r[0] for r in cur.fetchall()}
            if table_name not in valid:
                raise ValueError(f"Table '{table_name}' does not exist.")
            cur.execute(f'SELECT COUNT(*) FROM "{table_name}"')
            total = int(cur.fetchone()[0])
            cur.execute(f'SELECT * FROM "{table_name}" LIMIT %s OFFSET %s', (limit, offset))
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(columns, r)) for r in cur.fetchall()]
        finally:
            conn.close()
        return {"table": table_name, "columns": columns, "rows": rows, "total_rows": total}


class MySQLConnectorAdapter(DatabaseConnector):
    """Read-only MySQL connector (requires optional pymysql)."""

    db_type = "mysql"

    def __init__(self, host: str, port: int, user: str, password: str, database: str) -> None:
        self.cfg = {"host": host, "port": port, "user": user, "password": password, "database": database}

    def _connect(self):
        if importlib.util.find_spec("pymysql") is None:
            raise RuntimeError("MySQL driver not installed. Run: pip install pymysql")
        import pymysql
        return pymysql.connect(**self.cfg, connect_timeout=5, read_timeout=5)

    def test_connection(self) -> list[str]:
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SHOW TABLES")
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def execute_readonly(self, sql: str, max_rows: int = 1000, timeout_sec: float = 3.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql.rstrip(";"))
            fetched = cur.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            if truncated:
                fetched = fetched[:max_rows]
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(columns, r)) for r in fetched]
        finally:
            conn.close()
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def preview_table(self, table_name: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SHOW TABLES")
            valid = {r[0] for r in cur.fetchall()}
            if table_name not in valid:
                raise ValueError(f"Table '{table_name}' does not exist.")
            cur.execute(f"SELECT COUNT(*) FROM `{table_name}`")
            total = int(cur.fetchone()[0])
            cur.execute(f"SELECT * FROM `{table_name}` LIMIT %s OFFSET %s", (limit, offset))
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(columns, r)) for r in cur.fetchall()]
        finally:
            conn.close()
        return {"table": table_name, "columns": columns, "rows": rows, "total_rows": total}
