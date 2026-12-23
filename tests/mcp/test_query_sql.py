"""query_sql: read-only SQL over the served tables (docs/specs/mcp-governed-sql-tool.md).

Synthetic fixtures only: made-up gold tables in a temporary warehouse, and a
made-up OSI semantic model describing them.
"""

from __future__ import annotations

import pyarrow as pa
import pytest
import yaml

from brightsmith.mcp import sql_tool
from brightsmith.mcp.base_mcp_server import BaseMCPServer
from brightsmith.mcp.sql_tool import ResultPager, SQLToolError, load_descriptions


def _make_tables(warehouse_path, catalog_path, widget_rows: int = 3):
    from pyiceberg.schema import Schema
    from pyiceberg.types import IntegerType, NestedField, StringType

    from brightsmith.infra.iceberg_setup import append_data, get_catalog, get_or_create_table

    catalog = get_catalog(warehouse_path, catalog_path)
    schema = Schema(
        NestedField(1, "id", IntegerType(), required=True),
        NestedField(2, "name", StringType(), required=True),
    )
    widgets = get_or_create_table(catalog, "gold", "widgets", schema)
    append_data(widgets, [{"id": i, "name": f"w{i}"} for i in range(widget_rows)], strict=False)
    hidden = get_or_create_table(catalog, "gold", "hidden", schema)
    append_data(hidden, [{"id": 99, "name": "secret"}], strict=False)
    staged = get_or_create_table(catalog, "silver", "staged", schema)
    append_data(staged, [{"id": 7, "name": "internal"}], strict=False)
    return catalog


def _write_osi(project_root, datasets):
    path = project_root / "governance" / "semantic-model.osi.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": "1.0", "semantic_model": {"name": "t", "datasets": datasets}}))
    return path


WIDGETS_DATASET = {
    "name": "widgets",
    "source": "proj.gold.widgets",
    "description": "One row per widget the shop sells.",
    "fields": [
        {"name": "id", "description": "The widget's number."},
        {"name": "name", "description": "What the widget is called, it's 'quoted'."},
        {"name": "not_a_column", "description": "Described but absent from the table."},
    ],
}


@pytest.fixture
def built(project):
    """The worker's locked connection, built in this process so tests can run
    statements on it directly, past the server's checks."""
    from brightsmith.infra.iceberg_setup import get_catalog
    from brightsmith.mcp.sql_worker import ServedTable, build_connection

    _, warehouse, catalog_path = project
    meta = get_catalog(warehouse, catalog_path).load_table("gold.widgets").metadata_location
    con, pointers, skipped = build_connection(
        [ServedTable("gold", "widgets", meta, None)], sql_tool.QUERY_MEMORY_BYTES, sql_tool.QUERY_THREADS
    )
    assert skipped == []
    yield con
    con.close()


class OnlyWidgets(BaseMCPServer):
    def served_sql_tables(self):
        return ["gold.widgets"]


@pytest.fixture
def project(tmp_path, monkeypatch):
    from brightsmith import config

    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    warehouse, catalog = tmp_path / "warehouse", tmp_path / "catalog.db"
    _make_tables(warehouse, catalog)
    _write_osi(tmp_path, [WIDGETS_DATASET])
    return tmp_path, warehouse, catalog


def _server(project, cls=BaseMCPServer, **kwargs):
    _, warehouse, catalog = project
    server = cls(warehouse_path=warehouse, catalog_path=catalog, sql_tool=True, **kwargs)
    return server


def _names(result):
    return sorted(row[0] for row in result["rows"])


class TestListing:
    def test_off_by_default_without_a_manifest(self, tmp_path, monkeypatch):
        from brightsmith import config

        monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
        server = BaseMCPServer(warehouse_path=tmp_path / "w", catalog_path=tmp_path / "c.db")
        assert "query_sql" not in [t.name for t in server._all_tools()]

    def test_manifest_opt_in_lists_it(self, project):
        root, warehouse, catalog = project
        (root / "domain").mkdir()
        (root / "domain" / "manifest.yaml").write_text("domain:\n  name: test\nmcp:\n  sql_tool: true\n")
        server = BaseMCPServer(warehouse_path=warehouse, catalog_path=catalog)
        assert "query_sql" in [t.name for t in server._all_tools()]

    def test_manifest_false_leaves_it_out(self, project):
        root, warehouse, catalog = project
        (root / "domain").mkdir()
        (root / "domain" / "manifest.yaml").write_text("domain:\n  name: test\nmcp:\n  sql_tool: false\n")
        server = BaseMCPServer(warehouse_path=warehouse, catalog_path=catalog)
        assert "query_sql" not in [t.name for t in server._all_tools()]

    def test_manifest_non_boolean_raises(self, project):
        root, warehouse, catalog = project
        (root / "domain").mkdir()
        (root / "domain" / "manifest.yaml").write_text("domain:\n  name: test\nmcp:\n  sql_tool: 'yes'\n")
        server = BaseMCPServer(warehouse_path=warehouse, catalog_path=catalog)
        with pytest.raises(ValueError, match="sql_tool must be true or false"):
            server._all_tools()

    def test_description_lists_served_tables_with_descriptions(self, project):
        server = _server(project, OnlyWidgets)
        tool = next(t for t in server._all_tools() if t.name == "query_sql")
        assert "- gold.widgets: One row per widget the shop sells." in tool.description
        assert "gold.hidden" not in tool.description
        assert "duckdb_columns()" in tool.description
        # WP-1: no preference between SQL and domain tools in this wording.
        assert "prefer" not in tool.description.lower()
        assert "instead of" not in tool.description.lower()

    def test_description_says_when_no_semantic_model(self, project):
        root, _, _ = project
        (root / "governance" / "semantic-model.osi.yaml").unlink()
        server = _server(project)
        tool = next(t for t in server._all_tools() if t.name == "query_sql")
        assert "No descriptions are attached" in tool.description


class TestCatalogAndComments:
    def test_comments_visible_in_catalog(self, project):
        server = _server(project)
        result = server._handle_query_sql({
            "sql": "SELECT column_name, comment FROM duckdb_columns() "
                   "WHERE schema_name = 'gold' AND table_name = 'widgets' ORDER BY column_name"
        })
        assert result["rows"] == [
            ["id", "The widget's number."],
            ["name", "What the widget is called, it's 'quoted'."],
        ]
        tables = server._handle_query_sql({
            "sql": "SELECT table_name, comment FROM duckdb_tables() WHERE schema_name = 'gold'"
        })
        assert ["widgets", "One row per widget the shop sells."] in tables["rows"]

    def test_default_serves_every_gold_table_and_no_silver(self, project):
        server = _server(project)
        result = server._handle_query_sql({
            "sql": "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE NOT internal"
        })
        assert _names(result) == ["gold.hidden", "gold.widgets"]

    def test_non_served_table_is_invisible_not_refused(self, project):
        server = _server(project, OnlyWidgets)
        listed = server._handle_query_sql({
            "sql": "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE NOT internal"
        })
        assert _names(listed) == ["gold.widgets"]
        result = server._handle_query_sql({"sql": "SELECT * FROM gold.hidden"})
        assert "does not exist" in result["error"]
        assert "secret" not in str(result)

    def test_reads_rows_of_a_served_table(self, project):
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT id, name FROM gold.widgets ORDER BY id"})
        assert result == {
            "columns": ["id", "name"],
            "rows": [[0, "w0"], [1, "w1"], [2, "w2"]],
            "row_count": 3,
            "offset": 0,
            "next_cursor": None,
        }

    def test_semantic_model_change_rebuilds_comments(self, project):
        root, _, _ = project
        server = _server(project)
        sql = ("SELECT comment FROM duckdb_columns() WHERE schema_name = 'gold' "
               "AND table_name = 'widgets' AND column_name = 'id'")
        assert server._handle_query_sql({"sql": sql})["rows"] == [["The widget's number."]]
        changed = dict(WIDGETS_DATASET, fields=[{"name": "id", "description": "Renumbered in 2026."}])
        _write_osi(root, [changed])
        assert server._handle_query_sql({"sql": sql})["rows"] == [["Renumbered in 2026."]]

    def test_catalog_change_is_seen(self, project):
        _, warehouse, catalog_path = project
        from brightsmith.infra.iceberg_setup import append_data, get_catalog

        server = _server(project)
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[3]]
        widgets = get_catalog(warehouse, catalog_path).load_table("gold.widgets")
        append_data(widgets, [{"id": 3, "name": "w3"}], strict=False)
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[4]]

    def test_malformed_semantic_model_is_an_error_not_a_crash(self, project):
        root, _, _ = project
        (root / "governance" / "semantic-model.osi.yaml").write_text("semantic_model: [unclosed")
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT 1"})
        assert result["error"].startswith("query_sql is unavailable: semantic model")

    def test_served_table_outside_served_namespaces_raises(self, project):
        class Leaky(BaseMCPServer):
            def served_sql_tables(self):
                return ["silver.staged"]

        server = _server(project, Leaky)
        with pytest.raises(ValueError, match="not in a served namespace"):
            server._handle_query_sql({"sql": "SELECT 1"})


FILE_FORMS = [
    "SELECT * FROM read_csv('/etc/hosts')",
    'SELECT * FROM "read_parquet"(\'{data}\')',
    "SELECT * FROM read_parquet/**/('{data}')",
    "SELECT * FROM '{meta}'",
    "SELECT count(*) FROM '{data}'",
    "DESCRIBE SELECT * FROM '{data}'",
    "SELECT * FROM glob('{data}')",
    "SELECT * FROM iceberg_scan('{meta}')",
    'SELECT * FROM "query"(\'SELECT * FROM \'\'{data}\'\' \')',
]


class TestReadOnly:
    @pytest.mark.parametrize("sql", [
        "INSERT INTO gold.widgets VALUES (5, 'x')",
        "DELETE FROM gold.widgets",
        "CREATE TABLE t AS SELECT 1",
        "COPY (SELECT 1) TO 'out.csv'",
        "ATTACH 'other.db'",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access=true",
        "SELECT 1; DROP VIEW gold.widgets",
    ])
    def test_statement_rejected(self, project, sql):
        server = _server(project)
        result = server._handle_query_sql({"sql": sql})
        assert result["error"].startswith("SQL rejected")
        still = server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})
        assert still["rows"] == [[3]]

    @staticmethod
    def _paths(project, table):
        from pathlib import Path

        from brightsmith.infra.iceberg_setup import get_catalog

        _, warehouse, catalog_path = project
        meta = get_catalog(warehouse, catalog_path).load_table(table).metadata_location
        root = Path(meta).parent.parent
        return meta, str(root / "data" / "*.parquet")

    @pytest.mark.parametrize("form", FILE_FORMS)
    @pytest.mark.parametrize("table", ["gold.widgets", "gold.hidden", "silver.staged"])
    def test_no_spelling_reads_a_file(self, project, form, table):
        """Served or not, no table's files are readable from query_sql:
        the connection never opened a directory (review finding 1)."""
        meta, data = self._paths(project, table)
        server = _server(project, OnlyWidgets)
        result = server._handle_query_sql({"sql": form.format(meta=meta, data=data)})
        assert "error" in result, f"{form} on {table} returned {result}"
        assert "rows" not in result
        # Refused for the right reason, not because a path was wrong.
        assert any(k in result["error"] for k in ("SQL rejected", "Permission Error", "not in the catalog")), (
            result["error"]
        )

    @pytest.mark.parametrize("form", FILE_FORMS)
    def test_connection_alone_reads_no_file(self, project, built, form):
        """Defence in depth: past the parse-tree check, the connection itself
        still reads no file, served table or not."""
        import duckdb

        meta, data = self._paths(project, "gold.widgets")
        with pytest.raises(duckdb.Error) as exc:
            built.execute(form.format(meta=meta, data=data)).fetchall()
        assert "Permission Error" in str(exc.value) or "not in the catalog" in str(exc.value), str(exc.value)

    def test_no_directory_is_open(self, built):
        # Read on the worker's own connection: query_sql refuses current_setting() itself (TestHostConfiguration).
        row = built.execute(
            "SELECT current_setting('allowed_directories'), current_setting('temp_directory'), "
            "current_setting('enable_external_access')"
        ).fetchone()
        assert list(row) == [[], "", False]

    def test_no_table_sql_carries_a_path(self, project):
        _, warehouse, _ = project
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT sql FROM duckdb_tables() WHERE NOT internal"})
        assert result["rows"] and all(str(warehouse) not in row[0] for row in result["rows"])

    def test_server_python_objects_are_unreachable(self, project):
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT * FROM server"})
        assert "does not exist" in result["error"]

    def test_configuration_locked(self, built):
        import duckdb

        with pytest.raises(duckdb.Error):
            built.execute("SET enable_external_access=true")


class TestPaging:
    def test_pages_cover_every_row_once(self, tmp_path, monkeypatch):
        from brightsmith import config

        monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
        warehouse, catalog = tmp_path / "warehouse", tmp_path / "catalog.db"
        _make_tables(warehouse, catalog, widget_rows=1203)
        server = BaseMCPServer(warehouse_path=warehouse, catalog_path=catalog, sql_tool=True)

        first = server._handle_query_sql({"sql": "SELECT id FROM gold.widgets"})
        assert first["row_count"] == 1203 and len(first["rows"]) == 500 and first["offset"] == 0
        second = server._handle_query_sql({"cursor": first["next_cursor"]})
        assert second["offset"] == 500 and len(second["rows"]) == 500
        third = server._handle_query_sql({"cursor": second["next_cursor"]})
        assert third["offset"] == 1000 and len(third["rows"]) == 203 and third["next_cursor"] is None
        ids = [r[0] for page in (first, second, third) for r in page["rows"]]
        assert sorted(ids) == list(range(1203))

    def test_sql_and_cursor_together_is_an_error(self, project):
        server = _server(project)
        assert "not both" in server._handle_query_sql({"sql": "SELECT 1", "cursor": "a:500"})["error"]

    def test_malformed_query_returns_duckdb_message(self, project):
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT no_such_column FROM gold.widgets"})
        assert set(result) == {"error"}
        assert result["error"].startswith("query failed:") and "no_such_column" in result["error"]
        assert "Traceback" not in result["error"]

    def test_empty_sql_is_an_error(self, project):
        server = _server(project)
        assert server._handle_query_sql({})["error"] == "SQL rejected: empty statement."


def _t(*values, name="a"):
    return pa.table({name: list(values)})


class TestResultPager:
    def test_small_result_is_not_held(self):
        pager = ResultPager(page_size=2)
        page = pager.first_page(_t(1, 2))
        assert page["next_cursor"] is None and pager._held == {}

    def test_expired_cursor_says_run_again(self):
        now = [0.0]
        pager = ResultPager(page_size=1, ttl_seconds=60, clock=lambda: now[0])
        cursor = pager.first_page(_t(1, 2))["next_cursor"]
        now[0] = 61
        assert "run the query again" in pager.page(cursor)["error"]

    def test_reading_a_page_keeps_it_alive(self):
        now = [0.0]
        pager = ResultPager(page_size=1, ttl_seconds=60, clock=lambda: now[0])
        cursor = pager.first_page(_t(1, 2, 3))["next_cursor"]
        now[0] = 50
        nxt = pager.page(cursor)["next_cursor"]
        now[0] = 100
        assert pager.page(nxt)["rows"] == [[3]]

    def test_last_page_can_be_asked_for_again(self):
        """A client retrying after a lost response gets the same last page (finding 6)."""
        pager = ResultPager(page_size=2)
        last = pager.first_page(_t(1, 2, 3))["next_cursor"]
        assert pager.page(last)["rows"] == [[3]]
        assert pager.page(last)["rows"] == [[3]]

    def test_oldest_result_dropped_past_the_count_limit(self):
        pager = ResultPager(page_size=1, max_held=2)
        cursors = [pager.first_page(_t(i, i))["next_cursor"] for i in range(3)]
        assert "expired or is unknown" in pager.page(cursors[0])["error"]
        assert pager.page(cursors[2])["rows"] == [[2]]

    def test_oldest_result_dropped_past_the_byte_limit(self):
        big = pa.table({"s": ["x" * 1000] * 3})
        pager = ResultPager(page_size=1, max_held_bytes=int(big.nbytes * 1.5))
        first = pager.first_page(big)["next_cursor"]
        second = pager.first_page(big)["next_cursor"]
        assert "expired or is unknown" in pager.page(first)["error"]
        assert pager.page(second)["rows"] == [["x" * 1000]]

    def test_duplicate_column_names_keep_every_value(self):
        table = pa.Table.from_arrays([pa.array([1]), pa.array([2])], names=["a", "a"])
        page = ResultPager().first_page(table)
        assert page["columns"] == ["a", "a"] and page["rows"] == [[1, 2]]

    def test_garbage_cursor(self):
        assert "Invalid cursor" in ResultPager().page("nope")["error"]


class TestLimits:
    """Untrusted SQL is bounded in time, memory and result size (review finding 2)."""

    def test_slow_query_is_stopped_and_the_server_recovers(self, project, monkeypatch):
        monkeypatch.setattr(sql_tool, "QUERY_TIMEOUT_SECONDS", 0.3)
        server = _server(project)
        result = server._handle_query_sql({
            "sql": "SELECT count(*) FROM range(100000) a, range(100000) b WHERE (a.range * b.range) % 7 = 3"
        })
        assert result["error"].startswith("query stopped")
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[3]]

    def test_oversized_result_is_refused(self, project, monkeypatch):
        monkeypatch.setattr(sql_tool, "MAX_RESULT_BYTES", 50_000)
        server = _server(project)
        result = server._handle_query_sql({"sql": "SELECT repeat('x', 1000) FROM range(1000)"})
        assert "too large to hold" in result["error"]
        assert server._sql_pager._held == {}

    def test_connection_runs_with_limits(self, built):
        # The worker's own connection, as query_sql refuses current_setting() (TestHostConfiguration).
        threads, memory = built.execute("SELECT current_setting('threads'), current_setting('memory_limit')").fetchone()
        assert threads == sql_tool.QUERY_THREADS
        assert memory.endswith("GiB") and float(memory.split()[0]) < 2


class TestHelpers:
    def test_load_descriptions_missing_file_is_empty(self, tmp_path):
        assert load_descriptions(tmp_path / "absent.yaml") == {}

    @pytest.mark.parametrize("dataset, message", [
        (dict(WIDGETS_DATASET, source="widgets"), "not <project>.<namespace>.<table>"),
        (dict(WIDGETS_DATASET, fields="id"), "fields is not a list"),
        (dict(WIDGETS_DATASET, fields=[{"description": "no name"}]), "field with no name"),
    ])
    def test_load_descriptions_malformed_dataset_raises(self, tmp_path, dataset, message):
        with pytest.raises(SQLToolError, match=message):
            load_descriptions(_write_osi(tmp_path, [dataset]))

    def test_unreadable_model_is_named_in_the_tool_description(self, project):
        root, _, _ = project
        _write_osi(root, [dict(WIDGETS_DATASET, source="widgets")])
        tool = next(t for t in _server(project)._all_tools() if t.name == "query_sql")
        assert "unavailable until the semantic model is fixed" in tool.description
        assert "has not been generated" not in tool.description

    def test_load_descriptions_maps_source_to_table(self, tmp_path):
        path = _write_osi(tmp_path, [WIDGETS_DATASET])
        desc = load_descriptions(path)
        assert desc["gold.widgets"].description == "One row per widget the shop sells."
        assert desc["gold.widgets"].columns["id"] == "The widget's number."


class TestToolChoicePrompt:
    """WP-2: the system prompt says when to use the domain tools and when SQL."""

    class _Domain(BaseMCPServer):
        def get_tools(self):
            from brightsmith.mcp.base_mcp_server import ToolDef

            return [ToolDef(name="get_widget", description="d", input_schema={"type": "object"},
                            handler=lambda _: {})]

    def _prompt(self, project, sql_tool):
        from brightsmith.mcp.base_system_prompt import BaseSystemPrompt

        _, warehouse, catalog = project
        server = self._Domain(warehouse_path=warehouse, catalog_path=catalog, sql_tool=sql_tool)
        return BaseSystemPrompt(server=server).build()

    def test_section_names_domain_tools_and_sql(self, project):
        text = self._prompt(project, sql_tool=True)
        assert "## Choosing a Tool" in text
        assert "`get_widget`" in text and "`query_sql`" in text
        section = text.split("## Choosing a Tool")[1].split("##")[0].lower()
        for phrase in ("only use", "answer only", "use only", "only the domain", "never use"):
            assert phrase not in section

    def test_section_absent_without_sql_tool(self, project):
        assert "Choosing a Tool" not in self._prompt(project, sql_tool=False)

    def test_new_framework_tools_are_not_called_domain_tools(self, project):
        from brightsmith.mcp.base_mcp_server import ToolDef
        from brightsmith.mcp.base_system_prompt import BaseSystemPrompt

        class Future(self._Domain):
            def _framework_tools(self):
                return super()._framework_tools() + [
                    ToolDef(name="get_future_thing", description="d", input_schema={}, handler=lambda _: {})
                ]

        _, warehouse, catalog = project
        server = Future(warehouse_path=warehouse, catalog_path=catalog, sql_tool=True)
        text = BaseSystemPrompt(server=server).build()
        assert "`get_widget`" in text and "get_future_thing" not in text

    def test_refusal_advice_carries_the_reason(self, project):
        assert "carry that reason into your answer" in self._prompt(project, sql_tool=True)

    def test_section_follows_a_domain_server_that_drops_query_sql(self, project):
        """A domain server that overrides _all_tools without query_sql gets no
        SQL advice, even with the flag on."""
        from brightsmith.mcp.base_system_prompt import BaseSystemPrompt

        class NoSql(self._Domain):
            def _all_tools(self):
                return [t for t in super()._all_tools() if t.name != "query_sql"]

        _, warehouse, catalog = project
        server = NoSql(warehouse_path=warehouse, catalog_path=catalog, sql_tool=True)
        assert "Choosing a Tool" not in BaseSystemPrompt(server=server).build()


class TestParseTreeCheck:
    """Review 2, finding 1: functions that take raw pointers crash the process on
    NULL; table functions outside the allowlist run SQL strings or change state."""

    CRASHERS = [
        "SELECT * FROM pandas_scan(NULL)",
        'SELECT * FROM "Pandas_Scan"/**/(NULL)',
        "SELECT * FROM python_map_function(NULL, NULL, NULL)",
        "WITH x AS (SELECT * FROM arrow_scan(NULL, NULL, NULL)) SELECT * FROM x",
        "SELECT * FROM arrow_scan_dumb(NULL, NULL, NULL)",
        "DESCRIBE SELECT * FROM pandas_scan(NULL)",
        "SELECT list_transform([1], x -> (SELECT 1 FROM python_map_function(NULL, NULL, NULL)))",
    ]

    def test_pointer_functions_are_refused_and_the_process_survives(self, tmp_path):
        import json
        import subprocess
        import sys

        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from brightsmith import config\n"
            "config.PROJECT_ROOT = Path(sys.argv[1])\n"
            "from brightsmith.mcp.base_mcp_server import BaseMCPServer\n"
            "s = BaseMCPServer(warehouse_path=Path(sys.argv[1]) / 'w', catalog_path=Path(sys.argv[1]) / 'c.db',"
            " sql_tool=True)\n"
            "out = [s._handle_query_sql({'sql': q}) for q in json.loads(sys.argv[2])]\n"
            "print(json.dumps(out))\n"
        )
        run = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path), json.dumps(self.CRASHERS)],
            capture_output=True, text=True, timeout=120,
        )
        assert run.returncode == 0, f"server process died ({run.returncode}): {run.stderr[-500:]}"
        results = json.loads(run.stdout.strip().splitlines()[-1])
        for sql, result in zip(self.CRASHERS, results, strict=True):
            assert result.get("error", "").startswith("SQL rejected"), (sql, result)

    @pytest.mark.parametrize("sql", [
        "SELECT * FROM checkpoint()",
        "SELECT * FROM enable_logging()",
        "SELECT * FROM json_execute_serialized_sql(json_serialize_sql('SELECT 1'))",
        "SELECT * FROM query_table('gold.widgets')",
        "SELECT * FROM read_text('/etc/hosts')",
    ])
    def test_table_functions_outside_the_allowlist_are_refused(self, project, sql):
        result = _server(project)._handle_query_sql({"sql": sql})
        assert result["error"].startswith("SQL rejected: the table function")

    @pytest.mark.parametrize("sql, expected", [
        ("SELECT count(*) FROM range(abs(-3))", [[3]]),
        ("SELECT count(*) FROM duckdb_columns() WHERE table_name = 'widgets'", [[2]]),
        ("SELECT * FROM unnest([1, 2]) ORDER BY 1", [[1], [2]]),
        ("SHOW TABLES", [["widgets"]]),
    ])
    def test_allowed_table_functions_and_statements_run(self, project, sql, expected):
        result = _server(project, OnlyWidgets)._handle_query_sql({"sql": sql})
        assert result["rows"] == expected, result

    def test_syntax_error_is_reported(self, project):
        result = _server(project)._handle_query_sql({"sql": "SELECT 1 +"})
        assert result["error"].startswith("SQL rejected: syntax error")


class TestRefresh:
    """Review 2, finding 3: only a change to a served table reloads the copies."""

    def _append(self, project, table):
        from brightsmith.infra.iceberg_setup import append_data, get_catalog

        _, warehouse, catalog_path = project
        append_data(get_catalog(warehouse, catalog_path).load_table(table), [{"id": 50, "name": "n"}], strict=False)

    def test_write_to_an_unserved_table_does_not_reload(self, project):
        server = _server(project, OnlyWidgets)
        server._handle_query_sql({"sql": "SELECT 1"})
        assert server._sql_worker.loads == 1
        self._append(project, "silver.staged")
        self._append(project, "gold.hidden")
        server._handle_query_sql({"sql": "SELECT 1"})
        assert server._sql_worker.loads == 1

    def test_write_to_a_served_table_reloads(self, project):
        server = _server(project, OnlyWidgets)
        server._handle_query_sql({"sql": "SELECT 1"})
        self._append(project, "gold.widgets")
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[4]]
        assert server._sql_worker.loads == 2

    def test_query_iceberg_refresh_keeps_the_sql_copies(self, project):
        server = _server(project, OnlyWidgets)
        server._handle_query_sql({"sql": "SELECT 1"})
        server.query_iceberg("SELECT 1")
        self._append(project, "silver.staged")
        server.query_iceberg("SELECT 1")  # catalog changed: query_iceberg rebuilds its own connection
        assert server._sql_worker.alive and server._sql_worker.loads == 1
        server._handle_query_sql({"sql": "SELECT 1"})
        assert server._sql_worker.loads == 1


class TestStreamingTimeout:
    def test_timeout_while_rows_stream_says_query_stopped(self, project, monkeypatch):
        """Review 2, finding 2: an interrupt can land while rows stream, which
        raises from the Arrow reader rather than from execute."""
        monkeypatch.setattr(sql_tool, "QUERY_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(sql_tool, "_FETCH_BATCH_ROWS", 1)
        server = _server(project)
        result = server._handle_query_sql({
            "sql": "SELECT a.range, b.range FROM range(200000) a, range(2000) b "
                   "WHERE md5(a.range::VARCHAR || '-' || b.range::VARCHAR) LIKE '000%'"
        })
        assert result.get("error", "").startswith("query stopped"), result
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[3]]


class TestWorker:
    """Review 3, finding 1, and user decision 5: untrusted SQL runs in a worker
    process the server kills at the deadline."""

    @staticmethod
    def _nested(n):
        return "SELECT " + "(SELECT " * n + "1" + ")" * n

    def test_planner_blowup_is_killed_at_the_deadline(self, project, monkeypatch):
        import time

        from brightsmith.mcp import sql_worker

        monkeypatch.setattr(sql_tool, "QUERY_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(sql_worker, "KILL_GRACE_SECONDS", 1.0)
        server = _server(project)
        server._handle_query_sql({"sql": "SELECT 1"})
        started = time.monotonic()
        result = server._handle_query_sql({"sql": self._nested(40)})
        elapsed = time.monotonic() - started
        assert result["error"].startswith("query stopped"), result
        assert elapsed < 10, f"took {elapsed:.1f}s"
        assert not server._sql_worker.alive
        # The next call starts a fresh worker.
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[3]]
        assert server._sql_worker.loads == 2

    def test_slow_query_sql_does_not_block_query_iceberg(self, project, monkeypatch):
        import threading
        import time

        from brightsmith.mcp import sql_worker

        monkeypatch.setattr(sql_tool, "QUERY_TIMEOUT_SECONDS", 3.0)
        monkeypatch.setattr(sql_worker, "KILL_GRACE_SECONDS", 1.0)
        server = _server(project)
        server._handle_query_sql({"sql": "SELECT 1"})
        slow = threading.Thread(target=server._handle_query_sql, args=({"sql": self._nested(40)},))
        slow.start()
        time.sleep(0.5)
        started = time.monotonic()
        assert server.query_iceberg("SELECT 1 AS x") == [{"x": 1}]
        assert time.monotonic() - started < 2
        slow.join(30)

    def test_a_dead_worker_is_replaced(self, project):
        import os
        import signal

        server = _server(project)
        server._handle_query_sql({"sql": "SELECT 1"})
        os.kill(server._sql_worker._proc.pid, signal.SIGKILL)
        server._sql_worker._proc.join(5)
        assert server._handle_query_sql({"sql": "SELECT count(*) FROM gold.widgets"})["rows"] == [[3]]

    def test_worker_dying_mid_statement_is_an_error_not_a_crash(self, project):
        """If the worker dies while a statement runs (a crash nothing caught), the
        call fails with a clear error and the server carries on."""
        import os
        import signal
        import threading

        server = _server(project)
        server._handle_query_sql({"sql": "SELECT 1"})
        pid = server._sql_worker._proc.pid
        threading.Timer(0.5, os.kill, args=(pid, signal.SIGKILL)).start()
        result = server._handle_query_sql({
            "sql": "SELECT count(*) FROM range(100000) a, range(100000) b WHERE (a.range * b.range) % 7 = 3"
        })
        assert result["error"].startswith("query failed: the query process ended while running"), result
        assert server._handle_query_sql({"sql": "SELECT 1"})["rows"] == [[1]]

    def test_close_stops_the_worker(self, project):
        server = _server(project)
        server._handle_query_sql({"sql": "SELECT 1"})
        proc = server._sql_worker._proc
        server.close_query_connection()
        assert not proc.is_alive()


class TestStatementShapes:
    """Review 3, findings 2 and 3."""

    def test_deep_expression_is_answered_or_refused_cleanly(self, project):
        result = _server(project)._handle_query_sql({"sql": "SELECT " + " + ".join(["1"] * 900)})
        assert result.get("rows") == [[900]] or result["error"].startswith("SQL rejected"), result
        assert "recursion" not in str(result).lower()

    def test_pivot_says_what_to_do_instead(self, project):
        result = _server(project)._handle_query_sql({
            "sql": "SELECT * FROM (PIVOT gold.widgets ON name USING count(*))"
        })
        assert "conditional aggregation" in result["error"]

    def test_summarize_in_a_subquery_works(self, project):
        result = _server(project)._handle_query_sql({"sql": "SELECT column_name FROM (SUMMARIZE gold.widgets)"})
        assert sorted(r[0] for r in result["rows"]) == ["id", "name"]


class TestHostConfiguration:
    """SEC staff-engineer review of mcp-governed-sql-tool WP-4, finding 4: current_setting() read the host's
    configuration (the OS user's home path, the machine's time zone) past the duckdb_settings() refusal."""

    @pytest.mark.parametrize("sql", [
        "SELECT current_setting('secret_directory')",
        "SELECT current_setting('home_directory')",
        "SELECT CURRENT_SETTING('TimeZone')",
        "SELECT name FROM gold.widgets WHERE current_setting('threads') IS NOT NULL",
        "WITH s AS (SELECT current_setting('temp_directory') AS d) SELECT d FROM s",
        "SELECT list_transform(['secret_directory'], x -> current_setting(x))",
        "SELECT getvariable('x')",
    ])
    def test_settings_and_variables_are_refused_by_name(self, project, sql):
        result = _server(project)._handle_query_sql({"sql": sql})
        assert "rows" not in result and result["error"].startswith("SQL rejected"), result
        assert ".duckdb" not in str(result) and "/Users/" not in str(result)

    def test_timestamps_are_in_utc_not_the_machines_zone(self, project, monkeypatch):
        monkeypatch.setenv("TZ", "America/Chicago")  # a zone that is not UTC, inherited by the worker
        result = _server(project)._handle_query_sql({"sql": "SELECT strftime(now(), '%z')"})
        assert result["rows"] == [["+00"]], result


_CHILD_PRELUDE = (
    "import json, sys, threading, time\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, sys.argv[2])\n"
    "from brightsmith import config\n"
    "root = Path(sys.argv[1])\n"
    "config.PROJECT_ROOT = root\n"
    "import test_query_sql as t\n"
    "t._make_tables(root / 'warehouse', root / 'catalog.db')\n"
    "from brightsmith.mcp.base_mcp_server import BaseMCPServer\n"
    "s = BaseMCPServer(warehouse_path=root / 'warehouse', catalog_path=root / 'catalog.db', sql_tool=True)\n"
)


def _run_child(tmp_path, body, **kwargs):
    import subprocess
    import sys
    from pathlib import Path

    here = str(Path(__file__).parent)
    return subprocess.Popen(
        [sys.executable, "-c", _CHILD_PRELUDE + body, str(tmp_path), here],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs,
    )


class TestWorkerIsolation:
    """Review 4: the worker must never write to the server's stdout (the MCP
    stream) and must not outlive the server."""

    def test_a_long_query_writes_nothing_to_stdout(self, tmp_path):
        body = (
            "r = s._handle_query_sql({'sql': 'SELECT count(*) FROM range(40000) a, range(40000) b "
            "WHERE (a.range * b.range) % 7 = 3'})\n"
            "sys.stdout.write('RESULT ' + json.dumps(r, default=str) + '\\n')\n"
        )
        child = _run_child(tmp_path, body)
        out, err = child.communicate(timeout=120)
        assert child.returncode == 0, err[-800:]
        assert out.startswith("RESULT ") and out.count("\n") == 1, repr(out[:300])
        assert "rows" in out, out

    def test_worker_exits_when_the_server_is_killed(self, tmp_path):
        import os
        import signal
        import time

        body = (
            "s._handle_query_sql({'sql': 'SELECT 1'})\n"
            "nested = 'SELECT ' + '(SELECT ' * 60 + '1' + ')' * 60\n"
            "threading.Thread(target=s._handle_query_sql, args=({'sql': nested},), daemon=True).start()\n"
            "time.sleep(1.0)\n"
            "print(s._sql_worker._proc.pid, flush=True)\n"
            "time.sleep(600)\n"
        )
        child = _run_child(tmp_path, body)
        try:
            assert child.stdout is not None
            worker_pid = int(child.stdout.readline().strip())
            os.kill(child.pid, signal.SIGKILL)
            child.wait(10)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(worker_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.2)
            else:
                os.kill(worker_pid, signal.SIGKILL)
                pytest.fail("the worker outlived the killed server")
        finally:
            if child.poll() is None:
                child.kill()


class TestCooldown:
    def test_repeated_kills_pause_query_sql(self, project, monkeypatch):
        from brightsmith.mcp import sql_worker

        monkeypatch.setattr(sql_tool, "QUERY_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(sql_worker, "KILL_GRACE_SECONDS", 0.5)
        monkeypatch.setattr(sql_worker, "KILLS_BEFORE_COOLDOWN", 1)
        server = _server(project)
        nested = "SELECT " + "(SELECT " * 40 + "1" + ")" * 40
        assert server._handle_query_sql({"sql": nested})["error"].startswith("query stopped")
        paused = server._handle_query_sql({"sql": "SELECT 1"})
        assert paused["error"].startswith("query_sql is paused")
        assert server._sql_worker.loads == 1  # no reload while paused
        monkeypatch.setattr(sql_worker, "COOLDOWN_SECONDS", 0.0)
        assert server._handle_query_sql({"sql": "SELECT 1"})["rows"] == [[1]]


class TestQuerySqlOverStdio:
    """query_sql through `python -m brightsmith.serve` and a real MCP client,
    including a query long enough to start a worker-side progress bar.

    This proves the tool works over a real connection, not that stdout is
    clean: the SDK client skips stray bytes, so it passes even when they leak.
    TestWorkerIsolation checks the bytes."""

    def test_query_sql_answers_over_stdio_after_a_long_query(self, tmp_path):
        import json as _json
        import sys

        import anyio
        import yaml
        from mcp import Client, StdioServerParameters

        _make_tables(tmp_path / "data" / "bronze" / "iceberg_warehouse", tmp_path / "data" / "catalog" / "catalog.db")
        (tmp_path / "domain").mkdir()
        (tmp_path / "domain" / "manifest.yaml").write_text(yaml.safe_dump({
            "name": "test-domain", "version": "1.0", "description": "", "sources": [],
            "mcp": {"sql_tool": True},
        }))
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "brightsmith.serve"],
            cwd=str(tmp_path),
            env={"BRIGHTSMITH_PROJECT_ROOT": str(tmp_path)},
        )
        slow = ("SELECT count(*) FROM range(40000) a, range(40000) b "
                "WHERE (a.range * b.range) % 7 = 3")

        async def run():
            with anyio.fail_after(120):
                async with Client(params) as client:
                    names = [t.name for t in (await client.list_tools()).tools]
                    long = await client.call_tool("query_sql", {"sql": slow})
                    after = await client.call_tool("query_sql", {"sql": "SELECT count(*) FROM gold.widgets"})
                    return names, long, after

        names, long, after = anyio.run(run)
        assert "query_sql" in names
        assert not long.is_error and "rows" in _json.loads(long.content[0].text)
        assert _json.loads(after.content[0].text)["rows"] == [[3]]
