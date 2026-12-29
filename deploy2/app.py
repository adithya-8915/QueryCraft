"""FastAPI server and local browser launcher for QueryCraft NL2SQL Platform."""

import base64
import io
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from pathlib import Path
from typing import Annotated, Any, Optional

import pandas as pd
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.db_connector import (
    MySQLConnectorAdapter,
    PostgresConnectorAdapter,
    SQLiteConnector,
    available_drivers,
)
from engine.exporter import to_csv_bytes, to_xlsx_bytes
from engine.history_store import HistoryStore
from engine.nl2sql import (
    analyze_chart_suitability,
    generate_schema_suggestions,
    generate_sql,
)
from engine.safety import validate_readonly_sql, validate_sql_semantics
from engine.sample_dbs import SAMPLE_DATABASES, ensure_sample_databases
from engine.schema_inspector import SchemaGraph, inspect_schema
from engine.sql_helper import explain_sql_clauses, suggest_sql_fix
from engine.why_not import diagnose_why_not, find_excluded_and_near_misses, run_what_if_diff


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CUSTOM_DIR = DATA_DIR / "custom"
STATIC_DIR = BASE_DIR / "static"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB safety limit per uploaded file

CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
DB_PATHS: dict[str, Path] = ensure_sample_databases(DATA_DIR)
DB_META: dict[str, dict[str, Any]] = {k: {**v, "db_type": "sqlite"} for k, v in SAMPLE_DATABASES.items()}
SCHEMA_CACHE: dict[str, SchemaGraph] = {}
HISTORY = HistoryStore(DATA_DIR / "app_state.db")


def _scan_custom_dbs() -> None:
    for p in CUSTOM_DIR.glob("*.db"):
        db_id = f"custom_{p.stem}"
        if db_id not in DB_PATHS:
            DB_PATHS[db_id] = p
            DB_META[db_id] = {
                "id": db_id,
                "name": f"{p.stem} (Uploaded)",
                "filename": p.name,
                "db_type": "sqlite",
                "description": "Uploaded SQLite dataset.",
                "starter_prompts": [],
            }


_scan_custom_dbs()


def get_schema(db_id: str) -> SchemaGraph:
    if db_id not in DB_PATHS:
        raise HTTPException(status_code=404, detail=f"Database '{db_id}' not found.")
    if db_id not in SCHEMA_CACHE:
        SCHEMA_CACHE[db_id] = inspect_schema(DB_PATHS[db_id])
    return SCHEMA_CACHE[db_id]


def get_connector(db_id: str) -> SQLiteConnector:
    get_schema(db_id)
    return SQLiteConnector(DB_PATHS[db_id])


def _execute_ro_query(db_path: Path, sql: str, max_rows: int = 1000) -> dict[str, Any]:
    return SQLiteConnector(db_path).execute_readonly(sql, max_rows=max_rows, timeout_sec=3.0)


app = FastAPI(title="QueryCraft NL2SQL Platform", version="2.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class NL2SQLRequest(BaseModel):
    db_id: str
    prompt: str = Field(..., min_length=1, max_length=1000)
    prev_spec: Optional[dict[str, Any]] = None
    llm_config: Optional[dict[str, str]] = None


class ExecuteSQLRequest(BaseModel):
    db_id: str
    sql: str = Field(..., min_length=1)
    question: Optional[str] = None


class WhyNotRequest(BaseModel):
    db_id: str
    spec: dict[str, Any]
    entity_id: Any


class WhatIfRequest(BaseModel):
    db_id: str
    spec: dict[str, Any]
    baseline_rows: list[dict[str, Any]]
    overrides: dict[str, float]


class ExplainSQLRequest(BaseModel):
    db_id: str
    sql: str = Field(..., min_length=1)
    llm_config: Optional[dict[str, str]] = None


class FixSQLRequest(BaseModel):
    db_id: str
    sql: str = Field(..., min_length=1)
    error_message: str
    llm_config: Optional[dict[str, str]] = None


class ExportDataRequest(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    filename: str = "query_results"


class UploadedFileItem(BaseModel):
    filename: str
    content_base64: str


class UploadDatasetRequest(BaseModel):
    dataset_name: str = Field(..., min_length=1, max_length=60)
    files: list[UploadedFileItem] = Field(..., min_length=1)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content={"error": f"Server error: {type(exc).__name__}: {exc}", "path": str(request.url.path)},
    )


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def robots_txt() -> str:
    return "User-agent: *\nAllow: /\nSitemap: /sitemap.xml\n"


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request) -> Response:
    base_url = str(request.base_url).rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f'<url><loc>{base_url}/</loc><changefreq>weekly</changefreq><priority>1.0</priority></url>'
        '</urlset>'
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": "QueryCraft"}


@app.get("/api/databases")
def list_databases() -> dict[str, Any]:
    _scan_custom_dbs()
    return {"databases": list(DB_META.values())}


@app.get("/api/schema/{db_id}")
def get_database_schema(db_id: str) -> dict[str, Any]:
    schema = get_schema(db_id)
    meta = dict(DB_META.get(db_id, {}))
    meta["db_type"] = meta.get("db_type", "sqlite")
    meta["total_rows"] = sum(t.row_count for t in schema.tables.values())
    meta["table_count"] = len(schema.tables)
    meta["relationship_count"] = len(schema.edges)

    schema_suggestions = generate_schema_suggestions(schema)
    existing_starters = meta.get("starter_prompts") or []
    merged = list(dict.fromkeys([*existing_starters, *schema_suggestions]))[:8]
    meta["suggested_queries"] = merged

    return {"database": meta, "schema": schema.to_dict()}


@app.get("/api/table-preview/{db_id}/{table_name}")
def preview_table(
    db_id: str,
    table_name: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    conn = get_connector(db_id)
    try:
        return conn.preview_table(table_name, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except sqlite3.Error as exc:
        raise HTTPException(status_code=400, detail=f"Failed to preview table: {exc}")


@app.post("/api/nl2sql")
def run_nl2sql(req: NL2SQLRequest) -> dict[str, Any]:
    schema = get_schema(req.db_id)
    db_path = DB_PATHS[req.db_id]
    db_name = DB_META.get(req.db_id, {}).get("name", req.db_id)

    plan = generate_sql(req.prompt, schema, prev_spec=req.prev_spec, llm_config=req.llm_config)
    sql = plan["sql"]
    safety = validate_readonly_sql(sql, db_path)
    sem = plan.get("semantic_validation") or validate_sql_semantics(sql, schema)
    safety.semantic_issues = sem.get("issues", [])
    safety.warnings.extend(sem.get("warnings", []))
    if safety.safe and safety.semantic_issues:
        safety.safe = False
        safety.reason = "Semantic validation failed: " + "; ".join(safety.semantic_issues)
    if not safety.safe:
        HISTORY.record(
            question=req.prompt,
            sql_query=sql,
            status="blocked",
            execution_time_ms=0.0,
            row_count=0,
            db_id=req.db_id,
            db_name=db_name,
            error_message=safety.reason,
        )
        return {
            **plan,
            "safety": safety.to_dict(),
            "error": safety.reason,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "chart_info": analyze_chart_suitability([], []),
            "why_not_candidates": {"excluded": [], "near_misses": []},
        }

    try:
        exec_res = _execute_ro_query(db_path, sql)
    except sqlite3.Error as exc:
        err_msg = str(exc)
        HISTORY.record(
            question=req.prompt,
            sql_query=sql,
            status="error",
            execution_time_ms=0.0,
            row_count=0,
            db_id=req.db_id,
            db_name=db_name,
            error_message=err_msg,
        )
        return {
            **plan,
            "safety": safety.to_dict(),
            "error": err_msg,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "chart_info": analyze_chart_suitability([], []),
            "why_not_candidates": {"excluded": [], "near_misses": []},
        }

    HISTORY.record(
        question=req.prompt,
        sql_query=sql,
        status="success",
        execution_time_ms=exec_res["latency_ms"],
        row_count=exec_res["row_count"],
        db_id=req.db_id,
        db_name=db_name,
    )

    candidates = (
        find_excluded_and_near_misses(db_path, schema, plan["spec"], exec_res["rows"])
        if plan.get("spec") and not plan["spec"].get("is_cte_fanout")
        else {"excluded": [], "near_misses": []}
    )
    chart_info = analyze_chart_suitability(exec_res["columns"], exec_res["rows"])
    return {
        **plan,
        **exec_res,
        "safety": safety.to_dict(),
        "chart_info": chart_info,
        "why_not_candidates": candidates,
    }


@app.post("/api/execute")
def execute_custom_sql(req: ExecuteSQLRequest) -> dict[str, Any]:
    get_schema(req.db_id)
    db_path = DB_PATHS[req.db_id]
    db_name = DB_META.get(req.db_id, {}).get("name", req.db_id)
    q_label = req.question.strip() if req.question else "(Custom SQL)"

    safety = validate_readonly_sql(req.sql, db_path)
    if not safety.safe:
        status = "blocked" if safety.complexity == "BLOCKED" else "error"
        HISTORY.record(
            question=q_label,
            sql_query=req.sql,
            status=status,
            execution_time_ms=0.0,
            row_count=0,
            db_id=req.db_id,
            db_name=db_name,
            error_message=safety.reason,
        )
        return {
            "sql": req.sql,
            "safety": safety.to_dict(),
            "error": safety.reason,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "chart_info": analyze_chart_suitability([], []),
        }

    try:
        exec_res = _execute_ro_query(db_path, req.sql)
    except sqlite3.Error as exc:
        err_msg = str(exc)
        HISTORY.record(
            question=q_label,
            sql_query=req.sql,
            status="error",
            execution_time_ms=0.0,
            row_count=0,
            db_id=req.db_id,
            db_name=db_name,
            error_message=err_msg,
        )
        return {
            "sql": req.sql,
            "safety": safety.to_dict(),
            "error": err_msg,
            "columns": [],
            "rows": [],
            "row_count": 0,
            "chart_info": analyze_chart_suitability([], []),
        }

    HISTORY.record(
        question=q_label,
        sql_query=req.sql,
        status="success",
        execution_time_ms=exec_res["latency_ms"],
        row_count=exec_res["row_count"],
        db_id=req.db_id,
        db_name=db_name,
    )
    return {
        "sql": req.sql,
        "safety": safety.to_dict(),
        "chart_info": analyze_chart_suitability(exec_res["columns"], exec_res["rows"]),
        **exec_res,
    }


@app.post("/api/explain-sql")
def explain_sql(req: ExplainSQLRequest) -> dict[str, Any]:
    schema = get_schema(req.db_id)
    return explain_sql_clauses(req.sql, schema, llm_config=req.llm_config)


@app.post("/api/fix-sql")
def fix_sql(req: FixSQLRequest) -> dict[str, Any]:
    schema = get_schema(req.db_id)
    return suggest_sql_fix(req.sql, req.error_message, schema, DB_PATHS[req.db_id], llm_config=req.llm_config)


@app.post("/api/why-not")
def run_why_not(req: WhyNotRequest) -> dict[str, Any]:
    return diagnose_why_not(DB_PATHS[req.db_id], get_schema(req.db_id), req.spec, req.entity_id)


@app.post("/api/what-if")
def run_what_if(req: WhatIfRequest) -> dict[str, Any]:
    return run_what_if_diff(
        DB_PATHS[req.db_id], get_schema(req.db_id), req.spec, req.baseline_rows, req.overrides
    )


class BookmarkRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=100)
    sql_query: str = Field(..., min_length=1)
    db_id: str
    question: str = ""
    tag: str = ""


class ExternalDBConnectRequest(BaseModel):
    db_type: str = Field(..., pattern="^(postgresql|mysql)$")
    name: str = Field(..., min_length=1, max_length=60)
    host: str = "localhost"
    port: int = 5432
    database: str = ""
    user: str = ""
    password: str = ""
    dsn: str = ""


@app.get("/api/drivers")
def get_drivers() -> dict[str, bool]:
    return available_drivers()


@app.get("/api/bookmarks")
def list_bookmarks(search: str = "") -> dict[str, Any]:
    return {"bookmarks": HISTORY.list_bookmarks(search=search)}


@app.post("/api/bookmarks")
def create_bookmark(req: BookmarkRequest) -> dict[str, Any]:
    db_name = DB_META.get(req.db_id, {}).get("name", req.db_id)
    bm = HISTORY.save_bookmark(
        title=req.title,
        sql_query=req.sql_query,
        db_id=req.db_id,
        db_name=db_name,
        question=req.question,
        tag=req.tag,
    )
    return {"bookmark": bm}


@app.delete("/api/bookmarks/{bookmark_id}")
def delete_bookmark(bookmark_id: int) -> dict[str, Any]:
    if not HISTORY.delete_bookmark(bookmark_id):
        raise HTTPException(status_code=404, detail="Bookmark not found.")
    return {"deleted": True, "id": bookmark_id}


@app.post("/api/connect-db")
def connect_external_db(req: ExternalDBConnectRequest) -> dict[str, Any]:
    try:
        if req.db_type == "postgresql":
            dsn = req.dsn.strip() or f"postgresql://{req.user}:{req.password}@{req.host}:{req.port}/{req.database}"
            adapter = PostgresConnectorAdapter(dsn)
            tables = adapter.test_connection()
        else:
            adapter = MySQLConnectorAdapter(req.host, req.port, req.user, req.password, req.database)
            tables = adapter.test_connection()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Connection failed: {exc}")

    return {"connected": True, "db_type": req.db_type, "name": req.name, "tables": tables}


@app.get("/api/history")
def list_history(search: str = "", limit: Annotated[int, Query(ge=1, le=500)] = 100) -> dict[str, Any]:
    return {"entries": HISTORY.list_entries(search=search, limit=limit)}


@app.delete("/api/history/{entry_id}")
def delete_history_entry(entry_id: int) -> dict[str, Any]:
    deleted = HISTORY.delete_entry(entry_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="History entry not found.")
    return {"deleted": True, "id": entry_id}


@app.delete("/api/history")
def clear_history() -> dict[str, Any]:
    count = HISTORY.clear_all()
    return {"cleared": count}


@app.get("/api/analytics")
def get_analytics(db_id: Optional[str] = None) -> dict[str, Any]:
    stats = HISTORY.get_analytics()
    active_db_info = None
    if db_id and db_id in DB_PATHS:
        schema = get_schema(db_id)
        meta = DB_META.get(db_id, {})
        active_db_info = {
            "id": db_id,
            "name": meta.get("name", db_id),
            "db_type": meta.get("db_type", "sqlite"),
            "table_count": len(schema.tables),
            "relationship_count": len(schema.edges),
            "total_rows": sum(t.row_count for t in schema.tables.values()),
        }
    return {**stats, "database": active_db_info}


@app.post("/api/export/xlsx")
def export_xlsx(req: ExportDataRequest) -> Response:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", req.filename).strip("_") or "query_results"
    xlsx_bytes = to_xlsx_bytes(req.columns, req.rows)
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.xlsx"'},
    )


@app.post("/api/export/csv")
def export_csv(req: ExportDataRequest) -> Response:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", req.filename).strip("_") or "query_results"
    csv_bytes = to_csv_bytes(req.columns, req.rows)
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.csv"'},
    )


@app.post("/api/upload")
def upload_dataset(req: UploadDatasetRequest) -> dict[str, Any]:
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", req.dataset_name.strip().lower()).strip("_") or f"ds_{int(time.time())}"
    db_path = (CUSTOM_DIR / f"{slug}.db").resolve()
    # Prevent path traversal outside CUSTOM_DIR
    if db_path.parent != CUSTOM_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid dataset name.")

    base_name0 = Path(req.files[0].filename).name
    ext0 = Path(base_name0).suffix.lower()
    if ext0 in (".db", ".sqlite", ".sqlite3"):
        try:
            raw = base64.b64decode(req.files[0].content_base64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid base64 payload.")
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="Uploaded file exceeds 25 MB limit.")
        if not raw.startswith(b"SQLite format 3\x00"):
            raise HTTPException(status_code=400, detail="File is not a valid SQLite 3 database.")
        db_path.write_bytes(raw)
        # Integrity check on uploaded SQLite file
        try:
            chk = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            chk.execute("SELECT name FROM sqlite_master WHERE type='table' LIMIT 1").fetchall()
            chk.close()
        except sqlite3.Error:
            db_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Uploaded SQLite database is corrupted or unreadable.")
    else:
        if db_path.exists():
            db_path.unlink()
        conn = sqlite3.connect(db_path)
        try:
            for item in req.files:
                clean_filename = Path(item.filename).name
                ext = Path(clean_filename).suffix.lower()
                if ext != ".csv":
                    raise HTTPException(status_code=400, detail=f"Unsupported file '{ext}'. Upload .csv or .db/.sqlite.")
                raw_bytes = base64.b64decode(item.content_base64, validate=True)
                if len(raw_bytes) > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=400, detail=f"File '{clean_filename}' exceeds 25 MB limit.")
                df = pd.read_csv(io.BytesIO(raw_bytes))
                tbl_name = re.sub(r"[^a-zA-Z0-9_]+", "_", Path(clean_filename).stem.lower()).strip("_") or "table_1"
                df.columns = [re.sub(r"[^a-zA-Z0-9_]+", "_", str(c).strip().lower()).strip("_") or f"col_{i}" for i, c in enumerate(df.columns)]
                df.to_sql(tbl_name, conn, if_exists="replace", index=False)
            conn.commit()
        except HTTPException:
            conn.close()
            db_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            conn.close()
            db_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"Failed to parse CSV: {exc}")
        conn.close()

    db_id = f"custom_{slug}"
    DB_PATHS[db_id] = db_path
    SCHEMA_CACHE.pop(db_id, None)
    schema = get_schema(db_id)

    suggestions = generate_schema_suggestions(schema)
    DB_META[db_id] = {
        "id": db_id,
        "name": f"{req.dataset_name.strip()} (Uploaded)",
        "filename": db_path.name,
        "db_type": "sqlite",
        "description": f"Uploaded dataset ({len(schema.tables)} table(s)).",
        "starter_prompts": suggestions,
    }
    return {"db_id": db_id, "database": DB_META[db_id], "schema": schema.to_dict()}


@app.get("/api/download-project")
def download_project_zip() -> StreamingResponse:
    buf = io.BytesIO()
    skip_dirs = {"__pycache__", ".pytest_cache", ".git", "custom"}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in BASE_DIR.rglob("*"):
            if path.is_dir() or any(part in skip_dirs for part in path.parts) or path.suffix in (".pyc", ".zip"):
                continue
            if path.name == "app_state.db":
                continue
            zf.write(path, (Path("querycraft-nl2sql") / path.relative_to(BASE_DIR)).as_posix())
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="QueryCraft_NL2SQL_Project.zip"'},
    )


def _pick_free_port(start: int = 8000, end: int = 8020) -> int:
    import socket

    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


if __name__ == "__main__":
    import uvicorn

    os.chdir(BASE_DIR)
    env_port = os.environ.get("PORT")
    if env_port:
        # Cloud deployment mode (Render / Railway / Cloud Run / Docker)
        uvicorn.run(app, host="0.0.0.0", port=int(env_port), log_level="info")
    else:
        port = _pick_free_port()
        url = f"http://127.0.0.1:{port}"
        print(f"\n  QueryCraft running at {url}\n")
        print("  Keep this window open while using QueryCraft in your browser.\n")
        try:
            threading.Thread(target=lambda: (time.sleep(1.2), webbrowser.open(url)), daemon=True).start()
            uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
        except Exception as exc:
            print(f"\nFailed to start QueryCraft: {exc}")
            try:
                input("Press Enter to exit...")
            except EOFError:
                pass
