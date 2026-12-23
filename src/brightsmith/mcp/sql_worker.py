"""query_sql's worker process: the only place untrusted SQL runs.

The served-table copies and the locked DuckDB connection live in a child
process (user decision 5, governance/audit-trail/mcp-governed-sql-tool-user-decisions.md).
The server sends it one statement at a time and waits until the deadline plus
:data:`KILL_GRACE_SECONDS`. Inside, a timer interrupts a statement that is
executing or streaming; one that is still being planned cannot be
interrupted (DuckDB checks only once execution starts), so the server kills
the process instead and starts a fresh one on the next call. A crash in the
child, however caused, ends that call with an error and leaves the server
running.

What the child does is :func:`build_connection` (the containment described
in :mod:`brightsmith.mcp.sql_tool`) and :func:`run_statement`. Both are plain
functions, so tests can exercise the connection in-process.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any

import duckdb
import pyarrow as pa

from brightsmith.mcp.sql_tool import (
    ResultTooLarge,
    TableDescription,
    fetch_bounded,
    sql_identifier,
    sql_string,
    statement_problem,
)

logger = logging.getLogger(__name__)

KILL_GRACE_SECONDS = 5.0
"""How long past the query deadline the server waits before killing the worker."""

LOAD_TIMEOUT_SECONDS = 600.0
"""How long the worker may take to copy the served tables."""

KILLS_BEFORE_COOLDOWN = 3
"""Deadline kills within :data:`KILL_WINDOW_SECONDS` that start a cooldown."""

KILL_WINDOW_SECONDS = 300.0

COOLDOWN_SECONDS = 60.0
"""After repeated kills, new statements are refused this long, so a client
sending statement after statement that must be killed cannot make the server
re-copy the served tables over and over."""


@dataclass(frozen=True)
class ServedTable:
    """One table to copy into the worker. Its metadata location was checked by
    the server (``_load_trusted_tables``: a trusted warehouse only)."""

    namespace: str
    table: str
    metadata_location: str
    description: TableDescription | None


@dataclass(frozen=True)
class Limits:
    timeout_seconds: float
    max_result_bytes: int
    fetch_batch_rows: int


def build_connection(
    tables: list[ServedTable], memory_bytes: int, threads: int
) -> tuple[duckdb.DuckDBPyConnection, frozenset[str], list[str]]:
    """The locked connection holding copies of *tables*; also the names of the
    functions that take pointers, and the tables that could not be read.

    Each table is read through PyIceberg from its metadata file and copied into
    an in-memory connection that never opens a directory: external access off,
    no allowed directories, no temp directory, no extension loading, no Python
    replacement scans. Then the comments, ``gold`` as the default schema, a
    memory limit, and the configuration lock.
    """
    from pyiceberg.table import StaticTable

    con = duckdb.connect(config={
        "threads": threads,
        "temp_directory": "",
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "python_enable_replacements": False,
    })
    skipped: list[str] = []
    try:
        # No progress bar: it prints to stdout (fd 1 is devnull here anyway).
        con.execute("SET enable_progress_bar = false")
        con.execute("SET allowed_directories = []")
        con.execute("SET enable_external_access = false")
        try:  # now() and timestamptz values must not show the machine's zone (needs ICU; absent, there is none)
            con.execute("SET TimeZone = 'UTC'")
        except duckdb.Error:
            pass
        for ns in sorted({t.namespace for t in tables}):
            con.execute(f"CREATE SCHEMA IF NOT EXISTS {sql_identifier(ns)}")
        for t in tables:
            target = f"{sql_identifier(t.namespace)}.{sql_identifier(t.table)}"
            try:
                data = StaticTable.from_metadata(t.metadata_location).scan().to_arrow()
            except OSError as e:
                skipped.append(f"{t.namespace}.{t.table}: {e}")
                continue
            con.register("_brightsmith_load", data)
            try:
                con.execute(f"CREATE TABLE {target} AS SELECT * FROM _brightsmith_load")
            finally:
                con.unregister("_brightsmith_load")
            del data
            _comment_table(con, t)
        if any(t.namespace == "gold" for t in tables):
            # SHOW TABLES and unqualified names resolve to gold, not the empty main schema.
            con.execute("USE gold")
        pointer_rows = con.execute(
            "SELECT DISTINCT lower(function_name) FROM duckdb_functions() "
            "WHERE list_contains(parameter_types, 'POINTER')"
        ).fetchall()
        used = con.execute("SELECT coalesce(sum(memory_usage_bytes), 0) FROM duckdb_memory()").fetchone()
        limit_mib = ((used[0] if used else 0) + memory_bytes) // (1024 * 1024) + 1
        con.execute(f"SET memory_limit = '{int(limit_mib)}MiB'")
        con.execute("SET lock_configuration = true")
    except BaseException:
        con.close()
        raise
    return con, frozenset(r[0] for r in pointer_rows), skipped


def _comment_table(con: duckdb.DuckDBPyConnection, t: ServedTable) -> None:
    if t.description is None:
        return
    target = f"{sql_identifier(t.namespace)}.{sql_identifier(t.table)}"
    if t.description.description:
        con.execute(f"COMMENT ON TABLE {target} IS {sql_string(t.description.description)}")
    present = {
        r[0] for r in con.execute(
            "SELECT column_name FROM duckdb_columns() WHERE schema_name = ? AND table_name = ?",
            [t.namespace, t.table],
        ).fetchall()
    }
    for column, text in sorted(t.description.columns.items()):
        if column in present:
            con.execute(f"COMMENT ON COLUMN {target}.{sql_identifier(column)} IS {sql_string(text)}")


def stopped_message(timeout_seconds: float) -> str:
    return (
        f"query stopped: still running after {timeout_seconds:.0f} seconds. "
        "Filter or aggregate earlier, avoid an unbounded join, or simplify deeply nested subqueries."
    )


def run_statement(
    con: duckdb.DuckDBPyConnection, pointer_functions: frozenset[str], sql: str, limits: Limits
) -> dict[str, Any]:
    """``{"table": pa.Table}`` or ``{"error": message}`` for one statement.

    The statement is checked on its parse tree first. A timer interrupts it
    after ``limits.timeout_seconds``, whether it is executing or streaming rows.
    """
    problem = statement_problem(con, sql, pointer_functions)
    if problem is not None:
        return {"error": problem}
    timed_out = threading.Event()

    def stop() -> None:
        timed_out.set()
        con.interrupt()

    timer = threading.Timer(limits.timeout_seconds, stop)
    timer.start()
    try:
        reader = con.execute(sql).to_arrow_reader(limits.fetch_batch_rows)
        return {"table": fetch_bounded(reader, limits.max_result_bytes)}
    except ResultTooLarge:
        return {
            "error": (
                f"The result is over {limits.max_result_bytes // (1024 * 1024)} MB, too large to hold "
                "for paging. Filter or aggregate in SQL."
            )
        }
    except (duckdb.Error, OSError, pa.ArrowException) as e:
        if timed_out.is_set():
            return {"error": stopped_message(limits.timeout_seconds)}
        return {"error": f"query failed: {e}"}
    finally:
        timer.cancel()


def _isolate_from_parent() -> None:
    """Keep the child off the server's stdout and alive no longer than the server.

    The server's stdout is the MCP JSON-RPC stream: any byte the child (DuckDB,
    a library, a stray print) writes there corrupts it, so fd 1 goes to devnull
    and Python's stdout to stderr. And a child busy in a statement only reads
    its pipe between statements, so a watcher thread exits the process as soon
    as the parent is gone, however the parent died.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.close(devnull)
    sys.stdout = sys.stderr
    parent = mp.parent_process()
    if parent is not None:
        from multiprocessing.connection import wait

        def watch() -> None:
            wait([parent.sentinel])
            os._exit(1)

        threading.Thread(target=watch, daemon=True, name="parent-watch").start()


def _worker_main(conn: Connection) -> None:
    """The child's loop: ``load``, ``query`` or ``close`` messages, one reply each."""
    _isolate_from_parent()
    con: duckdb.DuckDBPyConnection | None = None
    pointers: frozenset[str] = frozenset()
    while True:
        try:
            message = conn.recv()
        except EOFError:
            break
        kind = message[0]
        if kind == "close":
            break
        if kind == "load":
            _, tables, memory_bytes, threads = message
            if con is not None:
                con.close()
                con = None
            try:
                con, pointers, skipped = build_connection(tables, memory_bytes, threads)
                conn.send(("ready", skipped))
            except (duckdb.Error, OSError, ValueError) as e:
                conn.send(("error", f"could not load the served tables: {e}"))
        elif kind == "query":
            _, sql, limits = message
            if con is None:
                conn.send(("result", {"error": "query_sql is not loaded"}))
            else:
                conn.send(("result", run_statement(con, pointers, sql, limits)))
    if con is not None:
        con.close()


class WorkerError(RuntimeError):
    """The worker could not load the served tables, or died while loading them."""


class SQLWorker:
    """The server's handle on the worker process. Not thread-safe: the server
    calls it under its own query_sql lock."""

    def __init__(self) -> None:
        self._ctx = mp.get_context("spawn")
        self._proc: Any = None
        self._conn: Connection | None = None
        self.loads = 0
        """How many times the served tables were copied (tests watch this)."""
        self._kill_times: deque[float] = deque()

    def cooldown_remaining(self) -> float:
        """Seconds left before new statements are accepted again, after
        :data:`KILLS_BEFORE_COOLDOWN` deadline kills in a short window."""
        now = time.monotonic()
        while self._kill_times and now - self._kill_times[0] > KILL_WINDOW_SECONDS:
            self._kill_times.popleft()
        if len(self._kill_times) < KILLS_BEFORE_COOLDOWN:
            return 0.0
        return max(0.0, self._kill_times[-1] + COOLDOWN_SECONDS - now)

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def load(self, tables: list[ServedTable], memory_bytes: int, threads: int) -> list[str]:
        """Copy *tables* into the worker, starting one if needed. Returns the
        tables it could not read. Raises :class:`WorkerError`."""
        if not self.alive:
            self._start()
        assert self._conn is not None
        try:
            self._conn.send(("load", tables, memory_bytes, threads))
            if not self._conn.poll(LOAD_TIMEOUT_SECONDS):
                self.kill()
                raise WorkerError(f"loading the served tables took longer than {LOAD_TIMEOUT_SECONDS:.0f} seconds")
            kind, payload = self._conn.recv()
        except (EOFError, OSError) as e:
            code = self._exitcode()
            self.kill()
            raise WorkerError(f"the query process ended while loading the served tables (exit code {code})") from e
        if kind != "ready":
            raise WorkerError(str(payload))
        self.loads += 1
        return list(payload)

    def query(self, sql: str, limits: Limits) -> dict[str, Any]:
        """Run one statement. A worker that misses the deadline is killed."""
        if not self.alive or self._conn is None:
            return {"error": "query failed: the query process is not running"}
        try:
            self._conn.send(("query", sql, limits))
            if not self._conn.poll(limits.timeout_seconds + KILL_GRACE_SECONDS):
                self.kill()
                self._kill_times.append(time.monotonic())
                return {"error": stopped_message(limits.timeout_seconds)}
            _, result = self._conn.recv()
            return result
        except (EOFError, OSError):
            code = self._exitcode()
            self.kill()
            logger.warning("query_sql: the query process ended during a statement (exit code %s)", code)
            return {
                "error": (
                    f"query failed: the query process ended while running this statement (exit code {code}). "
                    "The server is still running; the next call starts a new one."
                )
            }

    def close(self) -> None:
        """Stop the worker, politely and then by force."""
        if self._conn is not None and self.alive:
            try:
                self._conn.send(("close",))
            except OSError:
                logger.debug("query_sql: close message not delivered", exc_info=True)
            self._proc.join(2)
        self.kill()

    def kill(self) -> None:
        proc, conn = self._proc, self._conn
        self._proc, self._conn = None, None
        if proc is not None:
            if proc.is_alive():
                proc.kill()
            proc.join(5)
        if conn is not None:
            conn.close()

    def _start(self) -> None:
        self.kill()
        parent, child = self._ctx.Pipe()
        proc = self._ctx.Process(target=_worker_main, args=(child,), daemon=True, name="brightsmith-query-sql")
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent

    def _exitcode(self) -> int | None:
        if self._proc is None:
            return None
        self._proc.join(1)
        return self._proc.exitcode
