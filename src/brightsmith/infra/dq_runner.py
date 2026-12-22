"""DQ execution engine — runs governance rules against real Iceberg data.

Executes SQL rules against Iceberg tables via PyIceberg scan -> Arrow ->
DuckDB, evaluates thresholds, and stores runtime results in Iceberg.

Usage:
    python -m brightsmith.infra.dq_runner status [--spec NAME]
    python -m brightsmith.infra.dq_runner approve RULE_ID [RULE_ID ...]
    python -m brightsmith.infra.dq_runner run [--spec NAME] [--priority P0]
    python -m brightsmith.infra.dq_runner results [--spec NAME]
    python -m brightsmith.infra.dq_runner scorecard [--spec NAME]
    python -m brightsmith.infra.dq_runner acknowledge --spec NAME --run RUN_ID --reason "..."
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from brightsmith import config
from brightsmith.infra.governance.serializers import normalize_table_name
from brightsmith.infra.iceberg_setup import get_catalog

logger = logging.getLogger(__name__)

# Legacy module-level names. These stay assignable module attributes so existing
# tests (and domain packs) can patch them directly. Left at the _UNSET sentinel,
# they resolve from the live brightsmith.config at call time — so config.configure()
# takes effect even though this module was imported earlier (audit finding A3).
_UNSET = object()
DQ_RULES_DIR = _UNSET
DQ_RESULTS_DIR = _UNSET
WAREHOUSE_PATH = _UNSET
CATALOG_PATH = _UNSET


def _cfg(name):
    """Resolve a config path: a patched module-level value wins, else live config."""
    val = globals()[name]
    return getattr(config, name) if val is _UNSET else val


# ---------------------------------------------------------------------------
# Rule loading
# ---------------------------------------------------------------------------


def load_rules(spec: str | None = None) -> list[dict]:
    """Load DQ rules from JSON files in governance/dq-rules/.

    Args:
        spec: If provided, only load rules for this spec.

    Returns:
        List of rule dicts, each augmented with 'spec' and 'tables' from the file.
    """
    rules = []
    for path in sorted(_cfg("DQ_RULES_DIR").glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            raise DQRuleFileError(f"{path}: not valid JSON ({exc}). Fix the file; no rule in it can run.") from exc
        file_spec = data.get("spec", path.stem)
        if spec and file_spec != spec:
            continue
        tables = data.get("tables", [data.get("table", "")])
        for rule in data.get("rules", []):
            rule.setdefault("spec", file_spec)
            rule.setdefault("tables", tables)
            # BREAKING (audit finding M3/W5, CHANGELOG 0.5.0): a rule
            # that omits `status` used to default to "active" and bypass the
            # PROPOSED -> APPROVED -> ACTIVE lifecycle entirely. It now
            # defaults to "proposed" like any freshly-authored rule — see
            # _gate_rule_lifecycle for what that means for execution.
            rule.setdefault("status", "proposed")
            rules.append(rule)
    return rules


def _gate_rule_lifecycle(rules: list[dict]) -> tuple[list[dict], list[dict]]:
    """Partition rules into (executable, skipped) per the DQ rule lifecycle
    (PROPOSED -> APPROVED -> ACTIVE, audit finding M3/W5).

    APPROVED and ACTIVE rules always execute. PROPOSED rules — including
    status-less rules, which now default to "proposed" (see ``load_rules``)
    instead of silently defaulting to "active" — execute only when
    ``brightsmith.config.REQUIRE_HUMAN_APPROVAL`` is False, in which case
    they auto-advance to approved for the purposes of THIS run (matching
    CLAUDE.md's documented toggle semantics: "DQ rule approval respects
    REQUIRE_HUMAN_APPROVAL — when False, proposed rules auto-advance to
    approved"). The auto-advance is execution-time only; it does not rewrite
    the rules file. A durable status change still goes through
    ``approve_rules``/the ``approve`` CLI, so ``dq_runner status`` continues
    to show the rule's real on-disk lifecycle state.

    When REQUIRE_HUMAN_APPROVAL is True, PROPOSED (and status-less) rules do
    NOT execute — they land in the second, skipped list instead.

    Returns:
        (executable_rules, skipped_rules)
    """
    executable: list[dict] = []
    skipped: list[dict] = []
    for rule in rules:
        status = str(rule.get("status", "proposed")).lower()
        auto_advance = status == "proposed" and not config.REQUIRE_HUMAN_APPROVAL
        if status in ("approved", "active") or auto_advance:
            executable.append(rule)
        else:
            skipped.append(rule)
    return executable, skipped


def _warn_skipped_proposed_rules(skipped: list[dict]) -> None:
    """Log ONE loud warning naming every rule the lifecycle gate skipped,
    plus the exact command to approve them — never a silent no-op."""
    rule_ids = [r.get("rule_id", "?") for r in skipped]
    logger.warning(
        "DQ rule lifecycle: %d rule(s) NOT executed — PROPOSED and "
        "REQUIRE_HUMAN_APPROVAL is True (M3/W5). Skipped: %s. Approve with: "
        "python -m brightsmith.infra.dq_runner approve %s",
        len(rule_ids), ", ".join(rule_ids), " ".join(rule_ids),
    )


def _save_rules_file(path: Path, data: dict) -> None:
    """Write a DQ rules JSON file with consistent formatting."""
    path.write_text(json.dumps(data, indent=2) + "\n")


def _load_rules_file(path: Path) -> dict:
    """Load a single DQ rules JSON file."""
    return json.loads(path.read_text())


# ---------------------------------------------------------------------------
# Threshold evaluation
# ---------------------------------------------------------------------------

# Supported threshold expressions:
#   "result = 0"         → scalar result equals 0
#   "result_count = 0"   → row count of result equals 0
#   "result >= 25.0"     → scalar result >= 25.0

_THRESHOLD_RE = re.compile(
    r"^(result|result_count)\s*(=|==|!=|>=|<=|>|<)\s*(-?\d+(?:\.\d+)?)$"
)


def evaluate_threshold(raw_result: Any, threshold_expr: str) -> tuple[bool, str]:
    """Evaluate a threshold expression against a query result.

    Args:
        raw_result: For 'result' thresholds, a scalar value.
                    For 'result_count' thresholds, the row count.
        threshold_expr: Expression like "result = 0" or "result >= 25.0".

    Returns:
        (passed, detail_string)
    """
    # Strip non-numeric suffixes like "100% — zero violations"
    clean = threshold_expr.strip()
    # Try to extract the comparison part
    for candidate in [clean, clean.split("—")[0].strip(), clean.split("–")[0].strip()]:
        match = _THRESHOLD_RE.match(candidate.strip())
        if match:
            break
    else:
        return False, f"unparseable threshold: {threshold_expr}"

    target_type, operator, value_str = match.groups()
    threshold_value = float(value_str)

    if target_type == "result_count":
        actual = int(raw_result) if raw_result is not None else 0
    elif raw_result is None:
        # NULL is not 0: an aggregate over no rows is NULL, so treating it as 0 let a rule over a
        # missing file or an empty table pass. A value threshold with no value fails.
        return False, f"result is NULL, threshold={target_type} {operator} {threshold_value}"
    else:
        actual = float(raw_result)

    ops = {
        "=": lambda a, b: a == b,
        "==": lambda a, b: a == b,
        "!=": lambda a, b: a != b,
        ">=": lambda a, b: a >= b,
        "<=": lambda a, b: a <= b,
        ">": lambda a, b: a > b,
        "<": lambda a, b: a < b,
    }
    passed = ops[operator](actual, threshold_value)
    detail = f"actual={actual}, threshold={target_type} {operator} {threshold_value}"
    return passed, detail


# ---------------------------------------------------------------------------
# SQL execution
# ---------------------------------------------------------------------------

# Matches namespace.table references in SQL (e.g., bronze.financial_facts,
# gold.revenue_2024). A match only counts as a table reference when its
# namespace is one the caller supplies (the catalog's namespaces plus those the
# rule declares), which keeps alias.column references like r.cik out. Table
# names may contain digits (audit finding M4/T6a).
class DQRuleFileError(ValueError):
    """A DQ rule file that cannot be read, so none of its rules can run."""


_TABLE_REF_RE = re.compile(r"\b([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\b", re.IGNORECASE)

# A single-quoted SQL string literal, where a doubled '' escapes an inner quote.
# Used to isolate literal text so table-ref detection/rewriting never touches a
# namespace.table pattern that is really part of a string value (e.g. the literal
# 'bronze.holdings.market_value' in a `value_source = '...'` comparison).
_STRING_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")


def _split_sql_literals(sql: str) -> list[tuple[str, bool]]:
    """Split SQL into (segment, is_string_literal) parts.

    Callers process only the non-literal (code) segments, so a namespace.table
    token appearing inside a single-quoted string literal is left untouched.
    """
    parts: list[tuple[str, bool]] = []
    last = 0
    for m in _STRING_LITERAL_RE.finditer(sql):
        if m.start() > last:
            parts.append((sql[last:m.start()], False))
        parts.append((m.group(), True))
        last = m.end()
    if last < len(sql):
        parts.append((sql[last:], False))
    return parts


def _walk_base_tables(node: Any, out: list[tuple[str, str]]) -> None:
    if isinstance(node, dict):
        if node.get("type") == "BASE_TABLE" and node.get("schema_name"):
            ref = (str(node["schema_name"]).lower(), str(node.get("table_name", "")))
            if ref not in out:
                out.append(ref)
        for value in node.values():
            _walk_base_tables(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk_base_tables(value, out)


# One in-memory connection serves every parse: opening a connection per call
# cost ~10 ms, and a run parses each rule several times. DuckDB connections are
# not safe for concurrent use, hence the lock; results are cached by SQL text.
_PARSER_LOCK = threading.Lock()
_PARSER_CON: duckdb.DuckDBPyConnection | None = None


@functools.lru_cache(maxsize=8192)
def _parsed_table_refs_cached(sql: str) -> tuple[tuple[str, str], ...] | None:
    global _PARSER_CON
    with _PARSER_LOCK:
        if _PARSER_CON is None:
            _PARSER_CON = duckdb.connect()
        row = _PARSER_CON.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    tree = json.loads(row[0]) if row else {}
    if not isinstance(tree, dict) or tree.get("error"):
        return None
    out: list[tuple[str, str]] = []
    _walk_base_tables(tree, out)
    return tuple(out)


def _parsed_table_refs(sql: str) -> list[tuple[str, str]] | None:
    """Every schema-qualified table the SQL reads, from DuckDB's own parser.

    Returns None when the parser cannot serialize the SQL (a syntax error, or
    valid SQL the serializer does not support, such as PIVOT). The parser only
    reports tables in table position, so a subquery or CTE named like a
    namespace (``) silver`` then ``silver.cnt``) is never mistaken for a table,
    and string literals are never read. Namespaces are lower-cased, as DuckDB
    resolves them.
    """
    refs = _parsed_table_refs_cached(sql)
    return None if refs is None else list(refs)


def _could_hold_tables(ns: str) -> bool:
    from brightsmith.infra.zones import GOVERNANCE_NAMESPACES, SHADOW_PREFIX, ZONE_NAMESPACES

    return (
        ns in ZONE_NAMESPACES
        or ns in GOVERNANCE_NAMESPACES
        or ns.removeprefix(SHADOW_PREFIX) in ZONE_NAMESPACES
    )


def _regex_table_refs(sql: str) -> list[tuple[str, str]]:
    """Fallback for SQL the parser cannot serialize.

    The regex cannot tell ``alias.column`` from ``namespace.table``, so it
    reports only namespaces that can hold pipeline tables: enough to put the
    rule in its zone's gate, where it runs (and errors, if the SQL is broken).
    A non-zone table in such SQL is not refused here; the rule then reads no
    zone table and is listed as unassigned.
    """
    refs: list[tuple[str, str]] = []
    for segment, is_literal in _split_sql_literals(sql):
        if is_literal:
            continue
        for ns, tbl in _TABLE_REF_RE.findall(segment):
            ref = (ns.lower(), tbl)
            if _could_hold_tables(ref[0]) and ref not in refs:
                refs.append(ref)
    return refs


def sql_table_refs(sql: str) -> list[tuple[str, str]]:
    """(namespace, table) pairs the SQL reads, in first-seen order."""
    parsed = _parsed_table_refs(sql)
    return parsed if parsed is not None else _regex_table_refs(sql)


def _extract_table_refs(sql: str, namespaces: Collection[str]) -> list[tuple[str, str]]:
    """The tables the SQL reads whose namespace is in ``namespaces``."""
    return [ref for ref in sql_table_refs(sql) if ref[0] in namespaces]


def _declared_tables(rules: Iterable[dict]) -> set[tuple[str, str]]:
    """(namespace, table) pairs named in the rules' own ``tables`` declarations."""
    out = set()
    for rule in rules:
        for t in rule.get("tables", []):
            if isinstance(t, str) and "." in t:
                ns, tbl = t.split(".", 1)
                out.add((ns, tbl))
    return out


def _declared_namespaces(rules: Iterable[dict]) -> set[str]:
    """Namespaces named in the rules' own ``tables`` declarations."""
    return {ns for ns, _ in _declared_tables(rules)}


def _known_tables(catalog, rules: Iterable[dict]) -> set[tuple[str, str]]:
    """Every table a rule's SQL may reference: the catalog's (shadow tables
    under their real namespace), plus any a rule declares, so a declared table
    missing from the catalog errors with the load failure.

    Matching on whole tables rather than namespaces keeps a subquery alias
    that shares a namespace's name (``) silver`` then ``silver.cnt``) from
    being read as a table (2026-09-08 audit, item 13 verification).
    """
    tables = _declared_tables(rules)
    for ns_ident in catalog.list_namespaces():
        ns = ".".join(ns_ident)
        for ident in catalog.list_tables(ns):
            tables.add((ns.removeprefix("shadow_"), ident[-1]))
    return tables


def _rule_table_refs(sql: str, tables: set[tuple[str, str]]) -> list[tuple[str, str]]:
    return [ref for ref in _extract_table_refs(sql, {ns for ns, _ in tables}) if ref in tables]


def _rewrite_sql(sql: str, table_refs: list[tuple[str, str]]) -> str:
    """Rewrite SQL to replace namespace.table with namespace_table view names.

    The rewrite is confined to non-literal segments (string literals are copied
    verbatim, so a value like 'bronze.holdings.market_value' is preserved) and is
    word-boundary-anchored via ``_TABLE_REF_RE`` (so ``silver.foo`` never corrupts
    a longer ``silver.foo_bar`` reference).
    """
    wanted = {(ns, tbl) for ns, tbl in table_refs}

    def _sub(m: re.Match) -> str:
        # Namespaces resolve case-insensitively (``BRONZE.x`` is bronze.x), and
        # views are registered under the lower-cased name.
        ns, tbl = m.group(1).lower(), m.group(2)
        return f"{ns}_{tbl}" if (ns, tbl) in wanted else m.group(0)

    out = []
    for segment, is_literal in _split_sql_literals(sql):
        out.append(segment if is_literal else _TABLE_REF_RE.sub(_sub, segment))
    return "".join(out)


_FILE_READ_RE = re.compile(
    r"\b(read_text|read_blob|read_json|read_json_auto|read_json_objects|read_csv|read_csv_auto|read_parquet)"
    r"\s*\(\s*'((?:[^']|'')+)'\s*[,)]", re.IGNORECASE)


def missing_rule_files(sql: str, root: Path | None = None) -> list[str]:
    """The files a rule reads by literal path that do not exist.

    DuckDB's read_text and read_json return no rows for a missing path instead of
    raising, so a rule that counts mismatches in a file it cannot find returns 0
    and passes. A glob (``*``, ``?``, ``[``) may legitimately match nothing and is
    not checked. Relative paths resolve against *root*, default the working
    directory, as DuckDB resolves them.
    """
    base = root or Path.cwd()
    out = []
    for _, literal in _FILE_READ_RE.findall(sql):
        path = literal.replace("''", "'")
        if any(c in path for c in "*?[") or "://" in path:
            continue
        if not (Path(path) if Path(path).is_absolute() else base / path).exists():
            out.append(path)
    return sorted(set(out))


def execute_sql_rule(rule: dict, con: duckdb.DuckDBPyConnection) -> dict:
    """Execute a single SQL-based DQ rule.

    Args:
        rule: Rule dict with 'sql' and 'threshold' keys.
        con: DuckDB connection with Iceberg tables registered as views.

    Returns:
        Result dict with rule_id, passed, raw_value, violations, etc.
    """
    rule_id = rule["rule_id"]
    sql = rule["sql"]
    threshold = rule["threshold"]
    start = time.monotonic()

    missing = missing_rule_files(sql)
    if missing:
        return _errored_result(rule, f"file not found: {', '.join(missing)} (a rule over a missing file fails)",
                               int((time.monotonic() - start) * 1000))
    try:
        result = con.execute(sql).fetchall()

        # Determine raw_value based on threshold type
        if "result_count" in threshold:
            raw_value = len(result)
            passed, detail = evaluate_threshold(raw_value, threshold)
        elif not result:
            # A value threshold needs a value. No row is not 0: it is how a rule over a missing file
            # (DuckDB's read_text returns no rows) or an empty table would otherwise pass.
            raw_value = None
            passed, detail = False, "no result row: the rule's query returned nothing to compare"
        else:
            raw_value = result[0][0]
            passed, detail = evaluate_threshold(raw_value, threshold)
        elapsed = int((time.monotonic() - start) * 1000)

        return {
            "rule_id": rule_id,
            "spec": rule.get("spec"),
            "category": rule.get("category"),
            "priority": rule.get("priority", "P3"),
            "passed": passed,
            "raw_value": raw_value,
            "threshold": threshold,
            "detail": detail,
            "violations": 0 if passed else (raw_value if isinstance(raw_value, int) else None),
            "execution_time_ms": elapsed,
            "error": None,
            "executed_at": datetime.now(UTC).isoformat(),
        }
    except Exception as e:
        return _errored_result(rule, str(e), int((time.monotonic() - start) * 1000))


def _errored_result(rule: dict, error: str, elapsed_ms: int = 0) -> dict:
    """An errored rule is a FAILED rule (decision D3), with the cause recorded."""
    return {
        "rule_id": rule["rule_id"],
        "spec": rule.get("spec"),
        "category": rule.get("category"),
        "priority": rule.get("priority", "P3"),
        "passed": False,
        "raw_value": None,
        "threshold": rule["threshold"],
        "detail": None,
        "violations": None,
        "execution_time_ms": elapsed_ms,
        "error": error,
        "executed_at": datetime.now(UTC).isoformat(),
    }


def _register_iceberg_views(
    con: duckdb.DuckDBPyConnection,
    table_refs: list[tuple[str, str]],
    catalog,
    shadow: bool = False,
    snapshots: dict[tuple[str, str], int | None] | None = None,
) -> list[str]:
    """Register Iceberg tables as DuckDB views using iceberg_scan().

    When *snapshots* is given, each table's snapshot id (the data its view
    reads) is recorded in it, so a real run can stamp its DQ status only on a
    table that has not changed since.

    Uses DuckDB's native iceberg_scan() with the table's metadata_location
    so DuckDB reads directly from Iceberg data files. This enables predicate
    pushdown and column pruning — no full-table materialization into memory.

    When shadow=True, tables are loaded from the shadow_ namespace instead
    of the real namespace (for chaos monkey DQ testing).

    Returns list of view names created.
    """
    views = []
    for ns, tbl in table_refs:
        view_name = f"{ns}_{tbl}"
        catalog_ns = f"shadow_{ns}" if shadow else ns
        try:
            iceberg_table = catalog.load_table(f"{catalog_ns}.{tbl}")
            metadata_path = iceberg_table.metadata_location
            if snapshots is not None:
                current = iceberg_table.current_snapshot()
                snapshots[(ns, tbl)] = current.snapshot_id if current else None
            con.execute(
                f"CREATE VIEW {view_name} AS "
                f"SELECT * FROM iceberg_scan('{metadata_path}')"
            )
            views.append(view_name)
        except Exception as e:
            raise RuntimeError(f"Failed to load Iceberg table {ns}.{tbl}: {e}") from e
    return views


# ---------------------------------------------------------------------------
# Post-write validation
# ---------------------------------------------------------------------------


class DQValidationError(Exception):
    """Raised when P0 DQ rules fail after a data write."""

    def __init__(self, failures: list[dict], run_result: dict):
        self.failures = failures
        self.run_result = run_result
        rule_ids = ", ".join(f["rule_id"] for f in failures)
        super().__init__(f"P0 DQ gate FAILED: {rule_ids}")


def validate_after_write(
    spec: str,
    catalog=None,
) -> dict:
    """Run DQ rules for a spec after data is written. Raises on P0 failure.

    Call this after any promote/ingest operation to enforce DQ gates
    automatically. This is the lakehouse equivalent of database constraints.

    Args:
        spec: The spec whose rules to execute.
        catalog: PyIceberg catalog. If None, loads from default paths.

    Returns:
        Run result dict.

    Raises:
        DQValidationError: If any P0 rule fails.
    """
    result = run_rules(spec=spec, catalog=catalog)

    if not result["p0_passed"]:
        p0_failures = []
        rules = load_rules(spec=spec)
        rule_priorities = {r["rule_id"]: r.get("priority", "P3") for r in rules}
        for r in result["results"]:
            if not r["passed"] and rule_priorities.get(r["rule_id"]) == "P0":
                # Both real failures AND errors block: a P0 rule that cannot execute
                # (e.g. missing table, broken SQL) is not a pass.  The operator must
                # either fix the root cause or use the `acknowledge` CLI to explicitly
                # clear the error with documented justification.
                p0_failures.append(r)
        if p0_failures:
            raise DQValidationError(p0_failures, result)

    return result


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------


def run_rules(
    spec: str | None = None,
    priority: str | None = None,
    catalog=None,
    shadow: bool = False,
    rule_filter: Callable[[dict], bool] | None = None,
) -> dict:
    """Execute DQ rules against real Iceberg data.

    Args:
        spec: Filter to rules for this spec only.
        priority: Filter to this priority level only (e.g., "P0").
        catalog: PyIceberg catalog. If None, loads from default paths.
        shadow: If True, resolve tables from shadow_ namespace (chaos monkey).
        rule_filter: Optional predicate applied after status/priority
            filtering. Only rules for which it returns True are executed
            (and therefore only they appear in the returned results and get
            written to governance). Used by ``run.py``'s ``_run_dq_for_zone``
            (audit finding M2/W4) so a single ``run_rules()`` invocation can
            be scoped to one zone's rules instead of the caller discarding
            non-matching results from a run of EVERY rule — a 4-zone
            pipeline no longer executes every rule 4x.

    Returns:
        Run result dict with run_id, summary stats, and per-rule results.

    Raises:
        ShadowRunRefused: for a shadow run, when another shadow run holds the
            project's slot or free memory is below the floor
            (``brightsmith.infra.chaos_monkey.guard``).
    """
    if shadow:
        from brightsmith.infra.chaos_monkey.guard import shadow_run_slot

        with shadow_run_slot("dq_runner run --shadow"):
            return _run_rules(spec, priority, catalog, shadow, rule_filter)
    return _run_rules(spec, priority, catalog, shadow, rule_filter)


def _run_rules(
    spec: str | None,
    priority: str | None,
    catalog,
    shadow: bool,
    rule_filter: Callable[[dict], bool] | None,
) -> dict:
    if catalog is None:
        catalog = get_catalog(_cfg("WAREHOUSE_PATH"), _cfg("CATALOG_PATH"))

    rules = load_rules(spec=spec)

    # Filter by priority if specified
    if priority:
        rules = [r for r in rules if r.get("priority", "").upper() == priority.upper()]

    # Filter to SQL-based rules only (skip implementation-only rules)
    sql_rules = [r for r in rules if "sql" in r]

    # Optional caller-supplied predicate (e.g. "only rules touching this
    # zone") — applied before the lifecycle gate so a per-zone call only
    # executes, auto-advances, and warns about rules actually in its scope.
    if rule_filter is not None:
        sql_rules = [r for r in sql_rules if rule_filter(r)]

    # DQ rule lifecycle gate (PROPOSED -> APPROVED -> ACTIVE, audit finding
    # M3/W5): only APPROVED/ACTIVE rules execute unconditionally; PROPOSED
    # rules (including status-less rules — see load_rules) execute only when
    # REQUIRE_HUMAN_APPROVAL is False. Anything skipped is reported loudly —
    # never a silent no-op.
    sql_rules, skipped_rules = _gate_rule_lifecycle(sql_rules)
    if skipped_rules:
        _warn_skipped_proposed_rules(skipped_rules)

    # Collect all table references across all rules
    known = _known_tables(catalog, sql_rules) if sql_rules else set()
    all_table_refs = []
    for rule in sql_rules:
        refs = _rule_table_refs(rule["sql"], known)
        for ref in refs:
            if ref not in all_table_refs:
                all_table_refs.append(ref)

    # Create DuckDB connection with iceberg extension for iceberg_scan().
    # A table that can't be loaded fails every rule that references it, with the
    # load error as the rule's error — not a generic "view does not exist" from
    # DuckDB that hides why (2026-09-08 audit Phase 0 item 8).
    con = duckdb.connect()
    try:
        con.install_extension("iceberg")
        con.load_extension("iceberg")
        unloadable: dict[tuple[str, str], str] = {}
        read_snapshots: dict[tuple[str, str], int | None] = {}
        for ref in all_table_refs:
            try:
                _register_iceberg_views(con, [ref], catalog, shadow=shadow, snapshots=read_snapshots)
            except RuntimeError as e:
                unloadable[ref] = str(e)

        # Execute each rule
        results = []
        results_by_table: dict[tuple[str, str], list[dict]] = {}
        for rule in sql_rules:
            table_refs = _rule_table_refs(rule["sql"], known)
            missing = [unloadable[ref] for ref in table_refs if ref in unloadable]
            if missing:
                results.append(_errored_result(rule, "; ".join(missing)))
                continue
            # Rewrite SQL to use view names
            rewritten_sql = _rewrite_sql(rule["sql"], table_refs)
            rule_copy = {**rule, "sql": rewritten_sql}
            result = execute_sql_rule(rule_copy, con)
            results.append(result)
            for ref in table_refs:
                results_by_table.setdefault(ref, []).append(result)
    finally:
        con.close()

    # Build run summary
    run_id = str(uuid.uuid4())[:8]
    p0_results = [r for r in results if r["priority"] == "P0"]

    run_result = {
        "run_id": run_id,
        "spec": spec,
        "mode": "shadow" if shadow else "real",
        "executed_at": datetime.now(UTC).isoformat(),
        "rules_total": len(results),
        "rules_passed": sum(1 for r in results if r["passed"]),
        "rules_failed": sum(1 for r in results if not r["passed"]),
        "rules_errored": sum(1 for r in results if r["error"]),
        "p0_passed": all(r["passed"] for r in p0_results) if p0_results else True,
        "results": results,
    }

    _write_governance_results(run_result, sql_rules)

    # A real run is what activates a rule; a shadow (chaos) run reads corrupted
    # copies and proves nothing about the rule on real data.
    if not shadow:
        run_result["activated"] = _activate_executed_rules(results, run_id)
        run_result["stamped"] = _stamp_dq_status(catalog, run_result, results_by_table, read_snapshots)

    return run_result


def _stamp_dq_status(
    catalog,
    run_result: dict,
    results_by_table: dict[tuple[str, str], list[dict]],
    read_snapshots: dict[tuple[str, str], int | None],
) -> list[str]:
    """Stamp each checked table with this real run's DQ status (spec
    governance-stamped-tables, decision 2). Governance tables are not stamped,
    and a table that changed while the run read it is skipped. Returns the
    tables stamped."""
    from brightsmith.infra.governance_stamp import dq_properties, stamp_dq
    from brightsmith.infra.zones import GOVERNANCE_NAMESPACES

    stamped: list[str] = []
    for (ns, tbl), table_results in sorted(results_by_table.items()):
        if ns in GOVERNANCE_NAMESPACES or (ns, tbl) not in read_snapshots:
            continue
        checked = read_snapshots[(ns, tbl)]
        wanted = dq_properties(
            run_result["run_id"], run_result["executed_at"], run_result.get("spec"), checked, table_results
        )
        if stamp_dq(catalog.load_table(f"{ns}.{tbl}"), wanted, checked):
            stamped.append(f"{ns}.{tbl}")
    return stamped


def _activate_executed_rules(results: list[dict], run_id: str) -> list[str]:
    """Move APPROVED rules that executed against real data to ACTIVE.

    The lifecycle is PROPOSED -> APPROVED -> ACTIVE, with ACTIVE set on the
    first successful execution. Nothing set it, so rules stayed APPROVED
    forever. "Successful" means the rule ran (no error), not that it passed:
    a rule that finds a real data problem is working. Proposed rules that ran
    only because REQUIRE_HUMAN_APPROVAL is off stay PROPOSED on disk; skipping
    approval in one run never records one.
    """
    executed = {r["rule_id"] for r in results if not r.get("error")}
    if not executed:
        return []
    activated: list[str] = []
    now = datetime.now(UTC).isoformat()
    for path in sorted(_cfg("DQ_RULES_DIR").glob("*.json")):
        data = _load_rules_file(path)
        changed = False
        for rule in data.get("rules", []):
            if rule.get("rule_id") in executed and str(rule.get("status", "")).lower() == "approved":
                rule["status"] = "active"
                rule["activated_at"] = now
                rule["activated_by_run"] = run_id
                activated.append(rule["rule_id"])
                changed = True
        if changed:
            _save_rules_file(path, data)
    return activated


def _write_governance_results(run_result: dict, rules: list[dict]) -> None:
    """Write DQ run and rule results to Iceberg governance tables."""
    from brightsmith.infra.governance.sync import _last_known_status, _last_known_value
    from brightsmith.infra.governance_db import write_dq_rule_results, write_dq_run, write_spec_registry

    spec = run_result.get("spec") or "all"
    run_id = run_result["run_id"]
    executed_at_str = run_result.get("executed_at", "")
    executed_at = datetime.fromisoformat(executed_at_str) if executed_at_str else datetime.now(UTC)

    tables = set()
    for rule in rules:
        tables.update(normalize_table_name(table) for table in rule.get("tables", []))
    table_name = ", ".join(sorted(tables)) if tables else spec

    total = run_result.get("rules_total", 0)
    passed = run_result.get("rules_passed", 0)
    failed = run_result.get("rules_failed", 0)
    errored = run_result.get("rules_errored", 0)
    score = (passed / total * 100) if total > 0 else 0.0

    mode = run_result.get("mode", "real")
    p0_results = [r for r in run_result.get("results", []) if r.get("priority") == "P0"]
    p1_results = [r for r in run_result.get("results", []) if r.get("priority") == "P1"]

    enriched_results = []
    for result in run_result.get("results", []):
        enriched = {**result}
        rule_def = next((rule for rule in rules if rule["rule_id"] == result["rule_id"]), {})
        enriched.setdefault("description", rule_def.get("description", ""))
        enriched_results.append(enriched)

    write_dq_run(
        run_id=run_id,
        spec_name=spec,
        table_name=table_name,
        executed_at=executed_at,
        rules_total=total,
        rules_passed=passed,
        rules_failed=failed,
        rules_errored=errored,
        score_pct=score,
        p0_passed=run_result.get("p0_passed", True),
        p0_total=len(p0_results),
        p0_failed=sum(1 for r in p0_results if not r.get("passed")),
        p1_total=len(p1_results),
        p1_failed=sum(1 for r in p1_results if not r.get("passed")),
        duration_ms=sum(r.get("execution_time_ms", 0) for r in run_result.get("results", [])),
        mode=mode,
    )
    write_dq_rule_results(run_id, spec, enriched_results, mode=mode)

    # A shadow (chaos) run measures the rules against corrupted copies; it says
    # nothing about the real tables, so it must never move the spec's score.
    if spec != "all" and mode == "real":
        # The registry's own latest status (e.g. a staff-engineer-authored
        # COMPLETE) is the only place a terminal status can come from — carry
        # it forward instead of hardcoding IN_PROGRESS, or every DQ run would
        # clobber it back. dq_runner never has a zone signal of its own at
        # all (rule files carry no zone), so zone always carries forward.
        # output_tables comes from the rules' own "tables" metadata when
        # present and non-empty; otherwise carry forward too rather than
        # wiping a known table list to [].
        status = _last_known_status(spec) or "IN_PROGRESS"
        zone = _last_known_value(spec, "zone") or ""
        output_tables = sorted(tables) or _last_known_value(spec, "output_tables") or []
        write_spec_registry(
            spec_name=spec,
            zone=zone,
            status=status,
            output_tables=output_tables,
            updated_by="@dq-engineer",
            dq_score_pct=score,
            dq_rules_total=total,
            dq_rules_passing=passed,
            dq_rules_failing=failed,
            dq_p0_passed=run_result.get("p0_passed", True),
        )


# ---------------------------------------------------------------------------
# Rule approval
# ---------------------------------------------------------------------------


def approve_rules(rule_ids: list[str]) -> list[dict]:
    """Approve one or more proposed rules.

    Returns list of dicts with rule_id and new status.
    """
    results = []
    for rule_id in rule_ids:
        found = False
        for path in _cfg("DQ_RULES_DIR").glob("*.json"):
            data = _load_rules_file(path)
            for rule in data.get("rules", []):
                if rule["rule_id"] == rule_id:
                    found = True
                    old_status = rule.get("status", "unknown")
                    if old_status == "proposed":
                        rule["status"] = "approved"
                        rule["approved_by"] = "human"
                        rule["approved_at"] = datetime.now(UTC).isoformat()
                        _save_rules_file(path, data)
                        results.append({"rule_id": rule_id, "status": "approved", "previous": old_status})
                    else:
                        results.append({"rule_id": rule_id, "status": old_status, "message": f"not proposed (was {old_status})"})
                    break
            if found:
                break
        if not found:
            results.append({"rule_id": rule_id, "status": "not_found", "message": "rule not found"})
    return results


# ---------------------------------------------------------------------------
# Results lookup
# ---------------------------------------------------------------------------


def get_latest_results(spec: str | None = None) -> dict | None:
    """Get the most recent DQ results for a spec from Iceberg.

    ``spec`` must be a non-empty string.  Pass ``None`` (or omit it) only when
    you mean "no specific spec" — for an all-specs aggregate use
    :func:`get_all_latest_results` instead.
    """
    if not spec:
        return None

    from brightsmith.infra.governance_db import get_dq_rule_results, get_latest_dq_run

    latest = get_latest_dq_run(spec)
    if not latest:
        return None
    return {
        "run_id": latest["run_id"],
        "spec": spec,
        "executed_at": str(latest["executed_at"]),
        "rules_total": latest["rules_total"],
        "rules_passed": latest["rules_passed"],
        "rules_failed": latest["rules_failed"],
        "rules_errored": latest["rules_errored"],
        "p0_passed": latest["p0_passed"],
        "results": get_dq_rule_results(latest["run_id"]),
    }


def get_all_latest_results() -> list[dict]:
    """Get the most recent DQ results for every known spec.

    Iterates specs discovered from DQ rules files and returns one result dict
    per spec that has at least one recorded run.  Specs with no runs are
    silently skipped.  Results are returned in alphabetical spec order.
    """
    out = []
    for spec in _get_all_specs():
        r = get_latest_results(spec)
        if r is not None:
            out.append(r)
    return out


# ---------------------------------------------------------------------------
# Acknowledgment
# ---------------------------------------------------------------------------


def acknowledge_failures(spec: str, run_id: str, reason: str) -> dict:
    """Acknowledge failures in a specific run with a reason.

    Writes to Iceberg governance tables.
    """
    ack = {
        "spec": spec,
        "run_id": run_id,
        "acknowledged_by": "human",
        "acknowledged_at": datetime.now(UTC).isoformat(),
        "reason": reason,
    }

    from brightsmith.infra.governance_db import write_dq_acknowledgment

    write_dq_acknowledgment(
        run_id=run_id,
        rule_id="*",
        spec_name=spec,
        acknowledged_by="human",
        reason=reason,
    )
    return ack


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_status(spec: str | None = None) -> None:
    """Print rule statuses."""
    rules = load_rules(spec=spec)
    if not rules:
        print("No rules found.")
        return

    counts = {"proposed": 0, "approved": 0, "active": 0}
    print(f"{'Rule ID':<15} {'Status':<10} {'Priority':<5} {'Spec':<35} {'Description'}")
    print("-" * 110)
    for rule in rules:
        status = rule.get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
        print(f"{rule['rule_id']:<15} {status:<10} {rule.get('priority', '?'):<5} {rule.get('spec', '?'):<35} {rule.get('description', '')[:45]}")

    print(f"\nSummary: {len(rules)} rules — "
          f"{counts.get('active', 0)} active, "
          f"{counts.get('approved', 0)} approved, "
          f"{counts.get('proposed', 0)} proposed")


def _print_results(spec: str | None = None) -> None:
    """Print latest run results.

    When *spec* is given, prints results for that single spec only.
    When *spec* is ``None``, prints results for every spec that has a recorded
    run (via :func:`get_all_latest_results`).
    """
    if spec:
        single = get_latest_results(spec)
        all_results = [single] if single is not None else []
    else:
        all_results = get_all_latest_results()

    if not all_results:
        print("No results found.")
        return

    for results in all_results:
        spec_label = results.get("spec") or "unknown"
        print(f"=== Spec: {spec_label} ===")
        print(f"Run: {results['run_id']} at {results['executed_at']}")
        print(f"Total: {results['rules_total']} | Passed: {results['rules_passed']} | Failed: {results['rules_failed']}")
        print(f"P0 gate: {'PASS' if results['p0_passed'] else 'FAIL'}")
        print()
        print(f"{'Rule ID':<15} {'Result':<8} {'Value':<10} {'Time (ms)':<10} {'Detail'}")
        print("-" * 80)
        for r in results.get("results", []):
            status = "PASS" if r["passed"] else ("ERROR" if r.get("error") else "FAIL")
            value = str(r.get("raw_value", ""))[:10]
            detail = r.get("error") or r.get("detail", "")
            print(f"{r['rule_id']:<15} {status:<8} {value:<10} {r.get('execution_time_ms', 0):<10} {detail[:40]}")
        print()


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Brightsmith DQ Runner")
    subparsers = parser.add_subparsers(dest="command")

    # status
    status_parser = subparsers.add_parser("status", help="Show rule statuses")
    status_parser.add_argument("--spec", help="Filter by spec name")

    # approve
    approve_parser = subparsers.add_parser("approve", help="Approve proposed rules")
    approve_parser.add_argument("rule_ids", nargs="+", help="Rule IDs to approve")

    # run
    run_parser = subparsers.add_parser("run", help="Execute rules against real data")
    run_parser.add_argument("--spec", help="Filter by spec name")
    run_parser.add_argument("--priority", help="Filter by priority (e.g., P0)")
    run_parser.add_argument("--shadow", action="store_true", help="Run against shadow namespace (chaos monkey)")

    # results
    results_parser = subparsers.add_parser("results", help="Show latest results")
    results_parser.add_argument("--spec", help="Filter by spec name")

    # scorecard
    scorecard_parser = subparsers.add_parser("scorecard", help="Generate scorecard")
    scorecard_parser.add_argument("--spec", help="Filter by spec name")

    # acknowledge
    ack_parser = subparsers.add_parser("acknowledge", help="Acknowledge failures")
    ack_parser.add_argument("--spec", required=True, help="Spec name")
    ack_parser.add_argument("--run", required=True, dest="run_id", help="Run ID")
    ack_parser.add_argument("--reason", required=True, help="Acknowledgment reason")

    # badge
    subparsers.add_parser("badge", help="Update README.md badges from latest results")

    args = parser.parse_args()

    if args.command == "status":
        _print_status(args.spec)
    elif args.command == "approve":
        results = approve_rules(args.rule_ids)
        for r in results:
            msg = r.get("message", f"→ {r['status']}")
            print(f"{r['rule_id']}: {msg}")
    elif args.command == "run":
        from brightsmith.infra.chaos_monkey.guard import ShadowRunRefused

        print("Executing DQ rules against Iceberg data...")
        try:
            result = run_rules(spec=args.spec, priority=args.priority, shadow=args.shadow)
        except ShadowRunRefused as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        print(f"\nRun {result['run_id']} complete:")
        print(f"  Total: {result['rules_total']} | Passed: {result['rules_passed']} | Failed: {result['rules_failed']}")
        print(f"  P0 gate: {'PASS' if result['p0_passed'] else 'FAIL'}")
        if result.get("activated"):
            print(f"  Activated (approved -> active): {', '.join(result['activated'])}")
        if not result["p0_passed"]:
            print("\n  P0 FAILURES (blocking):")
            for r in result["results"]:
                if not r["passed"]:
                    print(f"    {r['rule_id']}: {r.get('error') or r.get('detail', '')}")
    elif args.command == "results":
        _print_results(args.spec)
    elif args.command == "scorecard":
        from brightsmith.infra.dq_scorecard import generate_scorecard
        specs = [args.spec] if args.spec else _get_all_specs()
        if args.spec:
            # Single-spec path: fail fast with a clear message when no run exists
            check = get_latest_results(args.spec)
            if not check:
                print("No results found. Run `dq_runner run` first.")
                sys.exit(1)
        found_any = False
        for s in specs:
            spec_results = get_latest_results(s)
            if spec_results:
                path = generate_scorecard(spec_results, s)
                print(f"Scorecard written: {path}")
                found_any = True
        if not found_any:
            print("No results found. Run `dq_runner run` first.")
            sys.exit(1)
    elif args.command == "acknowledge":
        acknowledge_failures(args.spec, args.run_id, args.reason)
        print(f"Acknowledged failures for run {args.run_id}: {args.reason}")
    elif args.command == "badge":
        _update_readme_badges()
    else:
        parser.print_help()


def _get_all_specs() -> list[str]:
    """Get all spec names from DQ rules files."""
    specs = set()
    for path in _cfg("DQ_RULES_DIR").glob("*.json"):
        data = json.loads(path.read_text())
        specs.add(data.get("spec", path.stem))
    return sorted(specs)


def _update_readme_badges() -> None:
    """Update shields.io badges in README.md from latest DQ results."""
    from brightsmith.config import PROJECT_ROOT

    readme_path = PROJECT_ROOT / "README.md"
    if not readme_path.exists():
        print("README.md not found.")
        return

    all_results = get_all_latest_results()
    if not all_results:
        print("No DQ results found. Run `dq_runner run` first.")
        return

    # Aggregate across all specs
    passed = sum(r["rules_passed"] for r in all_results)
    total = sum(r["rules_total"] for r in all_results)
    p0_passed = all(r["p0_passed"] for r in all_results)

    # Badge colors
    if passed == total:
        dq_color = "brightgreen"
    elif passed / total >= 0.9:
        dq_color = "yellow"
    else:
        dq_color = "red"

    p0_color = "brightgreen" if p0_passed else "red"
    p0_text = "PASS" if p0_passed else "FAIL"

    # URL-encode values for shields.io
    dq_badge = f"![DQ Rules](https://img.shields.io/badge/DQ%20rules-{passed}%2F{total}%20passing-{dq_color})"
    p0_badge = f"![P0 Gate](https://img.shields.io/badge/P0%20gate-{p0_text}-{p0_color})"

    content = readme_path.read_text()

    # Replace existing badges using regex
    content = re.sub(
        r"!\[DQ Rules\]\(https://img\.shields\.io/badge/DQ%20rules-[^)]+\)",
        dq_badge,
        content,
    )
    content = re.sub(
        r"!\[P0 Gate\]\(https://img\.shields\.io/badge/P0%20gate-[^)]+\)",
        p0_badge,
        content,
    )

    readme_path.write_text(content)
    print(f"Updated README badges: DQ {passed}/{total}, P0 gate {'PASS' if p0_passed else 'FAIL'}")


if __name__ == "__main__":
    main()
