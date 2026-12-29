"""Reads SQLite table metadata, column stats, and builds a foreign-key graph."""

import math
import re
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass
class ColumnProfile:
    name: str
    data_type: str
    is_pk: bool
    is_numeric: bool
    is_date: bool
    distinct_count: int = 0
    sample_values: list[Any] = field(default_factory=list)
    categorical_values: list[str] = field(default_factory=list)
    stats: Optional[dict[str, float]] = None
    date_range: Optional[tuple[str, str]] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.data_type,
            "is_pk": self.is_pk,
            "is_numeric": self.is_numeric,
            "is_date": self.is_date,
            "distinct_count": self.distinct_count,
            "sample_values": self.sample_values[:5],
            "stats": self.stats,
            "date_range": list(self.date_range) if self.date_range else None,
        }


@dataclass
class ForeignKeyEdge:
    from_table: str
    from_col: str
    to_table: str
    to_col: str
    inferred: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_table": self.from_table,
            "from_col": self.from_col,
            "to_table": self.to_table,
            "to_col": self.to_col,
            "inferred": self.inferred,
        }


@dataclass
class TableProfile:
    name: str
    row_count: int
    columns: dict[str, ColumnProfile]
    pk_column: Optional[str]
    display_column: Optional[str]
    foreign_keys: list[ForeignKeyEdge] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "row_count": self.row_count,
            "pk_column": self.pk_column,
            "display_column": self.display_column,
            "columns": [c.as_dict() for c in self.columns.values()],
            "foreign_keys": [fk.as_dict() for fk in self.foreign_keys],
        }


@dataclass
class SchemaGraph:
    db_path: Path
    tables: dict[str, TableProfile]
    edges: list[ForeignKeyEdge]
    adjacency: dict[str, list[tuple[str, str, str]]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tables": [t.as_dict() for t in self.tables.values()],
            "edges": [e.as_dict() for e in self.edges],
        }

    def find_join_path(self, start: str, target: str) -> Optional[list[tuple[str, str, str, str]]]:
        if start == target:
            return []
        if start not in self.adjacency or target not in self.adjacency:
            return None

        visited = {start}
        q = deque([(start, [])])
        while q:
            curr, path = q.popleft()
            for nxt, local_col, remote_col in self.adjacency.get(curr, []):
                if nxt in visited:
                    continue
                step = path + [(curr, local_col, nxt, remote_col)]
                if nxt == target:
                    return step
                visited.add(nxt)
                q.append((nxt, step))
        return None

    def connect_tables(self, anchor: str, targets: list[str]) -> tuple[list[str], list[tuple[str, str, str, str]]]:
        included = [anchor]
        seen = {anchor}
        joins: list[tuple[str, str, str, str]] = []

        for target in targets:
            if target in seen:
                continue
            best_path = None
            for src in included:
                cand = self.find_join_path(src, target)
                if cand is not None and (best_path is None or len(cand) < len(best_path)):
                    best_path = cand
            if not best_path:
                continue
            for frm, fcol, to_tbl, tcol in best_path:
                if to_tbl not in seen:
                    joins.append((frm, fcol, to_tbl, tcol))
                    included.append(to_tbl)
                    seen.add(to_tbl)
        return included, joins


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * pct
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    return float(sorted_vals[lo] * (1.0 - (pos - lo)) + sorted_vals[hi] * (pos - lo))


def _pick_display_column(table_name: str, columns: dict[str, ColumnProfile]) -> Optional[str]:
    singular = table_name[:-1] if table_name.endswith("s") else table_name
    candidates = [
        f"{singular}_name", "name", "title", f"{singular}_title",
        "course_title", "product_name", "doctor_name", "patient_name",
        "student_name", "department_name", "email", "course_code",
    ]
    for name in candidates:
        if name in columns:
            return name
    for cname, col in columns.items():
        if not col.is_pk and not col.is_numeric and not col.is_date:
            return cname
    return next(iter(columns), None)


def inspect_schema(db_path: Path) -> SchemaGraph:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = conn.cursor()

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
    table_names = [row[0] for row in cur.fetchall()]

    tables: dict[str, TableProfile] = {}
    edges: list[ForeignKeyEdge] = []
    adjacency: dict[str, list[tuple[str, str, str]]] = {t: [] for t in table_names}

    for tname in table_names:
        cur.execute(f'SELECT COUNT(*) FROM "{tname}"')
        row_count = int(cur.fetchone()[0])

        cur.execute(f'PRAGMA table_info("{tname}")')
        columns: dict[str, ColumnProfile] = {}
        pk_col: Optional[str] = None

        for _, cname, ctype, _, _, pk in cur.fetchall():
            ctype_u = (ctype or "TEXT").upper()
            is_pk = bool(pk)
            if is_pk and pk_col is None:
                pk_col = cname

            is_num = any(k in ctype_u for k in ("INT", "REAL", "FLOAT", "DOUBLE", "NUM", "DEC"))
            cur.execute(f'SELECT "{cname}" FROM "{tname}" WHERE "{cname}" IS NOT NULL LIMIT 300')
            vals = [r[0] for r in cur.fetchall()]

            cur.execute(f'SELECT COUNT(DISTINCT "{cname}") FROM "{tname}"')
            distinct_cnt = int(cur.fetchone()[0])

            is_date = False
            date_range = None
            if not is_num and vals:
                sample_strs = [str(v) for v in vals[:10]]
                if all(ISO_DATE_RE.match(s) for s in sample_strs) or "date" in cname.lower():
                    cur.execute(f'SELECT MIN("{cname}"), MAX("{cname}") FROM "{tname}" WHERE "{cname}" IS NOT NULL')
                    dmin, dmax = cur.fetchone()
                    if dmin and dmax and ISO_DATE_RE.match(str(dmin)):
                        is_date = True
                        date_range = (str(dmin)[:10], str(dmax)[:10])

            stats = None
            if is_num and vals and not is_pk:
                cur.execute(f'SELECT "{cname}" FROM "{tname}" WHERE "{cname}" IS NOT NULL ORDER BY "{cname}"')
                nums = []
                for r in cur.fetchall():
                    try:
                        nums.append(float(r[0]))
                    except (TypeError, ValueError):
                        pass
                if nums:
                    stats = {
                        "min": round(nums[0], 2),
                        "p25": round(_percentile(nums, 0.25), 2),
                        "median": round(_percentile(nums, 0.50), 2),
                        "p75": round(_percentile(nums, 0.75), 2),
                        "p90": round(_percentile(nums, 0.90), 2),
                        "max": round(nums[-1], 2),
                        "mean": round(sum(nums) / len(nums), 2),
                    }

            cat_vals = []
            if not is_num and not is_date and distinct_cnt <= 60:
                cur.execute(f'SELECT DISTINCT "{cname}" FROM "{tname}" WHERE "{cname}" IS NOT NULL ORDER BY "{cname}" LIMIT 60')
                cat_vals = [str(r[0]) for r in cur.fetchall()]

            samples = []
            seen_vals = set()
            for v in vals:
                if v not in seen_vals:
                    seen_vals.add(v)
                    samples.append(v)
                if len(samples) >= 6:
                    break

            columns[cname] = ColumnProfile(
                name=cname,
                data_type=ctype_u,
                is_pk=is_pk,
                is_numeric=is_num,
                is_date=is_date,
                distinct_count=distinct_cnt,
                sample_values=samples,
                categorical_values=cat_vals,
                stats=stats,
                date_range=date_range,
            )

        tables[tname] = TableProfile(
            name=tname,
            row_count=row_count,
            columns=columns,
            pk_column=pk_col,
            display_column=_pick_display_column(tname, columns),
        )

    seen_edges = set()
    for tname in table_names:
        cur.execute(f'PRAGMA foreign_key_list("{tname}")')
        for _, _, ref_table, from_col, to_col, *_ in cur.fetchall():
            if ref_table in tables:
                edge = ForeignKeyEdge(tname, from_col, ref_table, to_col, inferred=False)
                tables[tname].foreign_keys.append(edge)
                key = (tname, from_col, ref_table, to_col)
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(edge)
                    adjacency[tname].append((ref_table, from_col, to_col))
                    adjacency[ref_table].append((tname, to_col, from_col))

    # For uploaded CSVs (which lack FK constraints), infer links by matching *_id column names
    pk_lookup = {t.pk_column: tname for tname, t in tables.items() if t.pk_column}
    for tname, tbl in tables.items():
        for cname in tbl.columns:
            if cname == tbl.pk_column:
                continue
            target_tbl = pk_lookup.get(cname)
            if target_tbl and target_tbl != tname:
                key = (tname, cname, target_tbl, cname)
                rev = (target_tbl, cname, tname, cname)
                if key not in seen_edges and rev not in seen_edges:
                    edge = ForeignKeyEdge(tname, cname, target_tbl, cname, inferred=True)
                    tbl.foreign_keys.append(edge)
                    seen_edges.add(key)
                    edges.append(edge)
                    adjacency[tname].append((target_tbl, cname, cname))
                    adjacency[target_tbl].append((tname, cname, cname))

    conn.close()
    return SchemaGraph(db_path=db_path, tables=tables, edges=edges, adjacency=adjacency)
