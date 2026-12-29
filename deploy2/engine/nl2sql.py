"""Natural language to SQL translator using schema introspection, FK graph search,
multi-metric extraction, and fan-out-safe CTE decomposition.
"""

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Optional

from .safety import validate_sql_semantics
from .schema_inspector import SchemaGraph, TableProfile


AGG_SYNONYMS = {
    "total": "SUM",
    "sum": "SUM",
    "revenue": "SUM",
    "sales": "SUM",
    "spending": "SUM",
    "spent": "SUM",
    "spend": "SUM",
    "average": "AVG",
    "avg": "AVG",
    "mean": "AVG",
    "count": "COUNT",
    "number of": "COUNT",
    "how many": "COUNT",
    "maximum": "MAX",
    "max": "MAX",
    "highest": "MAX",
    "largest": "MAX",
    "minimum": "MIN",
    "min": "MIN",
    "lowest": "MIN",
    "smallest": "MIN",
}

FUZZY_MODIFIERS = {
    "expensive": {"pct": "p75", "op": ">=", "hints": ["price", "unit_price", "amount", "fee", "cost", "total_amount"]},
    "pricy": {"pct": "p75", "op": ">=", "hints": ["price", "unit_price", "amount", "fee", "cost"]},
    "premium": {"pct": "p75", "op": ">=", "hints": ["price", "unit_price", "amount", "fee", "total_amount"]},
    "high-value": {"pct": "p75", "op": ">=", "hints": ["total_amount", "amount", "price", "gpa"]},
    "high value": {"pct": "p75", "op": ">=", "hints": ["total_amount", "amount", "price"]},
    "cheap": {"pct": "p25", "op": "<=", "hints": ["price", "unit_price", "amount", "fee", "cost"]},
    "affordable": {"pct": "p25", "op": "<=", "hints": ["price", "unit_price", "amount", "fee", "cost"]},
    "budget": {"pct": "p25", "op": "<=", "hints": ["price", "unit_price", "amount", "fee", "cost"]},
    "low stock": {"pct": "p25", "op": "<=", "hints": ["stock_qty", "stock"]},
    "senior": {"pct": "p75", "op": ">=", "hints": ["years_experience", "experience", "age"]},
    "experienced": {"pct": "p75", "op": ">=", "hints": ["years_experience", "experience"]},
    "honor roll": {"pct": "p75", "op": ">=", "hints": ["gpa", "grade_points"]},
    "top-rated": {"pct": "p75", "op": ">=", "hints": ["rating", "gpa", "score"]},
    "highly rated": {"pct": "p75", "op": ">=", "hints": ["rating", "gpa", "score"]},
}

COLUMN_ALIASES = {
    "total_amount": ["spending", "spent", "spend", "order value", "order total"],
    "amount": ["billing amount", "bill amount", "bill", "billed", "payment", "cost"],
    "quantity": ["units sold", "unit sold", "items sold", "quantity sold", "units", "qty", "quantity"],
    "price": ["price", "cost", "priced", "unit price"],
    "unit_price": ["unit price", "price"],
    "consultation_fee": ["consultation fee", "fee", "fees"],
    "years_experience": ["experience", "years experience", "years of experience"],
    "stock_qty": ["stock", "inventory", "quantity in stock", "stock quantity"],
    "rating": ["rating", "ratings", "stars"],
    "gpa": ["gpa", "grade point average"],
    "grade_points": ["grade points", "grade", "grades"],
    "attendance_pct": ["attendance", "attendance percentage"],
    "order_date": ["order date", "ordered on", "date"],
    "appointment_date": ["appointment date", "visit date", "date"],
    "category": ["category", "categories"],
    "department_name": ["department", "departments"],
    "status": ["status", "state"],
    "tier": ["tier", "membership"],
    "credits": ["credits", "credit"],
}

RESERVED_ALIASES = {"as", "at", "by", "if", "in", "is", "no", "of", "on", "or", "to"}


@dataclass
class ProvenanceSpan:
    nl_phrase: str
    start: int
    end: int
    sql_clause: str
    role: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "nl_phrase": self.nl_phrase,
            "start": self.start,
            "end": self.end,
            "sql_clause": self.sql_clause,
            "role": self.role,
            "note": self.note,
        }


@dataclass
class PredicateSpec:
    table: str
    column: str
    op: str
    value: Any
    value_end: Any = None
    is_having: bool = False
    agg_func: Optional[str] = None
    label: str = ""
    raw_expr: Optional[str] = None

    def sql_fragment(self, alias_map: dict[str, str]) -> str:
        if self.raw_expr:
            return self.raw_expr
        a = alias_map[self.table]
        col_ref = f"{a}.{self.column}"
        if self.is_having and self.agg_func:
            col_ref = f"{self.agg_func}({col_ref})"

        if self.op.upper() == "NOT IN" and isinstance(self.value, list):
            vals = ", ".join(_sql_literal(str(v).lower()) for v in self.value)
            return f"LOWER({col_ref}) NOT IN ({vals})"
        if self.op.upper() == "IN" and isinstance(self.value, list):
            vals = ", ".join(_sql_literal(str(v).lower()) for v in self.value)
            return f"LOWER({col_ref}) IN ({vals})"
        if self.op.upper() == "BETWEEN":
            return f"{col_ref} BETWEEN {_sql_literal(self.value)} AND {_sql_literal(self.value_end)}"
        if self.op.upper() == "LIKE":
            return f"LOWER({col_ref}) LIKE LOWER({_sql_literal(self.value)})"
        if isinstance(self.value, str) and self.op == "=":
            return f"LOWER({col_ref}) = LOWER({_sql_literal(self.value)})"
        if isinstance(self.value, str) and self.op == "!=":
            return f"LOWER({col_ref}) != LOWER({_sql_literal(self.value)})"
        return f"{col_ref} {self.op} {_sql_literal(self.value)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "column": self.column,
            "op": self.op,
            "value": self.value,
            "value_end": self.value_end,
            "is_having": self.is_having,
            "agg_func": self.agg_func,
            "label": self.label,
            "raw_expr": self.raw_expr,
        }


@dataclass
class WhatIfControl:
    control_id: str
    label: str
    clause_type: str
    table: str
    column: str
    op: str
    current_value: float
    min_value: float
    max_value: float
    step: float
    unit: str = ""
    agg_func: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.control_id,
            "label": self.label,
            "clause_type": self.clause_type,
            "table": self.table,
            "column": self.column,
            "op": self.op,
            "current_value": self.current_value,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "step": self.step,
            "unit": self.unit,
            "agg_func": self.agg_func,
        }


@dataclass
class MetricSpec:
    agg_func: str
    table: str
    column: str  # real column name or "__line_revenue__"
    alias: str
    expr_template: str  # formatted with table alias, e.g. "SUM({a}.quantity)"


def _sql_literal(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if isinstance(val, float) and val.is_integer():
            return str(int(val))
        return str(round(val, 2)) if isinstance(val, float) else str(val)
    escaped = str(val).replace("'", "''")
    return f"'{escaped}'"


def _singular(word: str) -> str:
    w = word.lower().strip()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def _mask_sql_cue_phrases(nl: str) -> str:
    """Replace 'order by' / 'ordered by' / 'in order' so 'order' doesn't pull in the orders table."""
    masked = nl
    for pat in (
        r"\border(?:ed)?\s+by\b",
        r"\bsort(?:ed)?\s+in\s+(?:ascending|descending)\s+order\b",
        r"\bin\s+(?:ascending|descending)\s+order\b",
    ):
        masked = re.sub(pat, lambda m: " " * len(m.group(0)), masked)
    return masked


def _match_tables(nl: str, schema: SchemaGraph) -> list[tuple[str, int, int, str]]:
    masked_nl = _mask_sql_cue_phrases(nl)
    extra_words = {
        "orders": {"order", "orders", "purchase", "purchases"},
        "customers": {"customer", "customers", "buyer", "buyers", "client", "clients"},
        "products": {"product", "products", "item", "items"},
        "reviews": {"review", "reviews", "feedback"},
        "doctors": {"doctor", "doctors", "physician", "physicians"},
        "patients": {"patient", "patients"},
        "appointments": {"appointment", "appointments", "visit", "visits"},
        "billing": {"billing", "bill", "bills", "invoice", "invoices"},
        "students": {"student", "students", "learner", "learners"},
        "courses": {"course", "courses", "class", "classes"},
        "enrollments": {"enrollment", "enrollments", "enrolled"},
        "departments": {"department", "departments", "dept"},
    }
    hits = []
    for tname in schema.tables:
        variants = {tname.lower(), tname.lower().replace("_", " "), _singular(tname)}
        variants.update(extra_words.get(tname, set()))
        for v in sorted(variants, key=len, reverse=True):
            m = re.search(rf"\b{re.escape(v)}\b", masked_nl)
            if m:
                hits.append((tname, m.start(), m.end(), m.group(0)))
                break
    hits.sort(key=lambda x: x[1])
    return hits


def _match_columns(nl: str, schema: SchemaGraph) -> list[tuple[str, str, int, int, str]]:
    results = []
    seen = set()
    # Prefer non-ID columns and longer alias matches
    candidates: list[tuple[str, str, str]] = []
    for tname, tbl in schema.tables.items():
        for cname in tbl.columns:
            phrases = [cname.lower(), cname.lower().replace("_", " ")] + COLUMN_ALIASES.get(cname, [])
            for p in set(phrases):
                candidates.append((tname, cname, p))
    candidates.sort(key=lambda x: len(x[2]), reverse=True)

    for tname, cname, p in candidates:
        if (tname, cname) in seen:
            continue
        m = re.search(rf"\b{re.escape(p)}\b", nl)
        if m:
            results.append((tname, cname, m.start(), m.end(), m.group(0)))
            seen.add((tname, cname))
    return results


def _match_values(nl: str, schema: SchemaGraph) -> list[tuple[str, str, str, int, int, str]]:
    candidates = []
    for tname, tbl in schema.tables.items():
        for cname, col in tbl.columns.items():
            for val in col.categorical_values:
                if len(val.strip()) >= 3:
                    candidates.append((tname, cname, val))
    candidates.sort(key=lambda x: len(x[2]), reverse=True)

    matches = []
    used: list[tuple[int, int]] = []
    for tname, cname, val in candidates:
        m = re.search(rf"\b{re.escape(val.lower())}\b", nl)
        if m:
            s, e = m.start(), m.end()
            if any(not (e <= us or s >= ue) for us, ue in used):
                continue
            used.append((s, e))
            matches.append((tname, cname, val, s, e, m.group(0)))
    return matches


def _extract_negated_value_lists(
    nl: str, schema: SchemaGraph
) -> list[tuple[str, str, list[str], int, int, str]]:
    """Parse phrases like 'order status is not cancelled or returned' -> NOT IN ('cancelled', 'returned')."""
    out: list[tuple[str, str, list[str], int, int, str]] = []
    pat = re.compile(
        r"\b(?:([a-z_]+)\s+)?(?:is\s+|are\s+)?(?:not|neither|excluding|except)\s+"
        r"([a-z0-9_'\-]+(?:\s*(?:,|or|nor|and)\s*[a-z0-9_'\-]+)*)"
        r"(?=\s*(?:,|;|\b(?:having|where|group|order|ordered|limit|with|who|that)\b|$))"
    )
    for m in pat.finditer(nl):
        col_hint = m.group(1)
        raw_list = m.group(2)
        items = [x.strip().strip("'\"") for x in re.split(r"\s*(?:,|\bor\b|\bnor\b|\band\b)\s*", raw_list) if x.strip()]
        if not items:
            continue
        # Find target (table, column) matching col_hint or any of the categorical values
        target: Optional[tuple[str, str]] = None
        if col_hint:
            for tname, tbl in schema.tables.items():
                for cname in tbl.columns:
                    if cname.lower() == col_hint or col_hint in COLUMN_ALIASES.get(cname, []):
                        target = (tname, cname)
                        break
                if target:
                    break
        if not target:
            for item in items:
                for tname, tbl in schema.tables.items():
                    for cname, col in tbl.columns.items():
                        if any(v.lower() == item.lower() for v in col.categorical_values):
                            target = (tname, cname)
                            break
                    if target:
                        break
                if target:
                    break
        if target:
            out.append((target[0], target[1], items, m.start(), m.end(), m.group(0)))
    return out


def _extract_limit(nl: str) -> Optional[tuple[int, int, int, str]]:
    for pat in (r"\btop\s+(\d+)\b", r"\bfirst\s+(\d+)\b", r"\blimit\s+(\d+)\b", r"\bhighest\s+(\d+)\b", r"\bbottom\s+(\d+)\b"):
        m = re.search(pat, nl)
        if m:
            return int(m.group(1)), m.start(), m.end(), m.group(0)
    return None


def _extract_numeric_filters(nl: str) -> list[tuple[str, float, Optional[float], int, int, str]]:
    out = []
    for m in re.finditer(r"\bbetween\s+\$?(\d+(?:\.\d+)?)\s+and\s+\$?(\d+(?:\.\d+)?)\b", nl):
        out.append(("BETWEEN", float(m.group(1)), float(m.group(2)), m.start(), m.end(), m.group(0)))

    patterns = [
        (r"(?:more than|greater than|over|above|exceeding|at least|>=|>)\s*\$?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(k)?", ">"),
        (r"(?:less than|under|below|at most|<=|<)\s*\$?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(k)?", "<"),
    ]
    for pat, base_op in patterns:
        for m in re.finditer(pat, nl):
            if any(not (m.end() <= s or m.start() >= e) for _, _, _, s, e, _ in out):
                continue
            val = float(m.group(1).replace(",", "")) * (1000.0 if m.group(2) else 1.0)
            op = ">=" if ("at least" in m.group(0) or ">=" in m.group(0)) else (
                "<=" if ("at most" in m.group(0) or "<=" in m.group(0)) else base_op
            )
            out.append((op, val, None, m.start(), m.end(), m.group(0)))
    return out


def _extract_date_filters(nl: str, schema: SchemaGraph) -> list[tuple[str, str, str, int, int, str]]:
    out = []
    for m in re.finditer(r"\b(?:in|during|for|year)\s+(20\d{2})\b", nl):
        yr = m.group(1)
        out.append(("BETWEEN", f"{yr}-01-01", f"{yr}-12-31", m.start(), m.end(), m.group(0)))

    for m in re.finditer(r"\b(?:after|since|from)\s+(20\d{2}-\d{2}-\d{2})\b", nl):
        out.append((">=", m.group(1), "", m.start(), m.end(), m.group(0)))

    for m in re.finditer(r"\b(?:before|until)\s+(20\d{2}-\d{2}-\d{2})\b", nl):
        out.append(("<=", m.group(1), "", m.start(), m.end(), m.group(0)))

    m_days = re.search(r"\b(?:last|past)\s+(\d+)\s+days?\b", nl)
    if m_days and not out:
        days = int(m_days.group(1))
        max_dates = [c.date_range[1] for t in schema.tables.values() for c in t.columns.values() if c.date_range]
        anchor_d = date.fromisoformat(max(max_dates)) if max_dates else date.today()
        out.append((">=", (anchor_d - timedelta(days=days)).isoformat(), "", m_days.start(), m_days.end(), m_days.group(0)))

    m_rec = re.search(r"\brecent(?:ly)?\b", nl)
    if m_rec and not out:
        max_dates = [c.date_range[1] for t in schema.tables.values() for c in t.columns.values() if c.date_range]
        anchor_d = date.fromisoformat(max(max_dates)) if max_dates else date.today()
        out.append((">=", (anchor_d - timedelta(days=90)).isoformat(), "", m_rec.start(), m_rec.end(), m_rec.group(0)))
    return out


def _resolve_phrase_to_metric_column(
    phrase_window: str,
    candidate_tables: list[str],
    schema: SchemaGraph,
    anchor: Optional[str] = None,
) -> Optional[tuple[str, str, bool]]:
    """Resolve a local NL phrase to (table, column, is_line_revenue), never returning an ID column."""
    w = phrase_window.lower()

    # Check line-item revenue formula (quantity * unit_price or quantity * price)
    if any(k in w for k in ("revenue", "sales", "income")):
        for tname, tbl in schema.tables.items():
            if "quantity" in tbl.columns and ("unit_price" in tbl.columns or "price" in tbl.columns):
                if anchor != "customers" or tname in candidate_tables:
                    return tname, "__line_revenue__", True

    # Ordered semantic concept -> candidate column names (never *_id!)
    concept_rules = [
        (["units sold", "unit sold", "items sold", "quantity sold", "units", "qty", "quantity"], ["quantity", "qty", "units_sold"]),
        (["stock", "inventory"], ["stock_qty", "stock"]),
        (["rating", "stars"], ["rating"]),
        (["grade points", "grade point"], ["grade_points"]),
        (["gpa"], ["gpa"]),
        (["grade", "grades"], ["grade_points", "gpa"]),
        (["attendance"], ["attendance_pct"]),
        (["experience"], ["years_experience"]),
        (["credit", "credits"], ["credits"]),
        (["consultation fee", "fee", "fees"], ["consultation_fee", "amount"]),
        (["billing", "bill", "billed"], ["amount", "total_amount"]),
        (["spending", "spent", "spend", "revenue", "sales", "amount"], ["total_amount", "amount", "price", "unit_price"]),
        (["price", "cost", "expensive", "cheap", "cheapest", "priciest"], ["price", "unit_price", "consultation_fee", "amount"]),
    ]

    for words, cols in concept_rules:
        if any(re.search(rf"\b{re.escape(kw)}\b", w) for kw in words):
            for c in cols:
                for t in candidate_tables:
                    if t in schema.tables and c in schema.tables[t].columns and not schema.tables[t].columns[c].is_pk:
                        return t, c, False
                for t, tbl in schema.tables.items():
                    if c in tbl.columns and not tbl.columns[c].is_pk:
                        return t, c, False

    # Direct column name match inside window (excluding PKs and *_id)
    for t in candidate_tables:
        if t in schema.tables:
            for cname, col in schema.tables[t].columns.items():
                if col.is_numeric and not col.is_pk and not cname.endswith("_id"):
                    if re.search(rf"\b{re.escape(cname.replace('_', ' '))}\b", w) or re.search(rf"\b{re.escape(cname)}\b", w):
                        return t, cname, False
    return None


def _extract_requested_metrics(
    nl: str,
    candidate_tables: list[str],
    schema: SchemaGraph,
    anchor: str,
) -> list[MetricSpec]:
    """Extract all requested aggregations (e.g., total units sold, total revenue, average rating)."""
    metrics: list[MetricSpec] = []
    seen_keys: set[tuple[str, str, str]] = set()

    def add_metric(fn: str, tbl: str, col: str, is_line_rev: bool) -> None:
        key = (fn, tbl, col)
        if key in seen_keys:
            return
        seen_keys.add(key)
        if is_line_rev:
            alias = "total_revenue"
            tmpl = "ROUND(SUM({a}.quantity * {a}.unit_price), 2)" if "unit_price" in schema.tables[tbl].columns else "ROUND(SUM({a}.quantity * {a}.price), 2)"
        elif fn == "COUNT":
            pk = schema.tables[tbl].pk_column
            alias = f"{_singular(tbl)}_count" if tbl != anchor else "record_count"
            tmpl = f"COUNT(DISTINCT {{a}}.{pk})" if pk else "COUNT(*)"
        else:
            if col == "quantity":
                alias = "total_units_sold" if fn == "SUM" else f"{fn.lower()}_units_sold"
            else:
                alias = f"{fn.lower()}_{col}"
            tmpl = f"ROUND({fn}({{a}}.{col}), 2)" if fn in ("SUM", "AVG") else f"{fn}({{a}}.{col})"
        metrics.append(MetricSpec(agg_func=fn, table=tbl, column=col, alias=alias, expr_template=tmpl))

    # 0. "<singular_table> count" e.g. "appointment count", "review count", "order count"
    matched_count_spans: list[tuple[int, int]] = []
    for tname, tbl in schema.tables.items():
        if tname == anchor:
            continue
        sing = _singular(tname)
        m_tc = re.search(rf"\b(?:{re.escape(tname)}|{re.escape(sing)})\s+count\b", nl)
        if m_tc:
            add_metric("COUNT", tname, tbl.pk_column or "*", False)
            matched_count_spans.append((m_tc.start(), m_tc.end()))

    # 1. Explicit "<agg_word> <metric_phrase>" pairs (covers multiple metrics in one sentence!)
    agg_phrase_re = re.compile(
        r"\b(total|sum|average|avg|mean|count|number of|how many|maximum|max|minimum|min)\s+"
        r"([a-z_]+(?:\s+[a-z_]+){0,2})"
    )
    for m in agg_phrase_re.finditer(nl):
        if any(cs <= m.start() < ce for cs, ce in matched_count_spans):
            continue
        fn = AGG_SYNONYMS[m.group(1)]
        target_phrase = m.group(2)
        if fn == "COUNT":
            cnt_tbl = None
            for tname in schema.tables:
                if re.search(rf"\b(?:{re.escape(tname)}|{re.escape(_singular(tname))})\b", target_phrase):
                    cnt_tbl = tname
                    break
            if cnt_tbl:
                add_metric("COUNT", cnt_tbl, schema.tables[cnt_tbl].pk_column or "*", False)
                continue
        resolved = _resolve_phrase_to_metric_column(target_phrase, candidate_tables + list(schema.tables.keys()), schema, anchor=anchor)
        if resolved:
            add_metric(fn, resolved[0], resolved[1], resolved[2])

    # 2. Implicit aggregate phrases without explicit 'total'/'average' prefix
    implicit_patterns = [
        (r"\b(?:revenue|sales)\b", "SUM"),
        (r"\b(?:spending|spent)\b", "SUM"),
        (r"\b(?:units sold|unit sold|items sold|quantity sold)\b", "SUM"),
    ]
    for pat, fn in implicit_patterns:
        m = re.search(pat, nl)
        if m:
            resolved = _resolve_phrase_to_metric_column(m.group(0), candidate_tables + list(schema.tables.keys()), schema, anchor=anchor)
            if resolved:
                add_metric(fn, resolved[0], resolved[1], resolved[2])

    return metrics


def _pick_metric(
    nl: str,
    tables: list[str],
    col_hits: list[tuple[str, str, int, int, str]],
    schema: SchemaGraph,
) -> Optional[tuple[str, str]]:
    resolved = _resolve_phrase_to_metric_column(nl, tables, schema)
    if resolved:
        return resolved[0], resolved[1]
    for tname, cname, *_ in col_hits:
        col = schema.tables[tname].columns[cname]
        if col.is_numeric and not col.is_pk and not cname.endswith("_id"):
            return tname, cname
    for t in tables:
        if t in schema.tables:
            for cname, col in schema.tables[t].columns.items():
                if col.is_numeric and not col.is_pk and not cname.endswith("_id"):
                    return t, cname
    return None


def _pick_date_column(
    tables: list[str],
    schema: SchemaGraph,
    nl: str = "",
    metric: Optional[tuple[str, str]] = None,
) -> Optional[tuple[str, str]]:
    if any(w in nl for w in ("signup", "signed up", "registered", "joined")):
        for t in tables:
            for cname, col in schema.tables[t].columns.items():
                if col.is_date and "signup" in cname.lower():
                    return t, cname

    ordered = list(tables)
    if metric and metric[0] in ordered:
        ordered.remove(metric[0])
        ordered.insert(0, metric[0])

    fallback = None
    for t in ordered:
        if t not in schema.tables:
            continue
        for cname, col in schema.tables[t].columns.items():
            if col.is_date:
                if "signup" in cname.lower():
                    fallback = fallback or (t, cname)
                else:
                    return t, cname
    for t, tbl in schema.tables.items():
        for cname, col in tbl.columns.items():
            if col.is_date and "signup" not in cname.lower():
                return t, cname
    return fallback


def _extract_what_if_controls(
    where_preds: list[PredicateSpec],
    having_preds: list[PredicateSpec],
    limit_val: Optional[int],
    schema: SchemaGraph,
) -> list[WhatIfControl]:
    controls = []
    for idx, p in enumerate(where_preds + having_preds):
        if p.op in (">", ">=", "<", "<=") and isinstance(p.value, (int, float)):
            col = schema.tables[p.table].columns.get(p.column)
            stats = col.stats if col else None
            val = float(p.value)
            if p.is_having and p.agg_func == "SUM":
                cmin = 0.0
                cmax = max(val * 2.5, (stats["max"] * 5) if stats else val * 2.5)
                step = round(max(1.0, (cmax - cmin) / 40.0), 2)
            elif stats:
                cmin = float(stats["min"])
                cmax = float(max(stats["max"], val * 1.4))
                span = max(1.0, cmax - cmin)
                step = 0.05 if span <= 5 else (1.0 if span <= 100 else round(span / 40.0, 0))
            else:
                cmin, cmax = 0.0, max(10.0, val * 2.0)
                step = max(1.0, round(cmax / 20.0, 2))

            unit = "$" if any(k in p.column for k in ("price", "amount", "fee")) else ""
            prefix = f"{p.agg_func}({p.column})" if p.is_having and p.agg_func else p.column
            controls.append(
                WhatIfControl(
                    control_id=f"pred_{idx}",
                    label=p.label or f"{prefix} {p.op} {unit}{val:g}",
                    clause_type="HAVING" if p.is_having else "WHERE",
                    table=p.table,
                    column=p.column,
                    op=p.op,
                    current_value=val,
                    min_value=round(cmin, 2),
                    max_value=round(cmax, 2),
                    step=step,
                    unit=unit,
                    agg_func=p.agg_func,
                )
            )

    if limit_val is not None:
        controls.append(
            WhatIfControl(
                control_id="limit_ctrl",
                label="Result Limit (Top N)",
                clause_type="LIMIT",
                table="",
                column="LIMIT",
                op="LIMIT",
                current_value=float(limit_val),
                min_value=1.0,
                max_value=30.0,
                step=1.0,
                unit=" rows",
            )
        )
    return controls


def _make_alias_map(tables: list[str]) -> dict[str, str]:
    alias_map: dict[str, str] = {}
    used = set(RESERVED_ALIASES)
    for t in tables:
        cand = t[0].lower()
        if cand in used:
            cand = t[:2].lower()
        base, idx = cand, 2
        while cand in used:
            cand = f"{base}{idx}"
            idx += 1
        alias_map[t] = cand
        used.add(cand)
    return alias_map


def _partition_fanout_branches(
    anchor: str,
    included_tables: list[str],
    join_edges: list[tuple[str, str, str, str]],
    schema: SchemaGraph,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Identify independent 1-to-many child branches off anchor so they can be pre-aggregated in separate CTEs."""
    # Direct edges out of anchor
    children_of: dict[str, list[tuple[str, str, str]]] = {t: [] for t in included_tables}
    for frm, fcol, to_t, tcol in join_edges:
        children_of.setdefault(frm, []).append((fcol, to_t, tcol))

    anchor_side: list[str] = [anchor]
    branches: list[dict[str, Any]] = []

    def collect_subtree(start_tbl: str) -> tuple[list[str], list[tuple[str, str, str, str]]]:
        sub_tables = [start_tbl]
        sub_edges: list[tuple[str, str, str, str]] = []
        stack = [start_tbl]
        while stack:
            curr = stack.pop(0)
            for fc, nxt, tc in children_of.get(curr, []):
                sub_edges.append((curr, fc, nxt, tc))
                sub_tables.append(nxt)
                stack.append(nxt)
        return sub_tables, sub_edges

    for fcol, child_tbl, tcol in children_of.get(anchor, []):
        # Check multiplicity: if tcol is NOT the child's PK, 1 anchor row -> many child rows (fan-out!)
        is_fanout = schema.tables[child_tbl].pk_column != tcol
        sub_tables, sub_edges = collect_subtree(child_tbl)
        if is_fanout:
            branches.append({
                "root": child_tbl,
                "anchor_col": fcol,
                "root_fk_col": tcol,
                "tables": sub_tables,
                "edges": sub_edges,
            })
        else:
            anchor_side.extend(sub_tables)

    return anchor_side, branches


def _build_fanout_cte_sql(
    anchor: str,
    anchor_cols: list[tuple[str, str]],
    branches: list[dict[str, Any]],
    metrics: list[MetricSpec],
    where_preds: list[PredicateSpec],
    having_preds: list[PredicateSpec],
    order_by_hint: Optional[str],
    limit_val: Optional[int],
    schema: SchemaGraph,
) -> str:
    """Emit separate pre-aggregated CTEs per 1-to-many branch to prevent Cartesian multiplication."""
    anchor_alias = _make_alias_map([anchor])[anchor]
    cte_blocks: list[str] = []
    select_parts: list[str] = [f"{anchor_alias}.{c}" for _, c in anchor_cols]
    join_lines: list[str] = []
    post_where: list[str] = []

    # Map table -> branch index
    tbl_to_branch: dict[str, int] = {}
    for b_idx, br in enumerate(branches):
        for t in br["tables"]:
            tbl_to_branch[t] = b_idx

    # Anchor-level WHERE predicates
    for wp in where_preds:
        if wp.table == anchor:
            post_where.append(wp.sql_fragment({anchor: anchor_alias}))

    branch_metric_refs: dict[tuple[str, str, str], str] = {}
    for b_idx, br in enumerate(branches):
        br_tables = br["tables"]
        br_alias_map = _make_alias_map(br_tables)
        root = br["root"]
        root_alias = br_alias_map[root]
        fk_col = br["root_fk_col"]
        cte_name = f"branch_{root}"

        br_metrics = [m for m in metrics if m.table in br_tables]
        # Also include HAVING metrics belonging to this branch if not already in SELECT
        for hp in having_preds:
            if hp.table in br_tables:
                fn = hp.agg_func or "SUM"
                if not any(m.table == hp.table and m.column == hp.column and m.agg_func == fn for m in br_metrics):
                    alias = "total_units_sold" if hp.column == "quantity" and fn == "SUM" else f"{fn.lower()}_{hp.column}"
                    tmpl = f"ROUND({fn}({{a}}.{hp.column}), 2)" if fn in ("SUM", "AVG") else f"{fn}({{a}}.{hp.column})"
                    br_metrics.append(MetricSpec(fn, hp.table, hp.column, alias, tmpl))

        if not br_metrics:
            pk = schema.tables[root].pk_column or fk_col
            br_metrics.append(MetricSpec("COUNT", root, pk, f"{_singular(root)}_count", f"COUNT(DISTINCT {{a}}.{pk})"))

        cte_selects = [f"{root_alias}.{fk_col} AS join_key"]
        for m in br_metrics:
            expr = m.expr_template.format(a=br_alias_map[m.table])
            cte_selects.append(f"{expr} AS {m.alias}")
            if m.agg_func in ("SUM", "COUNT"):
                sel_expr = f"COALESCE({cte_name}.{m.alias}, 0) AS {m.alias}"
                val_ref = f"COALESCE({cte_name}.{m.alias}, 0)"
            else:
                sel_expr = f"{cte_name}.{m.alias} AS {m.alias}"
                val_ref = f"{cte_name}.{m.alias}"
            select_parts.append(sel_expr)
            branch_metric_refs[(m.agg_func, m.table, m.column)] = val_ref

        cte_lines = [
            f"{cte_name} AS (",
            "    SELECT " + ",\n           ".join(cte_selects),
            f"    FROM {root} AS {root_alias}",
        ]
        for frm, fcol, to_t, tcol in br["edges"]:
            cte_lines.append(
                f"    JOIN {to_t} AS {br_alias_map[to_t]} ON {br_alias_map[frm]}.{fcol} = {br_alias_map[to_t]}.{tcol}"
            )
        br_wheres = [wp.sql_fragment(br_alias_map) for wp in where_preds if wp.table in br_tables]
        if br_wheres:
            cte_lines.append("    WHERE " + "\n      AND ".join(br_wheres))
        cte_lines.append(f"    GROUP BY {root_alias}.{fk_col}")
        cte_lines.append(")")
        cte_blocks.append("\n".join(cte_lines))

        join_lines.append(
            f"LEFT JOIN {cte_name} ON {anchor_alias}.{br['anchor_col']} = {cte_name}.join_key"
        )

        # Convert HAVING predicates on this branch into outer WHERE checks on pre-aggregated columns
        for hp in having_preds:
            if hp.table in br_tables:
                fn = hp.agg_func or "SUM"
                ref = branch_metric_refs.get((fn, hp.table, hp.column))
                if ref:
                    post_where.append(f"{ref} {hp.op} {_sql_literal(hp.value)}")

    lines = [
        "WITH " + ",\n".join(cte_blocks),
        "SELECT " + ",\n       ".join(select_parts),
        f"FROM {anchor} AS {anchor_alias}",
        *join_lines,
    ]
    if post_where:
        lines.append("WHERE " + "\n  AND ".join(post_where))
    if order_by_hint:
        lines.append(f"ORDER BY {order_by_hint}")
    if limit_val is not None:
        lines.append(f"LIMIT {limit_val}")
    return "\n".join(lines) + ";"


def generate_sql(
    prompt: str,
    schema: SchemaGraph,
    prev_spec: Optional[dict[str, Any]] = None,
    llm_config: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    prompt_clean = prompt.strip()
    nl = prompt_clean.lower()

    if llm_config and llm_config.get("api_key"):
        llm_res = _try_llm_translation(prompt_clean, schema, llm_config)
        if llm_res is not None:
            return llm_res

    is_followup = bool(
        prev_spec
        and (
            nl.startswith(("now ", "also ", "only ", "filter ", "sort ", "limit ", "and ", "exclude "))
            or len(nl.split()) <= 5
        )
    )

    table_hits = _match_tables(nl, schema)
    col_hits = _match_columns(nl, schema)
    val_hits = _match_values(nl, schema)
    neg_lists = _extract_negated_value_lists(nl, schema)
    limit_hit = _extract_limit(nl)
    num_filters = _extract_numeric_filters(nl)
    date_filters = _extract_date_filters(nl, schema)

    provenance: list[ProvenanceSpan] = []

    agg_func = None
    agg_span = None
    for kw in sorted(AGG_SYNONYMS.keys(), key=len, reverse=True):
        m = re.search(rf"\b{re.escape(kw)}\b", nl)
        if m:
            agg_func = AGG_SYNONYMS[kw]
            agg_span = (m.start(), m.end(), m.group(0))
            break

    time_grain = (
        "quarter" if re.search(r"\b(quarterly|by quarter|per quarter)\b", nl) else
        "month" if re.search(r"\b(monthly|by month|per month)\b", nl) else
        "year" if re.search(r"\b(yearly|by year|per year|annual)\b", nl) else None
    )
    has_group_cue = bool(re.search(r"\b(by|per|for each|each)\b", nl) or time_grain or agg_func)

    # Determine anchor first from explicit table mentions
    anchor = table_hits[0][0] if table_hits else (
        prev_spec["anchor_table"] if (is_followup and prev_spec and prev_spec.get("anchor_table")) else None
    )

    # Collect ONLY tables genuinely needed by explicit table hits, filter values, or explicit non-ID columns
    needed_tables: list[str] = []
    for tname, s, e, phrase in table_hits:
        if tname not in needed_tables:
            needed_tables.append(tname)
            provenance.append(ProvenanceSpan(phrase, s, e, f"FROM/JOIN {tname}", "table"))

    for tname, _, _, *_ in val_hits:
        if tname not in needed_tables:
            needed_tables.append(tname)
    for tname, _, *_ in neg_lists:
        if tname not in needed_tables:
            needed_tables.append(tname)

    for tname, cname, *_ in col_hits:
        if not cname.endswith("_id") and tname not in needed_tables:
            # Prefer keeping column on an already-needed table when column name exists in multiple
            same_col_already = any(cname in schema.tables[nt].columns for nt in needed_tables)
            if not same_col_already:
                needed_tables.append(tname)

    if is_followup and prev_spec and not needed_tables:
        needed_tables = list(prev_spec.get("tables", []))

    if not needed_tables:
        for tname, tbl in schema.tables.items():
            if tbl.row_count > 0:
                needed_tables.append(tname)
                break

    if anchor is None:
        anchor = needed_tables[0]

    # Extract all requested metrics in the prompt
    metrics = _extract_requested_metrics(nl, needed_tables, schema, anchor=anchor)
    for ms in metrics:
        if ms.table not in needed_tables:
            needed_tables.append(ms.table)

    # If prompt asks about spending/revenue without explicit orders/order_items hit, resolve cleanly
    metric = _pick_metric(nl, needed_tables, col_hits, schema)
    if metric and metric[0] not in needed_tables:
        needed_tables.append(metric[0])

    use_line_revenue = any(m.column == "__line_revenue__" for m in metrics) or (
        "revenue" in nl and "order_items" in needed_tables
    )

    date_col = None
    if date_filters or time_grain:
        date_col = _pick_date_column(needed_tables, schema, nl=nl, metric=metric)
        if date_col and date_col[0] not in needed_tables:
            needed_tables.append(date_col[0])

    # Bind each numeric filter strictly to its immediate conjunction segment (never bleed across 'and' / 'having')
    context_preds: list[PredicateSpec] = []
    boundary_re = re.compile(r"(?:,|;|\band\b|\bwhere\b|\bhaving\b|\border(?:ed)?\s+by\b|\blimit\b)")
    for op, v1, v2, s, e, phrase in num_filters:
        left_part = nl[:s]
        right_part = nl[e:]
        left_boundaries = list(boundary_re.finditer(left_part))
        seg_start = left_boundaries[-1].end() if left_boundaries else 0
        right_boundary = boundary_re.search(right_part)
        seg_end = e + right_boundary.start() if right_boundary else len(nl)
        local_ctx = nl[seg_start:seg_end].strip()

        # Check if condition refers to count of a joined child table (e.g., "at least 3 appointments")
        cnt_tbl_match = None
        for tname in schema.tables:
            if tname != anchor and re.search(rf"\b(?:{re.escape(tname)}|{re.escape(_singular(tname))})\b", local_ctx):
                if not re.search(r"\b(price|amount|fee|rating|gpa|grade|credit|units|quantity|experience|stock)\b", local_ctx):
                    cnt_tbl_match = tname
                    break

        if cnt_tbl_match:
            if cnt_tbl_match not in needed_tables:
                needed_tables.append(cnt_tbl_match)
            pk = schema.tables[cnt_tbl_match].pk_column or "*"
            pred = PredicateSpec(
                table=cnt_tbl_match,
                column=pk,
                op=op,
                value=v1,
                value_end=v2,
                is_having=True,
                agg_func="COUNT",
                label=f"COUNT(DISTINCT {pk}) {op} {v1}",
                raw_expr=f"COUNT(DISTINCT {{a}}.{pk}) {op} {_sql_literal(v1)}" if pk != "*" else f"COUNT(*) {op} {_sql_literal(v1)}",
            )
            context_preds.append(pred)
            continue

        resolved = _resolve_phrase_to_metric_column(local_ctx, needed_tables + list(schema.tables.keys()), schema, anchor=anchor)
        if not resolved and metric:
            resolved = (metric[0], metric[1], False)
        if not resolved:
            t_fb, c_fb = _pick_any_numeric(needed_tables, schema)
            resolved = (t_fb, c_fb, False)

        ftbl, fcol, is_line_rev = resolved
        if ftbl not in needed_tables:
            needed_tables.append(ftbl)

        has_agg_cue = bool(
            re.search(r"\b(average|avg|mean|total|sum|count|units sold|sold|spent|spending)\b", local_ctx)
            or (ftbl != anchor and schema.tables[ftbl].pk_column and any(fk.to_table == anchor for fk in schema.tables[ftbl].foreign_keys))
        )

        if is_line_rev:
            expr_col = "quantity * unit_price" if "unit_price" in schema.tables[ftbl].columns else "quantity * price"
            pred = PredicateSpec(
                table=ftbl,
                column="quantity",
                op=op,
                value=v1,
                value_end=v2,
                is_having=True,
                agg_func="SUM",
                label=f"SUM({expr_col}) {op} {v1}",
                raw_expr=f"SUM({{a}}.{expr_col}) {op} {_sql_literal(v1)}",
            )
            context_preds.append(pred)
        elif has_agg_cue:
            fn = "AVG" if re.search(r"\b(average|avg|mean)\b", local_ctx) else ("COUNT" if "count" in local_ctx else "SUM")
            pred = PredicateSpec(
                table=ftbl,
                column=fcol,
                op=op,
                value=v1,
                value_end=v2,
                is_having=True,
                agg_func=fn,
                label=f"{fn}({fcol}) {op} {v1}",
            )
            context_preds.append(pred)
        else:
            pred = PredicateSpec(
                table=ftbl,
                column=fcol,
                op=op,
                value=v1,
                value_end=v2,
                label=f"{fcol} {op} {v1}",
            )
            context_preds.append(pred)

    # Connect ONLY the genuinely needed tables via BFS
    included_tables, join_edges = schema.connect_tables(anchor, needed_tables)
    alias_map = _make_alias_map(included_tables)

    where_preds: list[PredicateSpec] = []
    having_preds: list[PredicateSpec] = []

    if is_followup and prev_spec:
        where_preds = [PredicateSpec(**p) for p in prev_spec.get("where_predicates", []) if p["table"] in alias_map]
        having_preds = [PredicateSpec(**p) for p in prev_spec.get("having_predicates", []) if p["table"] in alias_map]

    # Add multi-value NOT IN negations first (e.g. "status is not cancelled or returned")
    neg_spans: list[tuple[int, int]] = []
    for tname, cname, items, s, e, phrase in neg_lists:
        if tname in alias_map:
            pred = PredicateSpec(
                table=tname,
                column=cname,
                op="NOT IN",
                value=items,
                label=f"{cname} NOT IN ({', '.join(items)})",
            )
            where_preds.append(pred)
            neg_spans.append((s, e))
            provenance.append(ProvenanceSpan(phrase, s, e, pred.sql_fragment(alias_map), "filter"))

    # Add single categorical value filters (skipping spans already captured by neg_lists)
    for tname, cname, val, s, e, phrase in val_hits:
        if any(not (e <= ns or s >= ne) for ns, ne in neg_spans):
            continue
        if tname in alias_map:
            neg = bool(re.search(rf"\b(not|exclude|except|without)\s+{re.escape(phrase)}\b", nl))
            op = "!=" if neg else "="
            pred = PredicateSpec(table=tname, column=cname, op=op, value=val, label=f"{cname} {op} '{val}'")
            where_preds = [p for p in where_preds if not (p.table == tname and p.column == cname and p.op in ("=", "!="))]
            where_preds.append(pred)
            provenance.append(ProvenanceSpan(phrase, s, e, pred.sql_fragment(alias_map), "filter", note=f"Matched {tname}.{cname} = '{val}'"))

    if date_filters and date_col:
        dt_tbl, dt_col = date_col
        for op, v1, v2, s, e, phrase in date_filters:
            pred = PredicateSpec(
                table=dt_tbl,
                column=dt_col,
                op=op,
                value=v1,
                value_end=v2 if op == "BETWEEN" else None,
                label=f"{dt_col} {op} {v1}" + (f"..{v2}" if v2 else ""),
            )
            where_preds.append(pred)
            provenance.append(ProvenanceSpan(phrase, s, e, pred.sql_fragment(alias_map), "date_filter"))

    # Superlative ranking ("top 5 most expensive", "cheapest 3") sorts without adding an unrequested WHERE threshold
    is_superlative = bool(
        re.search(r"\b(most\s+\w+|least\s+\w+|cheapest|priciest|highest|lowest|best|worst)\b", nl)
        or limit_hit is not None
    )

    if not num_filters and not is_superlative:
        for kw, cfg in FUZZY_MODIFIERS.items():
            m = re.search(rf"\b{re.escape(kw)}\b", nl)
            if m:
                target = _find_fuzzy_target(included_tables, cfg["hints"], schema)
                if target:
                    ftbl, fcol = target
                    col_prof = schema.tables[ftbl].columns[fcol]
                    if col_prof.stats and cfg["pct"] in col_prof.stats:
                        threshold = col_prof.stats[cfg["pct"]]
                        pred = PredicateSpec(
                            table=ftbl,
                            column=fcol,
                            op=cfg["op"],
                            value=threshold,
                            label=f"{fcol} {cfg['op']} {threshold} ({cfg['pct'].upper()})",
                        )
                        where_preds.append(pred)
                        provenance.append(
                            ProvenanceSpan(
                                m.group(0), m.start(), m.end(), pred.sql_fragment(alias_map),
                                "fuzzy_calibrated",
                                note=f"Set to {cfg['pct'].upper()} of {ftbl}.{fcol} ({threshold})",
                            )
                        )
                break

    # Attach context-bound numeric predicates to WHERE or HAVING
    for cp, (_, _, _, s, e, phrase) in zip(context_preds, num_filters):
        if cp.raw_expr and "{a}" in cp.raw_expr:
            cp.raw_expr = cp.raw_expr.format(a=alias_map[cp.table])
        if cp.is_having:
            having_preds.append(cp)
            provenance.append(ProvenanceSpan(phrase, s, e, cp.sql_fragment(alias_map), "having_filter"))
        else:
            where_preds.append(cp)
            provenance.append(ProvenanceSpan(phrase, s, e, cp.sql_fragment(alias_map), "filter"))

    # Collect all requested non-aggregated columns to ensure none are omitted from SELECT
    anchor_prof = schema.tables[anchor]
    anchor_alias = alias_map[anchor]
    requested_attrs: list[tuple[str, str]] = []
    if anchor_prof.pk_column:
        requested_attrs.append((anchor, anchor_prof.pk_column))
    if anchor_prof.display_column and anchor_prof.display_column != anchor_prof.pk_column:
        requested_attrs.append((anchor, anchor_prof.display_column))

    # Extract requested SELECT attributes ONLY from the projection zone (before WHERE/HAVING/ORDER BY)
    proj_split = re.search(r"\b(where|having|order(?:ed)?\s+by|sort(?:ed)?\s+by|limit)\b", nl)
    proj_end = proj_split.start() if proj_split else len(nl)

    neg_col_set = {(t, c) for t, c, *_ in neg_lists}
    for tname, cname, s, e, phrase in col_hits:
        if tname in alias_map and not cname.endswith("_id"):
            if s >= proj_end:
                continue
            if (tname, cname) in neg_col_set:
                continue
            if any(m.table == tname and m.column == cname for m in metrics):
                continue
            if (tname, cname) not in requested_attrs:
                if tname == anchor or schema.tables[tname].pk_column:
                    requested_attrs.append((tname, cname))

    limit_val = limit_hit[0] if limit_hit else (
        int(prev_spec["limit"]) if (is_followup and prev_spec and prev_spec.get("limit") and "all" not in nl) else None
    )
    if limit_hit:
        provenance.append(ProvenanceSpan(limit_hit[3], limit_hit[1], limit_hit[2], f"LIMIT {limit_val}", "limit"))

    # Determine explicit ORDER BY target; avoid matching 'at least' as 'least'
    order_target_hint: Optional[str] = None
    m_ord = re.search(r"\b(?:order(?:ed)?|sort(?:ed)?)\s+by\s+([a-z_ ]+?)(?:\s+(?:asc|desc|ascending|descending|limit|top)\b|$)", nl)
    ord_asc = bool(re.search(r"\b(asc|ascending|lowest|cheapest|smallest|bottom)\b|(?<!\bat\s)\bleast\s+\w+", nl))
    ord_dir = "ASC" if ord_asc else "DESC"
    if m_ord:
        ord_phrase = m_ord.group(1).strip()
        for ms in metrics:
            if ms.column.replace("_", " ") in ord_phrase or ms.alias.replace("_", " ") in ord_phrase or (
                "revenue" in ord_phrase and "revenue" in ms.alias
            ) or ("unit" in ord_phrase and "unit" in ms.alias) or ("rating" in ord_phrase and "rating" in ms.alias):
                order_target_hint = f"{ms.alias} {ord_dir}"
                break

    # Check for multi-branch 1-to-many fan-out (Problem 5: prevent duplicate aggregation!)
    anchor_side, fanout_branches = _partition_fanout_branches(anchor, included_tables, join_edges, schema)
    agg_branches = [
        br for br in fanout_branches
        if any(m.table in br["tables"] for m in metrics) or any(hp.table in br["tables"] for hp in having_preds)
    ]

    if len(fanout_branches) >= 2 and len(agg_branches) >= 1 and not time_grain:
        # Use CTE fan-out decomposition!
        anchor_cols_only = [(t, c) for t, c in requested_attrs if t == anchor]
        if not order_target_hint and metrics:
            order_target_hint = f"{metrics[0].alias} {ord_dir}"
        sql = _build_fanout_cte_sql(
            anchor=anchor,
            anchor_cols=anchor_cols_only,
            branches=fanout_branches,
            metrics=metrics,
            where_preds=where_preds,
            having_preds=having_preds,
            order_by_hint=order_target_hint,
            limit_val=limit_val,
            schema=schema,
        )
        spec_dict = {
            "anchor_table": anchor,
            "tables": included_tables,
            "alias_map": alias_map,
            "joins": [{"from_table": f, "from_col": fc, "to_table": t, "to_col": tc} for f, fc, t, tc in join_edges],
            "select_exprs": [f"{anchor_alias}.{c}" for _, c in anchor_cols_only] + [m.alias for m in metrics],
            "where_predicates": [p.to_dict() for p in where_preds],
            "group_by_exprs": [],
            "having_predicates": [p.to_dict() for p in having_preds],
            "order_by_exprs": [order_target_hint] if order_target_hint else [],
            "limit": limit_val,
            "is_cte_fanout": True,
        }
        sem = validate_sql_semantics(sql, schema)
        return {
            "mode": "local",
            "sql": sql,
            "spec": spec_dict,
            "provenance": [p.to_dict() for p in provenance],
            "reverse_english": build_reverse_english(spec_dict),
            "what_if_controls": [],
            "join_path_summary": [f"{f}.{fc} = {t}.{tc}" for f, fc, t, tc in join_edges],
            "semantic_validation": sem,
        }

    # Standard single-block SQL generation (preserves full Why-Not? & What-If StructuredSpec!)
    group_by_exprs: list[str] = []
    select_exprs: list[str] = []
    order_by_exprs: list[str] = []

    is_agg = bool(agg_func or having_preds or metrics or time_grain or (has_group_cue and len(included_tables) > 1 and "count" in nl))
    if limit_hit and metric and metric[0] != anchor and agg_func in (None, "SUM", "COUNT", "AVG"):
        is_agg = True
        agg_func = agg_func or "SUM"

    dim_col = None
    m_by = re.search(r"\b(?:by|per|each)\s+([a-z_ ]+?)(?:\s+(?:in|for|with|where|over|above|under|from|during|having|ordered)\b|$)", nl)
    if m_by:
        dim_phrase = m_by.group(1).strip()
        for tname, cname, s, e, phrase in col_hits:
            if (phrase in dim_phrase or dim_phrase in phrase) and (not schema.tables[tname].columns[cname].is_numeric or cname == "enrollment_year"):
                dim_col = (tname, cname)
                provenance.append(ProvenanceSpan(phrase, s, e, f"GROUP BY {alias_map[tname]}.{cname}", "group_by"))
                break

    # CTE support: "above average" / "below average"
    cte_prefix = ""
    avg_cmp = re.search(r"\b(?:above|greater than|more than|higher than|exceeding)\s+(?:the\s+)?average\b", nl)
    avg_cmp_low = re.search(r"\b(?:below|less than|lower than|under)\s+(?:the\s+)?average\b", nl)
    if (avg_cmp or avg_cmp_low) and metric and metric[0] in alias_map and not num_filters:
        mtbl, mcol = metric
        m_alias = alias_map[mtbl]
        cmp_op = ">" if avg_cmp else "<"
        cte_prefix = f"WITH avg_stats AS (\n    SELECT ROUND(AVG({mcol}), 2) AS avg_val FROM {mtbl}\n)\n"
        if mtbl == anchor:
            where_preds.append(
                PredicateSpec(
                    table=mtbl,
                    column=mcol,
                    op=cmp_op,
                    value="avg_stats.avg_val",
                    label=f"{mcol} {cmp_op} AVG({mcol})",
                    raw_expr=f"{m_alias}.{mcol} {cmp_op} (SELECT avg_val FROM avg_stats)",
                )
            )
            agg_func = None
            is_agg = False
        else:
            having_preds.append(
                PredicateSpec(
                    table=mtbl,
                    column=mcol,
                    op=cmp_op,
                    value="avg_stats.avg_val",
                    is_having=True,
                    agg_func="SUM",
                    label=f"SUM({mcol}) {cmp_op} AVG",
                    raw_expr=f"SUM({m_alias}.{mcol}) {cmp_op} (SELECT avg_val FROM avg_stats)",
                )
            )
            is_agg = True
            agg_func = "SUM"

    # Subquery / LEFT JOIN support: "customers with no orders" / "all products including those with no reviews"
    use_left_join = bool(re.search(r"\b(including|even if|with or without|all\s+\w+\s+and\s+their)\b", nl))
    no_rel_match = re.search(r"\b(?:with no|without(?: any)?|never|zero)\s+([a-z_]+)\b", nl)
    if no_rel_match and len(included_tables) >= 2 and not use_left_join:
        missing_tbl = next((t for t in included_tables if t != anchor), None)
        if missing_tbl:
            edge = next((j for j in join_edges if j[2] == missing_tbl or j[0] == missing_tbl), None)
            if edge:
                frm_t, frm_c, to_t, to_c = edge
                if frm_t == anchor:
                    where_preds.append(
                        PredicateSpec(
                            table=anchor,
                            column=frm_c,
                            op="NOT IN",
                            value="",
                            label=f"No linked {missing_tbl}",
                            raw_expr=f"{anchor_alias}.{frm_c} NOT IN (SELECT {to_c} FROM {to_t} WHERE {to_c} IS NOT NULL)",
                        )
                    )
                    included_tables = [anchor]
                    join_edges = []
                    is_agg = False
                    agg_func = None
                    metrics = []
                    if metric and metric[0] != anchor:
                        metric = None
                    where_preds = [p for p in where_preds if p.table == anchor]
                    having_preds = []

    if time_grain and date_col:
        dt_alias = alias_map[date_col[0]]
        if time_grain == "quarter":
            period_expr = f"strftime('%Y', {dt_alias}.{date_col[1]}) || '-Q' || ((CAST(strftime('%m', {dt_alias}.{date_col[1]}) AS INTEGER) - 1) / 3 + 1)"
        else:
            fmt = "%Y-%m" if time_grain == "month" else "%Y"
            period_expr = f"strftime('{fmt}', {dt_alias}.{date_col[1]})"
        fn = agg_func or "COUNT"
        m_expr = _agg_expr(fn, metric, alias_map, anchor_prof, use_line_revenue)
        m_alias = _metric_alias(fn, metric, use_line_revenue)
        select_exprs = [f"{period_expr} AS period", f"{m_expr} AS {m_alias}"]
        group_by_exprs = [period_expr]
        order_by_exprs = ["period ASC"]
        if agg_span:
            provenance.append(ProvenanceSpan(agg_span[2], agg_span[0], agg_span[1], f"{m_expr} AS {m_alias}", "aggregation"))

    elif is_agg:
        fn = agg_func or ("COUNT" if "count" in nl or "how many" in nl else "SUM")
        if dim_col and dim_col[0] in alias_map and not metrics[1:]:
            d_ref = f"{alias_map[dim_col[0]]}.{dim_col[1]}"
            m_expr = _agg_expr(fn, metric, alias_map, anchor_prof, use_line_revenue)
            m_alias = _metric_alias(fn, metric, use_line_revenue)
            select_exprs = [d_ref, f"{m_expr} AS {m_alias}"]
            group_by_exprs = [d_ref]
            order_by_exprs = [order_target_hint or f"{m_alias} {ord_dir}"]
        else:
            scalar_count = (
                fn == "COUNT"
                and not limit_hit
                and not use_left_join
                and not re.search(r"\b(by|per|each|and their)\b", nl)
                and not metrics[1:]
                and bool(re.match(r"^\s*(count|how many|number of|total number)\b", nl))
            )
            if scalar_count:
                pk = anchor_prof.pk_column or "*"
                cnt_expr = f"COUNT(DISTINCT {anchor_alias}.{pk})" if len(included_tables) > 1 and pk != "*" else "COUNT(*)"
                select_exprs = [f"{cnt_expr} AS total_count"]
            else:
                # Include all requested anchor/dimension attributes in SELECT & GROUP BY
                for t, c in requested_attrs:
                    if t in alias_map:
                        ref = f"{alias_map[t]}.{c}"
                        if ref not in select_exprs:
                            select_exprs.append(ref)
                            group_by_exprs.append(ref)

                if metrics:
                    for ms in metrics:
                        expr = ms.expr_template.format(a=alias_map[ms.table])
                        select_exprs.append(f"{expr} AS {ms.alias}")
                    order_by_exprs = [order_target_hint or f"{metrics[0].alias} {ord_dir}"]
                else:
                    m_expr = _agg_expr(fn, metric, alias_map, anchor_prof, use_line_revenue)
                    m_alias = _metric_alias(fn, metric, use_line_revenue)
                    select_exprs.append(f"{m_expr} AS {m_alias}")
                    order_by_exprs = [order_target_hint or f"{m_alias} {ord_dir}"]
        if agg_span and select_exprs:
            provenance.append(ProvenanceSpan(agg_span[2], agg_span[0], agg_span[1], select_exprs[-1], "aggregation"))

    else:
        cols = []
        for t, c in requested_attrs:
            if t in alias_map:
                ref = f"{alias_map[t]}.{c}"
                if ref not in cols:
                    cols.append(ref)
        for cname in anchor_prof.columns:
            ref = f"{anchor_alias}.{cname}"
            if ref not in cols and len(cols) < 6:
                cols.append(ref)
        for p in where_preds:
            ref = f"{alias_map[p.table]}.{p.column}"
            if ref not in cols:
                cols.append(ref)
        if metric and metric[0] in alias_map:
            m_ref = f"{alias_map[metric[0]]}.{metric[1]}"
            if m_ref not in cols:
                cols.append(m_ref)
        select_exprs = cols

        if (limit_hit or re.search(r"\b(sort|order|highest|lowest|top|best|most\s+\w+|cheapest|priciest)\b", nl)) and metric and metric[0] in alias_map:
            order_by_exprs = [f"{alias_map[metric[0]]}.{metric[1]} {ord_dir}"]

    if "asc" in nl or "ascending" in nl:
        order_by_exprs = [o.replace("DESC", "ASC") for o in order_by_exprs]

    sql = cte_prefix + _assemble_sql(
        anchor, alias_map, join_edges, select_exprs, where_preds, group_by_exprs, having_preds, order_by_exprs, limit_val,
        join_type="LEFT JOIN" if use_left_join else "JOIN",
    )

    spec_dict = {
        "anchor_table": anchor,
        "tables": included_tables,
        "alias_map": alias_map,
        "joins": [{"from_table": f, "from_col": fc, "to_table": t, "to_col": tc} for f, fc, t, tc in join_edges],
        "select_exprs": select_exprs,
        "where_predicates": [p.to_dict() for p in where_preds],
        "group_by_exprs": group_by_exprs,
        "having_predicates": [p.to_dict() for p in having_preds],
        "order_by_exprs": order_by_exprs,
        "limit": limit_val,
    }

    # Detect ambiguous top-N ranking without an explicit metric (e.g. "Show top 5 customers")
    clarification = _detect_clarification(nl, anchor, limit_val, metrics, col_hits, schema)

    sem = validate_sql_semantics(sql, schema)
    return {
        "mode": "local",
        "sql": sql,
        "spec": spec_dict,
        "provenance": [p.to_dict() for p in provenance],
        "reverse_english": build_reverse_english(spec_dict),
        "what_if_controls": [c.to_dict() for c in _extract_what_if_controls(where_preds, having_preds, limit_val, schema)],
        "join_path_summary": [f"{f}.{fc} = {t}.{tc}" for f, fc, t, tc in join_edges],
        "semantic_validation": sem,
        "clarification": clarification,
    }


def _detect_clarification(
    nl: str,
    anchor: str,
    limit_val: Optional[int],
    metrics: list[MetricSpec],
    col_hits: list[tuple[str, str, int, int, str]],
    schema: SchemaGraph,
) -> Optional[dict[str, Any]]:
    """Ask a quick clarifying question when a top-N query omits how to rank records."""
    if not limit_val or metrics:
        return None
    if re.search(r"\b(by|expensive|cheapest|priciest|rated|rating|spending|spent|revenue|sales|gpa|fee|experience|price|credits|stock|salary|amount|count|order(?:ed)?\s+by|sort(?:ed)?\s+by)\b", nl):
        return None
    if any(not c.endswith("_id") and schema.tables[t].columns[c].is_numeric for t, c, *_ in col_hits):
        return None

    options: list[str] = []
    # Suggest numeric columns directly on the anchor table
    tbl = schema.tables.get(anchor)
    if tbl:
        for cname, col in tbl.columns.items():
            if col.is_numeric and not col.is_pk and not cname.endswith("_id"):
                options.append(f"Show top {limit_val} {anchor} by {cname.replace('_', ' ')}")
                if len(options) >= 2:
                    break

    # Suggest 1-to-many child aggregations connected to anchor via FK
    for edge in schema.edges:
        if edge.to_table == anchor and edge.from_table in schema.tables:
            child = schema.tables[edge.from_table]
            num_cols = [c for c in child.columns.values() if c.is_numeric and not c.is_pk and not c.name.endswith("_id")]
            if num_cols:
                options.append(f"Show top {limit_val} {anchor} by total {num_cols[0].name.replace('_', ' ')}")
            options.append(f"Show top {limit_val} {anchor} by {_singular(child.name)} count")
        if len(options) >= 4:
            break

    # Deduplicate
    seen = set()
    unique_opts = [o for o in options if not (o in seen or seen.add(o))][:4]
    if len(unique_opts) < 2:
        return None
    return {
        "question": f"How would you like to rank the top {limit_val} {anchor}?",
        "options": unique_opts,
    }


def _find_fuzzy_target(tables: list[str], hints: list[str], schema: SchemaGraph) -> Optional[tuple[str, str]]:
    for hint in hints:
        for t in tables:
            if hint in schema.tables[t].columns and schema.tables[t].columns[hint].stats:
                return t, hint
    for t in tables:
        for cname, col in schema.tables[t].columns.items():
            if col.is_numeric and not col.is_pk and col.stats:
                return t, cname
    return None


def _pick_any_numeric(tables: list[str], schema: SchemaGraph) -> tuple[str, str]:
    for t in tables:
        for cname, col in schema.tables[t].columns.items():
            if col.is_numeric and not col.is_pk and not cname.endswith("_id"):
                return t, cname
    first_t = tables[0]
    return first_t, next(iter(schema.tables[first_t].columns))


def _agg_expr(
    fn: str,
    metric: Optional[tuple[str, str]],
    alias_map: dict[str, str],
    anchor_prof: TableProfile,
    use_line_revenue: bool,
) -> str:
    if use_line_revenue and "order_items" in alias_map:
        oi = alias_map["order_items"]
        price_col = "unit_price" if "unit_price" in anchor_prof.columns or True else "price"
        return f"ROUND(SUM({oi}.quantity * {oi}.{price_col}), 2)"
    if fn == "COUNT":
        return f"COUNT({alias_map[metric[0]]}.{metric[1]})" if metric and metric[0] in alias_map else "COUNT(*)"
    if metric and metric[0] in alias_map:
        if metric[1] == "__line_revenue__":
            a = alias_map[metric[0]]
            return f"ROUND(SUM({a}.quantity * {a}.unit_price), 2)"
        ref = f"{alias_map[metric[0]]}.{metric[1]}"
        return f"ROUND({fn}({ref}), 2)" if fn in ("SUM", "AVG") else f"{fn}({ref})"
    pk = anchor_prof.pk_column or "*"
    return f"COUNT({alias_map[anchor_prof.name]}.{pk})" if pk != "*" else "COUNT(*)"


def _metric_alias(fn: str, metric: Optional[tuple[str, str]], use_line_revenue: bool) -> str:
    if use_line_revenue:
        return "total_revenue"
    if fn == "COUNT":
        return "record_count"
    if metric and metric[1] == "__line_revenue__":
        return "total_revenue"
    return f"{fn.lower()}_{metric[1]}" if metric else "metric_value"


def _assemble_sql(
    anchor: str,
    alias_map: dict[str, str],
    join_edges: list[tuple[str, str, str, str]],
    select_exprs: list[str],
    where_preds: list[PredicateSpec],
    group_by_exprs: list[str],
    having_preds: list[PredicateSpec],
    order_by_exprs: list[str],
    limit_val: Optional[int],
    join_type: str = "JOIN",
) -> str:
    lines = [
        "SELECT " + ",\n       ".join(select_exprs),
        f"FROM {anchor} AS {alias_map[anchor]}",
    ]
    for frm, fcol, to_t, tcol in join_edges:
        lines.append(f"{join_type} {to_t} AS {alias_map[to_t]} ON {alias_map[frm]}.{fcol} = {alias_map[to_t]}.{tcol}")
    if where_preds:
        lines.append("WHERE " + "\n  AND ".join(p.sql_fragment(alias_map) for p in where_preds))
    if group_by_exprs:
        lines.append("GROUP BY " + ", ".join(group_by_exprs))
    if having_preds:
        lines.append("HAVING " + "\n   AND ".join(p.sql_fragment(alias_map) for p in having_preds))
    if order_by_exprs:
        lines.append("ORDER BY " + ", ".join(order_by_exprs))
    if limit_val is not None:
        lines.append(f"LIMIT {limit_val}")
    return "\n".join(lines) + ";"


def build_reverse_english(spec: dict[str, Any]) -> str:
    anchor = spec.get("anchor_table", "records")
    joins = spec.get("joins", [])
    where_preds = spec.get("where_predicates", [])
    group_by = spec.get("group_by_exprs", [])
    having_preds = spec.get("having_predicates", [])
    order_by = spec.get("order_by_exprs", [])
    limit = spec.get("limit")

    parts = [f"Reads **{anchor}**"]
    if joins:
        parts.append(f"joined with **{', '.join(j['to_table'] for j in joins)}**")
    if where_preds:
        conds = [p.get("label") or f"{p['column']} {p['op']} {p['value']}" for p in where_preds]
        parts.append(f"filtered by **{' AND '.join(conds)}**")
    if group_by:
        parts.append(f"grouped by **{', '.join(group_by)}**")
    if having_preds:
        hconds = [p.get("label") or f"{p.get('agg_func', '')}({p['column']}) {p['op']} {p['value']}" for p in having_preds]
        parts.append(f"keeping groups with **{' AND '.join(hconds)}**")
    if order_by:
        parts.append(f"ordered by **{', '.join(order_by)}**")
    if limit:
        parts.append(f"limited to **{limit}** rows")
    return ", ".join(parts) + "."


def rebuild_sql_with_what_if(spec: dict[str, Any], overrides: dict[str, float]) -> tuple[str, dict[str, Any]]:
    new_spec = json.loads(json.dumps(spec))
    alias_map = new_spec["alias_map"]

    where_preds = [PredicateSpec(**p) for p in new_spec.get("where_predicates", [])]
    having_preds = [PredicateSpec(**p) for p in new_spec.get("having_predicates", [])]

    for idx, pred in enumerate(where_preds + having_preds):
        key = f"pred_{idx}"
        if key in overrides:
            pred.value = overrides[key]
            prefix = f"{pred.agg_func}({pred.column})" if pred.is_having and pred.agg_func else pred.column
            pred.label = f"{prefix} {pred.op} {pred.value:g}"

    new_limit = new_spec.get("limit")
    if "limit_ctrl" in overrides:
        new_limit = max(1, int(round(overrides["limit_ctrl"])))
        new_spec["limit"] = new_limit

    new_spec["where_predicates"] = [p.to_dict() for p in where_preds]
    new_spec["having_predicates"] = [p.to_dict() for p in having_preds]

    joins = [(j["from_table"], j["from_col"], j["to_table"], j["to_col"]) for j in new_spec.get("joins", [])]
    sql = _assemble_sql(
        new_spec["anchor_table"],
        alias_map,
        joins,
        new_spec["select_exprs"],
        where_preds,
        new_spec["group_by_exprs"],
        having_preds,
        new_spec["order_by_exprs"],
        new_limit,
    )
    return sql, new_spec


def _try_llm_translation(prompt: str, schema: SchemaGraph, llm_config: dict[str, str]) -> Optional[dict[str, Any]]:
    api_key = llm_config.get("api_key", "").strip()
    endpoint = llm_config.get("endpoint", "https://api.openai.com/v1/chat/completions").strip()
    model = llm_config.get("model", "gpt-4o-mini").strip()
    if not api_key:
        return None

    schema_summary = {
        tname: {
            "columns": [f"{c.name} ({c.data_type})" for c in t.columns.values()],
            "fks": [f"{fk.from_col} -> {fk.to_table}.{fk.to_col}" for fk in t.foreign_keys],
        }
        for tname, t in schema.tables.items()
    }
    sys_msg = (
        "You are a SQLite SQL assistant. Return ONLY one read-only SQLite SELECT query "
        "without markdown fences. Never invent unrequested WHERE filters, never join unnecessary tables, "
        "and aggregate independent 1-to-many child tables in separate CTEs to avoid duplicate counts/sums. "
        "Schema:\n" + json.dumps(schema_summary)
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
        "temperature": 0,
    }).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        sql = data["choices"][0]["message"]["content"].strip()
        sql = re.sub(r"^```(?:sql)?\s*|\s*```$", "", sql, flags=re.IGNORECASE | re.DOTALL).strip()
        return {
            "mode": f"llm ({model})",
            "sql": sql,
            "spec": None,
            "provenance": [],
            "reverse_english": "Generated via external LLM API and checked by the read-only validator.",
            "what_if_controls": [],
            "join_path_summary": [],
            "semantic_validation": validate_sql_semantics(sql, schema),
        }
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError):
        return None


def generate_schema_suggestions(schema: SchemaGraph) -> list[str]:
    """Generate practical NL query suggestions directly from the connected database's tables and columns."""
    suggestions: list[str] = []
    tables = list(schema.tables.values())

    for tbl in tables:
        num_cols = [c for c in tbl.columns.values() if c.is_numeric and not c.is_pk and not c.name.endswith("_id")]
        if num_cols:
            col_phrase = num_cols[0].name.replace("_", " ")
            suggestions.append(f"Show top 5 {tbl.name} by {col_phrase}")
            suggestions.append(f"Find {tbl.name} with {col_phrase} above average")
            break

    for tbl in tables:
        cat_cols = [c for c in tbl.columns.values() if c.categorical_values and len(c.categorical_values) <= 15]
        num_cols = [c for c in tbl.columns.values() if c.is_numeric and not c.is_pk and not c.name.endswith("_id")]
        if cat_cols and num_cols:
            suggestions.append(f"Average {num_cols[0].name.replace('_', ' ')} per {cat_cols[0].name.replace('_', ' ')}")
            break

    if schema.edges:
        edge = schema.edges[0]
        from_tbl = schema.tables.get(edge.from_table)
        to_tbl = schema.tables.get(edge.to_table)
        if from_tbl and to_tbl:
            num_cols = [c for c in from_tbl.columns.values() if c.is_numeric and not c.is_pk and not c.name.endswith("_id")]
            if num_cols:
                suggestions.append(f"Show top 5 {to_tbl.name} by total {num_cols[0].name.replace('_', ' ')}")
            else:
                suggestions.append(f"Count {from_tbl.name} per {to_tbl.name}")

    for tbl in tables:
        date_cols = [c for c in tbl.columns.values() if c.is_date and "signup" not in c.name.lower()]
        if date_cols:
            suggestions.append(f"Monthly {tbl.name} count")
            break

    for tbl in tables:
        cat_cols = [c for c in tbl.columns.values() if c.categorical_values and 2 <= len(c.categorical_values) <= 15]
        if cat_cols:
            suggestions.append(f"Show {tbl.name} in {cat_cols[0].categorical_values[0]}")
            break

    seen = set()
    return [s for s in suggestions if not (s in seen or seen.add(s))][:6]


def analyze_chart_suitability(columns: list[str], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Inspect query output columns/rows and recommend the best chart types (or mark unsuitable)."""
    if not rows or len(rows) < 2 or len(columns) < 2:
        return {
            "suitable": False,
            "reason": "Charts require at least 2 rows and 2 columns (a label/dimension and a numeric value).",
            "recommended": None,
            "available_types": [],
            "label_col": None,
            "numeric_cols": [],
        }

    numeric_cols = [
        c for c in columns
        if isinstance(rows[0].get(c), (int, float))
        and not isinstance(rows[0].get(c), bool)
        and not c.endswith("_id")
        and c.lower() != "id"
    ]
    if not numeric_cols:
        return {
            "suitable": False,
            "reason": "No numeric metric column found to plot.",
            "recommended": None,
            "available_types": [],
            "label_col": None,
            "numeric_cols": [],
        }

    dim_cols = [c for c in columns if c not in numeric_cols]
    label_col = dim_cols[0] if dim_cols else columns[0]

    sample_labels = [str(r.get(label_col, "")) for r in rows[:10]]
    is_time = any(re.match(r"^\d{4}(?:-\d{2}|-Q\d)?", s) for s in sample_labels)

    if len(numeric_cols) >= 2 and not dim_cols:
        recommended = "scatter"
        available = ["scatter", "bar", "line"]
    elif is_time:
        recommended = "line"
        available = ["line", "area", "bar"]
    elif len(rows) <= 7 and len(numeric_cols) == 1:
        recommended = "bar"
        available = ["bar", "pie", "doughnut", "line", "area"]
    else:
        recommended = "bar"
        available = ["bar", "line", "area", "pie", "doughnut"] + (["scatter"] if len(numeric_cols) >= 2 else [])

    return {
        "suitable": True,
        "reason": "",
        "recommended": recommended,
        "available_types": available,
        "label_col": label_col,
        "numeric_cols": numeric_cols,
        "default_y_col": numeric_cols[-1],
    }
