# QueryCraft — Natural Language to SQL Analytics Platform

Convert plain-English questions into safe, verified SQLite queries — with interactive ER diagrams, automatic charts, Excel exports, persistent query history, SQL explanations, and a **"Why-Not?" Record Debugger** that explains why missing records were excluded.

**Live Demo:** https://n2sql-713p.onrender.com/

---

## Features

- **Natural Language to SQL (`engine/nl2sql.py`)**
  - Runs **100% locally** with zero API keys required (optional OpenAI-compatible LLM key supported in **Settings**).
  - Supports multi-table `JOIN` / `LEFT JOIN`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`, CTEs (`WITH`), subqueries (`NOT IN`), date filters, and multi-value negations (`NOT IN ('cancelled', 'returned')`).
  - Automatically separates independent 1-to-many child aggregations into pre-aggregated CTEs so joins (e.g., `reviews` + `order_items`) never duplicate sums or counts.
  - Calibrates subjective filters (`expensive`, `affordable`, `senior`, `honor roll`) using each column's live `P25` / `P75` percentiles — while keeping superlative rankings (`top 5 most expensive products`) free of extra `WHERE` filters.
  - Generates schema-based **Suggested Queries** from whichever database is connected.
- **Why-Not? Record Debugger & What-If Sliders (`engine/why_not.py`)**
  - Automatically surfaces the closest excluded records (*near-misses*).
  - Checks `JOIN`, `WHERE`, `HAVING`, and `LIMIT` conditions independently for any excluded record and shows the exact numeric gap.
  - Suggests 1-click minimal query relaxations and interactive threshold sliders with `+added` / `-removed` row diffs.
- **Interactive SQL Editor & Helpers (`engine/sql_helper.py`)**
  - Syntax highlighting, line numbers, auto-indentation, SQL formatting, Copy, Clear (`×` button on prompt input too), Save `.sql`, and manual execution.
  - **Explain SQL**: Clause-by-clause plain-English breakdown (`WITH`, `SELECT`, `FROM`, `JOIN`, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`).
  - **Smart SQL Error Correction**: Diagnoses errors, suggests schema-aware fixes, validates them as read-only, and lets you review before running.
- **Database Explorer & Interactive ER Diagram (`engine/schema_inspector.py`, `engine/db_connector.py`)**
  - Ships with 3 sample SQLite databases: **Retail Store**, **City Clinic**, and **College Academics**.
  - Upload your own `.csv` file(s) (converted into linked SQLite tables) or `.db` / `.sqlite` file.
  - Zoomable, pannable, draggable ER diagram with table search, `PK`/`FK` badges, and row previews.
  - Prepared connector interface (`PostgresConnectorAdapter`, `MySQLConnectorAdapter`) for future PostgreSQL/MySQL support.
- **Visualizations & Exports (`engine/exporter.py`)**
  - Auto-recommends and renders **Bar, Line, Area, Pie, Doughnut, and Scatter** charts with customizable title and axis labels, PNG export, and an explicit notice when data isn't chartable.
  - Exports results to **CSV**, **Excel (`.xlsx`)**, **JSON**, or clipboard (TSV).
- **Persistent Query History & Analytics (`engine/history_store.py`)**
  - Stores executed queries, status, latency, row count, database name, and timestamp in SQLite with search, reopen, re-run, delete, and clear controls.
  - Live analytics dashboard calculated from real query executions.
- **Read-Only Security (`engine/safety.py`, `app.py`)**
  - Blocks write/DDL/admin SQL keywords, multi-statement injection, and unsafe uploads.
  - Opens SQLite in `mode=ro` URI mode with a 3-second query timeout and validates joins, column references, `GROUP BY` consistency, and fan-out aggregation before execution.

---

## Tech Stack

- **Backend:** Python 3.12+, FastAPI, Uvicorn, Pydantic, Pandas, SQLite
- **Frontend:** HTML5, CSS3 (light/dark themes, responsive), Vanilla JavaScript, HTML5 Canvas & SVG

---

## Project Structure

```text
n2sql/
├── app.py                  # FastAPI server, API routes, upload & launcher
├── requirements.txt        # Python dependencies
├── render.yaml             # Render.com Blueprint config
├── Procfile                # Railway / Heroku start command
├── Dockerfile              # Container deployment config
├── runtime.txt             # Python version pin
├── data/                   # Sample SQLite databases
│   ├── ecommerce.db
│   ├── healthcare.db
│   └── university.db
├── engine/
│   ├── db_connector.py     # SQLite connector (+ Postgres/MySQL adapters)
│   ├── exporter.py         # CSV and pure-Python Excel (.xlsx) export
│   ├── history_store.py    # Persistent query history & analytics
│   ├── nl2sql.py           # NL2SQL engine, CTE fan-out splitter, suggestions & charts
│   ├── safety.py           # Read-only guardrail & semantic SQL validator
│   ├── sample_dbs.py       # Sample database seeders
│   ├── schema_inspector.py # Schema profiling, quantiles & BFS FK join graph
│   ├── sql_helper.py       # Clause explainer & smart SQL error correction
│   └── why_not.py          # Why-Not? debugger & What-If diff engine
├── static/
│   ├── index.html
│   ├── styles.css
│   └── app.js
└── tests/
    └── test_engine.py      # Automated unit & integration tests (14 tests)
```

---

## Run Locally

```bash
git clone https://github.com/adithya-8915/n2sql.git
cd n2sql
pip install -r requirements.txt
python app.py
```

On Windows, you can also double-click `Launch_QueryCraft.bat`. The app automatically selects a free local port (`8000`–`8020`) and opens your browser.

---

## Run Tests

```bash
python tests/test_engine.py
```

---

## Deploy on Render

- **Service Type:** Web Service (`Python 3`)
- **Root Directory:** `deploy` *(leave blank if `app.py` is at the repo root)*
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
- **Health Check Path:** `/api/health`
- **Environment Variables:** None required (`PORT` is set automatically by Render)

---

## API Overview

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Health check |
| `GET` | `/api/databases` | List sample and uploaded databases |
| `GET` | `/api/schema/{db_id}` | Schema metadata, FK graph & suggested queries |
| `GET` | `/api/table-preview/{db_id}/{table}` | Preview paginated table rows |
| `POST` | `/api/nl2sql` | Convert natural language to SQL & execute |
| `POST` | `/api/execute` | Validate & run custom SQL |
| `POST` | `/api/explain-sql` | Plain-English clause-by-clause explanation |
| `POST` | `/api/fix-sql` | Diagnose SQL error & suggest validated fix |
| `POST` | `/api/why-not` | Counterfactual check on an excluded record |
| `POST` | `/api/what-if` | Preview threshold changes with row diffs |
| `GET` / `DELETE` | `/api/history` | View, search, delete, or clear query history |
| `GET` | `/api/analytics` | Real execution metrics & database stats |
| `POST` | `/api/export/csv` / `/api/export/xlsx` | Export query results |
| `POST` | `/api/upload` | Upload `.csv` or `.db` / `.sqlite` dataset |
