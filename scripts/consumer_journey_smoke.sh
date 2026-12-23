#!/usr/bin/env bash
# Consumer-journey smoke test.
#
# Proves the documented headless Quickstart works end-to-end from a clean wheel
# install, run entirely from OUTSIDE this repo checkout. That is deliberate: a
# path that resolves only inside a source checkout (packaged templates, the
# example domain pack) breaks silently for anyone who `pip install`s the
# package, and only a test that plays the user catches it.
#
# Steps:
#   1. uv build --wheel                          (in this checkout)
#   2. scratch venv OUTSIDE the checkout, install the wheel into it
#   3. python -m brightsmith.setup init --example (scaffold a runnable project)
#   4. verify the scaffold: DQ templates present + non-empty, warehouse dir exists
#   5. verify the example domain pack, and that a project with no manifest
#      fails loudly (exit 4, with the reason) instead of reporting success
#   6. python -m brightsmith.run                  (from the scaffolded project root)
#      -> assert exit 0, rows land in bronze and are promoted to gold
#   7. instantiate BaseMCPServer against that warehouse: the gold table returns
#      real rows, and bronze is not served
#
# Usage: scripts/consumer_journey_smoke.sh
# Exits non-zero (via `set -e`) on the first failing step, printing what failed.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/brightsmith-consumer-journey.XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT

echo "== Brightsmith consumer-journey smoke test =="
echo "Repo checkout : $REPO_ROOT"
echo "Scratch dir   : $WORK_DIR (OUTSIDE the checkout)"

# ---------------------------------------------------------------------------
# 1. Build the wheel
# ---------------------------------------------------------------------------
echo
echo "[1/7] Building wheel (uv build --wheel)..."
(cd "$REPO_ROOT" && uv build --wheel)
WHEEL="$(ls -t "$REPO_ROOT"/dist/*.whl | head -1)"
echo "  built: $WHEEL"

# ---------------------------------------------------------------------------
# 2. Scratch venv (outside the checkout) + pip-install the wheel
# ---------------------------------------------------------------------------
echo
echo "[2/7] Creating scratch venv and installing the wheel..."
VENV_DIR="$WORK_DIR/venv"
uv venv "$VENV_DIR" >/dev/null
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
uv pip install "$WHEEL" >/dev/null
INSTALLED_AT="$(python -c 'import brightsmith, os; print(os.path.dirname(brightsmith.__file__))')"
echo "  installed brightsmith at: $INSTALLED_AT"
case "$INSTALLED_AT" in
  "$REPO_ROOT"*)
    echo "FAIL: installed package resolves inside the repo checkout ($INSTALLED_AT) — the venv is not isolated." >&2
    exit 1
    ;;
esac

# ---------------------------------------------------------------------------
# 3. Scaffold a project (outside the checkout)
# ---------------------------------------------------------------------------
echo
echo "[3/7] Scaffolding a project (python -m brightsmith.setup init --example)..."
PROJECT_DIR="$WORK_DIR/scaffolded-project"
(cd "$WORK_DIR" && python -m brightsmith.setup init --name smoke-project --output "$PROJECT_DIR" --example)

# ---------------------------------------------------------------------------
# 4. Verify the scaffold: DQ templates + warehouse path (H4a/H4b regression)
# ---------------------------------------------------------------------------
echo
echo "[4/7] Verifying scaffold contents..."
DQ_TEMPLATES_DIR="$PROJECT_DIR/governance/dq-rule-templates"
if [ ! -d "$DQ_TEMPLATES_DIR" ]; then
  echo "FAIL: DQ templates directory missing: $DQ_TEMPLATES_DIR" >&2
  exit 1
fi
TEMPLATE_FILES=("$DQ_TEMPLATES_DIR"/*.json)
if [ ! -e "${TEMPLATE_FILES[0]}" ]; then
  echo "FAIL: DQ templates directory is empty: $DQ_TEMPLATES_DIR" >&2
  exit 1
fi
for f in "${TEMPLATE_FILES[@]}"; do
  if [ ! -s "$f" ]; then
    echo "FAIL: DQ template is empty: $f" >&2
    exit 1
  fi
done
echo "  DQ templates: ${#TEMPLATE_FILES[@]} non-empty file(s) in $DQ_TEMPLATES_DIR"

WAREHOUSE_DIR="$PROJECT_DIR/data/bronze/iceberg_warehouse"
if [ ! -d "$WAREHOUSE_DIR" ]; then
  echo "FAIL: scaffolded warehouse directory missing: $WAREHOUSE_DIR (config.py default is data/bronze/..., H4b)" >&2
  exit 1
fi
echo "  warehouse dir present: $WAREHOUSE_DIR"

# ---------------------------------------------------------------------------
# 5. The example domain pack is in place; an empty project fails loudly
# ---------------------------------------------------------------------------
echo
echo "[5/7] Verifying the example domain pack and the empty-project error..."
for f in domain/manifest.yaml domain/sources/example_source.yaml src/bronze/example_ingestor.py src/gold/example_summary.py; do
  if [ ! -s "$PROJECT_DIR/$f" ]; then
    echo "FAIL: init --example did not write $f" >&2
    exit 1
  fi
done
echo "  example domain pack present: domain/manifest.yaml, domain/sources/example_source.yaml, src/bronze/example_ingestor.py"

EMPTY_DIR="$WORK_DIR/empty-project"
(cd "$WORK_DIR" && python -m brightsmith.setup init --name empty-project --output "$EMPTY_DIR" >/dev/null)
set +e
EMPTY_OUTPUT="$(cd "$EMPTY_DIR" && python -m brightsmith.run --zone bronze 2>&1)"
EMPTY_EXIT=$?
set -e
if [ "$EMPTY_EXIT" -ne 4 ] || ! grep -q "No pipeline zones are registered" <<<"$EMPTY_OUTPUT"; then
  echo "FAIL: a project with no manifest should exit 4 and say why; got exit $EMPTY_EXIT:" >&2
  echo "$EMPTY_OUTPUT" >&2
  exit 1
fi
echo "  empty project: exit 4 with the reason, as documented"

# ---------------------------------------------------------------------------
# 6. Run the headless pipeline from the scaffolded project root
# ---------------------------------------------------------------------------
echo
echo "[6/7] Running 'python -m brightsmith.run'..."
set +e
RUN_OUTPUT="$(cd "$PROJECT_DIR" && python -m brightsmith.run --output json 2>&1)"
RUN_EXIT=$?
set -e
echo "$RUN_OUTPUT"
if [ "$RUN_EXIT" -ne 0 ]; then
  echo "FAIL: python -m brightsmith.run exited $RUN_EXIT" >&2
  exit 1
fi

python - "$PROJECT_DIR" <<'PYEOF'
import sys
from pathlib import Path

project_dir = Path(sys.argv[1])

import brightsmith.config as config
config.configure(project_root=project_dir)

from brightsmith.infra.iceberg_setup import get_catalog, read_with_duckdb

catalog = get_catalog(config.WAREHOUSE_PATH, config.CATALOG_PATH)
for name in ("bronze.example_facts", "gold.example_summary"):
    rows = read_with_duckdb(catalog.load_table(name))
    assert len(rows) > 0, f"expected rows in {name} after the pipeline run, found none"
    print(f"  verified: {len(rows)} row(s) in {name} via read_with_duckdb")
PYEOF

# ---------------------------------------------------------------------------
# 7. Query gold through the MCP server; bronze is not served
# ---------------------------------------------------------------------------
echo
echo "[7/7] Querying through BaseMCPServer.query_iceberg..."
python - "$PROJECT_DIR" <<'PYEOF'
import sys
from pathlib import Path

project_dir = Path(sys.argv[1])

import brightsmith.config as config
config.configure(project_root=project_dir)

from brightsmith.mcp.base_mcp_server import BaseMCPServer

server = BaseMCPServer(
    warehouse_path=config.WAREHOUSE_PATH,
    catalog_path=config.CATALOG_PATH,
)
rows = server.query_iceberg("SELECT * FROM gold_example_summary")
assert isinstance(rows, list) and rows, f"expected real rows from query_iceberg, got: {rows!r}"
assert "error" not in rows[0], f"query_iceberg returned an error instead of rows: {rows[0]}"
print(f"  verified: query_iceberg returned {len(rows)} real row(s) from gold.example_summary")

# query_iceberg_simple too: both documented query paths must work.
simple_rows = server.query_iceberg_simple("gold.example_summary")
assert simple_rows and "error" not in simple_rows[0], f"query_iceberg_simple failed: {simple_rows!r}"
print(f"  verified: query_iceberg_simple returned {len(simple_rows)} real row(s)")

# Bronze is a pipeline internal: not listed, not queryable.
listed = [t["full_name"] for t in server._handle_list_tables({})["tables"]]
assert "gold.example_summary" in listed, f"gold.example_summary missing from MCP list_tables: {listed}"
assert not [t for t in listed if t.split(".")[0] in ("bronze", "silver")], f"MCP lists pipeline internals: {listed}"
hidden = server.query_iceberg("SELECT * FROM bronze_example_facts")
assert len(hidden) == 1 and "error" in hidden[0], f"bronze should not be queryable through MCP: {hidden!r}"
print("  verified: bronze.example_facts is not served through MCP")
PYEOF

echo
echo "== Consumer-journey smoke test PASSED =="
