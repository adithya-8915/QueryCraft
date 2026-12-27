"""Why-Not analysis and What-If query diff helpers.

Given a structured query spec, this inspects why specific rows/entities
were left out (JOIN, WHERE, HAVING, or LIMIT) and previews threshold changes.
"""

import sqlite3
from pathlib import Path
from typing import Any, Optional

from .nl2sql import PredicateSpec, rebuild_sql_with_what_if
from .safety import validate_readonly_sql
from .schema_inspector import SchemaGraph


def _row_key(row: dict[str, Any], pk_col: Optional[str], disp_col: Optional[str]) -> str:
    if pk_col and pk_col in row and row[pk_col] is not None:
        return str(row[pk_col])
    if disp_col and disp_col in row and row[disp_col] is not None:
        return str(row[disp_col])
    return str(tuple(sorted((k, str(v)) for k, v in row.items())))


def _join_clause(spec: dict[str, Any]) -> str:
    anchor = spec["anchor_table"]
    aliases = spec["alias_map"]
    lines = [f"FROM {anchor} AS {aliases[anchor]}"]
    for j in spec.get("joins", []):
        ft, fc, tt, tc = j["from_table"], j["from_col"], j["to_table"], j["to_col"]
        lines.append(f"JOIN {tt} AS {aliases[tt]} ON {aliases[ft]}.{fc} = {aliases[tt]}.{tc}")
    return "\n".join(lines)


def _numeric_gap(actual: float, op: str, target: float) -> tuple[bool, float, Optional[float]]:
    if op == ">":
        if actual > target:
            return True, 0.0, None
        step = 0.01 if actual > 1 else 0.001
        return False, round(target - actual, 2), round(actual - step, 2)
    if op == ">=":
        if actual >= target:
            return True, 0.0, None
        return False, round(target - actual, 2), round(actual, 2)
    if op == "<":
        if actual < target:
            return True, 0.0, None
        step = 0.01 if actual > 1 else 0.001
        return False, round(actual - target, 2), round(actual + step, 2)
    if op == "<=":
        if actual <= target:
            return True, 0.0, None
        return False, round(actual - target, 2), round(actual, 2)
    return False, 0.0, None


def find_excluded_and_near_misses(
    db_path: Path,
    schema: SchemaGraph,
    spec: dict[str, Any],
    current_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    anchor = spec.get("anchor_table")
    if not anchor or anchor not in schema.tables:
        return {"anchor_table": None, "excluded": [], "near_misses": []}

    tbl = schema.tables[anchor]
    pk_col = tbl.pk_column
    disp_col = tbl.display_column or pk_col
    if not pk_col or not disp_col:
        return {"anchor_table": anchor, "excluded": [], "near_misses": []}

    # Skip entity lookup when query groups by a non-entity dimension (e.g. category or month)
    if current_rows:
        cols = set(current_rows[0].keys())
        if pk_col not in cols and disp_col not in cols:
            return {"anchor_table": anchor, "excluded": [], "near_misses": []}

    included_keys = {_row_key(r, pk_col, disp_col) for r in current_rows}

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(f'SELECT "{pk_col}" AS pk_val, "{disp_col}" AS label FROM "{anchor}" ORDER BY "{pk_col}" LIMIT 120')
    all_entities = [{"id": r["pk_val"], "label": str(r["label"])} for r in cur.fetchall()]
    conn.close()

    excluded = [e for e in all_entities if str(e["id"]) not in included_keys and e["label"] not in included_keys]

    near_misses = []
    for ent in excluded[:35]:
        diag = diagnose_why_not(db_path, schema, spec, ent["id"])
        if diag.get("available"):
            near_misses.append({
                "id": ent["id"],
                "label": ent["label"],
                "near_miss_score": diag["near_miss_score"],
                "passed_count": diag["passed_count"],
                "total_checks": diag["total_checks"],
                "summary": diag["headline"],
                "relaxations": diag["relaxations"],
            })

    near_misses.sort(key=lambda x: (-x["near_miss_score"], -x["passed_count"]))
    return {
        "anchor_table": anchor,
        "pk_column": pk_col,
        "display_column": disp_col,
        "excluded": excluded[:60],
        "near_misses": near_misses[:5],
    }


def diagnose_why_not(
    db_path: Path,
    schema: SchemaGraph,
    spec: dict[str, Any],
    entity_id: Any,
) -> dict[str, Any]:
    anchor = spec.get("anchor_table")
    if not anchor or anchor not in schema.tables:
        return {"available": False, "reason": "No anchor table for this query."}

    tbl = schema.tables[anchor]
    pk_col = tbl.pk_column
    disp_col = tbl.display_column or pk_col
    aliases = spec["alias_map"]
    a_alias = aliases[anchor]

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute(f'SELECT * FROM "{anchor}" WHERE "{pk_col}" = ?', (entity_id,))
    base_row = cur.fetchone()
    if not base_row:
        conn.close()
        return {"available": False, "reason": f"Record {entity_id} not found in {anchor}."}

    entity_label = str(base_row[disp_col])
    joins = _join_clause(spec)

    # 1. Check whether the record survives the JOINs before any filters run
    cur.execute(f"SELECT COUNT(*) AS cnt {joins} WHERE {a_alias}.{pk_col} = ?", (entity_id,))
    joined_cnt = int(cur.fetchone()["cnt"])

    checks = []
    relaxations = []
    join_ok = joined_cnt > 0
    if spec.get("joins"):
        joined_names = ", ".join(j["to_table"] for j in spec["joins"])
        checks.append({
            "stage": "JOIN",
            "predicate": f"Linked rows in {joined_names}",
            "passed": join_ok,
            "actual_value": f"{joined_cnt} rows",
            "gap_text": "" if join_ok else f"No matching rows in {joined_names}",
        })

    if not join_ok:
        conn.close()
        return {
            "available": True,
            "entity_id": entity_id,
            "entity_label": entity_label,
            "anchor_table": anchor,
            "checks": checks,
            "passed_count": 0,
            "total_checks": len(checks),
            "near_miss_score": 0.05,
            "headline": f"Dropped at JOIN: {entity_label} has no linked rows.",
            "relaxations": [],
        }

    # 2. Check each WHERE filter on its own
    where_dicts = spec.get("where_predicates", [])
    having_dicts = spec.get("having_predicates", [])
    where_frags = []
    closeness = []

    for idx, p_dict in enumerate(where_dicts):
        pred = PredicateSpec(**p_dict)
        frag = pred.sql_fragment(aliases)
        where_frags.append(frag)

        cur.execute(
            f"SELECT COUNT(*) AS cnt {joins} WHERE {a_alias}.{pk_col} = ? AND ({frag})",
            (entity_id,),
        )
        passed = int(cur.fetchone()["cnt"]) > 0

        col_ref = f"{aliases[pred.table]}.{pred.column}"
        cur.execute(
            f"SELECT DISTINCT {col_ref} AS val {joins} WHERE {a_alias}.{pk_col} = ? LIMIT 5",
            (entity_id,),
        )
        actual_vals = [r["val"] for r in cur.fetchall() if r["val"] is not None]
        actual_str = ", ".join(str(v) for v in actual_vals) if actual_vals else "NULL"

        gap_text = ""
        if not passed and isinstance(pred.value, (int, float)) and actual_vals:
            nums = []
            for v in actual_vals:
                try:
                    nums.append(float(v))
                except (TypeError, ValueError):
                    pass
            if nums:
                best = max(nums) if ">" in pred.op else min(nums)
                _, gap, suggested = _numeric_gap(best, pred.op, float(pred.value))
                gap_text = f"Off by {gap:g}"
                closeness.append(max(0.0, 1.0 - min(gap / max(abs(float(pred.value)), 1.0), 1.0)))
                if suggested is not None:
                    relaxations.append({
                        "control_id": f"pred_{idx}",
                        "value": suggested,
                        "description": f"Change '{pred.label}' to {suggested:g}",
                    })
        elif not passed:
            gap_text = f"Found {actual_str} (needed {pred.op} {pred.value})"

        checks.append({
            "stage": "WHERE",
            "predicate": pred.label or frag,
            "passed": passed,
            "actual_value": actual_str,
            "gap_text": gap_text,
        })

    # 3. Check HAVING aggregate predicates
    where_sql = (" AND " + " AND ".join(f"({f})" for f in where_frags)) if where_frags else ""
    for h_idx, p_dict in enumerate(having_dicts):
        pred = PredicateSpec(**p_dict)
        ctrl_idx = len(where_dicts) + h_idx
        fn = pred.agg_func or "SUM"
        col_ref = f"{aliases[pred.table]}.{pred.column}"

        cur.execute(
            f"SELECT ROUND({fn}({col_ref}), 2) AS agg_val {joins} WHERE {a_alias}.{pk_col} = ? {where_sql}",
            (entity_id,),
        )
        row = cur.fetchone()
        agg_val = float(row["agg_val"]) if row and row["agg_val"] is not None else 0.0
        passed, gap, suggested = _numeric_gap(agg_val, pred.op, float(pred.value))
        gap_text = "" if passed else f"Got {agg_val:g} vs {pred.op} {pred.value:g} (short by {gap:g})"

        if not passed:
            closeness.append(max(0.0, 1.0 - min(gap / max(abs(float(pred.value)), 1.0), 1.0)))
            if suggested is not None:
                relaxations.append({
                    "control_id": f"pred_{ctrl_idx}",
                    "value": suggested,
                    "description": f"Lower {fn}({pred.column}) from {pred.value:g} to {suggested:g}",
                })

        checks.append({
            "stage": "HAVING",
            "predicate": pred.label or f"{fn}({pred.column}) {pred.op} {pred.value}",
            "passed": passed,
            "actual_value": f"{agg_val:g}",
            "gap_text": gap_text,
        })

    # 4. If all filters passed, check whether LIMIT cut it off
    limit_val = spec.get("limit")
    if all(c["passed"] for c in checks) and limit_val is not None:
        sql_no_limit, _ = rebuild_sql_with_what_if(spec, {})
        sql_no_limit = sql_no_limit.rstrip(";").rsplit("LIMIT", 1)[0].strip()
        cur.execute(sql_no_limit)
        full_rows = [dict(r) for r in cur.fetchall()]
        rank_pos = None
        for idx, r in enumerate(full_rows, start=1):
            if str(r.get(pk_col)) == str(entity_id) or str(r.get(disp_col)) == entity_label:
                rank_pos = idx
                break

        if rank_pos is not None and rank_pos > int(limit_val):
            checks.append({
                "stage": "LIMIT",
                "predicate": f"In Top {limit_val}",
                "passed": False,
                "actual_value": f"Rank #{rank_pos} of {len(full_rows)}",
                "gap_text": f"Missed Top {limit_val} by {rank_pos - int(limit_val)} spot(s)",
            })
            closeness.append(max(0.0, 1.0 - (rank_pos - int(limit_val)) / max(len(full_rows), 1)))
            relaxations.append({
                "control_id": "limit_ctrl",
                "value": float(rank_pos),
                "description": f"Raise LIMIT from {limit_val} to {rank_pos}",
            })
        elif rank_pos is None:
            checks.append({
                "stage": "LIMIT",
                "predicate": f"In Top {limit_val}",
                "passed": False,
                "actual_value": "Not ranked",
                "gap_text": "Excluded by grouping/ranking",
            })

    conn.close()

    passed_cnt = sum(1 for c in checks if c["passed"])
    pass_ratio = passed_cnt / max(1, len(checks))
    bonus = (sum(closeness) / len(closeness)) if closeness else 0.0
    score = round(0.6 * pass_ratio + 0.4 * bonus, 3)

    failed = [c for c in checks if not c["passed"]]
    headline = (
        f"Failed {failed[0]['stage']}: {failed[0]['gap_text'] or failed[0]['predicate']}"
        if failed
        else "Passed all checks."
    )

    return {
        "available": True,
        "entity_id": entity_id,
        "entity_label": entity_label,
        "anchor_table": anchor,
        "checks": checks,
        "passed_count": passed_cnt,
        "total_checks": len(checks),
        "near_miss_score": score,
        "headline": headline,
        "relaxations": relaxations,
    }


def run_what_if_diff(
    db_path: Path,
    schema: SchemaGraph,
    baseline_spec: dict[str, Any],
    baseline_rows: list[dict[str, Any]],
    overrides: dict[str, float],
) -> dict[str, Any]:
    modified_sql, modified_spec = rebuild_sql_with_what_if(baseline_spec, overrides)
    safety = validate_readonly_sql(modified_sql, db_path)
    if not safety.safe:
        return {"error": safety.reason, "sql": modified_sql}

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(modified_sql.rstrip(";"))
    new_rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    anchor = modified_spec.get("anchor_table")
    tbl = schema.tables.get(anchor) if anchor else None
    pk_col = tbl.pk_column if tbl else None
    disp_col = tbl.display_column if tbl else None

    base_map = {_row_key(r, pk_col, disp_col): r for r in baseline_rows}
    new_map = {_row_key(r, pk_col, disp_col): r for r in new_rows}

    added_keys = [k for k in new_map if k not in base_map]
    removed_keys = [k for k in base_map if k not in new_map]

    return {
        "sql": modified_sql,
        "spec": modified_spec,
        "rows": new_rows,
        "baseline_count": len(baseline_rows),
        "new_count": len(new_rows),
        "added_keys": added_keys,
        "removed_keys": removed_keys,
        "added_rows": [new_map[k] for k in added_keys],
        "removed_rows": [base_map[k] for k in removed_keys],
        "safety": safety.to_dict(),
    }
