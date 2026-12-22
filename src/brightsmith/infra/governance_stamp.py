"""Governance facts stamped onto Iceberg tables as properties.

Spec: docs/specs/governance-stamped-tables.md. The data contract and the DQ
results stay the source of truth; a table carries a copy so that any engine
that opens it (Spark ``SHOW TBLPROPERTIES``, Trino ``$properties``, PyIceberg,
DuckDB's ``iceberg_table_properties()`` on an attached catalog) sees how it
is governed. The properties live in the table's metadata file.

Every key starts with :data:`PREFIX`, one fact per key (user decision 1)::

    brightsmith.owner                      contract metadata.owner
    brightsmith.contract                   contract metadata.name
    brightsmith.contract.version           contract metadata.version
    brightsmith.column.<name>.term         business_term_id
    brightsmith.column.<name>.cde = true   only when is_cde
    brightsmith.column.<name>.pii = true   only when is_pii
    brightsmith.dq.*                       the latest real DQ run that read the table

The contract keys are synced in full on every promote and by
``python -m brightsmith.infra.governance_stamp sync`` (decision 5): keys the
contract no longer supports are removed, and keys outside the prefix are never
touched. The ``brightsmith.dq.`` keys are written only by a real
``dq_runner run``, for a table whose snapshot is still the one the run read,
and removed by any framework write of new data (decision 2): a table never
claims a pass for data that was not checked. The stamp records the snapshot
it checked (``brightsmith.dq.snapshot_id``); a write that commits in the
instant between a run's final check and its stamp can leave a status on newer
data, so a reader should trust the status only while that id is the table's
current snapshot.

Usage:
    python -m brightsmith.infra.governance_stamp sync                 # every contract
    python -m brightsmith.infra.governance_stamp sync --table gold.x  # one table
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from pyiceberg.exceptions import CommitFailedException
from pyiceberg.table import Table, Transaction
from pyiceberg.table.update import AssertRefSnapshotId

logger = logging.getLogger(__name__)

PREFIX = "brightsmith."
DQ_PREFIX = "brightsmith.dq."


def flag_suffix(is_cde: bool, is_pii: bool, term_id: str | None) -> str:
    """The short marker appended to a column's description (decision 4):
    ``[CDE] [PII] [term: BT-014]``, or ``""`` when there is nothing to mark."""
    parts = []
    if is_cde:
        parts.append("[CDE]")
    if is_pii:
        parts.append("[PII]")
    if term_id:
        parts.append(f"[term: {term_id}]")
    return " ".join(parts)


def with_flags(description: str, column: Mapping[str, Any]) -> str:
    """*description* followed by the column's flag suffix."""
    suffix = flag_suffix(bool(column.get("is_cde")), bool(column.get("is_pii")), _term(column))
    description = description.strip()
    if not suffix:
        return description
    return f"{description} {suffix}" if description else suffix


def _term(column: Mapping[str, Any]) -> str | None:
    term = column.get("business_term_id")
    return str(term).strip() or None if term else None


def table_contract(table_name: str, contracts_dir: Path | None = None) -> dict | None:
    """The data contract for ``namespace.table``, or None if it has none.

    Contracts are found by table name alone, so ``gold.x`` and ``silver.x``
    share a file name. A contract whose ``schema.table`` names a different
    table is not this table's contract. A contract file that cannot be parsed
    raises, so a broken contract fails the write instead of silently dropping
    the stamp.
    """
    from brightsmith.infra.contract import _to_contract_name, load_contract

    contract = load_contract(_to_contract_name(table_name), contracts_dir=contracts_dir)
    if not contract:
        return None
    if not isinstance(contract, dict):
        raise ValueError(f"The data contract for {table_name} is not a mapping")
    declared = str((contract.get("schema") or {}).get("table") or "").strip()
    if declared and declared.lower() != table_name.lower():
        logger.warning(
            "Contract %s declares table %s, not %s: not using it for %s's descriptions or governance stamp",
            _to_contract_name(table_name), declared, table_name, table_name,
        )
        return None
    return contract


def contract_properties(contract: Mapping[str, Any] | None, column_names: Iterable[str]) -> dict[str, str]:
    """Every contract-derived ``brightsmith.*`` property for a table, for the
    columns it actually has. ``{}`` when there is no contract."""
    if not contract:
        return {}
    meta = contract.get("metadata") or {}
    out: dict[str, str] = {}
    for key, value in (("owner", meta.get("owner")), ("contract", meta.get("name")),
                       ("contract.version", meta.get("version"))):
        if value not in (None, ""):
            out[PREFIX + key] = str(value)
    present = set(column_names)
    for column in (contract.get("schema") or {}).get("columns") or []:
        name = column.get("name") if isinstance(column, dict) else None
        if not name:
            continue
        if name not in present:
            logger.warning("Contract column %s is not in the table; not stamped", name)
            continue
        base = f"{PREFIX}column.{name}."
        term = _term(column)
        if term:
            out[base + "term"] = term
        if column.get("is_cde"):
            out[base + "cde"] = "true"
        if column.get("is_pii"):
            out[base + "pii"] = "true"
    return out


def _changes(
    current: Mapping[str, str], wanted: Mapping[str, str], in_scope
) -> tuple[dict[str, str], list[str]]:
    to_set = {k: v for k, v in wanted.items() if current.get(k) != v}
    to_remove = sorted(k for k in current if in_scope(k) and k not in wanted)
    return to_set, to_remove


def _is_contract_key(key: str) -> bool:
    return key.startswith(PREFIX) and not key.startswith(DQ_PREFIX)


def _is_dq_key(key: str) -> bool:
    return key.startswith(DQ_PREFIX)


def _apply(
    table: Table, wanted: Mapping[str, str], in_scope, at_snapshot: int | None | bool = False
) -> tuple[list[str], list[str]]:
    """Set and remove keys in one commit. With *at_snapshot* (a snapshot id,
    or None for an empty table), the commit is refused unless the table is
    still at that snapshot."""
    to_set, to_remove = _changes(table.properties, wanted, in_scope)
    if not to_set and not to_remove:
        return [], []
    with table.transaction() as tx:
        if at_snapshot is not False:
            # PyIceberg has no public way to add a requirement to a properties-only
            # commit; _apply is how its own update builders do it.
            requirement = AssertRefSnapshotId(snapshot_id=at_snapshot, ref="main")  # pyright: ignore[reportCallIssue]
            tx._apply((), (requirement,))
        if to_set:
            tx.set_properties(to_set)
        if to_remove:
            tx.remove_properties(*to_remove)
    table.refresh()
    logger.info(
        "Governance stamp for %s: set %s; removed %s",
        ".".join(table.name()), ", ".join(sorted(to_set)) or "nothing", ", ".join(to_remove) or "nothing",
    )
    return sorted(to_set), to_remove


def stamp_contract(table: Table, contracts_dir: Path | None = None) -> tuple[list[str], list[str]]:
    """Make the table's contract keys match its contract. Returns (keys set, keys removed).

    Commits only when something differs. The ``brightsmith.dq.`` keys are left
    alone. Governance tables are never stamped.
    """
    from brightsmith.infra.zones import GOVERNANCE_NAMESPACES

    table.refresh()  # removals must be computed from the catalog's current properties
    table_name = ".".join(table.name()[-2:])
    if table.name()[-2] in GOVERNANCE_NAMESPACES:
        return [], []
    contract = table_contract(table_name, contracts_dir)
    wanted = contract_properties(contract, (f.name for f in table.schema().fields))
    return _apply(table, wanted, _is_contract_key)


def dq_properties(
    run_id: str, executed_at: str, spec: str | None, snapshot_id: int | None, results: list[dict]
) -> dict[str, str]:
    """The ``brightsmith.dq.`` keys for one table, from the results of the rules that read it."""
    passed = sum(1 for r in results if r.get("passed"))
    errored = sum(1 for r in results if r.get("error"))
    p0 = [r for r in results if r.get("priority") == "P0"]
    status = "errored" if errored else ("passed" if passed == len(results) else "failed")
    out = {
        DQ_PREFIX + "status": status,
        DQ_PREFIX + "rules_total": str(len(results)),
        DQ_PREFIX + "rules_passed": str(passed),
        DQ_PREFIX + "p0_passed": "true" if all(r.get("passed") for r in p0) else "false",
        DQ_PREFIX + "run_id": run_id,
        DQ_PREFIX + "run_at": executed_at,
    }
    if spec:
        out[DQ_PREFIX + "spec"] = spec
    if snapshot_id is not None:
        out[DQ_PREFIX + "snapshot_id"] = str(snapshot_id)
    return out


def stamp_dq(table: Table, wanted: Mapping[str, str], checked_snapshot_id: int | None) -> bool:
    """Replace the table's ``brightsmith.dq.`` keys with *wanted*, but only if
    the table is still at the snapshot the run read. Returns whether it stamped."""
    table.refresh()
    current = table.current_snapshot()
    current_id = current.snapshot_id if current else None
    if current_id != checked_snapshot_id:
        logger.warning(
            "Not stamping DQ status on %s: it changed during the run (checked snapshot %s, now %s)",
            ".".join(table.name()), checked_snapshot_id, current_id,
        )
        return False
    try:
        _apply(table, wanted, _is_dq_key, at_snapshot=checked_snapshot_id)
    except CommitFailedException:
        logger.warning("Not stamping DQ status on %s: it changed while the status was being written",
                       ".".join(table.name()))
        return False
    return True


def clear_dq(tx: Transaction, table: Table) -> None:
    """Inside a write transaction: drop the table's DQ status, since the data
    it described is about to change. A no-op when there is none."""
    stale = [k for k in table.properties if _is_dq_key(k)]
    if stale:
        tx.remove_properties(*stale)


def drift(table: Table, contracts_dir: Path | None = None) -> tuple[list[str], list[str]]:
    """What :func:`stamp_contract` would set and remove, without changing anything."""
    from brightsmith.infra.zones import GOVERNANCE_NAMESPACES

    table.refresh()
    if table.name()[-2] in GOVERNANCE_NAMESPACES:
        return [], []
    contract = table_contract(".".join(table.name()[-2:]), contracts_dir)
    wanted = contract_properties(contract, (f.name for f in table.schema().fields))
    to_set, to_remove = _changes(table.properties, wanted, _is_contract_key)
    return sorted(to_set), to_remove


def sync_all(
    table_names: list[str] | None = None, check: bool = False
) -> dict[str, tuple[list[str], list[str]]]:
    """Stamp the named tables, or every table that has a contract; with
    *check*, only report what would change. A contracted table that is not in
    the catalog (planned, or dropped) is skipped with a warning."""
    from pyiceberg.exceptions import NoSuchNamespaceError, NoSuchTableError

    from brightsmith.config import CATALOG_PATH, WAREHOUSE_PATH
    from brightsmith.infra.contract import list_contracts
    from brightsmith.infra.iceberg_setup import get_catalog

    catalog = get_catalog(WAREHOUSE_PATH, CATALOG_PATH)
    if table_names is None:
        contracts = list_contracts()
        broken = [c["path"] for c in contracts if c["status"] == "error"]
        if broken:
            raise ValueError(f"Unreadable data contract(s): {', '.join(broken)}")
        table_names = [str(c["table"]) for c in contracts if c["table"] and c["table"] not in ("", "?")]
    results: dict[str, tuple[list[str], list[str]]] = {}
    for name in table_names:
        try:
            table = catalog.load_table(name)
        except (NoSuchTableError, NoSuchNamespaceError):
            logger.warning("Contract table %s is not in the catalog; not stamped", name)
            continue
        results[name] = drift(table) if check else stamp_contract(table)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Stamp data-contract governance onto Iceberg table properties")
    sub = parser.add_subparsers(dest="command", required=True)
    p_sync = sub.add_parser("sync", help="Make each table's brightsmith.* properties match its data contract")
    p_sync.add_argument("--table", action="append", help="namespace.table (repeatable); default: every contract")
    p_sync.add_argument("--check", action="store_true",
                        help="Report drift from the contracts without changing anything; exit 1 if any")
    args = parser.parse_args()

    results = sync_all(args.table, check=args.check)
    verb = ("would set", "would remove") if args.check else ("set", "removed")
    drifted = False
    for name, (set_keys, removed) in results.items():
        drifted = drifted or bool(set_keys or removed)
        print(f"{name}: {len(set_keys)} propert(ies) {verb[0]}, {len(removed)} {verb[1]}"
              + (f" ({', '.join(set_keys + removed)})" if set_keys or removed else ""))
    missing = sorted(set(args.table or ()) - set(results))
    for name in missing:
        print(f"{name}: not in the catalog; nothing checked", file=sys.stderr)
    if not results and not missing:
        print("No contracted tables found; nothing to stamp.", file=sys.stderr)
    if missing or (args.check and drifted):
        sys.exit(1)


if __name__ == "__main__":
    main()
