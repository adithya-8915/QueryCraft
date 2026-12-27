"""Read-only SQL checks, query plan inspection, and semantic validation."""

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .schema_inspector import SchemaGraph

BLOCKED_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE",
    "TRUNCATE", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX",
    "GRANT", "REVOKE", "BEGIN", "COMMIT", "ROLLBACK",
}


@dataclass
class SafetyReport:
    safe: bool
    reason: str
    complexity: str
    warnings: list[str]
    query_plan: list[str]
    semantic_issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "safe": self.safe,
            "reason": self.reason,
            "complexity": self.complexity,
            "warnings": self.warnings,
            "query_plan": self.query_plan,
            "semantic_issues": self.semantic_issues,
        }


def _strip_literals(sql: str) -> str:
    # Strip comments and string literals first so words inside quotes don't trip keyword checks
    out = re.sub(r"--[^\n]*", " ", sql)
    out = re.sub(r"/\*.*?\*/", " ", out, flags=re.DOTALL)
    out = re.sub(r"'(?:''|[^'])*'", "''", out)
    out = re.sub(r'"(?:""|[^"])*"', '""', out)
    return out


def validate_readonly_sql(sql: str, db_path: Path) -> SafetyReport:
    if not sql or not sql.strip():
        return SafetyReport(False, "Empty SQL query.", "NONE", [], [])

    raw = sql.strip()
    stripped = raw[:-1].strip() if raw.endswith(";") else raw
    skeleton = _strip_literals(stripped)

    if ";" in skeleton:
        return SafetyReport(
            False,
            "Multiple SQL statements aren't allowed; run one SELECT query at a time.",
            "BLOCKED",
            ["Multiple statements blocked"],
            [],
        )

    tokens = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", skeleton.upper())
    if not tokens:
        return SafetyReport(False, "No SQL tokens found.", "BLOCKED", [], [])

    if tokens[0] not in {"SELECT", "WITH"}:
        return SafetyReport(
            False,
            f"Only SELECT or WITH queries are allowed (got '{tokens[0]}').",
            "BLOCKED",
            ["Non-SELECT statement blocked"],
            [],
        )

    for tok in tokens:
        if tok in BLOCKED_KEYWORDS:
            return SafetyReport(
                False,
                f"Keyword '{tok}' is blocked in read-only mode.",
                "BLOCKED",
                [f"Blocked keyword: {tok}"],
                [],
            )

    warnings: list[str] = []
    plan_steps: list[str] = []
    complexity = "LOW"

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        cur.execute(f"EXPLAIN QUERY PLAN {stripped}")
        rows = cur.fetchall()
        conn.close()

        full_scans = 0
        temp_btree = False
        for row in rows:
            detail = str(row[-1])
            plan_steps.append(detail)
            u = detail.upper()
            if "SCAN " in u and "USING" not in u:
                full_scans += 1
            if "USE TEMP B-TREE" in u:
                temp_btree = True

        if full_scans >= 3:
            complexity = "HIGH"
            warnings.append(f"Full table scans across {full_scans} tables.")
        elif full_scans >= 2 or temp_btree:
            complexity = "MEDIUM"
            if temp_btree:
                warnings.append("Uses a temporary B-tree for sorting or grouping.")
    except sqlite3.Error as exc:
        return SafetyReport(False, f"SQLite error: {exc}", "ERROR", [str(exc)], [])

    return SafetyReport(
        safe=True,
        reason="Read-only SELECT verified.",
        complexity=complexity,
        warnings=warnings,
        query_plan=plan_steps,
    )


def validate_sql_semantics(
    sql: str,
    schema: SchemaGraph,
    expected_columns: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Validate join validity, aggregation/GROUP BY consistency, fan-out safety, and requested columns."""
    issues: list[str] = []
    warnings: list[str] = []
    cleaned = _strip_literals(sql)
    upper = cleaned.upper()

    is_cte = upper.lstrip().startswith("WITH ")

    # 1. Extract table -> alias bindings from FROM / JOIN
    table_bindings: list[tuple[str, str]] = []
    for m in re.finditer(
        r"\b(?:FROM|(?:LEFT\s+|INNER\s+|RIGHT\s+)?JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?",
        cleaned,
        re.IGNORECASE,
    ):
        tname = m.group(1)
        alias = m.group(2) or tname
        if alias.upper() in {"ON", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "LEFT", "INNER", "JOIN"}:
            alias = tname
        if tname in schema.tables:
            table_bindings.append((tname, alias))

    alias_to_table = {alias: tname for tname, alias in table_bindings}

    # 2. Verify JOIN ON columns exist
    for m in re.finditer(
        r"\bON\s+([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)",
        cleaned,
        re.IGNORECASE,
    ):
        a1, c1, a2, c2 = m.group(1), m.group(2), m.group(3), m.group(4)
        for a, c in ((a1, c1), (a2, c2)):
            tbl = alias_to_table.get(a)
            if tbl and c not in schema.tables[tbl].columns:
                issues.append(f"JOIN references unknown column '{tbl}.{c}'.")

    # 3. Verify qualified alias.column references against known schema tables
    for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b", cleaned):
        a, c = m.group(1), m.group(2)
        tbl = alias_to_table.get(a)
        if tbl and c not in schema.tables[tbl].columns:
            issues.append(f"Unknown column '{c}' on table '{tbl}'.")

    # 4. Detect fan-out duplicate aggregation in non-CTE queries
    if not is_cte and len(table_bindings) >= 3:
        has_agg = bool(re.search(r"\b(SUM|AVG|COUNT)\s*\(", upper))
        if has_agg:
            anchor_tbl = table_bindings[0][0]
            fanout_children = []
            for tname, _ in table_bindings[1:]:
                # Check if tname has an FK pointing to anchor_tbl (meaning 1 anchor -> many tname)
                for fk in schema.tables[tname].foreign_keys:
                    if fk.to_table == anchor_tbl and schema.tables[tname].pk_column != fk.from_col:
                        fanout_children.append(tname)
                        break
            if len(set(fanout_children)) >= 2:
                issues.append(
                    f"Potential duplicate aggregation across multiple 1-to-many tables ({', '.join(fanout_children)}); aggregate in separate CTEs."
                )

    # 5. Check aggregation consistency (non-CTE single-block SELECT with agg + non-agg columns needs GROUP BY)
    if not is_cte:
        m_sel = re.search(r"\bSELECT\s+(.+?)\s+FROM\b", cleaned, re.IGNORECASE | re.DOTALL)
        if m_sel:
            sel_items = [s.strip() for s in m_sel.group(1).split(",")]
            has_agg_item = any(re.search(r"\b(SUM|AVG|COUNT|MIN|MAX)\s*\(", item, re.IGNORECASE) for item in sel_items)
            has_non_agg = any(not re.search(r"\b(SUM|AVG|COUNT|MIN|MAX)\s*\(", item, re.IGNORECASE) for item in sel_items)
            if has_agg_item and has_non_agg and "GROUP BY" not in upper:
                issues.append("Query mixes aggregated and non-aggregated SELECT columns without GROUP BY.")

    # 6. Check expected columns are present in SELECT output
    if expected_columns:
        low_sql = sql.lower()
        for col_hint in expected_columns:
            if col_hint.lower() not in low_sql:
                warnings.append(f"Requested column '{col_hint}' may be missing from SELECT.")

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
    }
