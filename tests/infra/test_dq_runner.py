"""Tests for the DQ execution engine.

Validates threshold evaluation, rule loading, SQL execution, table reference
parsing, and the rule lifecycle (proposed -> approved -> active).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from unittest.mock import patch

import duckdb
import pytest

from brightsmith.infra.dq_runner import (
    DQValidationError,
    _extract_table_refs,
    _rewrite_sql,
    approve_rules,
    evaluate_threshold,
    execute_sql_rule,
    load_rules,
    run_rules,
    validate_after_write,
)

# ---------------------------------------------------------------------------
# Threshold evaluation
# ---------------------------------------------------------------------------


class TestEvaluateThreshold:
    """evaluate_threshold parses expressions and compares correctly."""

    def test_result_equals_zero_pass(self):
        passed, _ = evaluate_threshold(0, "result = 0")
        assert passed is True

    def test_result_equals_zero_fail(self):
        passed, _ = evaluate_threshold(5, "result = 0")
        assert passed is False

    def test_result_count_equals_zero_pass(self):
        passed, _ = evaluate_threshold(0, "result_count = 0")
        assert passed is True

    def test_result_count_equals_zero_fail(self):
        passed, _ = evaluate_threshold(3, "result_count = 0")
        assert passed is False

    def test_result_gte_pass(self):
        passed, _ = evaluate_threshold(30.0, "result >= 25.0")
        assert passed is True

    def test_result_gte_fail(self):
        passed, _ = evaluate_threshold(20.0, "result >= 25.0")
        assert passed is False

    def test_result_gte_boundary(self):
        passed, _ = evaluate_threshold(25.0, "result >= 25.0")
        assert passed is True

    def test_null_result_fails_a_value_threshold(self):
        """NULL is not 0: an aggregate over no rows is NULL, which let a rule over a missing file pass
        (SEC example, mcp-per-share-split-basis dq-rule-writer)."""
        for threshold in ("result = 0", "result <= 0", "result >= 0"):
            passed, detail = evaluate_threshold(None, threshold)
            assert passed is False and "NULL" in detail, threshold

    def test_null_row_count_is_still_zero(self):
        passed, _ = evaluate_threshold(None, "result_count = 0")
        assert passed is True

    def test_threshold_with_suffix_stripped(self):
        """Thresholds like '100% -- zero violations' should parse the comparison from context."""
        # These don't have a parseable comparison -- they're implementation-only rules
        passed, detail = evaluate_threshold(0, "100% — zero violations")
        assert passed is False  # unparseable
        assert "unparseable" in detail

    def test_detail_includes_actual_value(self):
        _, detail = evaluate_threshold(5, "result = 0")
        assert "actual=5" in detail

    def test_double_equals(self):
        passed, _ = evaluate_threshold(0, "result == 0")
        assert passed is True

    def test_not_equals(self):
        passed, _ = evaluate_threshold(5, "result != 0")
        assert passed is True

    def test_less_than(self):
        passed, _ = evaluate_threshold(3, "result < 5")
        assert passed is True

    def test_greater_than(self):
        passed, _ = evaluate_threshold(10, "result > 5")
        assert passed is True


# ---------------------------------------------------------------------------
# Table reference extraction
# ---------------------------------------------------------------------------


MEDALLION = {"bronze", "silver", "gold", "mcp"}


class TestExtractTableRefs:
    """_extract_table_refs finds namespace.table patterns in SQL."""

    def test_any_namespace_the_caller_knows(self):
        """2026-09-08 audit item 13: consumable.* used to be invisible because
        only the four medallion names counted as namespaces."""
        sql = "SELECT COUNT(*) FROM consumable.program_career_paths p JOIN base.x b ON p.id = b.id"
        assert _extract_table_refs(sql, {"consumable", "base"}) == [
            ("consumable", "program_career_paths"),
            ("base", "x"),
        ]
        assert _extract_table_refs(sql, MEDALLION) == []

    def test_single_table(self):
        refs = _extract_table_refs("SELECT * FROM silver.financial_facts", MEDALLION)
        assert ("silver", "financial_facts") in refs

    def test_cross_namespace_join(self):
        sql = "SELECT * FROM bronze.xbrl_company_facts r JOIN silver.entity_mappings m ON r.cik = m.cik"
        refs = _extract_table_refs(sql, MEDALLION)
        assert ("bronze", "xbrl_company_facts") in refs
        assert ("silver", "entity_mappings") in refs

    def test_skips_alias_column_refs(self):
        sql = "SELECT r.cik, m.status FROM bronze.xbrl_company_facts r JOIN silver.entity_mappings m ON r.cik = m.cik"
        refs = _extract_table_refs(sql, MEDALLION)
        # r.cik and m.status should be skipped (not known namespaces)
        assert ("r", "cik") not in refs
        assert ("m", "status") not in refs
        # But real table refs should be found
        assert ("bronze", "xbrl_company_facts") in refs
        assert ("silver", "entity_mappings") in refs

    def test_deduplicates(self):
        sql = "SELECT * FROM silver.financial_facts f WHERE f.cik IN (SELECT cik FROM silver.financial_facts)"
        refs = _extract_table_refs(sql, MEDALLION)
        assert refs.count(("silver", "financial_facts")) == 1

    def test_no_table_refs(self):
        refs = _extract_table_refs("SELECT 1", MEDALLION)
        assert refs == []

    def test_table_name_with_digits(self):
        """M4/T6a — a table name containing digits (e.g. a year-partitioned
        table) must resolve; the old `[a-z_]+` pattern couldn't match it."""
        refs = _extract_table_refs("SELECT * FROM gold.revenue_2024", MEDALLION)
        assert ("gold", "revenue_2024") in refs

    def test_table_name_with_digits_in_join(self):
        sql = "SELECT * FROM gold.revenue_2024 r JOIN silver.entity_mappings m ON r.cik = m.cik"
        refs = _extract_table_refs(sql, MEDALLION)
        assert ("gold", "revenue_2024") in refs
        assert ("silver", "entity_mappings") in refs

    def test_skips_namespace_table_inside_string_literal(self):
        """A namespace.table token inside a single-quoted string literal is
        string DATA (e.g. a provenance/value_source tag), not a table ref, and
        must not be registered/rewritten."""
        sql = (
            "SELECT COUNT(*) FROM silver.networth_position "
            "WHERE value_source = 'bronze.holdings.market_value'"
        )
        refs = _extract_table_refs(sql, MEDALLION)
        assert ("silver", "networth_position") in refs
        assert ("bronze", "holdings") not in refs

    def test_finds_real_ref_alongside_literal(self):
        """A real bronze.holdings FROM/JOIN ref is still found even when the same
        namespace.table text also appears inside a string literal."""
        sql = (
            "SELECT COUNT(*) FROM silver.networth_position n "
            "JOIN bronze.holdings h ON h.security_name = n.security_name "
            "WHERE n.value_source = 'bronze.holdings.market_value'"
        )
        refs = _extract_table_refs(sql, MEDALLION)
        assert ("silver", "networth_position") in refs
        assert ("bronze", "holdings") in refs


# ---------------------------------------------------------------------------
# SQL rewriting
# ---------------------------------------------------------------------------


class TestRewriteSql:
    """_rewrite_sql replaces namespace.table with view names."""

    def test_single_replacement(self):
        sql = "SELECT * FROM silver.financial_facts"
        result = _rewrite_sql(sql, [("silver", "financial_facts")])
        assert result == "SELECT * FROM silver_financial_facts"

    def test_multiple_replacements(self):
        sql = "FROM bronze.xbrl_company_facts r JOIN silver.entity_mappings m"
        result = _rewrite_sql(sql, [("bronze", "xbrl_company_facts"), ("silver", "entity_mappings")])
        assert "bronze_xbrl_company_facts" in result
        assert "silver_entity_mappings" in result

    def test_table_name_with_digits(self):
        sql = "SELECT * FROM gold.revenue_2024"
        result = _rewrite_sql(sql, [("gold", "revenue_2024")])
        assert result == "SELECT * FROM gold_revenue_2024"

    def test_preserves_namespace_table_inside_string_literal(self):
        """The FROM ref is rewritten to a view name but the identical text inside
        a string literal is left verbatim (the bug this guards: an unconditional
        str.replace corrupted the literal, spuriously failing the rule)."""
        sql = (
            "SELECT COUNT(*) FROM silver.networth_position "
            "WHERE value_source = 'bronze.holdings.market_value'"
        )
        result = _rewrite_sql(sql, [("silver", "networth_position")])
        assert "FROM silver_networth_position" in result
        assert "'bronze.holdings.market_value'" in result

    def test_rewrites_real_ref_but_not_literal(self):
        sql = (
            "SELECT COUNT(*) FROM silver.networth_position n "
            "JOIN bronze.holdings h ON h.security_name = n.security_name "
            "WHERE n.value_source = 'bronze.holdings.market_value'"
        )
        result = _rewrite_sql(sql, [("silver", "networth_position"), ("bronze", "holdings")])
        assert "JOIN bronze_holdings h" in result
        assert "FROM silver_networth_position n" in result
        assert "'bronze.holdings.market_value'" in result

    def test_does_not_corrupt_longer_table_name(self):
        """Word-boundary safety: rewriting silver.foo must not corrupt a longer
        silver.foo_bar reference (the old substring replace would)."""
        sql = "SELECT * FROM silver.foo JOIN silver.foo_bar ON true"
        result = _rewrite_sql(sql, [("silver", "foo"), ("silver", "foo_bar")])
        assert "FROM silver_foo " in result
        assert "JOIN silver_foo_bar " in result


# ---------------------------------------------------------------------------
# Rule loading
# ---------------------------------------------------------------------------


class TestLoadRules:
    """load_rules reads JSON files and augments rule dicts."""

    def test_load_from_tmp_dir(self, tmp_path):
        """Load rules from a temporary directory."""
        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        data = {
            "spec": "test-spec",
            "tables": ["test.table"],
            "rules": [
                {
                    "rule_id": "TMP-001",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "Test rule",
                    "sql": "SELECT 0",
                    "threshold": "result = 0",
                    "status": "active",
                },
                {
                    "rule_id": "TMP-002",
                    "category": "Completeness",
                    "priority": "P1",
                    "description": "Another test rule",
                    "sql": "SELECT 0",
                    "threshold": "result = 0",
                    "status": "proposed",
                },
            ],
        }
        (rules_dir / "test-spec.json").write_text(json.dumps(data, indent=2))

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", rules_dir):
            rules = load_rules()
            assert len(rules) == 2
            for rule in rules:
                assert "spec" in rule
                assert rule["spec"] == "test-spec"
                assert "status" in rule
                assert rule["status"] in ("proposed", "approved", "active")

    def test_filter_by_spec(self, tmp_path):
        """Filter rules by spec name."""
        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        data1 = {
            "spec": "spec-a",
            "tables": ["test.a"],
            "rules": [{"rule_id": "A-001", "category": "Validity", "priority": "P0",
                        "description": "Rule A", "sql": "SELECT 0", "threshold": "result = 0", "status": "active"}],
        }
        data2 = {
            "spec": "spec-b",
            "tables": ["test.b"],
            "rules": [{"rule_id": "B-001", "category": "Validity", "priority": "P0",
                        "description": "Rule B", "sql": "SELECT 0", "threshold": "result = 0", "status": "active"}],
        }
        (rules_dir / "spec-a.json").write_text(json.dumps(data1, indent=2))
        (rules_dir / "spec-b.json").write_text(json.dumps(data2, indent=2))

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", rules_dir):
            rules = load_rules(spec="spec-a")
            assert len(rules) == 1
            assert all(r["spec"] == "spec-a" for r in rules)

    def test_filter_nonexistent_spec(self):
        rules = load_rules(spec="nonexistent-spec")
        assert rules == []


# ---------------------------------------------------------------------------
# SQL execution against in-memory DuckDB
# ---------------------------------------------------------------------------


class TestExecuteSqlRule:
    """execute_sql_rule runs SQL and evaluates thresholds."""

    @pytest.fixture
    def con_with_data(self):
        """DuckDB connection with a test view registered."""
        con = duckdb.connect()
        con.execute("""
            CREATE TABLE silver_financial_facts AS
            SELECT * FROM (VALUES
                ('FACT-001', 'CIK001', 'revenue', 1000.0, 1, false, NULL),
                ('FACT-002', 'CIK001', 'assets', 5000.0, 2, false, NULL),
                ('FACT-003', 'CIK002', 'revenue', 2000.0, 1, true, 'ACC-999')
            ) AS t(fact_id, cik, concept, value, calendar_quarter, is_superseded, superseded_by)
        """)
        yield con
        con.close()

    def test_passing_rule(self, con_with_data):
        rule = {
            "rule_id": "TEST-001",
            "sql": "SELECT COUNT(*) FROM silver_financial_facts WHERE calendar_quarter < 1 OR calendar_quarter > 4",
            "threshold": "result = 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        assert result["passed"] is True
        assert result["raw_value"] == 0
        assert result["error"] is None

    def test_failing_rule(self, con_with_data):
        rule = {
            "rule_id": "TEST-002",
            "sql": "SELECT COUNT(*) FROM silver_financial_facts WHERE is_superseded = true AND superseded_by IS NULL",
            "threshold": "result = 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        # Our test data has superseded_by set for the superseded row, so this should pass
        assert result["passed"] is True

    def test_result_count_threshold(self, con_with_data):
        rule = {
            "rule_id": "TEST-003",
            "sql": "SELECT fact_id, COUNT(*) FROM silver_financial_facts GROUP BY fact_id HAVING COUNT(*) > 1",
            "threshold": "result_count = 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        assert result["passed"] is True  # no duplicates
        assert result["raw_value"] == 0

    def test_no_result_row_fails_a_value_threshold(self, con_with_data):
        """A query that returns no row has no value to compare; it used to score 0 and pass."""
        rule = {"rule_id": "TEST-NOROW", "sql": "SELECT 0 WHERE false", "threshold": "result = 0", "spec": "test"}
        result = execute_sql_rule(rule, con_with_data)
        assert result["passed"] is False and result["raw_value"] is None

    def test_rule_over_a_missing_file_fails(self, con_with_data, tmp_path):
        """DuckDB's read_text returns no rows for a missing path; a rule counting mismatches in it must fail."""
        missing = tmp_path / "absent.json"
        for sql in (f"SELECT sum(length(content)) - sum(length(content)) FROM read_text('{missing}')",
                    f"SELECT (SELECT 0 FROM read_text('{missing}'))"):
            result = execute_sql_rule({"rule_id": "TEST-MISSING", "sql": sql, "threshold": "result = 0",
                                       "spec": "test"}, con_with_data)
            assert result["passed"] is False, sql

    def test_count_over_a_missing_file_fails_before_running(self, con_with_data, tmp_path):
        """count(*) over a missing file is 0, a real value, so the threshold alone cannot catch it: the
        runner checks the file exists first (SEC example: seven active rules passed with their file gone)."""
        missing = tmp_path / "absent.json"
        rule = {"rule_id": "TEST-COUNT", "spec": "test", "threshold": "result = 0",
                "sql": f"WITH doc AS (SELECT content FROM read_text('{missing}')) SELECT count(*) FROM doc WHERE false"}
        result = execute_sql_rule(rule, con_with_data)
        assert result["passed"] is False and "file not found" in result["error"] and str(missing) in result["error"]
        missing.write_text("{}")
        assert execute_sql_rule(rule, con_with_data)["passed"] is True

    def test_missing_rule_files_reads_literals_only(self, tmp_path):
        from brightsmith.infra.dq_runner import missing_rule_files

        (tmp_path / "here.json").write_text("{}")
        sql = ("SELECT * FROM read_text('here.json'), READ_JSON( 'gone.json'), read_csv('logs/*.csv'), "
               "read_text('it''s gone.txt') WHERE x = 'read_text(''not-a-call.json'')'")
        assert missing_rule_files(sql, root=tmp_path) == ["gone.json", "it's gone.txt"]

    def test_null_value_threshold_with_rows_present_fails(self, con_with_data):
        rule = {"rule_id": "TEST-NULL", "sql": "SELECT max(value) FROM silver_financial_facts WHERE value < 0",
                "threshold": "result = 0", "spec": "test"}
        assert execute_sql_rule(rule, con_with_data)["passed"] is False

    def test_sql_error_captured(self, con_with_data):
        rule = {
            "rule_id": "TEST-ERR",
            "sql": "SELECT * FROM nonexistent_table",
            "threshold": "result = 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        assert result["passed"] is False
        assert result["error"] is not None
        assert "nonexistent_table" in result["error"]

    def test_execution_time_recorded(self, con_with_data):
        rule = {
            "rule_id": "TEST-TIME",
            "sql": "SELECT COUNT(*) FROM silver_financial_facts",
            "threshold": "result >= 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        assert result["execution_time_ms"] >= 0

    def test_result_has_all_fields(self, con_with_data):
        rule = {
            "rule_id": "TEST-FIELDS",
            "sql": "SELECT 0",
            "threshold": "result = 0",
            "spec": "test",
        }
        result = execute_sql_rule(rule, con_with_data)
        expected_keys = {"rule_id", "spec", "category", "priority", "passed", "raw_value", "threshold", "detail", "violations", "execution_time_ms", "error", "executed_at"}
        assert expected_keys == set(result.keys())


# ---------------------------------------------------------------------------
# Rule approval
# ---------------------------------------------------------------------------


class TestApproveRules:
    """approve_rules transitions proposed rules to approved."""

    @pytest.fixture
    def temp_rules_dir(self, tmp_path):
        """Create a temp DQ rules dir with a proposed rule."""
        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        data = {
            "spec": "test-spec",
            "tables": ["test.table"],
            "rules": [
                {
                    "rule_id": "TEST-PROP-001",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "Test proposed rule",
                    "sql": "SELECT 0",
                    "threshold": "result = 0",
                    "status": "proposed",
                    "proposed_by": "@dq-engineer",
                    "proposed_at": "2026-03-14T00:00:00Z",
                },
                {
                    "rule_id": "TEST-ACT-001",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "Already active rule",
                    "sql": "SELECT 0",
                    "threshold": "result = 0",
                    "status": "active",
                },
            ],
        }
        (rules_dir / "test-spec.json").write_text(json.dumps(data, indent=2))
        return rules_dir

    def test_approve_proposed_rule(self, temp_rules_dir):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", temp_rules_dir):
            results = approve_rules(["TEST-PROP-001"])
            assert results[0]["status"] == "approved"

            # Verify file was updated
            data = json.loads((temp_rules_dir / "test-spec.json").read_text())
            rule = next(r for r in data["rules"] if r["rule_id"] == "TEST-PROP-001")
            assert rule["status"] == "approved"
            assert rule["approved_by"] == "human"
            assert "approved_at" in rule

    def test_approve_already_active_no_change(self, temp_rules_dir):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", temp_rules_dir):
            results = approve_rules(["TEST-ACT-001"])
            assert "not proposed" in results[0].get("message", "")

    def test_approve_nonexistent_rule(self, temp_rules_dir):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", temp_rules_dir):
            results = approve_rules(["NOPE-001"])
            assert results[0]["status"] == "not_found"


# ---------------------------------------------------------------------------
# Integration: run_rules end-to-end with temp Iceberg tables
# ---------------------------------------------------------------------------


class TestRunRulesIntegration:
    """run_rules executes the full chain: JSON -> Iceberg -> DuckDB -> results."""

    @pytest.fixture
    def iceberg_env(self, tmp_path):
        """Create a temp Iceberg catalog with test tables and DQ rules."""
        from pyiceberg.schema import Schema
        from pyiceberg.types import DateType, DoubleType, IntegerType, NestedField, StringType

        from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

        warehouse = tmp_path / "warehouse"
        catalog_db = tmp_path / "catalog.db"
        catalog = get_catalog(warehouse, catalog_db)

        # Create silver.test_facts table
        schema = Schema(
            NestedField(1, "fact_id", StringType(), required=True),
            NestedField(2, "cik", IntegerType(), required=True),
            NestedField(3, "val", DoubleType(), required=True),
            NestedField(4, "filed_date", DateType(), required=True),
        )
        table = get_or_create_table(catalog, "silver", "test_facts", schema)

        import datetime
        append_data(table, [
            {"fact_id": "F1", "cik": 1, "val": 100.0, "filed_date": datetime.date(2024, 3, 15)},
            {"fact_id": "F2", "cik": 1, "val": 200.0, "filed_date": datetime.date(2024, 6, 15)},
            {"fact_id": "F3", "cik": 2, "val": 300.0, "filed_date": datetime.date(2024, 9, 15)},
            {"fact_id": "F1", "cik": 1, "val": 100.0, "filed_date": datetime.date(2024, 3, 15)},  # duplicate
        ])

        # Write DQ rules JSON
        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results"
        results_dir.mkdir()

        rules = {
            "spec": "test-integration",
            "tables": ["silver.test_facts"],
            "rules": [
                {
                    "rule_id": "INT-001",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "No future filed_dates",
                    "sql": "SELECT COUNT(*) FROM silver.test_facts WHERE filed_date > '2030-01-01'",
                    "threshold": "result = 0",
                    "status": "active",
                },
                {
                    "rule_id": "INT-002",
                    "category": "Uniqueness",
                    "priority": "P0",
                    "description": "No duplicate fact_ids",
                    "sql": "SELECT fact_id, COUNT(*) FROM silver.test_facts GROUP BY fact_id HAVING COUNT(*) > 1",
                    "threshold": "result_count = 0",
                    "status": "active",
                },
                {
                    "rule_id": "INT-003",
                    "category": "Completeness",
                    "priority": "P1",
                    "description": "All vals positive",
                    "sql": "SELECT COUNT(*) FROM silver.test_facts WHERE val <= 0",
                    "threshold": "result = 0",
                    "status": "active",
                },
                {
                    "rule_id": "INT-SKIP",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "Proposed rule -- should not execute",
                    "sql": "SELECT 1/0",
                    "threshold": "result = 0",
                    "status": "proposed",
                },
            ],
        }
        (rules_dir / "test-integration.json").write_text(json.dumps(rules, indent=2))

        return {
            "catalog": catalog,
            "rules_dir": rules_dir,
            "results_dir": results_dir,
        }

    def test_run_rules_returns_all_active_results(self, iceberg_env):
        """run_rules executes active/approved rules and returns results."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        assert result["rules_total"] == 3  # INT-SKIP is proposed, excluded
        assert result["run_id"] is not None
        assert result["executed_at"] is not None

    def test_unloadable_table_fails_its_rules_with_the_load_error(self, iceberg_env):
        """A table that cannot be loaded used to be skipped with `pass`; its rules
        then failed with DuckDB's generic missing-view error, hiding the cause."""
        rules = {
            "spec": "missing-table",
            "rules": [{
                "rule_id": "MISS-001",
                "category": "Validity",
                "priority": "P0",
                "description": "References a table that does not exist",
                "sql": "SELECT COUNT(*) FROM silver.no_such_table",
                "threshold": "result = 0",
                "status": "active",
            }],
        }
        (iceberg_env["rules_dir"] / "missing-table.json").write_text(json.dumps(rules))
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="missing-table", catalog=iceberg_env["catalog"])

        [rule] = result["results"]
        assert rule["passed"] is False
        assert "silver.no_such_table" in rule["error"]
        assert result["p0_passed"] is False

    def test_subquery_alias_named_like_a_namespace_is_not_a_table(self, iceberg_env):
        """futureproof-data's SLV-CS-028 names its subqueries `silver` and `raw`
        and reads `silver.cnt`; that is a column, not the table silver.cnt."""
        rules = {
            "spec": "alias",
            "rules": [{
                "rule_id": "ALIAS-001",
                "priority": "P1",
                "status": "active",
                "sql": (
                    "SELECT ABS(silver.cnt - raw.cnt) FROM "
                    "(SELECT COUNT(*) AS cnt FROM silver.test_facts) silver, "
                    "(SELECT COUNT(*) AS cnt FROM silver.test_facts) raw"
                ),
                "threshold": "result = 0",
            }],
        }
        (iceberg_env["rules_dir"] / "alias.json").write_text(json.dumps(rules))
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="alias", catalog=iceberg_env["catalog"])

        [rule] = result["results"]
        assert rule["error"] is None
        assert rule["passed"] is True

    def test_run_rules_detects_duplicate_fact_ids(self, iceberg_env):
        """INT-002 (uniqueness) should fail -- we inserted a duplicate F1."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        int002 = next(r for r in result["results"] if r["rule_id"] == "INT-002")
        assert int002["passed"] is False
        assert int002["raw_value"] == 1  # one duplicate fact_id

    def test_run_rules_passes_valid_rules(self, iceberg_env):
        """INT-001 (no future dates) and INT-003 (positive vals) should pass."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        int001 = next(r for r in result["results"] if r["rule_id"] == "INT-001")
        assert int001["passed"] is True

        int003 = next(r for r in result["results"] if r["rule_id"] == "INT-003")
        assert int003["passed"] is True

    def test_run_rules_p0_gate_fails_on_duplicate(self, iceberg_env):
        """P0 gate should fail because INT-002 (P0 uniqueness) failed."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        assert result["p0_passed"] is False

    def test_run_rules_skips_proposed(self, iceberg_env):
        """Proposed rules (INT-SKIP) should not be executed."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        rule_ids = [r["rule_id"] for r in result["results"]]
        assert "INT-SKIP" not in rule_ids

    def test_run_rules_does_not_write_results_file(self, iceberg_env):
        """Runtime results should be written to Iceberg, not DQ_RESULTS_DIR."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            run_rules(spec="test-integration", catalog=iceberg_env["catalog"])

        files = list(iceberg_env["results_dir"].glob("*.json"))
        assert len(files) == 0

    def test_run_rules_priority_filter(self, iceberg_env):
        """Filtering by priority should only run matching rules."""
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", iceberg_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", iceberg_env["results_dir"]):
            result = run_rules(spec="test-integration", priority="P1", catalog=iceberg_env["catalog"])

        assert result["rules_total"] == 1
        assert result["results"][0]["rule_id"] == "INT-003"


# ---------------------------------------------------------------------------
# W5 (audit finding M3): the DQ rule lifecycle must be enforced for
# status-less rules, not silently bypassed via an "active" default.
# ---------------------------------------------------------------------------


class TestRuleLifecycleGate:
    """load_rules() now defaults missing `status` to "proposed"; run_rules()
    only executes PROPOSED rules when REQUIRE_HUMAN_APPROVAL is False, and
    always logs a loud warning naming what it skipped."""

    @pytest.fixture
    def lifecycle_env(self, tmp_path):
        from pyiceberg.schema import Schema
        from pyiceberg.types import NestedField, StringType

        from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

        warehouse = tmp_path / "warehouse"
        catalog_db = tmp_path / "catalog.db"
        catalog = get_catalog(warehouse, catalog_db)

        schema = Schema(NestedField(1, "id", StringType(), required=True))
        table = get_or_create_table(catalog, "silver", "lifecycle_facts", schema)
        append_data(table, [{"id": "A"}])

        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results"
        results_dir.mkdir()

        rules_path = rules_dir / "lifecycle-test.json"
        rules_path.write_text(json.dumps({
            "spec": "lifecycle-test",
            "tables": ["silver.lifecycle_facts"],
            "rules": [{
                "rule_id": "NOSTATUS-1",
                "priority": "P1",
                "category": "Validity",
                "description": "status-less rule — must default to proposed, not active",
                "sql": "SELECT COUNT(*) FROM silver.lifecycle_facts",
                "threshold": "result >= 0",
                # Deliberately no "status" key.
            }],
        }, indent=2))

        return {
            "catalog": catalog,
            "rules_dir": rules_dir,
            "results_dir": results_dir,
            "rules_path": rules_path,
        }

    def test_status_less_rule_defaults_to_proposed(self, lifecycle_env):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", lifecycle_env["rules_dir"]):
            rules = load_rules(spec="lifecycle-test")
        assert rules[0]["status"] == "proposed"

    def test_proposed_rule_does_not_execute_when_approval_required(self, lifecycle_env, monkeypatch):
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "REQUIRE_HUMAN_APPROVAL", True)

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", lifecycle_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", lifecycle_env["results_dir"]):
            result = run_rules(spec="lifecycle-test", catalog=lifecycle_env["catalog"])

        assert result["rules_total"] == 0
        assert "NOSTATUS-1" not in [r["rule_id"] for r in result["results"]]

    def test_proposed_rule_auto_advances_when_approval_not_required(self, lifecycle_env, monkeypatch):
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "REQUIRE_HUMAN_APPROVAL", False)

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", lifecycle_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", lifecycle_env["results_dir"]):
            result = run_rules(spec="lifecycle-test", catalog=lifecycle_env["catalog"])

        assert result["rules_total"] == 1
        assert "NOSTATUS-1" in [r["rule_id"] for r in result["results"]]

        # Auto-advance is execution-time only — it must NOT rewrite the rules
        # file (a durable transition still goes through approve_rules/the
        # `approve` CLI, so `dq_runner status` keeps reflecting reality).
        on_disk = json.loads(lifecycle_env["rules_path"].read_text())
        assert on_disk["rules"][0].get("status") is None

    def test_skipped_proposed_rule_logs_one_warning_with_approve_command(self, lifecycle_env, monkeypatch, caplog):
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "REQUIRE_HUMAN_APPROVAL", True)

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", lifecycle_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", lifecycle_env["results_dir"]):
            with caplog.at_level(logging.WARNING, logger="brightsmith.infra.dq_runner"):
                run_rules(spec="lifecycle-test", catalog=lifecycle_env["catalog"])

        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
        message = warnings[0].getMessage()
        assert "NOSTATUS-1" in message
        assert "python -m brightsmith.infra.dq_runner approve NOSTATUS-1" in message

    def test_active_rule_executes_regardless_of_approval_toggle(self, lifecycle_env, monkeypatch):
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "REQUIRE_HUMAN_APPROVAL", True)

        data = json.loads(lifecycle_env["rules_path"].read_text())
        data["rules"][0]["status"] = "active"
        lifecycle_env["rules_path"].write_text(json.dumps(data, indent=2))

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", lifecycle_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", lifecycle_env["results_dir"]):
            result = run_rules(spec="lifecycle-test", catalog=lifecycle_env["catalog"])

        assert result["rules_total"] == 1
        assert "NOSTATUS-1" in [r["rule_id"] for r in result["results"]]

    # --- APPROVED -> ACTIVE ---------------------------------------------------

    def _set_rule(self, env, **fields):
        data = json.loads(env["rules_path"].read_text())
        data["rules"][0].update(fields)
        env["rules_path"].write_text(json.dumps(data, indent=2))

    def _run(self, env, **kwargs):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", env["results_dir"]):
            return run_rules(spec="lifecycle-test", catalog=env["catalog"], **kwargs)

    def _status(self, env):
        return json.loads(env["rules_path"].read_text())["rules"][0].get("status")

    @pytest.mark.parametrize("threshold", ["result >= 0", "result < 0"], ids=["passes", "fails"])
    def test_approved_rule_becomes_active_after_a_real_run(self, lifecycle_env, threshold):
        """ACTIVE is set on the first execution against real data. Nothing set
        it, so rules stayed APPROVED forever. A rule that runs and finds a
        problem is working, so failing still activates it."""
        self._set_rule(lifecycle_env, status="approved", threshold=threshold)
        result = self._run(lifecycle_env)
        assert result["activated"] == ["NOSTATUS-1"]
        rule = json.loads(lifecycle_env["rules_path"].read_text())["rules"][0]
        assert rule["status"] == "active"
        assert rule["activated_by_run"] == result["run_id"]

    def test_errored_rule_stays_approved(self, lifecycle_env):
        self._set_rule(lifecycle_env, status="approved", sql="SELECT COUNT(*) FROM silver.no_such_table")
        assert self._run(lifecycle_env)["activated"] == []
        assert self._status(lifecycle_env) == "approved"

    def test_shadow_run_does_not_activate(self, lifecycle_env, tmp_path, monkeypatch):
        # A shadow run takes the project's shadow-run slot under
        # PROJECT_ROOT/data; keep it out of the repo's own data/ folder.
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
        from pyiceberg.schema import Schema
        from pyiceberg.types import NestedField, StringType

        from brightsmith.infra.iceberg_setup import append_data, get_or_create_table

        schema = Schema(NestedField(1, "id", StringType(), required=True))
        shadow = get_or_create_table(lifecycle_env["catalog"], "shadow_silver", "lifecycle_facts", schema)
        append_data(shadow, [{"id": "A"}])
        self._set_rule(lifecycle_env, status="approved")
        result = self._run(lifecycle_env, shadow=True)
        assert result["rules_total"] == 1 and not result["results"][0]["error"]
        assert "activated" not in result
        assert self._status(lifecycle_env) == "approved"

    def test_auto_advanced_proposed_rule_is_not_activated(self, lifecycle_env, monkeypatch):
        import brightsmith.config as cfg
        monkeypatch.setattr(cfg, "REQUIRE_HUMAN_APPROVAL", False)
        self._set_rule(lifecycle_env, status="proposed")
        assert self._run(lifecycle_env)["activated"] == []
        assert self._status(lifecycle_env) == "proposed"


# ---------------------------------------------------------------------------
# Integration: validate_after_write
# ---------------------------------------------------------------------------


class TestValidateAfterWrite:
    """validate_after_write raises DQValidationError on real P0 failures."""

    @pytest.fixture
    def passing_env(self, tmp_path):
        """Iceberg env where all rules pass."""
        from pyiceberg.schema import Schema
        from pyiceberg.types import DoubleType, NestedField, StringType

        from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

        catalog = get_catalog(tmp_path / "wh", tmp_path / "cat.db")
        schema = Schema(
            NestedField(1, "id", StringType(), required=True),
            NestedField(2, "val", DoubleType(), required=True),
        )
        table = get_or_create_table(catalog, "silver", "clean_table", schema)
        append_data(table, [{"id": "A", "val": 1.0}, {"id": "B", "val": 2.0}])

        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results"
        results_dir.mkdir()

        rules = {
            "spec": "test-pass",
            "tables": ["silver.clean_table"],
            "rules": [{
                "rule_id": "PASS-001",
                "category": "Validity",
                "priority": "P0",
                "description": "All vals positive",
                "sql": "SELECT COUNT(*) FROM silver.clean_table WHERE val <= 0",
                "threshold": "result = 0",
                "status": "active",
            }],
        }
        (rules_dir / "test-pass.json").write_text(json.dumps(rules, indent=2))

        return {"catalog": catalog, "rules_dir": rules_dir, "results_dir": results_dir}

    @pytest.fixture
    def failing_env(self, tmp_path):
        """Iceberg env where a P0 rule fails."""
        from pyiceberg.schema import Schema
        from pyiceberg.types import DoubleType, NestedField, StringType

        from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

        catalog = get_catalog(tmp_path / "wh", tmp_path / "cat.db")
        schema = Schema(
            NestedField(1, "id", StringType(), required=True),
            NestedField(2, "val", DoubleType(), required=True),
        )
        table = get_or_create_table(catalog, "silver", "dirty_table", schema)
        append_data(table, [
            {"id": "A", "val": 1.0},
            {"id": "A", "val": 2.0},  # duplicate id
        ])

        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results"
        results_dir.mkdir()

        rules = {
            "spec": "test-fail",
            "tables": ["silver.dirty_table"],
            "rules": [{
                "rule_id": "FAIL-001",
                "category": "Uniqueness",
                "priority": "P0",
                "description": "No duplicate ids",
                "sql": "SELECT id, COUNT(*) FROM silver.dirty_table GROUP BY id HAVING COUNT(*) > 1",
                "threshold": "result_count = 0",
                "status": "active",
            }],
        }
        (rules_dir / "test-fail.json").write_text(json.dumps(rules, indent=2))

        return {"catalog": catalog, "rules_dir": rules_dir, "results_dir": results_dir}

    def test_validate_returns_result_on_pass(self, passing_env):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", passing_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", passing_env["results_dir"]):
            result = validate_after_write("test-pass", catalog=passing_env["catalog"])

        assert result["rules_passed"] == 1
        assert result["p0_passed"] is True

    def test_validate_raises_on_p0_failure(self, failing_env):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", failing_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", failing_env["results_dir"]):
            with pytest.raises(DQValidationError) as exc_info:
                validate_after_write("test-fail", catalog=failing_env["catalog"])

        assert "FAIL-001" in str(exc_info.value)
        assert len(exc_info.value.failures) == 1

    def test_validate_error_includes_run_result(self, failing_env):
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", failing_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", failing_env["results_dir"]):
            with pytest.raises(DQValidationError) as exc_info:
                validate_after_write("test-fail", catalog=failing_env["catalog"])

        assert exc_info.value.run_result["rules_total"] == 1
        assert exc_info.value.run_result["p0_passed"] is False

    # ------------------------------------------------------------------
    # WP-1.4: errored P0 rules must BLOCK (Q2 / D3 hard-block decision)
    # ------------------------------------------------------------------

    @pytest.fixture
    def erroring_p0_env(self, tmp_path):
        """Iceberg env where a P0 rule references a nonexistent table (SQL error)."""
        from brightsmith.infra.iceberg_setup import get_catalog

        # Catalog exists but contains no tables — the rule's table is absent.
        catalog = get_catalog(tmp_path / "wh", tmp_path / "cat.db")

        rules_dir = tmp_path / "dq-rules"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results"
        results_dir.mkdir()

        rules = {
            "spec": "test-error",
            "tables": ["silver.ghost_table"],
            "rules": [
                {
                    "rule_id": "ERR-P0-001",
                    "category": "Validity",
                    "priority": "P0",
                    "description": "P0 rule against a nonexistent table",
                    "sql": "SELECT COUNT(*) FROM silver.ghost_table",
                    "threshold": "result = 0",
                    "status": "active",
                },
                {
                    "rule_id": "ERR-P1-001",
                    "category": "Completeness",
                    "priority": "P1",
                    "description": "Non-P0 rule against a nonexistent table",
                    "sql": "SELECT COUNT(*) FROM silver.ghost_table WHERE 1=0",
                    "threshold": "result = 0",
                    "status": "active",
                },
            ],
        }
        import json
        (rules_dir / "test-error.json").write_text(json.dumps(rules, indent=2))

        return {"catalog": catalog, "rules_dir": rules_dir, "results_dir": results_dir}

    def test_validate_raises_on_p0_error(self, erroring_p0_env):
        """An errored P0 rule (nonexistent table) must raise DQValidationError.

        This is the WP-1.4 regression test: before the fix, `not r.get("error")`
        silently excused the errored rule and let the gate pass.
        """
        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", erroring_p0_env["rules_dir"]), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", erroring_p0_env["results_dir"]):
            with pytest.raises(DQValidationError) as exc_info:
                validate_after_write("test-error", catalog=erroring_p0_env["catalog"])

        assert "ERR-P0-001" in str(exc_info.value)
        assert len(exc_info.value.failures) >= 1
        p0_failure = next(f for f in exc_info.value.failures if f["rule_id"] == "ERR-P0-001")
        assert p0_failure["passed"] is False
        # The error text must be carried into the failure so the operator can diagnose
        assert p0_failure["error"] is not None
        assert p0_failure["error"] != ""

    def test_non_p0_error_does_not_raise(self, erroring_p0_env, tmp_path):
        """An errored non-P0 rule must NOT raise; only P0 errors block.

        Uses a separate env with only the P1 rule so p0_passed stays True.
        """
        import json

        from brightsmith.infra.iceberg_setup import get_catalog

        catalog = get_catalog(tmp_path / "wh2", tmp_path / "cat2.db")
        rules_dir = tmp_path / "dq-rules2"
        rules_dir.mkdir()
        results_dir = tmp_path / "dq-results2"
        results_dir.mkdir()

        rules = {
            "spec": "test-p1-error",
            "tables": ["silver.ghost_table"],
            "rules": [{
                "rule_id": "P1-ERR-001",
                "category": "Completeness",
                "priority": "P1",
                "description": "Non-P0 error: nonexistent table, should not block",
                "sql": "SELECT COUNT(*) FROM silver.ghost_table",
                "threshold": "result = 0",
                "status": "active",
            }],
        }
        (rules_dir / "test-p1-error.json").write_text(json.dumps(rules, indent=2))

        with patch("brightsmith.infra.dq_runner.DQ_RULES_DIR", rules_dir), \
             patch("brightsmith.infra.dq_runner.DQ_RESULTS_DIR", results_dir):
            # Must not raise — no P0 rules at all, so p0_passed is vacuously True
            result = validate_after_write("test-p1-error", catalog=catalog)

        assert result["p0_passed"] is True


# ---------------------------------------------------------------------------
# WP-2.5: CLI no-spec forms — subprocess tests (Q6)
# ---------------------------------------------------------------------------


def _make_seeded_root(tmp_path):
    """Seed a minimal project root in *tmp_path* and run `dq_runner run`.

    Creates governance/dq-rules/cli-test-spec.json with one trivially-passing
    rule (``SELECT 0`` / ``result = 0``) that requires no Iceberg tables, so no
    data warehouse setup is needed.  Also drops a stub README.md for the badge
    command.  All writes are isolated to *tmp_path* via BRIGHTSMITH_PROJECT_ROOT.
    """
    rules_dir = tmp_path / "governance" / "dq-rules"
    rules_dir.mkdir(parents=True)
    rules = {
        "spec": "cli-test-spec",
        "tables": [],
        "rules": [
            {
                "rule_id": "CLI-001",
                "category": "Validity",
                "priority": "P0",
                "description": "Always-passing constant check — no Iceberg tables needed",
                "sql": "SELECT 0",
                "threshold": "result = 0",
                "status": "active",
            }
        ],
    }
    (rules_dir / "cli-test-spec.json").write_text(json.dumps(rules, indent=2))

    # Stub README required by the badge subcommand
    (tmp_path / "README.md").write_text(
        "# Test Project\n"
        "![DQ Rules](https://img.shields.io/badge/DQ%20rules-0%2F0%20passing-lightgrey)\n"
        "![P0 Gate](https://img.shields.io/badge/P0%20gate-UNKNOWN-lightgrey)\n"
    )

    env = {**os.environ, "BRIGHTSMITH_PROJECT_ROOT": str(tmp_path)}

    # Seed governance DB by running the DQ engine once
    result = subprocess.run(
        [sys.executable, "-m", "brightsmith.infra.dq_runner", "run", "--spec", "cli-test-spec"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"dq_runner run failed (seed step):\nstdout={result.stdout}\nstderr={result.stderr}"
    )
    return tmp_path


class TestCLINoSpec:
    """Subprocess tests — all three no-``--spec`` CLI forms produce real output.

    Each test:
    * Uses a dedicated tmp_path so Iceberg writes never touch the shared
      project warehouse (avoids CommitFailedException flakiness).
    * Seeds results via ``dq_runner run --spec cli-test-spec`` before
      exercising the no-spec form.
    * Asserts exit 0, non-empty stdout, and that the "No results found"
      failure path was NOT taken.
    """

    def test_results_no_spec_exits_0_with_output(self, tmp_path):
        """``results`` without ``--spec`` exits 0 and prints spec results."""
        seeded = _make_seeded_root(tmp_path)
        env = {**os.environ, "BRIGHTSMITH_PROJECT_ROOT": str(seeded)}

        proc = subprocess.run(
            [sys.executable, "-m", "brightsmith.infra.dq_runner", "results"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"Expected exit 0 for 'results':\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
        assert proc.stdout.strip(), "Expected non-empty stdout for 'results'"
        assert "No results found" not in proc.stdout, (
            f"'No results found' should not appear; got:\n{proc.stdout}"
        )
        # Verify a meaningful spec line was printed
        assert "cli-test-spec" in proc.stdout or "Spec:" in proc.stdout

    def test_scorecard_no_spec_exits_0_and_writes_file(self, tmp_path):
        """``scorecard`` without ``--spec`` exits 0 and reports a written file."""
        seeded = _make_seeded_root(tmp_path)
        env = {**os.environ, "BRIGHTSMITH_PROJECT_ROOT": str(seeded)}

        proc = subprocess.run(
            [sys.executable, "-m", "brightsmith.infra.dq_runner", "scorecard"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"Expected exit 0 for 'scorecard':\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
        assert proc.stdout.strip(), "Expected non-empty stdout for 'scorecard'"
        assert "No results found" not in proc.stdout, (
            f"'No results found' should not appear; got:\n{proc.stdout}"
        )
        assert "Scorecard written" in proc.stdout, (
            f"Expected 'Scorecard written' in output; got:\n{proc.stdout}"
        )

    def test_badge_no_spec_exits_0_and_updates_readme(self, tmp_path):
        """``badge`` without ``--spec`` exits 0 and reports badge update."""
        seeded = _make_seeded_root(tmp_path)
        env = {**os.environ, "BRIGHTSMITH_PROJECT_ROOT": str(seeded)}

        proc = subprocess.run(
            [sys.executable, "-m", "brightsmith.infra.dq_runner", "badge"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"Expected exit 0 for 'badge':\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )
        assert proc.stdout.strip(), "Expected non-empty stdout for 'badge'"
        assert "No DQ results found" not in proc.stdout, (
            f"'No DQ results found' should not appear; got:\n{proc.stdout}"
        )
        assert "Updated README badges" in proc.stdout, (
            f"Expected 'Updated README badges' in output; got:\n{proc.stdout}"
        )


# ---------------------------------------------------------------------------
# spec_registry status carry-forward — _write_governance_results must not
# clobber a status a human/agent already wrote directly to spec_registry
# (e.g. @staff-engineer's COMPLETE). Same _last_known_status() carry-forward
# doctrine as the governance-sync fix (test_governance_sync_migration.py) and
# the pipeline-gate fix (test_pipeline_gate_validation.py).
# ---------------------------------------------------------------------------


@pytest.fixture
def gov_project(tmp_path):
    """Isolate config at a tmp project + governance warehouse, then restore.

    ``configure`` mutates the process-global config, so we snapshot and restore
    it to avoid leaking into other tests.
    """
    import brightsmith.config as config
    from brightsmith.infra.iceberg_setup import reset_catalog_cache

    original = config.get_config()
    config.configure(project_root=tmp_path)
    config.DQ_RULES_DIR.mkdir(parents=True, exist_ok=True)
    try:
        yield tmp_path
    finally:
        config._CONFIG = original
        reset_catalog_cache()


def _write_active_rule(rules_dir, spec):
    """A single trivial, always-passing, unconditionally-active rule with no
    table dependency -- only the registry side effect matters here."""
    (rules_dir / f"{spec}.json").write_text(json.dumps({
        "spec": spec,
        "tables": [],
        "rules": [{
            "rule_id": "CF-001",
            "category": "Validity",
            "priority": "P2",
            "description": "Trivial always-pass rule (no table dependency)",
            "sql": "SELECT 0",
            "threshold": "result = 0",
            "status": "active",
        }],
    }))


class TestSpecRegistryStatusCarryForward:
    """Regression for the reported clobber bug: dq_runner's
    ``_write_governance_results`` used to hardcode ``status="IN_PROGRESS"`` on
    every DQ run, reverting any staff-authored terminal status back to
    IN_PROGRESS on the very next `dq_runner run`."""

    def test_dq_run_does_not_clobber_staff_engineer_complete_status(self, gov_project):
        import brightsmith.config as config
        from brightsmith.infra.governance_db import get_current_specs, write_spec_registry

        write_spec_registry(
            spec_name="dq-clobber-1", zone="gold", status="COMPLETE",
            output_tables=["gold.t"], updated_by="@staff-engineer",
        )
        _write_active_rule(config.DQ_RULES_DIR, "dq-clobber-1")

        run_rules(spec="dq-clobber-1")

        specs = {s["spec_name"]: s for s in get_current_specs()}
        assert specs["dq-clobber-1"]["status"] == "COMPLETE"

    def test_dq_run_on_brand_new_spec_still_defaults_to_in_progress(self, gov_project):
        """The genuine case: a spec with no prior registry row at all still
        defaults sensibly to IN_PROGRESS after its first DQ run -- carry-forward
        must not break normal spec creation."""
        import brightsmith.config as config
        from brightsmith.infra.governance_db import get_current_specs

        _write_active_rule(config.DQ_RULES_DIR, "dq-fresh-1")

        run_rules(spec="dq-fresh-1")

        specs = {s["spec_name"]: s for s in get_current_specs()}
        assert specs["dq-fresh-1"]["status"] == "IN_PROGRESS"


class TestSpecRegistryZoneAndOutputTablesCarryForward:
    """Regression for the reported clobber bug: dq_runner's
    ``_write_governance_results`` hardcoded ``zone=""`` on every DQ run (it has
    no zone signal of its own at all), and wrote ``output_tables`` from the DQ
    rules' own "tables" metadata with no fallback -- blanking both fields on
    any spec whose rule file declares no tables. Live-observed twice against
    the finances domain project."""

    def test_dq_run_does_not_clobber_zone_and_output_tables(self, gov_project):
        import brightsmith.config as config
        from brightsmith.infra.governance_db import get_current_specs, write_spec_registry

        write_spec_registry(
            spec_name="dq-clobber-zt", zone="gold", status="COMPLETE",
            output_tables=["gold.portfolio_exposure"], updated_by="@staff-engineer",
        )
        _write_active_rule(config.DQ_RULES_DIR, "dq-clobber-zt")

        run_rules(spec="dq-clobber-zt")

        specs = {s["spec_name"]: s for s in get_current_specs()}
        assert specs["dq-clobber-zt"]["zone"] == "gold"
        assert json.loads(specs["dq-clobber-zt"]["output_tables"]) == ["gold.portfolio_exposure"]

    def test_dq_run_on_brand_new_spec_zone_and_output_tables_default_to_empty(self, gov_project):
        """The genuine case: a spec with no prior registry row at all still
        defaults zone/output_tables sensibly to empty -- carry-forward must
        not break normal spec creation."""
        import brightsmith.config as config
        from brightsmith.infra.governance_db import get_current_specs

        _write_active_rule(config.DQ_RULES_DIR, "dq-fresh-zt")

        run_rules(spec="dq-fresh-zt")

        specs = {s["spec_name"]: s for s in get_current_specs()}
        assert specs["dq-fresh-zt"]["zone"] == ""
        assert json.loads(specs["dq-fresh-zt"]["output_tables"]) == []

    def test_dq_run_uses_real_table_list_from_rule_when_present(self, gov_project):
        """A rule file that DOES declare tables still drives output_tables as
        before -- carry-forward is a fallback, not a override of real signal."""
        import brightsmith.config as config
        from brightsmith.infra.governance_db import get_current_specs, write_spec_registry

        write_spec_registry(
            spec_name="dq-real-tables", zone="gold", status="COMPLETE",
            output_tables=["gold.stale"], updated_by="@staff-engineer",
        )
        (config.DQ_RULES_DIR / "dq-real-tables.json").write_text(json.dumps({
            "spec": "dq-real-tables",
            "tables": ["gold.portfolio_exposure"],
            "rules": [{
                "rule_id": "CF-002",
                "category": "Validity",
                "priority": "P2",
                "description": "Trivial always-pass rule with a real table",
                "sql": "SELECT 0",
                "threshold": "result = 0",
                "status": "active",
            }],
        }))

        run_rules(spec="dq-real-tables")

        specs = {s["spec_name"]: s for s in get_current_specs()}
        assert json.loads(specs["dq-real-tables"]["output_tables"]) == ["gold.portfolio_exposure"]
