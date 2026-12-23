"""Pipeline zones are catalog namespaces.

A table in ``gold.*`` is a gold table; there is no other mapping. The pipeline's
data lives only in the four medallion namespaces (bronze, silver, gold, mcp),
next to the framework's own governance namespaces. Any other namespace in the
manifest, or in a DQ rule, is refused as a config error instead of being
silently left out of every zone gate (roadmap item 13).
"""

from __future__ import annotations

from collections.abc import Iterable

ZONE_ORDER = ("bronze", "silver", "gold", "mcp")
ZONE_NAMESPACES = frozenset(ZONE_ORDER)

# Namespaces the framework writes for itself. They are not pipeline zones.
GOVERNANCE_NAMESPACES = frozenset({"governance_product", "governance_enterprise"})

# The chaos monkey's shadow copies live under ``shadow_<zone>``.
SHADOW_PREFIX = "shadow_"


# DuckDB's own catalogs, which a rule may legitimately read.
_SYSTEM_SCHEMAS = frozenset({"information_schema", "main", "pg_catalog"})


class ZoneNamespaceError(ValueError):
    """A pipeline table names a namespace other than bronze/silver/gold/mcp."""


def zone_namespaces(zone: str) -> frozenset[str]:
    """The namespaces whose tables belong to ``zone``: just its own name."""
    return frozenset({zone}) if zone in ZONE_NAMESPACES else frozenset()


def _rename_hint(table: str, zone: str | None) -> str:
    name = table.split(".", 1)[1] if "." in table else table
    if zone:
        return f"Rename it to {zone}.{name}."
    return f"Use one of {', '.join(ZONE_ORDER)} (for example gold.{name})."


def check_table_namespace(table: str, where: str, zone: str | None = None) -> None:
    """Refuse ``table`` unless its namespace is a zone (``zone`` itself, if given).

    Raises:
        ZoneNamespaceError: naming the table, where it was found, and the fix.
    """
    ns = table.split(".", 1)[0].lower() if "." in table else ""
    allowed = {zone} if zone else ZONE_NAMESPACES
    if ns in allowed:
        return
    if not ns:
        raise ZoneNamespaceError(
            f"{where}: table {table!r} has no namespace. Write it as <zone>.<table>. "
            + _rename_hint(table, zone)
        )
    expected = f"'{zone}'" if zone else "one of " + ", ".join(ZONE_ORDER)
    raise ZoneNamespaceError(
        f"{where}: table {table!r} is in namespace '{ns}', but pipeline tables must live in "
        f"{expected}. The namespace is the zone. " + _rename_hint(table, zone)
    )


def _step_targets(step: object) -> list[str]:
    if not isinstance(step, dict):
        return []
    target = step.get("target_table")
    if target is None:
        return []
    items = target if isinstance(target, list) else str(target).split(",")
    return [str(t).strip() for t in items if str(t).strip()]


def check_pipeline_section(pipeline: object, where: str = "domain/manifest.yaml") -> None:
    """Refuse pipeline zone keys that are not zones, and step targets outside
    their step's zone. Both shapes (flat and ``zones:``) are checked.

    Raises:
        ZoneNamespaceError: on the first offending key or target.
    """
    if not isinstance(pipeline, dict):
        return
    zones = pipeline.get("zones", pipeline)
    if not isinstance(zones, dict):
        return
    for zone, steps in zones.items():
        if zone not in ZONE_NAMESPACES:
            raise ZoneNamespaceError(
                f"{where}: pipeline zone '{zone}' is not a zone. Pipeline zones are "
                f"{', '.join(ZONE_ORDER)}; a step in any other key would never run."
            )
        for step in steps if isinstance(steps, list) else [steps]:
            for target in _step_targets(step):
                check_table_namespace(target, f"{where}: pipeline step in zone '{zone}'", zone)


def check_rule_tables(rule_id: str, tables: Iterable[tuple[str, str]], where: str) -> None:
    """Refuse a DQ rule that reads a table outside the zone namespaces.

    Governance namespaces, chaos-monkey shadow copies of a zone
    (``shadow_gold``) and DuckDB's own catalogs are allowed.
    """
    for ns, tbl in tables:
        ns = ns.lower()
        if (
            ns in ZONE_NAMESPACES
            or ns in GOVERNANCE_NAMESPACES
            or ns in _SYSTEM_SCHEMAS
            or ns.removeprefix(SHADOW_PREFIX) in ZONE_NAMESPACES
        ):
            continue
        check_table_namespace(f"{ns}.{tbl}", f"{where}: DQ rule {rule_id}")

