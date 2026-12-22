"""The ``query_sql`` tool's parts that are not the server itself.

``query_sql`` (docs/specs/mcp-governed-sql-tool.md) lets an MCP client run
read-only SQL over the served gold tables, each table and column carrying its
semantic-model description as a DuckDB comment.

Containment is by construction, not by filtering SQL text. The served tables
are read in Python, through PyIceberg, and copied into an in-memory DuckDB
connection that never had a directory opened to it: external access off, no
allowed directories, no temp directory, no extension loading, no Python
replacement scans, configuration locked. No statement on that connection can
reach a file, whatever its spelling (a quoted function name, a comment before a
parenthesis, a bare ``FROM '<path>'``). The statement allowlist in
``base_mcp_server`` still refuses anything but SELECT, WITH, DESCRIBE and SHOW.

Untrusted SQL is also bounded: a time limit (the query is interrupted), a
memory limit inside DuckDB, a byte limit on each result, and a byte limit on
everything held for paging.

This module holds the limits, :func:`load_descriptions` (table and column
descriptions from the OSI export, never from a hand-kept list),
:func:`fetch_bounded` and :class:`ResultPager`. The user chose all rows,
paginated, 500 a page (governance/audit-trail/mcp-governed-sql-tool-user-decisions.md):
a query runs once and its result is held, so the pages of one result always
agree even when the SQL has no ORDER BY.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa
import yaml

from brightsmith.infra.governance_stamp import with_flags

PAGE_SIZE = 500
"""Rows per page (user decision 3a)."""

MAX_HELD_RESULTS = 16
"""Results kept for paging at once; the least recently read is dropped first."""

RESULT_TTL_SECONDS = 15 * 60
"""How long a held result can be paged after it was last read."""

MAX_RESULT_BYTES = 256 * 1024 * 1024
"""A result larger than this (in Arrow memory) is refused with a message to
filter or aggregate. This bounds memory, not rows: the page size is separate."""

MAX_HELD_BYTES = 1024 * 1024 * 1024
"""Everything held for paging, across results. Oldest results go first."""

QUERY_TIMEOUT_SECONDS = 30.0
"""A query still running after this is interrupted."""

QUERY_MEMORY_BYTES = 1024 * 1024 * 1024
"""DuckDB's working memory for queries, on top of what the served tables take."""

QUERY_THREADS = 4
"""DuckDB worker threads for the query_sql connection."""

_FETCH_BATCH_ROWS = 10_000


ALLOWED_TABLE_FUNCTIONS = frozenset({
    # The catalog, where the descriptions are.
    "duckdb_columns", "duckdb_tables", "duckdb_views", "duckdb_schemas", "duckdb_types",
    "duckdb_constraints", "duckdb_indexes", "duckdb_keywords", "duckdb_functions",
    "pragma_table_info", "pragma_show",
    # Generators over values in the statement itself.
    "range", "generate_series", "unnest", "repeat", "repeat_row", "json_each", "json_tree",
    "pg_timezone_names", "icu_calendar_names",
})
"""Table functions untrusted SQL may call; any other is refused by name.

DuckDB also registers table functions that run a SQL string (``query``,
``query_table``, ``json_execute_serialized_sql``, whose contents no parse can
see into), change state (``checkpoint``, ``enable_logging``, ...), read files,
or take raw pointers and crash the process on NULL (``pandas_scan``,
``python_map_function``). An allowlist keeps whatever a later DuckDB adds out
too."""


DENIED_SCALAR_FUNCTIONS = frozenset({
    "current_setting", "getvariable", "getenv", "which_secret",
})
"""Scalar functions untrusted SQL may not call. They read the host's configuration
rather than the served tables: ``current_setting('secret_directory')`` gives the
OS user's home path and ``current_setting('TimeZone')`` the machine's zone, which
the ``duckdb_settings()`` refusal alone does not stop (``getenv`` and
``which_secret`` exist only in some builds; listed so a later DuckDB cannot add
them back)."""


def statement_problem(con: Any, sql: str, pointer_functions: frozenset[str]) -> str | None:
    """Why *sql* is refused, from DuckDB's own parse tree, or None.

    The statement is parsed with ``json_serialize_sql`` (parsed, not bound or
    run), so quoting, comments, case, CTEs, subqueries and lambdas do not hide
    a call. Refused: anything but exactly one statement, a table function not in
    :data:`ALLOWED_TABLE_FUNCTIONS`, a function in :data:`DENIED_SCALAR_FUNCTIONS`,
    and any function that takes a pointer.
    """
    import json

    raw = con.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    try:
        tree = json.loads(raw[0]) if raw else {"error": True, "error_message": "no parse"}
    except RecursionError:
        return "SQL rejected: the statement is too deeply nested."
    if tree.get("error"):
        message = str(tree.get("error_message") or "could not parse the statement")
        if "Only SELECT statements" in message:
            return (
                "SQL rejected: this statement form is not supported here (PIVOT is one). "
                "Use conditional aggregation instead, for example sum(x) FILTER (WHERE y = 'a')."
            )
        return f"SQL rejected: {message}"
    if len(tree.get("statements") or []) != 1:
        return "SQL rejected: send exactly one statement."
    table_functions: set[str] = set()
    all_functions: set[str] = set()
    _collect_functions(tree, table_functions, all_functions)
    for name in sorted(all_functions & (pointer_functions | DENIED_SCALAR_FUNCTIONS)):
        return f"SQL rejected: {name}() is not available here."
    for name in sorted(table_functions - ALLOWED_TABLE_FUNCTIONS):
        return (
            f"SQL rejected: the table function {name}() is not available here. Query the served "
            "tables by name (SELECT * FROM gold.<table>); the list is in duckdb_tables()."
        )
    return None


def _collect_functions(node: Any, table_functions: set[str], all_functions: set[str]) -> None:
    """Every function name in a parse tree, and separately the names called as
    table functions (a TABLE_FUNCTION ref's own function, not its arguments).
    Iterative, so a deeply nested statement cannot exhaust the Python stack."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get("type") == "TABLE_FUNCTION" and isinstance(item.get("function"), dict):
                name = item["function"].get("function_name")
                if isinstance(name, str):
                    table_functions.add(name.lower())
            name = item.get("function_name")
            if isinstance(name, str):
                all_functions.add(name.lower())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


class SQLToolError(ValueError):
    """The semantic model the descriptions come from is unreadable or malformed."""


class ResultTooLarge(Exception):
    """A query's result is over :data:`MAX_RESULT_BYTES`."""


@dataclass(frozen=True)
class TableDescription:
    description: str
    columns: dict[str, str]


def load_descriptions(path: Path) -> dict[str, TableDescription]:
    """``namespace.table`` → its description and column descriptions, from the OSI export.

    A missing file gives an empty map: the tool still works, without comments,
    and says so in its description. A file that exists but cannot be read, or
    whose shape is wrong anywhere, raises :class:`SQLToolError`.
    """
    if not path.exists():
        return {}
    try:
        doc = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise SQLToolError(f"semantic model {path} is unreadable: {e}") from e
    model = doc.get("semantic_model") if isinstance(doc, dict) else None
    datasets = model.get("datasets") if isinstance(model, dict) else None
    if not isinstance(datasets, list):
        raise SQLToolError(f"semantic model {path} has no semantic_model.datasets list")

    out: dict[str, TableDescription] = {}
    for dataset in datasets:
        if not isinstance(dataset, dict):
            raise SQLToolError(f"semantic model {path} has a dataset that is not a mapping")
        name = dataset.get("name", "?")
        table = _dataset_table(dataset)
        if table is None:
            raise SQLToolError(
                f"semantic model {path}: dataset {name!r} has source {dataset.get('source')!r}, "
                "not <project>.<namespace>.<table>"
            )
        fields = dataset.get("fields") or []
        if not isinstance(fields, list):
            raise SQLToolError(f"semantic model {path}: dataset {name!r} fields is not a list")
        columns: dict[str, str] = {}
        for field in fields:
            if not isinstance(field, dict) or not field.get("name"):
                raise SQLToolError(f"semantic model {path}: dataset {name!r} has a field with no name")
            text = with_flags(str(field.get("description") or ""), _brightsmith_extension(path, name, field))
            if text:
                columns[str(field["name"])] = text
        out[table] = TableDescription(description=str(dataset.get("description") or "").strip(), columns=columns)
    return out


def _brightsmith_extension(path: Path, dataset: str, field: dict) -> dict:
    """A field's brightsmith custom extension (business_term_id, is_cde, is_pii;
    see osi._field_from_column), or ``{}``. One that cannot be parsed raises."""
    extensions = field.get("custom_extensions") or []
    if not isinstance(extensions, list):
        raise SQLToolError(f"semantic model {path}: dataset {dataset!r} field {field['name']!r} "
                           "custom_extensions is not a list")
    for ext in extensions:
        if isinstance(ext, dict) and ext.get("vendor_name") == "brightsmith":
            try:
                data = json.loads(ext.get("data") or "{}")
            except (TypeError, ValueError) as e:
                raise SQLToolError(f"semantic model {path}: dataset {dataset!r} field {field['name']!r} "
                                   f"has an unreadable brightsmith extension: {e}") from e
            if not isinstance(data, dict):
                raise SQLToolError(f"semantic model {path}: dataset {dataset!r} field {field['name']!r} "
                                   "brightsmith extension is not an object")
            return data
    return {}


def _dataset_table(dataset: dict) -> str | None:
    """The ``namespace.table`` an OSI dataset describes, from its ``source``
    (``project.namespace.table``, see osi._dataset_from_contract)."""
    parts = str(dataset.get("source") or "").split(".")
    if len(parts) < 2 or not all(parts[-2:]):
        return None
    return f"{parts[-2]}.{parts[-1]}"


def sql_string(text: str) -> str:
    """A SQL string literal for *text* (COMMENT ON takes no bind parameters)."""
    return "'" + text.replace("'", "''") + "'"


def sql_identifier(name: str) -> str:
    """A quoted SQL identifier for *name*."""
    return '"' + name.replace('"', '""') + '"'


def fetch_bounded(reader: pa.RecordBatchReader, max_bytes: int) -> pa.Table:
    """Read a whole result, raising :class:`ResultTooLarge` past *max_bytes*."""
    batches: list[pa.RecordBatch] = []
    size = 0
    for batch in reader:
        size += batch.nbytes
        if size > max_bytes:
            raise ResultTooLarge(size)
        batches.append(batch)
    return pa.Table.from_batches(batches, schema=reader.schema)


# ---------------------------------------------------------------------------
# Paging
# ---------------------------------------------------------------------------


@dataclass
class _Held:
    table: pa.Table
    last_read: float


class ResultPager:
    """Holds query results and hands them out a page at a time by cursor.

    A cursor is ``<result id>:<offset>``. The result id is random, so one
    client cannot guess another's cursor. A held result expires
    *ttl_seconds* after it was last read; at most *max_held* results and
    *max_held_bytes* are held, the least recently read dropped first. A result
    that fits on one page is never held. A page can be asked for again, as a
    client retrying after a lost response would, until its result expires.
    """

    def __init__(
        self,
        page_size: int = PAGE_SIZE,
        max_held: int = MAX_HELD_RESULTS,
        ttl_seconds: float = RESULT_TTL_SECONDS,
        max_held_bytes: int = MAX_HELD_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.page_size = page_size
        self.max_held = max_held
        self.ttl_seconds = ttl_seconds
        self.max_held_bytes = max_held_bytes
        self._clock = clock
        self._held: OrderedDict[str, _Held] = OrderedDict()
        self._lock = threading.Lock()

    def first_page(self, table: pa.Table) -> dict[str, Any]:
        """Page one of a new result, holding the rest when there is more."""
        result_id = None
        if table.num_rows > self.page_size:
            result_id = secrets.token_hex(8)
            with self._lock:
                self._expire()
                self._held[result_id] = _Held(table, self._clock())
                while self._held and (
                    len(self._held) > self.max_held or self._held_bytes() > self.max_held_bytes
                ):
                    self._held.popitem(last=False)
        return self._page(result_id, table, 0)

    def page(self, cursor: str) -> dict[str, Any]:
        """The page a cursor points at, or an error saying to run the query again."""
        result_id, sep, offset_text = str(cursor).partition(":")
        if not sep or not offset_text.isdigit():
            return {"error": f"Invalid cursor {cursor!r}. Pass the next_cursor value from the previous page."}
        with self._lock:
            self._expire()
            held = self._held.get(result_id)
            if held is None:
                return {
                    "error": (
                        "This cursor has expired or is unknown. Results are kept "
                        f"{self.ttl_seconds / 60:.0f} minutes after their last page was read; "
                        "run the query again."
                    )
                }
            held.last_read = self._clock()
            self._held.move_to_end(result_id)
        offset = int(offset_text)
        if offset >= held.table.num_rows:
            return {"error": f"Cursor offset {offset} is past the end of the result ({held.table.num_rows} rows)."}
        return self._page(result_id, held.table, offset)

    def _page(self, result_id: str | None, table: pa.Table, offset: int) -> dict[str, Any]:
        end = offset + self.page_size
        more = end < table.num_rows
        chunk = table.slice(offset, self.page_size)
        columns = [col.to_pylist() for col in chunk.columns]
        rows = [list(r) for r in zip(*columns, strict=True)] if columns else []
        return {
            "columns": list(table.column_names),
            "rows": rows,
            "row_count": table.num_rows,
            "offset": offset,
            "next_cursor": f"{result_id}:{end}" if more else None,
        }

    def _held_bytes(self) -> int:
        return sum(h.table.nbytes for h in self._held.values())

    def _expire(self) -> None:
        now = self._clock()
        for key in [k for k, h in self._held.items() if now - h.last_read > self.ttl_seconds]:
            del self._held[key]
