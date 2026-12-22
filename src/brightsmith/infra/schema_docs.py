"""Column descriptions written into the Iceberg schema itself.

Brightsmith keeps column meaning in two governed places: the data contract
(``governance/data-contracts/<name>.yaml``, a column's ``description``) and the
business glossary (a term's ``definition``). This module copies that meaning
into each Iceberg column's ``doc`` field, so any engine or agent that opens the
table sees what its columns mean without going back to the governance files.

The contract and glossary stay the source; the schema doc is a copy, refreshed
on every :func:`~brightsmith.infra.promote.promote` and by
``python -m brightsmith.infra.schema_docs sync``. A column with no description
anywhere keeps whatever doc it already has.

Usage:
    python -m brightsmith.infra.schema_docs sync                 # every contract
    python -m brightsmith.infra.schema_docs sync --table gold.x  # one table
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from pyiceberg.table import Table

logger = logging.getLogger(__name__)


def describe_column(column: dict, glossary: dict[str, dict]) -> str:
    """A column's description: the contract's own wording, else its glossary term's definition.

    ``glossary`` is keyed by term id and by lowercased term name. The term is
    found by the column's ``business_term_id``, else by the column's name.
    Shared with the OSI export so both say the same thing.
    """
    if column.get("description"):
        return str(column["description"])
    term = None
    term_id = column.get("business_term_id")
    if term_id:
        term = glossary.get(str(term_id))
    if term is None:
        term = glossary.get(str(column.get("name", "")).lower())
    return str(term.get("definition", "")) if term else ""


def contract_descriptions(
    table_name: str,
    contracts_dir: Path | None = None,
    glossary: dict[str, dict] | None = None,
) -> dict[str, str]:
    """Column name → description from a table's data contract. Empty if it has no contract.

    Each description ends with the column's governance flags, such as
    ``[CDE] [PII] [term: BT-014]`` (spec governance-stamped-tables, decision 4).

    A contract that exists but cannot be parsed raises: its descriptions would
    otherwise vanish from the schema without a word.
    """
    from brightsmith.infra.governance_stamp import table_contract, with_flags

    contract = table_contract(table_name, contracts_dir=contracts_dir)
    if not contract:
        return {}
    if glossary is None:
        from brightsmith.infra.osi import _load_glossary_terms

        glossary = _load_glossary_terms()
    columns = (contract.get("schema") or {}).get("columns") or []
    out: dict[str, str] = {}
    for column in columns:
        name = column.get("name")
        text = with_flags(describe_column(column, glossary), column)
        if name and text:
            out[name] = text
    return out


def apply_column_docs(table: Table, descriptions: dict[str, str]) -> list[str]:
    """Set each top-level column's Iceberg doc to its description. Returns the columns changed.

    Only columns whose doc differs are touched, and a schema update is committed
    only when something changed, so calling this on every write is cheap.
    Descriptions for columns the table lacks are ignored.
    """
    current = {f.name: (f.doc or "") for f in table.schema().fields}
    changed = sorted(
        name for name, text in descriptions.items()
        if name in current and text and current[name] != text
    )
    if not changed:
        return []
    with table.update_schema() as update:
        for name in changed:
            update.update_column(name, doc=descriptions[name])
    table.refresh()
    logger.info("Schema docs for %s: updated %s", ".".join(table.name()), ", ".join(changed))
    return changed


def sync_table_docs(table: Table, contracts_dir: Path | None = None) -> list[str]:
    """Copy a table's contract descriptions into its schema. Returns the columns changed."""
    table_name = ".".join(table.name()[-2:])
    return apply_column_docs(table, contract_descriptions(table_name, contracts_dir=contracts_dir))


def sync_all(table_names: list[str] | None = None) -> dict[str, list[str]]:
    """Sync schema docs for the named tables, or for every table that has a contract."""
    from brightsmith.config import CATALOG_PATH, WAREHOUSE_PATH
    from brightsmith.infra.contract import list_contracts
    from brightsmith.infra.iceberg_setup import get_catalog

    catalog = get_catalog(WAREHOUSE_PATH, CATALOG_PATH)
    if table_names is None:
        contracts = list_contracts()
        broken = [c["path"] for c in contracts if c["status"] == "error"]
        if broken:
            raise ValueError(f"Unreadable data contract(s): {', '.join(broken)}")
        table_names = [c["table"] for c in contracts if c["table"] not in ("", "?")]
    results: dict[str, list[str]] = {}
    for name in table_names:
        results[name] = sync_table_docs(catalog.load_table(name))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Write contract column descriptions into Iceberg schemas")
    sub = parser.add_subparsers(dest="command", required=True)
    p_sync = sub.add_parser("sync", help="Copy descriptions from data contracts into table schemas")
    p_sync.add_argument("--table", action="append", help="namespace.table (repeatable); default: every contract")
    args = parser.parse_args()

    results = sync_all(args.table)
    for name, changed in results.items():
        print(f"{name}: {len(changed)} column doc(s) updated" + (f" ({', '.join(changed)})" if changed else ""))
    if not results:
        print("No data contracts found; nothing to sync.", file=sys.stderr)


if __name__ == "__main__":
    main()
