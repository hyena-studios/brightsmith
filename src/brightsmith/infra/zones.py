"""Which catalog namespaces belong to which pipeline zone.

A zone (bronze/silver/gold/mcp) is a pipeline stage; a namespace is where its
tables live in the Iceberg catalog. They used to be assumed identical, so a
project whose gold tables live in ``consumable.*`` had every rule silently
skipped by the zone DQ gate (2026-09-08 audit, Phase 1 item 13).

The mapping is read from ``domain/manifest.yaml``:

- every zone owns the namespace with its own name;
- the bronze zone owns each source's ``namespace:``;
- a pipeline step's ``target_table:`` (``ns.table``, comma-separated for
  multi-table steps) puts ``ns`` in that step's zone.

A namespace claimed by two zones is a manifest error, raised rather than
guessed. A namespace no zone claims is reported by the runner, never dropped.
"""

from __future__ import annotations

from pathlib import Path

ZONE_ORDER = ("bronze", "silver", "gold", "mcp")


class ZoneNamespaceConflictError(ValueError):
    """A namespace is declared under more than one zone in the manifest."""


def _target_namespaces(step: object) -> list[str]:
    if not isinstance(step, dict):
        return []
    target = step.get("target_table")
    if not isinstance(target, str):
        return []
    return [t.strip().split(".", 1)[0] for t in target.split(",") if "." in t]


def _pipeline_targets(pipeline: object) -> list[tuple[str, str, str]]:
    """(namespace, zone, where) for every step target in either manifest shape."""
    if not isinstance(pipeline, dict):
        return []
    zones = pipeline.get("zones", pipeline)
    if not isinstance(zones, dict):
        return []
    out = []
    for zone, steps in zones.items():
        for step in steps if isinstance(steps, list) else [steps]:
            for ns in _target_namespaces(step):
                out.append((ns, str(zone), f"pipeline step in zone '{zone}'"))
    return out


def namespace_zones(manifest_path: Path | None = None) -> dict[str, str]:
    """Map every known namespace to the zone that owns it.

    With no manifest (a fresh project) each zone owns only its own name.

    Raises:
        ZoneNamespaceConflictError: a namespace is claimed by two zones.
    """
    from brightsmith.domain_loader import load_manifest

    owners: dict[str, tuple[str, str]] = {z: (z, "zone name") for z in ZONE_ORDER}
    try:
        manifest = load_manifest(manifest_path)
    except FileNotFoundError:
        return {ns: zone for ns, (zone, _) in owners.items()}

    claims = [(s.namespace, "bronze", f"source '{s.name}'") for s in manifest.sources]
    claims += _pipeline_targets(manifest.pipeline)
    for ns, zone, where in claims:
        owners.setdefault(zone, (zone, "zone name"))
        prev = owners.get(ns)
        if prev is not None and prev[0] != zone:
            raise ZoneNamespaceConflictError(
                f"Namespace '{ns}' belongs to zone '{prev[0]}' ({prev[1]}) but {where} "
                f"puts it in zone '{zone}'. A namespace must belong to exactly one zone; "
                f"fix domain/manifest.yaml."
            )
        owners[ns] = (zone, where)
    return {ns: zone for ns, (zone, _) in owners.items()}


def zone_namespaces(zone: str, manifest_path: Path | None = None) -> frozenset[str]:
    """The namespaces whose tables belong to ``zone``."""
    return frozenset(ns for ns, z in namespace_zones(manifest_path).items() if z == zone)
