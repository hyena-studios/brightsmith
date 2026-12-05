#!/usr/bin/env python3
"""Optional migration: move legacy zone-alias namespaces to medallion names.

You do not have to run this. A zone's namespaces come from
``domain/manifest.yaml`` (source ``namespace:`` values and step
``target_table:`` values), so ``consumable.*`` tables are gold tables when the
manifest says so. Run it only if you want the medallion names everywhere.

It migrates both halves together, because migrating one without the other
breaks the project: the governance inputs (text) and the Iceberg catalog
(table identifiers). Alias to medallion:

    raw        -> bronze
    base       -> silver
    consumable -> gold
    ai_ready   -> mcp

Text: only zone-semantic occurrences change — namespace-qualified table
references (``raw.college_scorecard`` -> ``bronze.college_scorecard``) and
``namespace:`` / ``zone:`` config values. Generic English ("raw data") and
cache directories (``data/raw/json_cache``) are left alone.

Catalog: every table in an alias namespace is renamed into its medallion
namespace (``catalog.rename_table``; data files do not move). If the medallion
namespace already holds a table of the same name, nothing is applied.

Code is not rewritten. Python under ``src/`` and ``scripts/`` that names an
alias namespace (``"consumable"``) or a DuckDB view built from one
(``consumable_career_outcomes``) is listed for you to change by hand; ``--apply``
refuses while any remain unless you pass ``--ignore-code``.

Usage (run from anywhere; pass the domain project's root):

    python scripts/migrate_zone_aliases.py /path/to/my-domain-project        # dry run
    python scripts/migrate_zone_aliases.py /path/to/my-domain-project --apply

Dry run (the default) prints every file line, catalog rename and code
reference. Review it, then re-run with ``--apply``. Commit the result (and the
catalog, if it is committed) in the domain project's own repo.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ALIAS_TO_MEDALLION = {
    "raw": "bronze",
    "base": "silver",
    "consumable": "gold",
    "ai_ready": "mcp",
}

# Governance/config locations that hold live pipeline inputs (relative to the
# project root). Historical output artifacts (dq-results, dq-scorecards,
# lineage events) are intentionally left as-is — they record what happened.
_TARGET_GLOBS = (
    "domain/manifest.yaml",
    "domain/sources/*.yaml",
    "domain/sources/*.yml",
    "domain/concept-mappings/*.yaml",
    "governance/dq-rules/*.json",
    "governance/data-contracts/*.yaml",
    "governance/data-contracts/*.yml",
    "governance/models/**/*.yaml",
)

_ALIASES = "|".join(ALIAS_TO_MEDALLION)

# A namespace-qualified table reference: an alias immediately followed by a dot
# and an identifier char (e.g. raw.college_scorecard, consumable.metrics). The
# lookahead keeps ``data/raw/json_cache`` (slash, not dot) and bare "raw" prose
# untouched.
_TABLE_REF_RE = re.compile(rf"\b({_ALIASES})\.(?=[A-Za-z_])")

# A bare alias used as a config value on a zone/namespace key.
_ZONE_VALUE_RE = re.compile(
    rf"""(?P<key>(?:namespace|zone|target_zone|source_zone|backing_zone)\s*:\s*['"]?)"""
    rf"(?P<alias>{_ALIASES})"
    rf"""(?P<tail>['"]?\s*(?:\#.*)?)$""",
    re.MULTILINE,
)


def _apply_replacements(text: str) -> tuple[str, int]:
    """Return (new_text, num_replacements)."""
    count = 0

    def _table_sub(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return ALIAS_TO_MEDALLION[m.group(1)] + "."

    def _zone_sub(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return m.group("key") + ALIAS_TO_MEDALLION[m.group("alias")] + m.group("tail")

    text = _TABLE_REF_RE.sub(_table_sub, text)
    text = _ZONE_VALUE_RE.sub(_zone_sub, text)
    return text, count


def _iter_target_files(root: Path):
    seen: set[Path] = set()
    for pattern in _TARGET_GLOBS:
        for path in root.glob(pattern):
            if path.is_file() and path not in seen:
                seen.add(path)
                yield path


def _diff_lines(before: str, after: str) -> list[str]:
    """Compact per-line report of what changed (old -> new)."""
    changes = []
    for old, new in zip(before.splitlines(), after.splitlines(), strict=False):
        if old != new:
            changes.append(f"    - {old.strip()}\n    + {new.strip()}")
    return changes


def _catalog_renames(catalog_db: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """(renames, collisions) for every table in an alias namespace."""
    if not catalog_db.exists():
        return [], []
    con = sqlite3.connect(catalog_db)
    try:
        rows = con.execute("SELECT table_namespace, table_name FROM iceberg_tables").fetchall()
    finally:
        con.close()
    existing = {f"{ns}.{name}" for ns, name in rows}
    renames: list[tuple[str, str]] = []
    collisions: list[str] = []
    for ns, name in sorted(rows):
        if ns not in ALIAS_TO_MEDALLION:
            continue
        src, dst = f"{ns}.{name}", f"{ALIAS_TO_MEDALLION[ns]}.{name}"
        if dst in existing:
            collisions.append(f"{src} (and {dst})")
        else:
            renames.append((src, dst))
    return renames, collisions


def _code_references(root: Path, catalog_db: Path) -> list[str]:
    """Lines in project Python that name an alias namespace or an alias view."""
    tables: set[str] = set()
    if catalog_db.exists():
        con = sqlite3.connect(catalog_db)
        try:
            rows = con.execute("SELECT table_namespace, table_name FROM iceberg_tables").fetchall()
        finally:
            con.close()
        tables = {f"{ns}_{name}" for ns, name in rows if ns in ALIAS_TO_MEDALLION}
    patterns = [re.compile(rf"""['"]({_ALIASES})['"]|\b({_ALIASES})\.(?=[A-Za-z_])""")]
    if tables:
        patterns.append(re.compile(r"\b(" + "|".join(sorted(map(re.escape, tables))) + r")\b"))
    hits = []
    for base in ("src", "scripts"):
        for path in sorted((root / base).rglob("*.py")):
            for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if any(p.search(line) for p in patterns):
                    hits.append(f"    {path.relative_to(root)}:{n}: {line.strip()}")
    return hits


def _rename_tables(catalog_db: Path, renames: list[tuple[str, str]]) -> None:
    from pyiceberg.catalog.sql import SqlCatalog
    from pyiceberg.exceptions import NamespaceAlreadyExistsError

    con = sqlite3.connect(catalog_db)
    try:
        (name,) = con.execute("SELECT DISTINCT catalog_name FROM iceberg_tables").fetchone()
    finally:
        con.close()
    catalog = SqlCatalog(name, uri=f"sqlite:///{catalog_db}", warehouse=str(catalog_db.parent))
    for src, dst in renames:
        try:
            catalog.create_namespace(dst.split(".", 1)[0])
        except NamespaceAlreadyExistsError:
            pass
        catalog.rename_table(src, dst)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project_dir", help="Path to the domain project root to migrate")
    parser.add_argument("--apply", action="store_true", help="Write changes (default: dry run)")
    parser.add_argument(
        "--ignore-code", action="store_true", help="Apply even though project Python still names alias namespaces"
    )
    parser.add_argument(
        "--catalog", default="data/catalog/catalog.db", help="Catalog database, relative to the project"
    )
    args = parser.parse_args()

    root = Path(args.project_dir).expanduser().resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    catalog_db = root / args.catalog
    renames, collisions = _catalog_renames(catalog_db)
    code_refs = _code_references(root, catalog_db)

    total_files = 0
    total_repls = 0
    edits: list[tuple[Path, str]] = []
    for path in sorted(_iter_target_files(root)):
        original = path.read_text()
        migrated, n = _apply_replacements(original)
        if n == 0:
            continue
        total_files += 1
        total_repls += n
        rel = path.relative_to(root)
        print(f"{rel}  ({n} change{'s' if n != 1 else ''})")
        for line in _diff_lines(original, migrated):
            print(line)
        edits.append((path, migrated))

    if renames:
        print(f"\nCatalog renames ({len(renames)}):")
        for src, dst in renames:
            print(f"    {src} -> {dst}")
    if collisions:
        print(f"\nBLOCKED — the medallion namespace already has a table of the same name ({len(collisions)}):")
        for src in collisions:
            print(f"    {src}")
    if code_refs:
        print(f"\nProject code that names an alias namespace or view ({len(code_refs)} line(s)) — change by hand:")
        for line in code_refs:
            print(line)

    if not (edits or renames or collisions):
        print("No zone-alias references found — nothing to migrate.")
        return 0

    if not args.apply:
        print(f"\nWould apply {total_repls} text replacement(s) across {total_files} file(s) "
              f"and {len(renames)} catalog rename(s). Re-run with --apply to write them.")
        return 0

    if collisions:
        print("\nNothing applied: resolve the colliding tables first (drop or rename one side).", file=sys.stderr)
        return 1
    if code_refs and not args.ignore_code:
        print("\nNothing applied: update the code above, or pass --ignore-code.", file=sys.stderr)
        return 1

    _rename_tables(catalog_db, renames)
    for path, migrated in edits:
        path.write_text(migrated)
    print(f"\nApplied {total_repls} text replacement(s) across {total_files} file(s) "
          f"and {len(renames)} catalog rename(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
