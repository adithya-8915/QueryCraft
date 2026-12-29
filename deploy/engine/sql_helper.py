"""SQL clause-by-clause explainer and smart SQL error correction."""

import difflib
import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .safety import validate_readonly_sql
from .schema_inspector import SchemaGraph


CLAUSE_ORDER = ["WITH", "SELECT", "FROM", "JOIN", "WHERE", "GROUP BY", "HAVING", "ORDER BY", "LIMIT"]


def explain_sql_clauses(
    sql: str,
    schema: SchemaGraph,
    llm_config: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Break down any SELECT/WITH SQL query into plain-English clause explanations."""
    if llm_config and llm_config.get("api_key"):
        llm_res = _try_llm_explain(sql, llm_config)
        if llm_res is not None:
            return llm_res

    cleaned = re.sub(r"\s+", " ", sql.strip().rstrip(";"))
    sections: list[dict[str, str]] = []

    # Detect CTEs / subqueries
    cte_match = re.match(r"^WITH\s+([A-Za-z_][A-Za-z0-9_]*)\s+AS\s*\((.+?)\)\s+(SELECT\b.+)$", cleaned, re.IGNORECASE)
    main_sql = cleaned
    if cte_match:
        cte_name, cte_body, main_sql = cte_match.group(1), cte_match.group(2), cte_match.group(3)
        sections.append({
            "clause": "WITH (Subquery / CTE)",
            "sql": f"{cte_name} AS ({cte_body})",
            "explanation": f"First computes a temporary result named '{cte_name}' by running the inner query ({cte_body}), which the outer query then references.",
        })

    if re.search(r"\b(?:IN|FROM|EXISTS)\s*\(\s*SELECT\b", main_sql, re.IGNORECASE):
        sections.append({
            "clause": "Subquery",
            "sql": "(SELECT ...)",
            "explanation": "Uses a nested SELECT subquery so the outer query can filter or compare against dynamically computed results.",
        })

    # Extract top-level clauses
    clause_re = re.compile(
        r"\b(SELECT|FROM|(?:LEFT\s+|INNER\s+|RIGHT\s+|CROSS\s+)?JOIN|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT)\b",
        re.IGNORECASE,
    )
    matches = list(clause_re.finditer(main_sql))
    for i, m in enumerate(matches):
        # Skip matches inside parentheses
        depth = main_sql[:m.start()].count("(") - main_sql[:m.start()].count(")")
        if depth > 0:
            continue
        kw = re.sub(r"\s+", " ", m.group(1).upper())
        start = m.end()
        end = len(main_sql)
        for j in range(i + 1, len(matches)):
            d2 = main_sql[:matches[j].start()].count("(") - main_sql[:matches[j].start()].count(")")
            if d2 == 0:
                end = matches[j].start()
                break
        body = main_sql[start:end].strip()
        sections.append({
            "clause": kw,
            "sql": body,
            "explanation": _describe_clause(kw, body),
        })

    summary = _build_overall_summary(sections)
    return {"summary": summary, "clauses": sections, "mode": "local"}


def _describe_clause(kw: str, body: str) -> str:
    if kw == "SELECT":
        agg_notes = []
        for fn, label in (("COUNT", "row counts"), ("SUM", "totals"), ("AVG", "averages"), ("MIN", "minimums"), ("MAX", "maximums")):
            if re.search(rf"\b{fn}\s*\(", body, re.IGNORECASE):
                agg_notes.append(label)
        extra = f" (calculating {', '.join(agg_notes)})" if agg_notes else ""
        return f"Chooses the output columns to display: {body}{extra}."
    if kw == "FROM":
        return f"Starts reading rows from the primary table {body}."
    if "JOIN" in kw:
        parts = re.split(r"\bON\b", body, flags=re.IGNORECASE)
        if len(parts) == 2:
            return f"Connects {parts[0].strip()} by matching {parts[1].strip()}."
        return f"Combines rows with {body}."
    if kw == "WHERE":
        return f"Filters individual rows before grouping, keeping only rows where {body}."
    if kw == "GROUP BY":
        return f"Buckets matching rows into groups by {body} so aggregate functions run per group."
    if kw == "HAVING":
        return f"Filters the grouped buckets, keeping only groups that satisfy {body}."
    if kw == "ORDER BY":
        direction = "highest to lowest" if "DESC" in body.upper() else "lowest to highest"
        return f"Sorts the final results ({direction}) by {body}."
    if kw == "LIMIT":
        return f"Caps the output to at most {body} row(s)."
    return body


def _build_overall_summary(sections: list[dict[str, str]]) -> str:
    parts = [s["explanation"] for s in sections[:5]]
    return " ".join(parts) if parts else "Executes a read-only SQL query."


def _try_llm_explain(sql: str, llm_config: dict[str, str]) -> Optional[dict[str, Any]]:
    api_key = llm_config.get("api_key", "").strip()
    endpoint = llm_config.get("endpoint", "https://api.openai.com/v1/chat/completions").strip()
    model = llm_config.get("model", "gpt-4o-mini").strip()
    if not api_key:
        return None
    body = json.dumps({
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": 'Explain the SQL query clearly in simple English. Return JSON: {"summary": "...", "clauses": [{"clause": "SELECT", "sql": "...", "explanation": "..."}]}.',
            },
            {"role": "user", "content": sql},
        ],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"]
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE | re.DOTALL)
        parsed = json.loads(raw)
        if "clauses" in parsed:
            parsed["mode"] = f"llm ({model})"
            return parsed
    except Exception:
        return None
    return None


def suggest_sql_fix(
    sql: str,
    error_message: str,
    schema: SchemaGraph,
    db_path: Path,
    llm_config: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Diagnose a SQL failure, propose a safe corrected SQL, and validate it without executing."""
    friendly_cause = _humanize_error(error_message)

    # 1. Try LLM correction first if user configured an API key
    if llm_config and llm_config.get("api_key"):
        llm_fix = _try_llm_fix(sql, error_message, schema, llm_config)
        if llm_fix:
            safety = validate_readonly_sql(llm_fix["corrected_sql"], db_path)
            if safety.safe:
                return {
                    "can_fix": True,
                    "cause": friendly_cause,
                    "explanation": llm_fix["explanation"],
                    "corrected_sql": llm_fix["corrected_sql"],
                    "safety": safety.to_dict(),
                    "mode": f"llm ({llm_config.get('model', 'llm')})",
                }

    # 2. Deterministic schema-aware correction
    candidate = sql.strip()
    notes: list[str] = []

    all_tables = list(schema.tables.keys())
    all_columns = {c for t in schema.tables.values() for c in t.columns}

    # Fix: no such table: xyz
    m_tbl = re.search(r"no such table:\s*([A-Za-z_][A-Za-z0-9_]*)", error_message, re.IGNORECASE)
    if m_tbl:
        bad = m_tbl.group(1)
        matches = difflib.get_close_matches(bad, all_tables, n=1, cutoff=0.5)
        if matches:
            candidate = re.sub(rf"\b{re.escape(bad)}\b", matches[0], candidate)
            notes.append(f"Replaced unknown table '{bad}' with closest match '{matches[0]}'.")

    # Fix: no such column: xyz or alias.xyz
    m_col = re.search(r"no such column:\s*(?:([A-Za-z_][A-Za-z0-9_]*)\.)?([A-Za-z_][A-Za-z0-9_]*)", error_message, re.IGNORECASE)
    if m_col:
        alias_or_tbl, bad_col = m_col.group(1), m_col.group(2)
        pool = list(all_columns)
        if alias_or_tbl and alias_or_tbl in schema.tables:
            pool = list(schema.tables[alias_or_tbl].columns.keys())
        matches = difflib.get_close_matches(bad_col, pool, n=1, cutoff=0.45)
        if matches:
            candidate = re.sub(rf"\b{re.escape(bad_col)}\b", matches[0], candidate)
            notes.append(f"Replaced unknown column '{bad_col}' with '{matches[0]}'.")

    # Fix: ambiguous column name: col
    m_amb = re.search(r"ambiguous column name:\s*([A-Za-z_][A-Za-z0-9_]*)", error_message, re.IGNORECASE)
    if m_amb:
        amb_col = m_amb.group(1)
        m_from = re.search(r"\bFROM\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?", candidate, re.IGNORECASE)
        if m_from:
            tbl = m_from.group(1)
            qual = m_from.group(2) or tbl
            candidate = re.sub(rf"(?<![.\w]){re.escape(amb_col)}\b", f"{qual}.{amb_col}", candidate)
            notes.append(f"Qualified ambiguous column '{amb_col}' as '{qual}.{amb_col}'.")

    # Fix trailing comma before FROM/WHERE/GROUP/ORDER/LIMIT
    fixed_comma = re.sub(r",\s*\b(FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT)\b", r" \1", candidate, flags=re.IGNORECASE)
    if fixed_comma != candidate:
        candidate = fixed_comma
        notes.append("Removed stray comma before SQL clause.")

    # Fix missing SELECT keyword if user typed columns/FROM directly
    if "syntax error" in error_message.lower() and not re.match(r"^\s*(SELECT|WITH)\b", candidate, re.IGNORECASE):
        if re.search(r"\bFROM\b", candidate, re.IGNORECASE):
            candidate = "SELECT " + candidate
            notes.append("Added missing leading SELECT keyword.")

    if candidate != sql.strip():
        safety = validate_readonly_sql(candidate, db_path)
        if safety.safe:
            return {
                "can_fix": True,
                "cause": friendly_cause,
                "explanation": " ".join(notes),
                "corrected_sql": candidate,
                "safety": safety.to_dict(),
                "mode": "schema_repair",
            }

    return {
        "can_fix": False,
        "cause": friendly_cause,
        "explanation": "Could not automatically repair this SQL safely. Review the table and column names in the Schema Explorer.",
        "corrected_sql": None,
        "safety": None,
        "mode": "none",
    }


def _humanize_error(err: str) -> str:
    low = err.lower()
    if "no such table" in low:
        return "The query references a table name that does not exist in the selected database."
    if "no such column" in low:
        return "The query references a column name that was not found (possible typo or wrong table alias)."
    if "ambiguous column" in low:
        return "A column name appears in multiple joined tables and needs a table prefix (e.g., c.name)."
    if "syntax error" in low:
        return "SQL syntax error — check for missing keywords, stray commas, or unmatched quotes/parentheses."
    if "interrupted" in low or "timeout" in low:
        return "Query execution exceeded the safety time limit."
    return err


def _try_llm_fix(sql: str, error_message: str, schema: SchemaGraph, llm_config: dict[str, str]) -> Optional[dict[str, str]]:
    api_key = llm_config.get("api_key", "").strip()
    endpoint = llm_config.get("endpoint", "https://api.openai.com/v1/chat/completions").strip()
    model = llm_config.get("model", "gpt-4o-mini").strip()
    if not api_key:
        return None
    schema_info = {t: list(p.columns.keys()) for t, p in schema.tables.items()}
    body = json.dumps({
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": 'Fix the broken read-only SQLite SELECT query using the schema. Return JSON {"explanation": "...", "corrected_sql": "..."}. Schema: ' + json.dumps(schema_info),
            },
            {"role": "user", "content": f"SQL:\n{sql}\n\nError:\n{error_message}"},
        ],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"]
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE | re.DOTALL)
        parsed = json.loads(raw)
        if parsed.get("corrected_sql"):
            return parsed
    except Exception:
        return None
    return None
