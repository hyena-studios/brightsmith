"""Zone membership of catalog namespaces, read from the manifest (2026-09-08
audit, Phase 1 item 13).

The manifest shapes here are futureproof-data's: sources in `bronze` and `raw`,
silver steps targeting `base.*`, gold steps targeting `consumable.*` (one of
them a comma-separated multi-table target), and an MCP server entry with no
target.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from brightsmith.infra.zones import ZoneNamespaceConflictError, namespace_zones, zone_namespaces


def _source(root: Path, name: str, namespace: str) -> dict:
    path = root / "domain" / "sources" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"name": name, "namespace": namespace, "table": name, "dedup_grain": ["id"]}))
    return {"name": name, "source_config": f"domain/sources/{name}.yaml", "zone": "raw"}


def _manifest(root: Path, sources: list[dict], pipeline: dict) -> Path:
    path = root / "domain" / "manifest.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"name": "t", "version": "0.1", "sources": sources, "pipeline": pipeline}))
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    import brightsmith.config as cfg

    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    return tmp_path


def _futureproof_shape(root: Path) -> None:
    _manifest(
        root,
        [_source(root, "college_scorecard", "bronze"), _source(root, "cip_soc_crosswalk", "raw")],
        {
            "zones": {
                "silver": [{"module": "src/silver/a.py", "function": "transform", "target_table": "base.onet_*"}],
                "gold": [
                    {"module": "src/gold/a.py", "function": "transform", "target_table": "consumable.career_outcomes"},
                    {
                        "module": "src/gold/b.py",
                        "function": "transform",
                        "target_table": "consumable.program_career_paths, gold.career_branches",
                    },
                ],
                "mcp": [{"name": "server", "class": "FutureProofMCPServer"}],
            }
        },
    )


def test_consumer_namespaces_map_to_their_zones(project):
    _futureproof_shape(project)

    assert namespace_zones() == {
        "bronze": "bronze",
        "raw": "bronze",
        "silver": "silver",
        "base": "silver",
        "gold": "gold",
        "consumable": "gold",
        "mcp": "mcp",
    }
    assert zone_namespaces("gold") == {"gold", "consumable"}


def test_flat_manifest_shape(project):
    _manifest(project, [], {"gold": {"module": "m", "function": "f", "target_table": "consumable.x"}})
    assert zone_namespaces("gold") == {"gold", "consumable"}


def test_no_manifest_means_medallion_names_only(project):
    assert namespace_zones() == {z: z for z in ("bronze", "silver", "gold", "mcp")}


def test_namespace_claimed_by_two_zones_is_an_error(project):
    _manifest(
        project,
        [_source(project, "s", "consumable")],
        {"zones": {"gold": [{"module": "m", "target_table": "consumable.x"}]}},
    )
    with pytest.raises(ZoneNamespaceConflictError, match="'consumable' belongs to zone 'bronze'"):
        namespace_zones()


def test_step_targeting_another_zones_medallion_name_is_an_error(project):
    _manifest(project, [], {"zones": {"gold": [{"module": "m", "target_table": "silver.x"}]}})
    with pytest.raises(ZoneNamespaceConflictError, match="'silver'"):
        namespace_zones()


def test_rule_and_contract_matching_follow_the_manifest(project):
    from brightsmith.run import _contract_matches_zone, _rule_matches_zone

    _futureproof_shape(project)
    rule = {"tables": [], "sql": "SELECT COUNT(*) FROM consumable.career_outcomes WHERE x IS NULL"}
    assert _rule_matches_zone(rule, "gold") is True
    assert _rule_matches_zone(rule, "silver") is False
    assert _rule_matches_zone({"tables": ["raw.cip_soc_crosswalk"], "sql": "SELECT 1"}, "bronze") is True
    assert _contract_matches_zone({"table": "base.onet_occupations"}, "silver") is True
    assert _contract_matches_zone({"table": "base.onet_occupations"}, "gold") is False


def test_warehouse_population_check_reads_every_zone_namespace(project, monkeypatch):
    """The pipeline gate's 'did it write to the warehouse' check used to look
    only for a namespace literally named after the zone, so a consumer whose
    gold tables live in consumable.* failed with "Namespace 'gold' not found"."""
    from pyiceberg.schema import Schema
    from pyiceberg.types import NestedField, StringType

    import brightsmith.config as cfg
    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table
    from brightsmith.infra.pipeline_gate import PipelineGate

    _futureproof_shape(project)
    catalog = get_catalog(cfg.WAREHOUSE_PATH, cfg.CATALOG_PATH)
    schema = Schema(NestedField(1, "id", StringType(), required=False))
    append_data(get_or_create_table(catalog, "consumable", "career_outcomes", schema), [{"id": "a"}])

    gate = PipelineGate.__new__(PipelineGate)
    assert gate._validate_warehouse_population("gold") == []

    get_or_create_table(catalog, "consumable", "empty", schema)
    assert gate._validate_warehouse_population("gold") == [
        "Table consumable.empty has 0 rows — pipeline has not populated this table"
    ]
