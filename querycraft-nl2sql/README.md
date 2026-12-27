# QueryCraft — AI SQL Analytics Platform

QueryCraft is a FastAPI + SQLite Natural Language to SQL platform that converts plain-English questions into safe, read-only SQL queries, visualizes results, explains SQL clauses, corrects broken SQL, tracks persistent query history, and lets you inspect why specific records were excluded.

## Running Locally

On Windows, double-click `Launch_QueryCraft.bat`, or run:

```bash
pip install -r requirements.txt
python app.py
```

The app opens at `http://127.0.0.1:8000`.

## Key Capabilities

- **NL2SQL Engine (`engine/nl2sql.py`)**: Translates English questions into multi-table `SELECT` / `WITH` queries with `JOIN`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`, CTEs, subqueries, date calculations, and schema-derived query suggestions without hallucinating unrequested `WHERE` conditions.
- **Database Schema & Connectors (`engine/schema_inspector.py`, `engine/db_connector.py`)**: Auto-detects SQLite tables, columns, data types, primary/foreign keys, row counts, and quantiles, with an abstract connector layer prepared for PostgreSQL and MySQL.
- **Interactive SQL Editor & Error Correction (`engine/sql_helper.py`)**: Syntax highlighting, line numbers, auto-indentation, SQL formatting, clause-by-clause **Explain SQL**, and **Smart SQL Error Correction** (diagnoses errors and validates fixes before execution).
- **Interactive ER Diagram & Data Explorer (`static/app.js`)**: Zoomable, draggable ER diagram with table search and live row previews.
- **Automatic Charts & Exports (`engine/exporter.py`)**: Recommends and renders Bar, Line, Area, Pie, Doughnut, and Scatter charts (or skips charting when unsuitable), with CSV, Excel (`.xlsx`), JSON, clipboard, and chart PNG export.
- **Persistent History & Analytics (`engine/history_store.py`)**: SQLite-backed query history with search, reopen/re-run, delete/clear, and real execution analytics.
- **Why-Not? & What-If Debugger (`engine/why_not.py`)**: Diagnoses why excluded records failed `JOIN`/`WHERE`/`HAVING`/`LIMIT` checks and previews live threshold diffs.
- **Security (`engine/safety.py`, `app.py`)**: Read-only AST validation, `mode=ro` SQLite handles, query execution timeouts, parameterized queries, and strict upload validation.
