"""Publish the concept map to the warehouse as ``silver.concept_map``.

The JSON files in ``domain/concept-mappings/`` stay the governed source a human
edits and approves. This writes the rules they hold as a table, one row per
rule, with every column documented in the Iceberg schema, so agents and engines
can query the map ("which tags count as revenue?") instead of reading config.

Each publish replaces the table's contents in one snapshot; Iceberg history
keeps earlier versions of the map.

Usage:
    python -m brightsmith.silver.concept_normalization.publish
"""

from __future__ import annotations

import argparse
import logging
import sys

import pyarrow as pa
from pyiceberg.catalog import Catalog
from pyiceberg.schema import Schema
from pyiceberg.table import Table
from pyiceberg.types import DoubleType, IntegerType, NestedField, StringType

from brightsmith.infra.governance_stamp import clear_dq
from brightsmith.infra.iceberg_setup import add_missing_columns, get_or_create_table, records_to_arrow
from brightsmith.infra.schema_docs import apply_column_docs
from brightsmith.silver.concept_normalization.normalize import ConceptNormalizer

logger = logging.getLogger(__name__)

NAMESPACE = "silver"
TABLE = "concept_map"

TABLE_DOC = (
    "The concept map: how raw source classification codes (e.g. XBRL tags) map to "
    "business terms. One row per rule. Rules are tried in tier order; the first match "
    "wins. Source of truth: domain/concept-mappings/*.json."
)

SCHEMA = Schema(
    NestedField(1, "match_method", StringType(), required=True,
                doc="How the rule matches a code: exact_match (the whole code), prefix_match "
                    "(code starts with rule), pattern_match (regex), heuristic (code contains "
                    "rule; sets statement and category only)."),
    NestedField(2, "tier", IntegerType(), required=True,
                doc="Order rules are tried in, 1 first. 1 exact, 2 prefix, 3 pattern, 4 heuristic."),
    NestedField(3, "confidence", DoubleType(), required=True,
                doc="Confidence given to a match by this rule: 1.0 exact, 0.7 prefix, 0.6 pattern, "
                    "0.3 heuristic. Matches below the project's confidence floor need approval."),
    NestedField(4, "rule", StringType(), required=True,
                doc="The source code, prefix, regex or substring the rule matches."),
    NestedField(5, "business_term_id", StringType(), required=False,
                doc="Business glossary term id the code maps to (e.g. BT-038). Null for "
                    "heuristic rules, which map to a category only."),
    NestedField(6, "business_term", StringType(), required=False,
                doc="Canonical name of the business term (e.g. revenue): the value written to "
                    "canonical_concept for matching codes."),
    NestedField(7, "business_term_display", StringType(), required=False,
                doc="Human-readable name of the business term (e.g. Revenue)."),
    NestedField(8, "financial_statement", StringType(), required=False,
                doc="Statement or top-level group a matching code belongs to "
                    "(e.g. income_statement, balance_sheet)."),
    NestedField(9, "category", StringType(), required=False,
                doc="Category within the statement (e.g. revenue, cost_of_revenue)."),
    NestedField(10, "source_mapping", StringType(), required=True,
                doc="The mapping file the rule came from (its mapping_metadata.name)."),
)


def publish_concept_map(normalizer: ConceptNormalizer, catalog: Catalog) -> Table:
    """Replace ``silver.concept_map`` with the normalizer's rules. Returns the table.

    A normalizer with no rules (discovery mode) raises: publishing an empty map
    would look like a project whose every code is deliberately unmapped.
    """
    rows = normalizer.mapping_rows()
    if not rows:
        raise ValueError(
            "No concept mapping rules loaded; nothing to publish. Declare concept_mappings "
            "in domain/manifest.yaml and add *.json mapping files."
        )
    table = get_or_create_table(catalog, NAMESPACE, TABLE, SCHEMA)
    foreign = sorted({f.name for f in table.schema().fields} - {f.name for f in SCHEMA.fields})
    if foreign:
        raise ValueError(
            f"{NAMESPACE}.{TABLE} already exists with columns the framework's concept map "
            f"does not have ({', '.join(foreign)}): it was built by hand. Rename or drop it "
            f"before publishing, so the framework does not overwrite a project's own table."
        )
    table = add_missing_columns(table, SCHEMA)
    apply_column_docs(table, {f.name: f.doc for f in SCHEMA.fields if f.doc})
    if table.properties.get("comment") != TABLE_DOC:
        with table.transaction() as tx:
            tx.set_properties(comment=TABLE_DOC)
        table.refresh()

    data: pa.Table = records_to_arrow(table, rows)
    table.refresh()  # so clear_dq sees a DQ status stamped since this table was loaded
    with table.transaction() as tx:
        if table.current_snapshot() is None:
            tx.append(data)
        else:
            tx.overwrite(data)
        clear_dq(tx, table)  # the last DQ run did not check these rows
    table.refresh()
    logger.info("Published %d concept mapping rules to %s.%s", len(rows), NAMESPACE, TABLE)
    return table


def main() -> None:
    argparse.ArgumentParser(description="Publish domain/concept-mappings as silver.concept_map").parse_args()

    from brightsmith.config import CATALOG_PATH, WAREHOUSE_PATH
    from brightsmith.infra.iceberg_setup import get_catalog
    from brightsmith.silver.concept_normalization.config import get_concept_mappings_dir

    mappings_dir = get_concept_mappings_dir()
    if mappings_dir is None:
        print("No concept_mappings declared in domain/manifest.yaml; nothing to publish.", file=sys.stderr)
        sys.exit(1)
    table = publish_concept_map(ConceptNormalizer(mappings_dir), get_catalog(WAREHOUSE_PATH, CATALOG_PATH))
    count = len(table.scan().to_arrow())
    print(f"{NAMESPACE}.{TABLE}: {count} rules from {mappings_dir}")


if __name__ == "__main__":
    main()
