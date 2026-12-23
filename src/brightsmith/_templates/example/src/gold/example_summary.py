"""Example gold step, written by ``python -m brightsmith.setup init --example``.

Reads ``bronze.example_facts`` and promotes one gold row per entity into
``gold.example_summary``, the table the MCP server serves. It shows the pattern
every derived table follows:

- a deterministic ``record_id`` from the table's grain (``compute_grain_id``);
- an idempotent write (``promote``): re-running with the same data adds nothing,
  and a changed value for an existing grain raises instead of being dropped.
"""

from __future__ import annotations

from pyiceberg.schema import Schema
from pyiceberg.types import LongType, NestedField, StringType

from brightsmith.config import CATALOG_PATH, WAREHOUSE_PATH
from brightsmith.infra.grain import compute_grain_id
from brightsmith.infra.iceberg_setup import get_catalog, get_or_create_table, read_with_duckdb
from brightsmith.infra.promote import promote

GRAIN = ["entity_id"]

SUMMARY_SCHEMA = Schema(
    NestedField(field_id=1, name="record_id", field_type=StringType(), required=False),
    NestedField(field_id=2, name="entity_id", field_type=StringType(), required=False),
    NestedField(field_id=3, name="name", field_type=StringType(), required=False),
    NestedField(field_id=4, name="value", field_type=LongType(), required=False),
)


def main() -> dict:
    """Zone-transform entry point registered in domain/manifest.yaml."""
    catalog = get_catalog(WAREHOUSE_PATH, CATALOG_PATH)
    facts = read_with_duckdb(catalog.load_table("bronze.example_facts"))

    rows = []
    for fact in facts:
        row = {"entity_id": fact["entity_id"], "name": fact["name"], "value": int(fact["value"])}
        row["record_id"] = compute_grain_id(row, GRAIN, prefix="EX")
        rows.append(row)

    table = get_or_create_table(catalog, "gold", "example_summary", SUMMARY_SCHEMA)
    result = promote(table, rows)
    return {"rows_promoted": result["promoted"], "rows_skipped": result["skipped"]}
