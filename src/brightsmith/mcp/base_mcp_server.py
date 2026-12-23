"""Base MCP server for AI-Ready zone — the standard deliverable.

Every Brightsmith pipeline produces an MCP server as its AI-Ready zone output.
Domain projects extend BaseMCPServer with domain-specific tools and
resources. The framework handles MCP protocol, tool registration,
Iceberg query execution, and governance metadata attachment.

Usage:
    class MyDomainServer(BaseMCPServer):
        def get_tools(self) -> list[ToolDef]:
            return [
                ToolDef(
                    name="query_financials",
                    description="Query financial data by company and period",
                    input_schema={...},
                    handler=self._query_financials,
                ),
            ]

        def get_resources(self) -> list[ResourceDef]:
            return [
                ResourceDef(
                    uri="brightsmith://domain-context",
                    name="Domain Context",
                    description="Domain knowledge for financial data",
                    handler=self._get_domain_context,
                ),
            ]
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
from pyiceberg.exceptions import NoSuchTableError

from brightsmith.infra.iceberg_setup import get_catalog, list_catalog_table_locations
from brightsmith.infra.zones import GOVERNANCE_NAMESPACES
from brightsmith.mcp import sql_tool as _sqlt
from brightsmith.mcp.sql_tool import ResultPager, SQLToolError, load_descriptions
from brightsmith.mcp.sql_worker import Limits, ServedTable, SQLWorker, WorkerError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SQL identifier validation (W3c/d — the 2026-07-02 technical review M1/M6)
# ---------------------------------------------------------------------------

# Table/namespace/column identifiers are validated against this strict
# pattern before ever being interpolated into SQL text. VALUES (filter
# values) are never interpolated — they are always passed as DuckDB bind
# parameters. Adapted from futureproof-data's `_query_engine.py` (a field
# rewrite of these same helpers) `_IDENT_PATTERN`.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# What AI clients can see: the gold data products, plus the governance tables
# that describe them (DQ runs, lineage, contracts). Bronze and silver are
# pipeline internals: not contracted, not served. The `mcp` zone holds the
# server's own bookkeeping (e.g. a tool registry), not data products.
SERVED_NAMESPACES = frozenset({"gold"}) | GOVERNANCE_NAMESPACES


def _not_served_error(table_name: str) -> str:
    return (
        f"Cannot query {table_name}: only gold tables and governance tables "
        f"({', '.join(sorted(SERVED_NAMESPACES))}) are served through MCP"
    )

# ---------------------------------------------------------------------------
# Read-only SQL validation (WP-1.5 / S1)
# ---------------------------------------------------------------------------

# Keywords whose statements are permitted on the untrusted MCP surface.
_ALLOWED_FIRST_KEYWORDS: frozenset[str] = frozenset({"SELECT", "WITH", "DESCRIBE", "SHOW"})

_RE_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_RE_LINE_COMMENT = re.compile(r"--[^\n]*")
_RE_FIRST_IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def _strip_sql_comments(sql: str) -> str:
    """Remove /* … */ block comments and -- line comments from SQL."""
    sql = _RE_BLOCK_COMMENT.sub(" ", sql)
    sql = _RE_LINE_COMMENT.sub(" ", sql)
    return sql.strip()


def _validate_read_only_sql(sql: str) -> str | None:
    """Validate that *sql* is a single, read-only statement.

    Returns ``None`` when the statement is allowed.  Returns a human-readable
    rejection reason string when it should be blocked.

    Allowed first keywords: SELECT, WITH, DESCRIBE, SHOW.
    Everything else (COPY, INSTALL, LOAD, ATTACH, CREATE, DROP, ALTER,
    INSERT, UPDATE, DELETE, PRAGMA that sets state, …) is rejected.

    The check is robust to:
    * Leading/trailing whitespace
    * ``/* … */`` block comments and ``--`` line comments
    * Leading parentheses (e.g. ``(WITH cte AS …)``)

    Multiple statements (detected via embedded semicolons) are also rejected.
    Note: semicolons inside string literals are a known edge case; the
    conservative approach here is to reject such SQL — better to false-positive
    than to allow an injected second statement on an untrusted surface.
    """
    cleaned = _strip_sql_comments(sql)
    if not cleaned:
        return "SQL rejected: empty statement."

    # Multiple-statement check: strip trailing semicolon(s), then flag any
    # remaining semicolons as an embedded statement separator.
    without_trailing = cleaned.rstrip(";").rstrip()
    if ";" in without_trailing:
        return (
            "SQL rejected: multiple statements are not allowed "
            "(semicolon detected inside the statement)."
        )

    # Strip leading parentheses/whitespace to reach the first keyword.
    # Handles forms like (WITH cte AS …) or (SELECT …).
    stripped = cleaned.lstrip("(").strip()

    m = _RE_FIRST_IDENT.match(stripped)
    if not m:
        return "SQL rejected: could not parse first keyword."

    first_keyword = m.group(0).upper()
    if first_keyword not in _ALLOWED_FIRST_KEYWORDS:
        allowed = ", ".join(sorted(_ALLOWED_FIRST_KEYWORDS))
        return (
            f"SQL rejected: statement type '{first_keyword}' is not permitted "
            f"on this read-only surface. Allowed statement types: {allowed}."
        )

    return None


# ---------------------------------------------------------------------------
# Tool and resource definitions (framework-level, not MCP types)
# ---------------------------------------------------------------------------


@dataclass
class ToolDef:
    """A tool definition for the MCP server.

    Framework-level definition that gets converted to MCP Tool objects.
    """

    name: str
    description: str
    input_schema: dict
    handler: Any  # callable(dict) -> dict


@dataclass
class ResourceDef:
    """A resource definition for the MCP server.

    Framework-level definition that gets converted to MCP Resource objects.
    """

    uri: str
    name: str
    description: str
    mime_type: str = "text/plain"
    handler: Any = None  # callable() -> str


# ---------------------------------------------------------------------------
# BaseMCPServer
# ---------------------------------------------------------------------------


class BaseMCPServer:
    """Framework base class for AI-Ready zone MCP servers.

    Parallel to BaseIngestor for the Raw zone — domain projects extend
    this class with domain-specific tools and resources.

    Trust boundary
    --------------
    Two SQL execution paths exist with different trust levels:

    * **Trusted (operator-supplied):** DQ-rule SQL loaded from governance JSON
      files in ``governance/dq-rules/``.  These are written by the
      ``@dq-rule-writer`` agent, reviewed, and committed to the repo.  They
      execute through ``dq_runner.run_rules()`` without going through
      ``query_iceberg``.

    * **Untrusted (MCP-client-supplied):** SQL arriving via ``query_iceberg``
      from an LLM client.  This surface is prompt-injection territory.
      ``query_iceberg`` enforces two layers of read-only protection:

      1. **Statement allowlist** — only SELECT, WITH, DESCRIBE, and SHOW are
         permitted as the leading statement keyword; anything else (COPY, DDL,
         DML, INSTALL, LOAD, ATTACH, …) is rejected before DuckDB sees it.
      2. **DuckDB external-access lock** — ``SET enable_external_access=false``
         is applied on every connection, blocking file reads/writes
         (``read_csv``, ``read_parquet``, ``COPY … TO``, etc.) even if a
         statement somehow passed the allowlist.

    RLS / entitlements are explicitly deferred until non-localhost deployment
    (decision D5 in the audit-remediation spec).

    Args:
        warehouse_path: Path to Iceberg warehouse.
        catalog_path: Path to SQLite catalog.
        grounding_docs_path: Optional path to grounding docs directory.
        server_name: Name for the MCP server.
        formatter: Optional value formatter for response enrichment.
        anomaly_checker: Optional anomaly checker for response enrichment.
        system_prompt: Optional system prompt builder.
        sql_tool: Whether to list the ``query_sql`` tool. ``None`` (the
            default) reads ``sql_tool`` from the manifest's top-level ``mcp:``
            block, which is off unless set to ``true`` (user decision 1 of
            docs/specs/mcp-governed-sql-tool.md: opt-in per domain).
    """

    def __init__(
        self,
        warehouse_path: str | Path,
        catalog_path: str | Path,
        grounding_docs_path: str | Path | None = None,
        server_name: str = "brightsmith",
        formatter: Any | None = None,
        anomaly_checker: Any | None = None,
        system_prompt: Any | None = None,
        sql_tool: bool | None = None,
    ):
        self.warehouse_path = Path(warehouse_path)
        self.catalog_path = Path(catalog_path)
        self.grounding_docs_path = Path(grounding_docs_path) if grounding_docs_path else None
        self.server_name = server_name
        self.formatter = formatter
        self.anomaly_checker = anomaly_checker
        self.system_prompt = system_prompt
        self._catalog = None

        # --- Cached query connection (M6) ---
        # See _ensure_query_connection for the caching/refresh design. A
        # persistent duckdb connection is opened lazily on first query and
        # reused across query_iceberg / query_iceberg_simple calls until the
        # catalog's table set or a table's metadata_location changes.
        self._query_con: duckdb.DuckDBPyConnection | None = None
        self._view_registry: dict[str, str] = {}  # view_name -> metadata_location
        self._table_locations_seen: dict[tuple[str, str], str] | None = None
        self._query_lock = threading.RLock()

        # --- query_sql (docs/specs/mcp-governed-sql-tool.md) ---
        # Untrusted SQL runs in a worker process holding in-memory copies of
        # the served tables only (see sql_worker). Its own lock: a slow query
        # never waits on, or blocks, query_iceberg. Reloaded when a served
        # table or the semantic model changes; results are paged by cursor.
        self._sql_tool = sql_tool
        self._sql_lock = threading.Lock()
        self._sql_worker = SQLWorker()
        self._sql_seen: tuple | None = None
        self._sql_pager = ResultPager()

    @property
    def catalog(self):
        if self._catalog is None:
            # get_catalog is thread-safe; at worst two threads assign the same cached instance.
            self._catalog = get_catalog(self.warehouse_path, self.catalog_path)
        return self._catalog

    # --- Abstract methods (domain projects override) ---

    def get_tools(self) -> list[ToolDef]:
        """Override in domain project. Returns domain-specific tool definitions.

        Framework tools (query_table, list_tables, etc.) are always included
        automatically. Domain tools are added on top.
        """
        return []

    def get_resources(self) -> list[ResourceDef]:
        """Override in domain project. Returns domain-specific resource definitions.

        Framework resources (domain context, glossary, etc.) are always
        included automatically. Domain resources are added on top.
        """
        return []

    # --- Framework-provided tools ---

    def _all_tools(self) -> list[ToolDef]:
        """Combine framework tools with domain tools."""
        return self._framework_tools() + self.get_tools()

    def _framework_tools(self) -> list[ToolDef]:
        """The tools every server gets, ``query_sql`` included when enabled."""
        framework_tools = [
            ToolDef(
                name="query_table",
                description="Query a gold-zone Iceberg table with optional filters",
                input_schema={
                    "type": "object",
                    "properties": {
                        "table": {"type": "string", "description": "Full table name (e.g., gold.company_financials)"},
                        "filters": {"type": "object", "description": "Column-value filter pairs", "default": {}},
                        "columns": {"type": "array", "items": {"type": "string"}, "description": "Columns to return (empty = all)"},
                        "limit": {"type": "integer", "description": "Max rows to return", "default": 100},
                    },
                    "required": ["table"],
                },
                handler=self._handle_query_table,
            ),
            ToolDef(
                name="list_tables",
                description="List available Iceberg tables with descriptions",
                input_schema={"type": "object", "properties": {}},
                handler=self._handle_list_tables,
            ),
            ToolDef(
                name="get_data_quality",
                description="Get data quality scorecard for a table",
                input_schema={
                    "type": "object",
                    "properties": {
                        "table": {"type": "string", "description": "Table name"},
                    },
                    "required": ["table"],
                },
                handler=self._handle_get_data_quality,
            ),
            ToolDef(
                name="get_lineage",
                description="Get lineage information for a table",
                input_schema={
                    "type": "object",
                    "properties": {
                        "table": {"type": "string", "description": "Table name"},
                    },
                    "required": ["table"],
                },
                handler=self._handle_get_lineage,
            ),
            ToolDef(
                name="get_contract",
                description=(
                    "Get data contract for a table: columns, grain, owner, version, and why each column "
                    "is or is not a CDE or PII. The flags themselves are also on the table, as "
                    "brightsmith.* table properties and at the end of each column's description."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "table": {"type": "string", "description": "Table name"},
                    },
                    "required": ["table"],
                },
                handler=self._handle_get_contract,
            ),
            ToolDef(
                name="get_semantic_model",
                description=(
                    "Get the OSI semantic model: datasets, primary keys, column "
                    "meanings and synonyms, relationships with their join columns, and "
                    "metric definitions. Pass 'table' "
                    "to get just that dataset plus its relationships and the model's "
                    "metrics (omits the full domain-context instructions)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "table": {
                            "type": "string",
                            "description": "Optional table to scope to (e.g. gold.company_metrics or company_metrics). Empty = full model.",
                        },
                    },
                },
                handler=self._handle_get_semantic_model,
            ),
        ]
        if self.sql_tool_enabled():
            framework_tools.insert(1, self._query_sql_tool())
        return framework_tools

    # --- query_sql: read-only SQL over the served tables ---

    def sql_tool_enabled(self) -> bool:
        """Whether ``query_sql`` is listed: the constructor's ``sql_tool``, else
        the manifest's ``mcp.sql_tool`` (off when absent). A value that is not
        a boolean raises rather than being read as on or off."""
        if self._sql_tool is not None:
            return self._sql_tool
        from brightsmith.domain_loader import load_manifest

        try:
            manifest = load_manifest()
        except FileNotFoundError:
            return False
        value = (manifest.mcp or {}).get("sql_tool", False)
        if not isinstance(value, bool):
            raise ValueError(f"domain/manifest.yaml: mcp.sql_tool must be true or false, not {value!r}")
        return value

    def served_sql_tables(self) -> list[str] | None:
        """The tables ``query_sql`` can see, as ``namespace.table``.

        ``None`` (the default) means every table in the ``gold`` namespace.
        A domain server that serves fewer tables overrides this; a table outside
        the served namespaces raises.
        """
        return None

    def _served_sql_set(self, current: dict[tuple[str, str], str]) -> set[tuple[str, str]]:
        names = self.served_sql_tables()
        if names is None:
            return {key for key in current if key[0] == "gold"}
        served: set[tuple[str, str]] = set()
        for name in names:
            parts = str(name).split(".")
            if len(parts) != 2 or not all(_IDENT_RE.match(p) for p in parts):
                raise ValueError(f"served_sql_tables: {name!r} is not a namespace.table name")
            if parts[0] not in SERVED_NAMESPACES:
                raise ValueError(f"served_sql_tables: {name} is not in a served namespace")
            if (parts[0], parts[1]) not in current:
                logger.warning("query_sql: served table %s is not in the catalog", name)
                continue
            served.add((parts[0], parts[1]))
        return served

    @staticmethod
    def _semantic_model_path() -> Path:
        from brightsmith.config import PROJECT_ROOT

        return PROJECT_ROOT / "governance" / "semantic-model.osi.yaml"

    def _query_sql_tool(self) -> ToolDef:
        """The ``query_sql`` definition. Its description lists the served tables."""
        current = list_catalog_table_locations(self.catalog_path)
        tables = sorted(f"{ns}.{tbl}" for ns, tbl in self._served_sql_set(current))
        problem = None
        try:
            descriptions = load_descriptions(self._semantic_model_path())
        except SQLToolError as e:
            logger.warning("query_sql: %s", e)
            descriptions, problem = {}, str(e)
        lines = [
            "Run one read-only DuckDB SQL statement (SELECT, WITH, DESCRIBE or SHOW) over the served "
            "tables. Tables are named <zone>.<table>, for example `SELECT * FROM gold.<table> LIMIT 5`, "
            "and nothing can be written.",
            "",
        ]
        if problem:
            lines.append(f"query_sql is unavailable until the semantic model is fixed: {problem}")
        elif descriptions:
            lines.append(
                "Each table's and column's description is in the catalog: "
                "`SELECT table_name, column_name, comment FROM duckdb_columns() WHERE schema_name = 'gold'`, "
                "and `duckdb_tables()` for tables. A column's comment ends with its governance flags: "
                "`[CDE]` (critical data element), `[PII]` (personal data) and `[term: <id>]` (its business "
                "glossary term). `get_semantic_model` gives join keys and metric definitions."
            )
        else:
            lines.append(
                "No descriptions are attached: the semantic model has not been generated "
                "(python -m brightsmith.infra.osi generate)."
            )
        lines += [
            "",
            f"The result is columns, rows ({_sqlt.PAGE_SIZE} a page), row_count (all rows), offset and "
            "next_cursor. When next_cursor is set, call again with only `cursor` set to it for the next page. "
            f"A query is stopped after {_sqlt.QUERY_TIMEOUT_SECONDS:.0f} seconds. PIVOT is not supported "
            "(use conditional aggregation); for column statistics use `SELECT * FROM (SUMMARIZE gold.<table>)`.",
            "",
            "Tables:",
        ]
        for table in tables:
            text = descriptions[table].description if table in descriptions else ""
            lines.append(f"- {table}" + (f": {text}" if text else ""))
        if not tables:
            lines.append("- (none yet)")
        return ToolDef(
            name="query_sql",
            description="\n".join(lines),
            input_schema={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "One read-only SQL statement"},
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from a previous page; give it instead of sql",
                    },
                },
            },
            handler=self._handle_query_sql,
        )

    def _handle_query_sql(self, input_dict: dict) -> dict:
        """Run untrusted SQL over the served tables, or return the next page of a result."""
        sql = input_dict.get("sql")
        cursor = input_dict.get("cursor")
        if cursor and sql:
            return {"error": "Give either sql or cursor, not both."}
        if cursor:
            return self._sql_pager.page(str(cursor))
        if not isinstance(sql, str) or not sql.strip():
            return {"error": "SQL rejected: empty statement."}

        rejection = _validate_read_only_sql(sql)
        if rejection is not None:
            logger.warning("query_sql rejected SQL: %s", rejection)
            return {"error": rejection}

        with self._sql_lock:
            wait = self._sql_worker.cooldown_remaining()
            if wait > 0:
                return {
                    "error": (
                        "query_sql is paused: several recent statements ran past the time limit and had to be "
                        f"stopped. Try again in {wait:.0f} seconds with a simpler query."
                    )
                }
            try:
                self._ensure_sql_worker()
            except (SQLToolError, WorkerError) as e:
                return {"error": f"query_sql is unavailable: {e}"}
            result = self._sql_worker.query(
                sql,
                Limits(
                    timeout_seconds=_sqlt.QUERY_TIMEOUT_SECONDS,
                    max_result_bytes=_sqlt.MAX_RESULT_BYTES,
                    fetch_batch_rows=_sqlt._FETCH_BATCH_ROWS,
                ),
            )
        if "error" in result:
            logger.warning("query_sql: %s", result["error"])
            return {"error": result["error"]}
        return self._sql_pager.first_page(result["table"])

    def _ensure_sql_worker(self) -> None:
        """Make sure the worker is running and holds the current served tables.

        Reloaded when a served table's location or the semantic model changed,
        or when the worker is not running (it was killed at a deadline, or
        crashed). A DQ run, lineage write or bronze load elsewhere in the
        catalog does not reload it. Raises SQLToolError for an unreadable
        semantic model and WorkerError when the worker cannot load.
        """
        current = list_catalog_table_locations(self.catalog_path)
        served = self._served_sql_set(current)
        osi_path = self._semantic_model_path()
        stat = osi_path.stat() if osi_path.exists() else None
        seen = (
            sorted((key, current[key]) for key in served),
            (stat.st_mtime_ns, stat.st_size) if stat else None,
        )
        if self._sql_worker.alive and seen == self._sql_seen:
            return
        self._sql_seen = None
        descriptions = load_descriptions(osi_path)
        loaded, _ = self._load_trusted_tables(current, served.__contains__)
        tables = [
            ServedTable(ns, tbl, iceberg_table.metadata_location, descriptions.get(f"{ns}.{tbl}"))
            for (ns, tbl), iceberg_table in loaded
        ]
        for problem in self._sql_worker.load(tables, _sqlt.QUERY_MEMORY_BYTES, _sqlt.QUERY_THREADS):
            logger.warning("query_sql: not serving %s", problem)
        self._sql_seen = seen

    def _close_sql_connection(self) -> None:
        """Stop the query_sql worker (teardown, or a forced reload)."""
        self._sql_seen = None
        self._sql_worker.close()

    # --- Framework-provided resources ---

    def _all_resources(self) -> list[ResourceDef]:
        """Combine framework resources with domain resources."""
        from brightsmith.config import PROJECT_ROOT

        framework_resources = []

        # Domain context
        domain_ctx = PROJECT_ROOT / "governance" / "domain-context.md"
        if domain_ctx.exists():
            framework_resources.append(ResourceDef(
                uri="brightsmith://domain-context",
                name="Domain Context",
                description="Canonical domain knowledge for interpreting this data",
                mime_type="text/markdown",
                handler=lambda p=domain_ctx: p.read_text(),
            ))

        # Business glossary
        glossary = PROJECT_ROOT / "governance" / "business-glossary.json"
        if glossary.exists():
            framework_resources.append(ResourceDef(
                uri="brightsmith://business-glossary",
                name="Business Glossary",
                description="Business term definitions with CDE/PII flags",
                mime_type="application/json",
                handler=lambda p=glossary: p.read_text(),
            ))

        # OSI semantic model (generated by `python -m brightsmith.infra.osi generate`
        # from contracts/glossary/models — see docs/specs/osi-semantic-model-export.md).
        # Served verbatim so OSI-aware clients get datasets/relationships/metrics in
        # the vendor-neutral interchange format rather than our internal artifacts.
        osi_model = PROJECT_ROOT / "governance" / "semantic-model.osi.yaml"
        if osi_model.exists():
            framework_resources.append(ResourceDef(
                uri="brightsmith://semantic-model",
                name="OSI Semantic Model",
                description="Open Semantic Interchange (OSI) semantic model: datasets, relationships, metrics, AI context",
                mime_type="application/yaml",
                handler=lambda p=osi_model: p.read_text(),
            ))

        # Data dictionary
        data_dict = PROJECT_ROOT / "governance" / "data-dictionary.json"
        if data_dict.exists():
            framework_resources.append(ResourceDef(
                uri="brightsmith://data-dictionary",
                name="Data Dictionary",
                description="Field-level documentation for all tables",
                mime_type="application/json",
                handler=lambda p=data_dict: p.read_text(),
            ))

        # Grounding docs
        if self.grounding_docs_path and self.grounding_docs_path.exists():
            for md_file in sorted(self.grounding_docs_path.glob("*.md")):
                framework_resources.append(ResourceDef(
                    uri=f"brightsmith://grounding/{md_file.stem}",
                    name=f"Grounding: {md_file.stem}",
                    description=f"Grounding document: {md_file.stem}",
                    mime_type="text/markdown",
                    handler=lambda p=md_file: p.read_text(),
                ))

        # System prompt (if configured)
        if self.system_prompt is not None:
            framework_resources.append(ResourceDef(
                uri="brightsmith://system-prompt",
                name="Recommended System Prompt",
                description="Data-aware system prompt for LLM clients using this MCP server",
                mime_type="text/markdown",
                handler=self.system_prompt.build,
            ))

        return framework_resources + self.get_resources()

    # --- Tool handlers ---

    def _handle_query_table(self, input_dict: dict) -> dict:
        """Query a gold table with filters."""
        table_name = input_dict["table"]
        filters = input_dict.get("filters", {})
        columns = input_dict.get("columns", [])
        limit = input_dict.get("limit", 100)

        rows = self.query_iceberg_simple(table_name, filters, columns, limit)
        return self.attach_governance({"data": rows, "row_count": len(rows)}, table_name)

    def _handle_list_tables(self, input_dict: dict) -> dict:
        """List available tables."""
        tables = []
        for ns_tuple in self.catalog.list_namespaces():
            ns = ns_tuple[0] if isinstance(ns_tuple, tuple) else ns_tuple
            if ns not in SERVED_NAMESPACES:
                continue
            try:
                for table_id in self.catalog.list_tables(ns):
                    tbl = table_id[1] if isinstance(table_id, tuple) else table_id
                    tables.append({"namespace": ns, "table": tbl, "full_name": f"{ns}.{tbl}"})
            except Exception:
                # Advisory list-tables tool: a namespace we can't enumerate is
                # skipped so the rest still list; logged, never silent.
                logger.warning("list_tables: skipping namespace %s", ns, exc_info=True)
        return {"tables": tables}

    def _handle_get_data_quality(self, input_dict: dict) -> dict:
        """Get DQ scorecard for a table."""
        from brightsmith.config import DQ_SCORECARDS_DIR
        table_name = input_dict["table"]
        if not DQ_SCORECARDS_DIR.exists():
            return {"table": table_name, "scorecard": "No scorecard found"}
        # Scorecards are per spec and named with hyphens (<spec>-scorecard.md); table names use
        # underscores. The spec that owns the table (its contract's metadata.spec) comes first:
        # other specs' rules may read the table too, but their scorecards are about their own
        # tables. Then the specs whose DQ rules read the table, then a name match.
        readers = _specs_with_rules_on(table_name)
        owner = _owning_spec(table_name)
        specs = ([owner] if owner else []) + [s for s in readers if s != owner]
        for spec in specs:
            f = DQ_SCORECARDS_DIR / f"{spec}-scorecard.md"
            if f.exists():
                return {"table": table_name, "spec": spec, "owned_by_spec": spec == owner,
                        "also_checked_by": [s for s in readers if s != spec], "scorecard": f.read_text()}
        wanted = {table_name.replace(".", "-").replace("_", "-"), table_name.split(".")[-1].replace("_", "-")}
        for f in sorted(DQ_SCORECARDS_DIR.glob("*.md")):
            if any(w in f.stem.replace("_", "-") for w in wanted):
                return {"table": table_name, "scorecard": f.read_text()}
        return {"table": table_name, "scorecard": "No scorecard found"}

    def _handle_get_lineage(self, input_dict: dict) -> dict:
        """Get lineage for a table. Queries Iceberg events, falls back to governance docs."""
        table_name = input_dict["table"]

        # 1. Try Iceberg lineage_events table (runtime data)
        try:
            from brightsmith.infra.lineage import query_lineage_events
            events = query_lineage_events(table_name, limit=20)
            if events:
                latest = events[0]
                # Inputs are recorded on a run's START event and the counts on COMPLETE, so both
                # are queried (query_lineage_events returns one event type per call). Inputs come
                # from the latest run's START, else the newest START that names any.
                starts = query_lineage_events(table_name, event_type="START", limit=20)
                same_run = [e for e in starts if e.get("run_id") == latest.get("run_id")]
                input_tables = []
                for e in same_run + starts:
                    found = _parse_inputs(e.get("input_tables"))
                    if found:
                        input_tables = found
                        break
                last_write = next((e for e in events if (e.get("row_count") or 0) > 0), None)
                return self.attach_governance({
                    "table": table_name,
                    "source": "runtime",
                    "latest_event": {
                        "run_id": latest.get("run_id"),
                        "event_time": str(latest.get("event_time", "")),
                        "row_count": latest.get("row_count"),
                        "snapshot_id": latest.get("output_snapshot_id"),
                        "duration_ms": latest.get("duration_ms"),
                        "dq_passed": latest.get("dq_rules_passed"),
                        "dq_total": latest.get("dq_rules_total"),
                    },
                    "input_tables": input_tables,
                    # Runtime events record only the tables a write read. A table built from
                    # config records none, so say so and give what its contract declares.
                    "input_tables_recorded": bool(input_tables),
                    **({} if input_tables else {
                        "note": ("No input tables are recorded for this table's writes. It was built "
                                 "from configuration or its writer passed no inputs; see "
                                 "declared_sources from its data contract."),
                        "declared_sources": _declared_sources(table_name),
                    }),
                    "last_write": None if last_write is None else {
                        "run_id": last_write.get("run_id"),
                        "event_time": str(last_write.get("event_time", "")),
                        "rows_written": last_write.get("row_count"),
                        "snapshot_id": last_write.get("output_snapshot_id"),
                    },
                    "event_count": len(events),
                }, table_name)
        except Exception:
            # Governance-DB lineage unavailable — fall back to files below.
            # Logged so the fallback is visible, never silent.
            logger.debug("get_lineage: governance-DB lookup failed, falling back to files", exc_info=True)

        # 2. Fall back to governance/lineage/ files
        from brightsmith.config import PROJECT_ROOT
        lineage_dir = PROJECT_ROOT / "governance" / "lineage"
        if lineage_dir.exists():
            for f in lineage_dir.glob("*.json"):
                try:
                    data = json.loads(f.read_text())
                    if table_name in str(data):
                        return {"table": table_name, "source": "governance_doc", "lineage": data}
                except (OSError, ValueError) as e:
                    # Unreadable/invalid lineage JSON is skipped; logged so the
                    # omission is visible, never silent.
                    logger.debug("get_lineage: skipping %s: %s", f, e)
        return {"table": table_name, "lineage": "No lineage found"}

    def _handle_get_contract(self, input_dict: dict) -> dict:
        """Get data contract for a table."""
        try:
            from brightsmith.infra.contract import list_contracts, load_contract
            contracts = list_contracts()
            for c in contracts:
                if c.get("table") == input_dict["table"]:
                    contract = load_contract(c["name"])
                    return {"table": input_dict["table"], "contract": contract}
        except Exception:
            # Advisory contract lookup: on failure the tool reports "No contract
            # found" rather than crashing; logged so the failure is visible.
            logger.debug("get_contract: lookup failed for %s", input_dict.get("table"), exc_info=True)
        return {"table": input_dict["table"], "contract": "No contract found"}

    def _handle_get_semantic_model(self, input_dict: dict) -> dict:
        """Return the OSI semantic model, optionally scoped to one dataset.

        Model-invokable counterpart of the ``brightsmith://semantic-model``
        resource (docs/specs/osi-semantic-model-export.md follow-up): MCP
        resources are client-pulled and not all clients auto-attach them, so
        a tool guarantees the model can fetch semantic context mid-conversation.

        Unscoped: the full document (including model-level ``ai_context``).
        Scoped via ``table`` (``namespace.table`` or bare dataset name): just
        that dataset, the relationships touching it, and the model's metrics —
        the model-level ``ai_context`` (the full domain-context text, the token
        hog) is omitted; read the resource or call unscoped when you need it.
        """
        import yaml

        from brightsmith.config import PROJECT_ROOT

        path = PROJECT_ROOT / "governance" / "semantic-model.osi.yaml"
        if not path.exists():
            return {
                "semantic_model": None,
                "message": (
                    "No OSI semantic model found. Generate it with: "
                    "python -m brightsmith.infra.osi generate"
                ),
            }
        try:
            doc = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError) as e:
            # Advisory tool: an unreadable model becomes a structured error
            # (matching get_contract/get_lineage), never a handler crash.
            logger.warning("get_semantic_model: %s is unreadable: %s", path, e)
            return {"error": f"Semantic model file is unreadable: {e}"}

        if not isinstance(doc, dict) or not isinstance(doc.get("semantic_model"), dict):
            return {"error": f"Semantic model file has an unexpected shape: {path}"}
        model = doc["semantic_model"]

        table = str(input_dict.get("table") or "").strip()
        if not table:
            return {"version": doc.get("version"), "semantic_model": model}

        wanted = (table.split(".", 1)[1] if "." in table else table).lower()
        datasets = model.get("datasets", [])
        match = next((d for d in datasets if str(d.get("name", "")).lower() == wanted), None)
        if match is None:
            return {
                "error": f"No dataset named {table!r} in the semantic model",
                "available_datasets": sorted(str(d.get("name", "")) for d in datasets),
            }

        name = match.get("name")
        relationships = [
            r for r in model.get("relationships", [])
            if r.get("from") == name or r.get("to") == name
        ]
        return {
            "version": doc.get("version"),
            "dataset": match,
            "relationships": relationships,
            "metrics": model.get("metrics", []),
        }

    # --- Query utility ---

    def _view_name_for(self, table_name: str) -> str:
        """Translate ``namespace.table`` -> the ``namespace_table`` view name
        registered by :meth:`_ensure_query_connection`, validating both
        halves are safe SQL identifiers before they are ever interpolated
        into a SQL statement.

        Raises:
            ValueError: ``table_name`` isn't a ``namespace.table`` pair of
                identifiers matching ``_IDENT_RE``.
        """
        parts = table_name.split(".", 1)
        if len(parts) != 2 or not all(_IDENT_RE.match(p) for p in parts):
            raise ValueError(f"invalid table name: {table_name!r}")
        ns, tbl = parts
        return f"{ns}_{tbl}"

    def _ensure_query_connection(self) -> duckdb.DuckDBPyConnection:
        """Return a ready-to-query DuckDB connection with every current
        Iceberg table registered as a view.

        Design (the 2026-07-02 technical review M6 / W3d): a PERSISTENT
        connection is cached on the instance and reused across
        ``query_iceberg``/``query_iceberg_simple`` calls instead of being
        rebuilt from scratch every time. Each call still pays one CHEAP
        staleness check — a single raw-SQLite read of the catalog's
        (namespace, table) -> metadata_location rows via
        :func:`list_catalog_table_locations` (no PyIceberg ``Table``
        construction, no ``metadata.json`` parsing) — compared against the
        last-registered snapshot:

        * Unchanged since last call (the common case): the cached,
          already-locked connection is returned as-is. No view DDL, no
          per-table catalog I/O beyond that one cheap read.
        * Changed (a table was added/removed, or an existing table's
          metadata_location moved because new data was committed): the
          connection is torn down and rebuilt from scratch. This is the only
          path that pays the guarded ``catalog.load_table()`` per table
          (which re-applies the relocation guard) and re-creates every view —
          all BEFORE ``lock_configuration`` is set. A locked connection
          cannot re-register views, so "refresh" here always means
          close-and-reopen, never mutating a locked connection in place.

        Security ordering is identical to (and only executed during) a
        rebuild, matching the C1 fix: allowed_directories ->
        enable_external_access=false -> view registrations ->
        lock_configuration=true -> (caller executes SQL against the result).
        """
        with self._query_lock:
            current = list_catalog_table_locations(self.catalog_path)
            if self._query_con is not None and current == self._table_locations_seen:
                return self._query_con

            self.close_query_connection(keep_sql=True)

            # No progress bar: it prints to stdout, which is the MCP stream.
            con = duckdb.connect()
            con.execute("SET enable_progress_bar = false")
            con.install_extension("iceberg")
            con.load_extension("iceberg")

            # Load through PyIceberg first. A catalog can legitimately contain
            # data and governance tables under different warehouse roots, so
            # the allowlist must be derived from every verified table location
            # rather than only from the server's primary data warehouse. Only
            # the served tables' own directories are opened: the warehouse root
            # also holds bronze and silver, which `iceberg_scan`, `read_parquet`
            # or `glob` would otherwise reach by path.
            loaded, allowed_roots = self._load_trusted_tables(
                current, lambda key: key[0] in SERVED_NAMESPACES  # bronze/silver: never a view
            )
            loaded_tables = [(f"{ns}.{tbl}", f"{ns}_{tbl}", t) for (ns, tbl), t in loaded]

            # `iceberg_scan()` views are lazy: the file reads they need happen
            # when the view is *queried*, not when it is created. A blanket
            # `enable_external_access=false` blocks those reads unconditionally,
            # so disabling access before registering views made every real-table
            # query fail with "Table … does not exist" (audit finding C1) — the
            # views were created but could never be scanned. Fix (sketch A):
            # scope external access to the served tables' directories via
            # `allowed_directories`, which DuckDB honors even with
            # `enable_external_access=false`, *before* disabling access, so
            # `iceberg_scan` can still read warehouse files while everything
            # else (read_csv, read_parquet outside the warehouse, COPY, …)
            # stays blocked. Verified empirically against the pinned DuckDB
            # 1.5.0 (uv.lock) — see the 2026-07-02 technical review sketch A.
            con.execute("SET allowed_directories = ?", [sorted(allowed_roots)])
            # Disable all other file-system access (read_csv, COPY TO, read_parquet, …).
            # Pragma name verified against DuckDB 1.5.0 (uv.lock).
            con.execute("SET enable_external_access=false")

            registry: dict[str, str] = {}
            for full_id, view_name, iceberg_table in loaded_tables:
                try:
                    metadata_path = iceberg_table.metadata_location
                    con.execute(
                        f"CREATE VIEW IF NOT EXISTS {view_name} AS "
                        f"SELECT * FROM iceberg_scan('{metadata_path}')"
                    )
                    registry[view_name] = metadata_path
                except (duckdb.Error, OSError) as e:
                    # A single unloadable/relocated table must not sink the
                    # whole connection — it just won't be queryable. Logged so
                    # the omission is visible, never silent.
                    logger.warning("query_iceberg: skipping view for %s: %s", full_id, e)

            # Lock the configuration so untrusted SQL executed against this
            # connection cannot flip `enable_external_access` /
            # `allowed_directories` back open. Defense-in-depth: Layer 1 of
            # query_iceberg already rejects SET as a leading keyword, so this
            # only matters if that allowlist is ever bypassed. Once set, this
            # connection can never register another view — the only way to
            # pick up new/changed tables is the close-and-reopen path above.
            con.execute("SET lock_configuration=true")

            self._query_con = con
            self._view_registry = registry
            self._table_locations_seen = current
            return con

    def _load_trusted_tables(
        self, current: dict[tuple[str, str], str], include: Any
    ) -> tuple[list[tuple[tuple[str, str], Any]], set[str]]:
        """Load the catalog tables *include* accepts, through the guarded
        ``catalog.load_table`` path, keeping only those inside a trusted
        warehouse. Returns the loaded tables and their directories, the only
        ones a query connection opens to DuckDB."""
        loaded: list[tuple[tuple[str, str], Any]] = []
        allowed_roots: set[str] = set()
        for key in current:
            if not include(key):
                continue
            full_id = f"{key[0]}.{key[1]}"
            try:
                iceberg_table = self.catalog.load_table(full_id)
                table_root = self._trusted_table_root(iceberg_table.metadata_location)
                if table_root is None:
                    logger.warning(
                        "query_iceberg: not serving %s: its metadata (%s) is outside the data and "
                        "governance warehouses",
                        full_id, iceberg_table.metadata_location,
                    )
                    continue
                allowed_roots.add(table_root)
                loaded.append((key, iceberg_table))
            except (OSError, NoSuchTableError) as e:
                # Missing metadata file, or a catalog row dropped between
                # listing and loading: that one table is not queryable.
                logger.warning("query_iceberg: skipping view for %s: %s", full_id, e)
        return loaded, allowed_roots

    def _trusted_table_root(self, metadata_location: str) -> str | None:
        """The table directory to open to DuckDB, or None if it is not trusted.

        The allowlist is granted to untrusted (LLM-written) SQL, so a table's
        directory is admitted only when it lies strictly inside the server's
        data warehouse or the configured governance warehouse. Otherwise a
        crafted catalog row (say, a relative ``evil.metadata.json`` at the
        project root) would open the whole project to ``read_csv``.
        """
        from brightsmith import config

        table_root = Path(metadata_location).resolve().parent.parent
        for warehouse in (self.warehouse_path, Path(config.GOVERNANCE_WAREHOUSE)):
            base = warehouse.resolve()
            if table_root != base and table_root.is_relative_to(base):
                return str(table_root)
        return None

    def close_query_connection(self, *, keep_sql: bool = False) -> None:
        """Close and drop the cached persistent query connection, if any.

        Idempotent — safe to call with no connection open. Called
        automatically by ``__del__`` so a forgotten close doesn't leak a
        DuckDB connection (see tests/infra/test_no_unclosed_connections.py);
        domain projects managing an explicit server shutdown may also call it
        directly. The ``query_sql`` connection is closed too, unless
        ``keep_sql`` (the ``query_iceberg`` refresh path, which must not drop
        the served-table copies).
        """
        if not keep_sql:
            self._close_sql_connection()
        con = self._query_con
        self._query_con = None
        self._view_registry = {}
        self._table_locations_seen = None
        if con is not None:
            try:
                con.close()
            except Exception:
                # Best-effort cleanup during teardown/refresh/finalization —
                # a close failure here must never raise out of __del__.
                # (Allowlisted in tests/infra/test_no_swallowed_exceptions.py.)
                logger.debug("query connection close failed", exc_info=True)

    def __del__(self) -> None:
        # getattr guard: if __init__ raised before _query_con was set (e.g. a
        # subclass failing in its own __init__ before calling super()),
        # __del__ must not itself raise an AttributeError during finalization.
        worker = getattr(self, "_sql_worker", None)
        if getattr(self, "_query_con", None) is not None or (worker is not None and worker.alive):
            self.close_query_connection()

    def query_iceberg_simple(
        self,
        table_name: str,
        filters: dict | None = None,
        columns: list[str] | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Query an Iceberg table with simple filters — predicate pushdown.

        The 2026-07-02 technical review M1/W3c: this used to read the
        WHOLE table into Python (``read_with_duckdb``) and filter/limit
        there. It now builds a parameterized SQL statement against the
        cached ``iceberg_scan`` view (see ``_ensure_query_connection``, M6)
        so filtering and limiting happen inside DuckDB — a non-matching
        filter or a small ``limit`` never materializes more than DuckDB
        itself needs to scan.

        ``table_name``/``columns``/filter *keys* are validated against a
        strict identifier pattern (``_IDENT_RE``) before being interpolated
        into SQL; filter *values* are always passed as DuckDB bind
        parameters, never interpolated — adapted from futureproof-data's
        ``_query_engine.py`` (``query_filtered``), which upstreams this exact
        pattern back into the framework.

        Args:
            table_name: Full table name (namespace.table).
            filters: Column-value equality filters (values are bind params).
            columns: Columns to return (empty = all).
            limit: Max rows, pushed into the SQL as ``LIMIT``.

        Returns:
            List of row dicts, or ``[{"error": "..."}]`` on a validation or
            execution failure (matching ``query_iceberg``'s error shape).
        """
        try:
            view_name = self._view_name_for(table_name)
        except ValueError as e:
            return [{"error": str(e)}]
        if table_name.split(".", 1)[0] not in SERVED_NAMESPACES:
            return [{"error": _not_served_error(table_name)}]

        if columns:
            for c in columns:
                if not _IDENT_RE.match(c):
                    return [{"error": f"invalid column identifier: {c!r}"}]

        where_parts: list[str] = []
        params: list[Any] = []
        if filters:
            for col, val in filters.items():
                if not _IDENT_RE.match(col):
                    return [{"error": f"invalid filter column: {col!r}"}]
                where_parts.append(f"{col} = ?")
                params.append(val)
        where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
        select_cols = ", ".join(columns) if columns else "*"
        safe_limit = max(0, int(limit))
        sql = f"SELECT {select_cols} FROM {view_name}{where_clause} LIMIT {safe_limit}"

        try:
            with self._query_lock:
                self._ensure_query_connection()
                if view_name not in self._view_registry:
                    return [{"error": f"Cannot query {table_name}: table not found in catalog"}]
                con = self._query_con
                assert con is not None  # _ensure_query_connection always sets this
                cur = con.execute(sql, params) if params else con.execute(sql)
                rows_raw = cur.fetchall()
                col_names = [d[0] for d in con.description]
        except Exception as e:
            # Any failure here (unknown column, mid-flight table drift, engine
            # error) becomes a structured result — never raises out of an MCP
            # tool handler. (Allowlisted in test_no_swallowed_exceptions.py.)
            return [{"error": f"Cannot query {table_name}: {e}"}]

        return [dict(zip(col_names, row, strict=False)) for row in rows_raw]

    def query_iceberg(self, sql: str) -> list[dict]:
        """Execute read-only SQL against Iceberg tables via DuckDB.

        This is the single choke point for MCP-client data access.  Two
        layers of read-only enforcement protect the host:

        1. ``_validate_read_only_sql`` rejects any statement whose first
           keyword is not in {SELECT, WITH, DESCRIBE, SHOW}, returning a
           structured ``[{"error": "…"}]`` without touching the query
           connection.
        2. ``SET enable_external_access=false`` (DuckDB 1.x pragma) is set on
           the cached connection (see ``_ensure_query_connection``), blocking
           file-system reads and writes even if a statement somehow passed
           the allowlist.

        Unlike round-1, the DuckDB connection is now a PERSISTENT,
        per-instance cache (M6) rather than opened and closed on every call —
        see ``_ensure_query_connection`` for the refresh design. It is closed
        via ``close_query_connection``/``__del__``, not a per-call ``finally``.

        Future RLS filters, entitlement checks, and audit logging inject here.
        """
        # --- Layer 1: allowlist validation (before touching the connection) ---
        rejection = _validate_read_only_sql(sql)
        if rejection is not None:
            logger.warning("query_iceberg rejected SQL: %s", rejection)
            return [{"error": rejection}]

        # --- Layer 2: cached, locked, read-only DuckDB connection ---
        with self._query_lock:
            con = self._ensure_query_connection()

            # Execution of the untrusted statement itself. A bad column / unknown
            # table / type error becomes a structured error result (matching the
            # allowlist-rejection shape) rather than raising out of the tool
            # handler. Genuine bugs surface because we catch only duckdb.Error.
            try:
                result = con.execute(sql).fetchall()
                columns_list = [desc[0] for desc in con.description]
            except duckdb.Error as e:
                logger.warning("query_iceberg execution failed: %s", e)
                return [{"error": f"query failed: {e}"}]

            return [dict(zip(columns_list, row, strict=False)) for row in result]

    # --- Governance metadata ---

    def attach_governance(self, result: dict, table_name: str) -> dict:
        """Attach governance metadata to a tool response.

        Every tool response includes: contract info, DQ status, lineage,
        and last update time. The LLM client can use this to calibrate confidence.
        """
        governance = {"table": table_name}

        try:
            from brightsmith.infra.contract import list_contracts
            for c in list_contracts():
                if c.get("table") == table_name:
                    governance["contract_version"] = c.get("version", "?")
                    governance["contract_status"] = c.get("status", "?")
                    break
        except Exception:
            # Best-effort governance enrichment on a tool response — absence of
            # contract metadata must not fail the response; logged, not silent.
            logger.debug("attach_governance: contract lookup failed for %s", table_name, exc_info=True)

        result["governance"] = governance
        return result

    def enrich_response(self, result: dict, table_name: str) -> dict:
        """Full response enrichment pipeline.

        1. Format values (if formatter configured)
        2. Flag anomalies (if anomaly checker configured)
        3. Attach governance metadata (always)

        This is the recommended wrapper for tool responses. Falls back to
        ``attach_governance()`` behavior when no intelligence layer components
        are configured.
        """
        # Step 1: Format values
        if self.formatter and "data" in result and isinstance(result["data"], list):
            result["data"] = self.formatter.format_rows(result["data"])

        # Step 2: Flag anomalies
        if self.anomaly_checker and "data" in result and isinstance(result["data"], list):
            result["data"] = self.anomaly_checker.check_rows(result["data"])

        # Step 3: Attach governance metadata (always)
        return self.attach_governance(result, table_name)

    # --- Grounding docs ---

    def load_grounding_docs(self, path: str | Path | None = None) -> str:
        """Load grounding documents into a single string.

        Concatenates all .md files in the grounding docs directory.
        """
        docs_path = Path(path) if path else self.grounding_docs_path
        if not docs_path or not docs_path.exists():
            return ""

        parts = []
        for md_file in sorted(docs_path.glob("*.md")):
            parts.append(f"## {md_file.stem}\n\n{md_file.read_text()}")

        return "\n\n---\n\n".join(parts)

    # --- MCP server creation ---

    def create_mcp_server(self):
        """Create and configure an MCP Server instance.

        Returns a configured low-level ``mcp.server.Server`` ready to run. MCP
        Python SDK 2.x: request handlers are passed to the constructor and
        return typed result objects.
        """
        from mcp.server import Server
        from mcp.types import (
            CallToolResult,
            ListResourcesResult,
            ListToolsResult,
            ReadResourceResult,
            Resource,
            TextContent,
            TextResourceContents,
            Tool,
        )

        all_tools = self._all_tools()
        all_resources = self._all_resources()
        tool_handlers = {t.name: t.handler for t in all_tools}
        tool_list = [Tool(name=t.name, description=t.description, input_schema=t.input_schema) for t in all_tools]
        resource_list = [
            Resource(uri=r.uri, name=r.name, description=r.description, mime_type=r.mime_type)
            for r in all_resources
        ]

        def text_result(text: str, is_error: bool = False) -> CallToolResult:
            return CallToolResult(content=[TextContent(type="text", text=text)], is_error=is_error)

        async def handle_list_tools(ctx, params) -> ListToolsResult:
            return ListToolsResult(tools=tool_list)

        async def handle_call_tool(ctx, params) -> CallToolResult:
            handler = tool_handlers.get(params.name)
            if not handler:
                return text_result(json.dumps({"error": f"Unknown tool: {params.name}"}), is_error=True)
            try:
                # Off the event loop, so one slow tool call does not stall the others.
                result = await asyncio.to_thread(handler, params.arguments or {})
            except Exception as e:
                logger.exception("MCP tool %s failed", params.name)
                return text_result(json.dumps({"error": str(e)}), is_error=True)
            return text_result(result if isinstance(result, str) else json.dumps(result, default=str))

        async def handle_list_resources(ctx, params) -> ListResourcesResult:
            return ListResourcesResult(resources=resource_list)

        async def handle_read_resource(ctx, params) -> ReadResourceResult:
            uri = str(params.uri)
            for r in all_resources:
                if r.uri == uri:
                    text = r.handler() if r.handler else ""
                    return ReadResourceResult(contents=[TextResourceContents(uri=uri, mime_type=r.mime_type, text=text)])
            return ReadResourceResult(
                contents=[TextResourceContents(uri=uri, mime_type="text/plain", text=f"Resource not found: {uri}")]
            )

        return Server(
            self.server_name,
            on_list_tools=handle_list_tools,
            on_call_tool=handle_call_tool,
            on_list_resources=handle_list_resources,
            on_read_resource=handle_read_resource,
        )

    async def serve(self) -> None:
        """Start the MCP server in stdio mode."""
        from mcp.server.stdio import stdio_server

        server = self.create_mcp_server()
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())


def _parse_inputs(raw) -> list:
    """A lineage event's input_tables, stored as a JSON array string."""
    if not raw:
        return []
    try:
        return json.loads(raw) if isinstance(raw, str) else list(raw)
    except (json.JSONDecodeError, TypeError):
        return []


def _contract_doc(table_name: str) -> dict:
    """The parsed data contract for ``table_name``, or {} when there is none or it is unreadable."""
    import yaml

    from brightsmith.infra.contract import list_contracts

    for c in list_contracts():
        if c.get("table") != table_name:
            continue
        try:
            doc = yaml.safe_load(Path(c["path"]).read_text())
        except (OSError, yaml.YAMLError):
            # An unreadable contract declares nothing; callers fall back to other evidence.
            logger.debug("contract %s unreadable", c.get("path"), exc_info=True)
            return {}
        return doc if isinstance(doc, dict) else {}
    return {}


def _owning_spec(table_name: str) -> str | None:
    """The spec named by the table's data contract (metadata.spec), as a spec name."""
    spec = (_contract_doc(table_name).get("metadata") or {}).get("spec")
    return Path(spec).stem if spec else None


def _declared_sources(table_name: str) -> list[dict]:
    """The sources the table's contract declares under lineage.sources (tables or config files)."""
    sources = (_contract_doc(table_name).get("lineage") or {}).get("sources") or []
    return [s for s in sources if isinstance(s, dict)]


def _specs_with_rules_on(table_name: str) -> list[str]:
    """Specs whose DQ rules read ``table_name`` (rule files are named for their spec)."""
    import re

    from brightsmith.config import DQ_RULES_DIR

    pattern = re.compile(rf"\b{re.escape(table_name)}\b")
    specs = []
    if DQ_RULES_DIR.exists():
        for f in sorted(DQ_RULES_DIR.glob("*.json")):
            try:
                rules = json.loads(f.read_text()).get("rules", [])
            except (json.JSONDecodeError, OSError, AttributeError):
                continue
            if any(pattern.search(r.get("sql") or "") for r in rules):
                specs.append(f.stem)
    return specs
