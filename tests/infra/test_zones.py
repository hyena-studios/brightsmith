"""The namespace is the zone (roadmap item 13).

Pipeline tables live only in bronze, silver, gold and mcp. A manifest or DQ
rule that names any other namespace is refused as a config error, because its
tables would otherwise be silently left out of every zone gate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from brightsmith.domain_loader import load_manifest
from brightsmith.infra.zones import (
    ZoneNamespaceError,
    check_pipeline_section,
    check_rule_tables,
    check_table_namespace,
    zone_namespaces,
)


def _source(root: Path, name: str, namespace: str) -> dict:
    path = root / "domain" / "sources" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"name": name, "namespace": namespace, "table": name, "dedup_grain": ["id"]}))
    return {"name": name, "source_config": f"domain/sources/{name}.yaml"}


def _manifest(root: Path, sources: list[dict], pipeline: dict | None) -> Path:
    path = root / "domain" / "manifest.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {"name": "t", "version": "0.1", "sources": sources}
    if pipeline is not None:
        data["pipeline"] = pipeline
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def project(tmp_path):
    import brightsmith.config as cfg

    saved = cfg.get_config()
    cfg.configure(project_root=tmp_path)
    yield tmp_path
    cfg.configure(
        project_root=saved.project_root,
        project_name=saved.project_name,
        require_human_approval=saved.require_human_approval,
    )


def _write_rules(root: Path, rules: list[dict]) -> None:
    path = root / "governance" / "dq-rules" / "rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rules": rules}))


# --- the mapping ------------------------------------------------------------


def test_each_zone_owns_exactly_its_own_name():
    for zone in ("bronze", "silver", "gold", "mcp"):
        assert zone_namespaces(zone) == {zone}
    assert zone_namespaces("consumable") == frozenset()


# --- the manifest -----------------------------------------------------------


def test_medallion_manifest_loads(project):
    _manifest(
        project,
        [_source(project, "s", "bronze")],
        {"zones": {"silver": [{"module": "m", "target_table": "silver.a, silver.b"}],
                   "gold": [{"module": "m", "target_table": "gold.c"}],
                   "mcp": [{"name": "server", "class": "MyServer"}]}},
    )
    assert load_manifest().sources[0].namespace == "bronze"


def test_source_outside_bronze_is_refused(project):
    _manifest(project, [_source(project, "s", "raw")], None)
    with pytest.raises(ZoneNamespaceError, match=r"'raw\.s'.*Rename it to bronze\.s"):
        load_manifest()


def test_step_target_outside_its_zone_is_refused(project):
    _manifest(project, [], {"zones": {"gold": [{"module": "m", "target_table": "consumable.x"}]}})
    with pytest.raises(ZoneNamespaceError, match=r"'consumable\.x'.*Rename it to gold\.x"):
        load_manifest()


def test_step_targeting_another_zone_is_refused(project):
    _manifest(project, [], {"zones": {"gold": [{"module": "m", "target_table": "silver.x"}]}})
    with pytest.raises(ZoneNamespaceError, match="zone 'gold'"):
        load_manifest()


def test_one_bad_table_in_a_multi_table_target_is_refused():
    with pytest.raises(ZoneNamespaceError, match="consumable.b"):
        check_pipeline_section({"zones": {"gold": [{"module": "m", "target_table": "gold.a, consumable.b"}]}})
    with pytest.raises(ZoneNamespaceError, match="consumable.b"):
        check_pipeline_section({"zones": {"gold": [{"module": "m", "target_table": ["gold.a", "consumable.b"]}]}})


@pytest.mark.parametrize("shape", ["nested", "flat"])
def test_unknown_pipeline_zone_key_is_refused(shape):
    """A typo'd zone (`glod:`) used to quietly own namespaces no gate runs."""
    step = {"module": "m", "function": "f"}
    pipeline = {"zones": {"glod": [step]}} if shape == "nested" else {"glod": step}
    with pytest.raises(ZoneNamespaceError, match="'glod' is not a zone"):
        check_pipeline_section(pipeline)


def test_missing_source_file_is_not_mistaken_for_no_manifest(project):
    """A missing source YAML used to make zone lookups fall back silently to
    the medallion names; now the load error propagates."""
    _manifest(project, [{"name": "gone", "source_config": "domain/sources/gone.yaml"}], None)
    with pytest.raises(FileNotFoundError, match="gone.yaml"):
        load_manifest()


def test_unqualified_target_is_refused():
    with pytest.raises(ZoneNamespaceError, match="has no namespace"):
        check_table_namespace("career_outcomes", "step", "gold")


# --- DQ rules ---------------------------------------------------------------


def test_rule_on_non_zone_namespace_is_refused():
    with pytest.raises(ZoneNamespaceError, match=r"DQ rule GLD-1.*'consumable\.x'"):
        check_rule_tables("GLD-1", [("gold", "a"), ("consumable", "x")], "rules")


def test_framework_namespaces_are_allowed_in_rules():
    check_rule_tables(
        "R", [("governance_product", "dq_runs"), ("shadow_gold", "x"), ("silver", "y")], "rules"
    )


def test_rule_zone_matching_ignores_subquery_and_cte_aliases():
    """A subquery or CTE named like a zone used to put the rule in that zone's
    gate (the SLV-CS-028 shape); only tables in table position count now."""
    from brightsmith.run import _rule_matches_zone

    rule = {
        "rule_id": "R",
        "sql": "WITH silver AS (SELECT * FROM gold.y) "
        "SELECT silver.amount - bronze.cnt FROM silver, "
        "(SELECT count(*) cnt FROM gold.z) bronze",
    }
    assert _rule_matches_zone(rule, "gold") is True
    assert _rule_matches_zone(rule, "silver") is False
    assert _rule_matches_zone(rule, "bronze") is False


def test_rule_matching_ignores_string_literals():
    from brightsmith.run import _rule_matches_zone

    rule = {"rule_id": "R", "sql": "SELECT COUNT(*) FROM gold.a WHERE src = 'silver.b'"}
    assert _rule_matches_zone(rule, "silver") is False
    assert _rule_matches_zone(rule, "gold") is True


def test_unparseable_sql_falls_back_to_regex_matching():
    from brightsmith.run import _rule_matches_zone

    assert _rule_matches_zone({"rule_id": "R", "sql": "SELEC * FROM gold.a"}, "gold") is True


@pytest.mark.parametrize(
    "sql",
    [
        # A typo: the parser rejects it, and `r.val` is alias.column.
        "SELEC COUNT(*) FROM gold.f r WHERE r.val IS NULL",
        # Valid DuckDB the serializer cannot handle.
        "SELECT COUNT(*) FROM (PIVOT gold.f ON k USING sum(v)) p WHERE p.k IS NULL",
    ],
)
def test_unparseable_sql_does_not_refuse_the_run(project, sql):
    """The regex fallback used to report `alias.column` as a table in a
    non-zone namespace, so one such rule stopped the whole pipeline with
    advice to rename a column. The rule now reaches its gate and runs."""
    from brightsmith.run import _check_rule_namespaces, _rule_matches_zone

    rule = {"rule_id": "R", "status": "active", "priority": "P2", "sql": sql, "threshold": "result_count = 0"}
    _write_rules(project, [rule])
    _check_rule_namespaces()
    assert _rule_matches_zone(rule, "gold") is True


def test_namespaces_are_case_insensitive(project):
    from brightsmith.run import _check_rule_namespaces, _rule_matches_zone

    rule = {"rule_id": "R", "status": "active", "sql": "SELECT COUNT(*) FROM GOLD.y", "threshold": "result_count = 0"}
    _write_rules(project, [rule])
    _check_rule_namespaces()
    assert _rule_matches_zone(rule, "gold") is True
    check_table_namespace("GOLD.y", "step", "gold")


def test_parser_reuses_one_connection_and_caches():
    from brightsmith.infra import dq_runner

    dq_runner._parsed_table_refs_cached.cache_clear()
    dq_runner.sql_table_refs("SELECT 1 FROM gold.a")
    con = dq_runner._PARSER_CON
    dq_runner.sql_table_refs("SELECT 1 FROM gold.b")
    dq_runner.sql_table_refs("SELECT 1 FROM gold.a")
    assert dq_runner._PARSER_CON is con
    assert dq_runner._parsed_table_refs_cached.cache_info().hits >= 1


def test_shadow_exemption_covers_only_shadow_zones():
    check_rule_tables("R", [("shadow_gold", "x")], "rules")
    with pytest.raises(ZoneNamespaceError, match="shadow_consumable"):
        check_rule_tables("R", [("shadow_consumable", "x")], "rules")


def test_rules_that_never_run_do_not_block_the_run(project):
    """A deprecated rule on an old namespace never executes, so it cannot be
    silently skipped either; refusing it would block every run."""
    from brightsmith.run import _check_rule_namespaces

    _write_rules(project, [{"rule_id": "OLD", "status": "deprecated", "priority": "P0",
                            "sql": "SELECT COUNT(*) FROM consumable.x", "threshold": "result_count = 0"}])
    _check_rule_namespaces()


def test_contract_on_non_zone_namespace_is_refused(project):
    """No zone matched such a contract, so it was silently never verified."""
    from brightsmith.run import _check_rule_namespaces

    path = project / "governance" / "data-contracts" / "x.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"metadata": {"name": "x", "version": "1", "status": "active"},
                                    "schema": {"table": "consumable.x"}}))
    with pytest.raises(ZoneNamespaceError, match=r"contract.*'consumable\.x'"):
        _check_rule_namespaces()


def test_source_without_namespace_says_so(project):
    path = project / "domain" / "sources" / "s.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"name": "s", "table": "s", "dedup_grain": ["id"]}))
    _manifest(project, [{"name": "s", "source_config": "domain/sources/s.yaml"}], None)
    with pytest.raises(ZoneNamespaceError, match="no 'namespace'.*namespace: bronze"):
        load_manifest()


@pytest.mark.parametrize(
    "kwargs", [{}, {"validate_only": True}, {"zones": ["bronze"], "dry_run": True}], ids=["run", "validate", "dry"]
)
def test_run_reports_a_missing_source_file(project, kwargs):
    """Used to report "no pipeline steps" on a full run and exit 0 under
    --validate-only and --dry-run."""
    from brightsmith.run import _ZONE_REGISTRY, EXIT_CONFIG_ERROR, run_pipeline

    _ZONE_REGISTRY.clear()
    _manifest(
        project,
        [{"name": "gone", "source_config": "domain/sources/gone.yaml"}],
        {"zones": {"bronze": [{"module": "m", "function": "main"}]}},
    )
    try:
        result = run_pipeline(**kwargs)
    finally:
        _ZONE_REGISTRY.clear()
    assert result.exit_code == EXIT_CONFIG_ERROR
    assert "gone.yaml" in result.error
    assert "pipeline:" not in result.error


def test_run_refuses_rule_on_non_zone_namespace(project):
    from unittest.mock import patch

    from brightsmith.run import EXIT_CONFIG_ERROR, run_pipeline

    _write_rules(project, [{"rule_id": "GLD-9", "status": "active", "priority": "P0",
                            "sql": "SELECT COUNT(*) FROM consumable.x", "threshold": "result_count = 0"}])
    with (
        patch("brightsmith.run._ZONE_REGISTRY", {"gold": ["dummy"]}),
        patch("brightsmith.run._load_zone_registry"),
    ):
        result = run_pipeline(zones=["gold"])
    assert result.exit_code == EXIT_CONFIG_ERROR
    assert "GLD-9" in result.error and "consumable.x" in result.error
    assert result.zones == {}


def test_run_refuses_manifest_with_non_zone_namespace(project):
    from brightsmith.run import EXIT_CONFIG_ERROR, run_pipeline

    _manifest(project, [], {"zones": {"gold": [{"module": "m", "target_table": "consumable.x"}]}})
    result = run_pipeline(zones=["gold"])
    assert result.exit_code == EXIT_CONFIG_ERROR
    assert "consumable.x" in result.error


def test_unassigned_rules_are_reported_even_when_a_zone_fails(project):
    """The list was computed after every zone succeeded, so a failed run
    reported []."""
    from unittest.mock import patch

    from brightsmith.run import run_pipeline

    _write_rules(project, [{"rule_id": "NOZONE", "status": "active", "priority": "P2",
                            "sql": "SELECT 1", "threshold": "result_count = 0"}])
    with (
        patch("brightsmith.run._ZONE_REGISTRY", {"bronze": ["dummy"]}),
        patch("brightsmith.run._load_zone_registry"),
        patch("brightsmith.run._preflight_relocation"),
        patch("brightsmith.run._execute_zone_module", side_effect=RuntimeError("boom")),
    ):
        result = run_pipeline(zones=["bronze"])
    assert result.status == "TRANSFORM_ERROR"
    assert result.unassigned_rules == ["NOZONE"]


def test_warehouse_population_check_reads_the_zone_namespace(project):
    from pyiceberg.schema import Schema
    from pyiceberg.types import NestedField, StringType

    import brightsmith.config as cfg
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table
    from brightsmith.infra.pipeline_gate import PipelineGate

    catalog = get_catalog(cfg.WAREHOUSE_PATH, cfg.CATALOG_PATH)
    schema = Schema(NestedField(1, "id", StringType(), required=False))
    append_data(get_or_create_table(catalog, "gold", "career_outcomes", schema), [{"id": "a"}])

    gate = PipelineGate.__new__(PipelineGate)
    assert gate._validate_warehouse_population("gold") == []
    assert "Namespace 'silver' not found" in gate._validate_warehouse_population("silver")[0]


def test_get_catalog_warns_on_a_catalog_other_than_the_project_one(project, caplog):
    import logging

    import brightsmith.config as cfg
    from brightsmith.infra.iceberg_setup import get_catalog

    with caplog.at_level(logging.WARNING, logger="brightsmith.infra.iceberg_setup"):
        get_catalog(cfg.WAREHOUSE_PATH, cfg.CATALOG_PATH)
        assert "not the project catalog" not in caplog.text
        get_catalog(project / "elsewhere", project / "stray.db")
    assert "stray.db" in caplog.text and "not the project catalog" in caplog.text


def test_summary_names_unassigned_rules(capsys):
    from brightsmith.run import PipelineResult, _print_summary

    result = PipelineResult()
    result.unassigned_rules = ["A", "B"]
    _print_summary(result)
    out = capsys.readouterr().out
    assert "2 DQ rule(s) read no bronze, silver, gold or mcp table" in out
    assert "A, B" in out


def test_uppercase_namespace_is_rewritten_to_its_view():
    """The config check accepted BRONZE.x, but the rewrite compared case
    exactly, so the rule then failed with "schema BRONZE does not exist"."""
    from brightsmith.infra.dq_runner import _rewrite_sql

    assert _rewrite_sql("SELECT * FROM BRONZE.x", [("bronze", "x")]) == "SELECT * FROM bronze_x"


def test_deprecated_contract_does_not_block_the_run(project):
    from brightsmith.run import _check_rule_namespaces

    path = project / "governance" / "data-contracts" / "x.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"metadata": {"name": "x", "version": "1", "status": "deprecated"},
                                    "schema": {"table": "consumable.x"}}))
    _check_rule_namespaces()


def test_malformed_rule_file_is_a_config_error(project):
    from unittest.mock import patch

    from brightsmith.run import EXIT_CONFIG_ERROR, run_pipeline

    path = project / "governance" / "dq-rules" / "broken.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    with (
        patch("brightsmith.run._ZONE_REGISTRY", {"gold": ["dummy"]}),
        patch("brightsmith.run._load_zone_registry"),
    ):
        result = run_pipeline(zones=["gold"])
    assert result.exit_code == EXIT_CONFIG_ERROR
    assert "broken.json" in result.error and "not valid JSON" in result.error
