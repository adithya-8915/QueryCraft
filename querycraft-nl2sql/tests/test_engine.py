"""Comprehensive unit and integration tests for QueryCraft NL2SQL Platform."""

from __future__ import annotations

import base64
import io
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as backend_app
from engine.nl2sql import analyze_chart_suitability, generate_schema_suggestions, generate_sql
from engine.safety import validate_readonly_sql, validate_sql_semantics
from engine.sample_dbs import ensure_sample_databases
from engine.schema_inspector import inspect_schema
from engine.why_not import diagnose_why_not, find_excluded_and_near_misses, run_what_if_diff


class TestQueryCraftPlatform(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_dir = Path(tempfile.mkdtemp(prefix="querycraft_test_"))
        cls.db_paths = ensure_sample_databases(cls.tmp_dir)
        cls.ecom_schema = inspect_schema(cls.db_paths["ecommerce"])
        cls.health_schema = inspect_schema(cls.db_paths["healthcare"])
        cls.uni_schema = inspect_schema(cls.db_paths["university"])
        backend_app.HISTORY.clear_all()

    def test_schema_inspector_and_bfs_join(self) -> None:
        self.assertIn("customers", self.ecom_schema.tables)
        self.assertIn("products", self.ecom_schema.tables)
        path = self.ecom_schema.find_join_path("customers", "products")
        self.assertIsNotNone(path)
        self.assertEqual(path[0][0], "customers")
        self.assertEqual(path[-1][2], "products")
        self.assertLessEqual(len(path), 3)

    def test_no_hallucinated_conditions_on_superlatives(self) -> None:
        plan = generate_sql("Show the top 5 most expensive products", self.ecom_schema)
        sql = plan["sql"]
        self.assertNotIn("WHERE", sql.upper(), msg=f"Unexpected WHERE hallucinated:\n{sql}")
        self.assertIn("ORDER BY", sql.upper())
        self.assertIn("DESC", sql.upper())
        self.assertIn("LIMIT 5", sql.upper())
        res = backend_app._execute_ro_query(self.db_paths["ecommerce"], sql)
        self.assertEqual(res["row_count"], 5)

    def test_quantile_fuzzy_calibration(self) -> None:
        plan = generate_sql("Find expensive Electronics products", self.ecom_schema)
        sql = plan["sql"]
        self.assertIn("products", sql)
        self.assertIn("Electronics", sql)
        p75 = self.ecom_schema.tables["products"].columns["price"].stats["p75"]
        self.assertIn(str(p75).rstrip("0").rstrip("."), sql)
        self.assertTrue(any(p["role"] == "fuzzy_calibrated" for p in plan["provenance"]))

    def test_cte_and_subquery_support(self) -> None:
        plan_cte = generate_sql("Find products with price above average", self.ecom_schema)
        self.assertTrue(plan_cte["sql"].startswith("WITH avg_stats AS"))
        res_cte = backend_app._execute_ro_query(self.db_paths["ecommerce"], plan_cte["sql"])
        self.assertGreater(res_cte["row_count"], 0)

        plan_sub = generate_sql("Find customers with no orders", self.ecom_schema)
        self.assertIn("NOT IN (SELECT", plan_sub["sql"])
        safety = validate_readonly_sql(plan_sub["sql"], self.db_paths["ecommerce"])
        self.assertTrue(safety.safe)

    def test_multi_table_nl2sql_and_execution(self) -> None:
        prompts = [
            ("ecommerce", self.ecom_schema, "Show top 5 customers by total spending in 2025"),
            ("ecommerce", self.ecom_schema, "Total revenue by category for delivered orders"),
            ("ecommerce", self.ecom_schema, "Which customers spent over $1500?"),
            ("ecommerce", self.ecom_schema, "Monthly order count in 2025"),
            ("healthcare", self.health_schema, "Show top 5 doctors by appointment count"),
            ("university", self.uni_schema, "Count students enrolled in Computer Science"),
        ]
        for db_id, schema, prompt in prompts:
            plan = generate_sql(prompt, schema)
            safety = validate_readonly_sql(plan["sql"], self.db_paths[db_id])
            self.assertTrue(safety.safe, msg=f"Failed safety for '{prompt}': {safety.reason}\n{plan['sql']}")
            res = backend_app._execute_ro_query(self.db_paths[db_id], plan["sql"])
            self.assertGreater(res["row_count"], 0, msg=f"0 rows for '{prompt}':\n{plan['sql']}")

    def test_safety_guardrail_blocks_writes(self) -> None:
        bad_queries = [
            "DROP TABLE customers;",
            "DELETE FROM orders WHERE order_id = 1;",
            "SELECT * FROM customers; DROP TABLE orders;",
            "PRAGMA table_info(customers);",
            "INSERT INTO customers VALUES (999, 'x', 'x', 'x', 'x', 'x', '2025-01-01');",
        ]
        for q in bad_queries:
            report = validate_readonly_sql(q, self.db_paths["ecommerce"])
            self.assertFalse(report.safe, msg=f"Should have blocked: {q}")

    def test_why_not_and_what_if_diff(self) -> None:
        prompt = "Which customers spent over $1500?"
        plan = generate_sql(prompt, self.ecom_schema)
        exec_res = backend_app._execute_ro_query(self.db_paths["ecommerce"], plan["sql"])
        candidates = find_excluded_and_near_misses(
            self.db_paths["ecommerce"], self.ecom_schema, plan["spec"], exec_res["rows"]
        )
        self.assertGreater(len(candidates["excluded"]), 0)
        self.assertGreater(len(candidates["near_misses"]), 0)

        target_id = candidates["near_misses"][0]["id"]
        diag = diagnose_why_not(self.db_paths["ecommerce"], self.ecom_schema, plan["spec"], target_id)
        self.assertTrue(diag["available"])
        self.assertTrue(any(not c["passed"] for c in diag["checks"]))

        if diag["relaxations"]:
            rel = diag["relaxations"][0]
            diff = run_what_if_diff(
                self.db_paths["ecommerce"],
                self.ecom_schema,
                plan["spec"],
                exec_res["rows"],
                {rel["control_id"]: rel["value"]},
            )
            self.assertGreaterEqual(diff["new_count"], diff["baseline_count"])
            self.assertGreater(len(diff["added_rows"]), 0)

    def test_followup_refinement(self) -> None:
        p1 = generate_sql("Show top 5 customers by total spending", self.ecom_schema)
        p2 = generate_sql("now limit 3", self.ecom_schema, prev_spec=p1["spec"])
        self.assertIn("LIMIT 3", p2["sql"])

    def test_explain_and_smart_sql_error_correction(self) -> None:
        broken_sql = "SELECT prodct_name, price FROM products LIMIT 5"
        exec_fail = backend_app.execute_custom_sql(
            backend_app.ExecuteSQLRequest(db_id="ecommerce", sql=broken_sql)
        )
        self.assertIn("error", exec_fail)

        fix = backend_app.fix_sql(
            backend_app.FixSQLRequest(
                db_id="ecommerce",
                sql=broken_sql,
                error_message=exec_fail["error"],
            )
        )
        self.assertTrue(fix["can_fix"])
        self.assertIn("product_name", fix["corrected_sql"])
        self.assertTrue(fix["safety"]["safe"])

        exp = backend_app.explain_sql(
            backend_app.ExplainSQLRequest(
                db_id="ecommerce",
                sql="SELECT p.category, SUM(o.total_amount) FROM orders o JOIN order_items oi ON o.order_id = oi.order_id JOIN products p ON oi.product_id = p.product_id GROUP BY p.category ORDER BY 2 DESC LIMIT 5",
            )
        )
        clauses = {c["clause"] for c in exp["clauses"]}
        self.assertIn("SELECT", clauses)
        self.assertIn("GROUP BY", clauses)
        self.assertIn("LIMIT", clauses)

    def test_history_analytics_suggestions_and_table_preview(self) -> None:
        backend_app.HISTORY.clear_all()
        nl_res = backend_app.run_nl2sql(
            backend_app.NL2SQLRequest(db_id="ecommerce", prompt="Total revenue by category for delivered orders")
        )
        self.assertGreater(nl_res["row_count"], 0)
        self.assertTrue(nl_res["chart_info"]["suitable"])

        hist = backend_app.list_history(search="revenue")
        self.assertEqual(len(hist["entries"]), 1)
        entry_id = hist["entries"][0]["id"]

        analytics = backend_app.get_analytics(db_id="ecommerce")
        self.assertEqual(analytics["total_queries"], 1)
        self.assertEqual(analytics["successful_queries"], 1)
        self.assertEqual(analytics["database"]["db_type"], "sqlite")

        backend_app.delete_history_entry(entry_id)
        self.assertEqual(len(backend_app.list_history()["entries"]), 0)

        # Scalar count should be marked unsuitable for charting
        scalar_chart = analyze_chart_suitability(["total_count"], [{"total_count": 12}])
        self.assertFalse(scalar_chart["suitable"])

        # Schema suggestions should use real tables
        sugg = generate_schema_suggestions(self.ecom_schema)
        self.assertGreaterEqual(len(sugg), 3)

        # Table preview endpoint
        prev = backend_app.preview_table("ecommerce", "products", limit=5, offset=0)
        self.assertEqual(len(prev["rows"]), 5)
        self.assertEqual(prev["total_rows"], 24)

    def test_csv_xlsx_exports_and_upload_validation(self) -> None:
        cols = ["category", "revenue"]
        rows = [{"category": "Electronics", "revenue": 12345.67}, {"category": "Books", "revenue": 890.5}]

        csv_resp = backend_app.export_csv(backend_app.ExportDataRequest(columns=cols, rows=rows))
        self.assertIn(b"Electronics,12345.67", csv_resp.body)

        xlsx_resp = backend_app.export_xlsx(backend_app.ExportDataRequest(columns=cols, rows=rows))
        with zipfile.ZipFile(io.BytesIO(xlsx_resp.body)) as zf:
            names = set(zf.namelist())
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/worksheets/sheet1.xml", names)
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("Electronics", sheet_xml)
            self.assertIn("12345.67", sheet_xml)

        # Reject invalid .db upload
        bad_b64 = base64.b64encode(b"NOT_A_SQLITE_FILE").decode("ascii")
        with self.assertRaises(Exception):
            backend_app.upload_dataset(
                backend_app.UploadDatasetRequest(
                    dataset_name="bad_db",
                    files=[backend_app.UploadedFileItem(filename="evil.db", content_base64=bad_b64)],
                )
            )

        # Valid CSV upload + schema detection + query
        csv_text = "emp_id,name,department,salary\n1,Ada,Engineering,140000\n2,Bob,Sales,95000\n3,Cara,Engineering,125000\n"
        b64 = base64.b64encode(csv_text.encode("utf-8")).decode("ascii")
        up_res = backend_app.upload_dataset(
            backend_app.UploadDatasetRequest(
                dataset_name="Test HR",
                files=[backend_app.UploadedFileItem(filename="employees.csv", content_base64=b64)],
            )
        )
        self.assertEqual(up_res["db_id"], "custom_test_hr")
        hr_res = backend_app.run_nl2sql(
            backend_app.NL2SQLRequest(db_id="custom_test_hr", prompt="Find Engineering employees")
        )
        self.assertEqual(hr_res["row_count"], 2)

        # Cleanup uploaded test db & history
        test_db_file = backend_app.CUSTOM_DIR / "test_hr.db"
        if test_db_file.exists():
            test_db_file.unlink()
        backend_app.DB_PATHS.pop("custom_test_hr", None)
        backend_app.DB_META.pop("custom_test_hr", None)
        backend_app.SCHEMA_CACHE.pop("custom_test_hr", None)
        backend_app.HISTORY.clear_all()

    def test_complex_fanout_cte_prevents_duplicate_aggregation(self) -> None:
        prompt = (
            "Show top 10 products with category, total units sold, total revenue, and average rating "
            "where order status is not cancelled or returned, having at least 5 units sold "
            "and average rating above 4, ordered by highest revenue"
        )
        res = backend_app.run_nl2sql(backend_app.NL2SQLRequest(db_id="ecommerce", prompt=prompt))
        sql = res["sql"]
        self.assertTrue(res["safety"]["safe"], msg=res.get("error"))
        self.assertTrue(sql.startswith("WITH "), msg=f"Expected CTE decomposition:\n{sql}")
        self.assertNotIn("customers", sql.lower(), msg="Should not join unnecessary customers table")
        self.assertNotIn("SUM(o.product_id)", sql, msg="Must not confuse product_id with quantity")
        self.assertIn("NOT IN ('cancelled', 'returned')", sql)
        self.assertIn("ORDER BY total_revenue DESC", sql)
        self.assertIn("LIMIT 10", sql)

        # Verify all requested columns are present in output
        self.assertGreater(res["row_count"], 0)
        row0 = res["rows"][0]
        for col in ("product_name", "category", "total_units_sold", "total_revenue", "avg_rating"):
            self.assertIn(col, row0)

        # Ground-truth check: verify ThinkBook / Spin Bike units sold wasn't multiplied by reviews
        conn = sqlite3.connect(self.db_paths["ecommerce"])
        gt_units = conn.execute(
            """
            SELECT SUM(oi.quantity) FROM order_items oi
            JOIN orders o ON oi.order_id = o.order_id
            WHERE oi.product_id = ? AND LOWER(o.status) NOT IN ('cancelled', 'returned')
            """,
            (row0["product_id"],),
        ).fetchone()[0]
        conn.close()
        self.assertEqual(float(row0["total_units_sold"]), float(gt_units))

    def test_left_join_and_multi_schema_group_having(self) -> None:
        # 1. LEFT JOIN preserves all 24 products even if review count is 0
        lj_res = backend_app.run_nl2sql(
            backend_app.NL2SQLRequest(
                db_id="ecommerce",
                prompt="Show all products and their review count including products with no reviews",
            )
        )
        self.assertTrue(lj_res["safety"]["safe"], msg=lj_res.get("error"))
        self.assertIn("LEFT JOIN reviews", lj_res["sql"])
        self.assertEqual(lj_res["row_count"], 24)
        self.assertIn("review_count", lj_res["columns"])
        self.assertNotIn("record_count", lj_res["columns"])

        # 2. Healthcare multi-JOIN + GROUP BY + HAVING + NOT IN
        hc_res = backend_app.run_nl2sql(
            backend_app.NL2SQLRequest(
                db_id="healthcare",
                prompt="Show top 5 doctors with department name and appointment count where appointment status is not cancelled, having at least 3 appointments",
            )
        )
        self.assertTrue(hc_res["safety"]["safe"], msg=hc_res.get("error"))
        self.assertEqual(hc_res["row_count"], 5)
        self.assertIn("department_name", hc_res["columns"])
        self.assertIn("appointment_count", hc_res["columns"])
        self.assertTrue(all(r["appointment_count"] >= 3 for r in hc_res["rows"]))

        # 3. University multi-JOIN + WHERE + GROUP BY
        uni_res = backend_app.run_nl2sql(
            backend_app.NL2SQLRequest(
                db_id="university",
                prompt="Show top 5 students with department name and average grade points having GPA above 3.5",
            )
        )
        self.assertTrue(uni_res["safety"]["safe"], msg=uni_res.get("error"))
        self.assertEqual(uni_res["row_count"], 5)
        self.assertIn("department_name", uni_res["columns"])
        self.assertIn("avg_grade_points", uni_res["columns"])

    def test_semantic_validator_catches_fanout_and_bad_joins(self) -> None:
        bad_fanout_sql = (
            "SELECT p.product_name, SUM(oi.quantity), AVG(r.rating) "
            "FROM products p "
            "JOIN order_items oi ON p.product_id = oi.product_id "
            "JOIN reviews r ON p.product_id = r.product_id "
            "GROUP BY p.product_name"
        )
        sem = validate_sql_semantics(bad_fanout_sql, self.ecom_schema)
        self.assertFalse(sem["valid"])
        self.assertTrue(any("duplicate aggregation" in i.lower() for i in sem["issues"]))

        bad_col_sql = "SELECT p.product_name FROM products p JOIN orders o ON p.product_id = o.nonexistent_col"
        sem2 = validate_sql_semantics(bad_col_sql, self.ecom_schema)
        self.assertFalse(sem2["valid"])
        backend_app.HISTORY.clear_all()


if __name__ == "__main__":
    unittest.main(verbosity=2)
