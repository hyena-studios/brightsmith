# End-to-end proof

Brightsmith includes an executable proof of its documented consumer journey. It exercises the built package from outside the source checkout, which catches packaging and onboarding failures that in-repository unit tests cannot.

## Run it

Requirements: Python 3.11 or 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/hyena-studios/brightsmith.git
cd brightsmith
bash scripts/consumer_journey_smoke.sh
```

The script uses a temporary directory and removes it when finished. It does not modify a consumer project or require credentials.

## What it proves

The script performs seven independently checked stages:

1. Builds a Brightsmith wheel.
2. Installs that wheel into a clean virtual environment outside the repository.
3. Scaffolds a new domain project with `python -m brightsmith.setup init --example`.
4. Verifies that required DQ templates and warehouse directories were packaged correctly.
5. Verifies the example domain pack, and that a project with no manifest exits 4 with the reason instead of reporting success.
6. Runs the pipeline: bronze ingestion, then a gold step that promotes the rows into a data product, and verifies real rows in both Apache Iceberg tables.
7. Queries the gold table through both MCP-facing query APIs, and checks that bronze is not served.

A successful run ends with:

```text
verified: rows in bronze.example_facts via read_with_duckdb
verified: rows in gold.example_summary via read_with_duckdb
verified: query_iceberg returned real rows from gold.example_summary
verified: query_iceberg_simple returned real rows
verified: bronze.example_facts is not served through MCP
== Consumer-journey smoke test PASSED ==
```

Exact row counts are intentionally omitted here because the example may evolve. Every assertion runs against the live table created during that invocation.

## Two-minute screen-recording outline

For a short demo:

1. Show the example ingestor (`src/brightsmith/_templates/example/src/bronze/example_ingestor.py`) and its two inline rows, then the gold step beside it.
2. Run `bash scripts/consumer_journey_smoke.sh`.
3. While it runs, show the architecture diagram in the README and explain that the test installs the wheel outside the checkout.
4. Highlight the successful Iceberg read and MCP query lines.
5. End on the governance features: DQ rules, contracts, lineage, and metadata-enriched responses.

This is a functional correctness demonstration, not a throughput or production-scale benchmark.
