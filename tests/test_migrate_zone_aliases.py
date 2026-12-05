"""scripts/migrate_zone_aliases.py migrates text and catalog together, or not
at all (2026-09-08 audit, Phase 1 item 13: it used to rewrite rule text and
leave the tables in the alias namespace, so every view registration broke)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pyiceberg.schema import Schema
from pyiceberg.types import NestedField, StringType

from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table, reset_catalog_cache

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_zone_aliases.py"
SCHEMA = Schema(NestedField(1, "id", StringType(), required=False))


def _migrate(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), *args], capture_output=True, text=True, timeout=120
    )


def _tables(root: Path) -> set[str]:
    import sqlite3

    con = sqlite3.connect(root / "data" / "catalog" / "catalog.db")
    try:
        return {f"{ns}.{t}" for ns, t in con.execute("SELECT table_namespace, table_name FROM iceberg_tables")}
    finally:
        con.close()


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    catalog = get_catalog(root / "data" / "warehouse", root / "data" / "catalog" / "catalog.db")
    append_data(get_or_create_table(catalog, "consumable", "career_outcomes", SCHEMA), [{"id": "a"}])
    reset_catalog_cache()
    rules = root / "governance" / "dq-rules"
    rules.mkdir(parents=True)
    (rules / "r.json").write_text(json.dumps({"rules": [{"sql": "SELECT COUNT(*) FROM consumable.career_outcomes"}]}))
    return root


def test_apply_renames_tables_and_rewrites_rules(project):
    proc = _migrate(project, "--apply")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _tables(project) == {"gold.career_outcomes"}
    assert "gold.career_outcomes" in (project / "governance" / "dq-rules" / "r.json").read_text()
    reset_catalog_cache()
    catalog = get_catalog(project / "data" / "warehouse", project / "data" / "catalog" / "catalog.db")
    assert catalog.load_table("gold.career_outcomes").scan().to_arrow().num_rows == 1


def test_dry_run_changes_nothing(project):
    before = (project / "governance" / "dq-rules" / "r.json").read_text()

    proc = _migrate(project)

    assert proc.returncode == 0, proc.stderr
    assert "consumable.career_outcomes -> gold.career_outcomes" in proc.stdout
    assert _tables(project) == {"consumable.career_outcomes"}
    assert (project / "governance" / "dq-rules" / "r.json").read_text() == before


def test_collision_blocks_everything(project):
    """futureproof-data has both consumable.career_transitions and
    gold.career_transitions; renaming one onto the other is impossible."""
    catalog = get_catalog(project / "data" / "warehouse", project / "data" / "catalog" / "catalog.db")
    get_or_create_table(catalog, "gold", "career_outcomes", SCHEMA)
    reset_catalog_cache()
    before = (project / "governance" / "dq-rules" / "r.json").read_text()

    proc = _migrate(project, "--apply")

    assert proc.returncode == 1
    assert "consumable.career_outcomes (and gold.career_outcomes)" in proc.stdout
    assert _tables(project) == {"consumable.career_outcomes", "gold.career_outcomes"}
    assert (project / "governance" / "dq-rules" / "r.json").read_text() == before


def test_code_naming_an_alias_view_blocks_apply(project):
    (project / "src").mkdir()
    (project / "src" / "tools.py").write_text('SQL = "SELECT * FROM consumable_career_outcomes"\n')

    proc = _migrate(project, "--apply")

    assert proc.returncode == 1
    assert "src/tools.py:1" in proc.stdout
    assert _tables(project) == {"consumable.career_outcomes"}

    assert _migrate(project, "--apply", "--ignore-code").returncode == 0
    assert _tables(project) == {"gold.career_outcomes"}
