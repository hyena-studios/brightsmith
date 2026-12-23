"""Schema-agnostic corruption injector.

SchemaIntrospector reads a PyIceberg table schema and maps each column's
type to appropriate corruption strategies. ChaosInjector copies a table
to a shadow namespace and applies corruptions at a configurable rate.
"""

from __future__ import annotations

import os
import random
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pyarrow as pa
from pyiceberg.schema import Schema
from pyiceberg.types import (
    BooleanType,
    DateType,
    DoubleType,
    FloatType,
    IntegerType,
    LongType,
    StringType,
    TimestampType,
    TimestamptzType,
)

from brightsmith.infra.chaos_monkey.manifest import ChaosManifest, CorruptionRecord
from brightsmith.infra.chaos_monkey.safety import SHADOW_PREFIX, SafetyGate
from brightsmith.infra.iceberg_setup import append_data, get_or_create_table

# A corruption function takes (value, rng) and returns (corrupted_value, strategy_label).
CorruptionFn = Callable[[Any, random.Random], "tuple[Any, str]"]

# ---------------------------------------------------------------------------
# Type → corruption strategy mapping
# ---------------------------------------------------------------------------

def _corrupt_string(value: Any, rng: random.Random) -> tuple[Any, str]:
    strategy = rng.choice(["null", "empty", "unicode_garbage", "truncation"])
    if strategy == "null":
        return None, "null"
    elif strategy == "empty":
        return "", "empty_string"
    elif strategy == "unicode_garbage":
        return "".join(chr(rng.randint(0x4E00, 0x9FFF)) for _ in range(5)), "unicode_garbage"
    else:
        if isinstance(value, str) and len(value) > 2:
            return value[: len(value) // 2], "truncation"
        return "", "truncation_to_empty"


def _corrupt_double(value: Any, rng: random.Random) -> tuple[Any, str]:
    strategy = rng.choice(["null", "negative", "nan", "extreme", "zero"])
    if strategy == "null":
        return None, "null"
    elif strategy == "negative":
        v = float(value) if value is not None else 1.0
        return -abs(v), "negative"
    elif strategy == "nan":
        return float("nan"), "nan"
    elif strategy == "extreme":
        return 9.999e15, "extreme_value"
    else:
        return 0.0, "zero"


def _corrupt_integer(value: Any, rng: random.Random) -> tuple[Any, str]:
    strategy = rng.choice(["null", "negative", "overflow", "zero"])
    if strategy == "null":
        return None, "null"
    elif strategy == "negative":
        v = int(value) if value is not None else 1
        return -abs(v), "negative"
    elif strategy == "overflow":
        return 2**31 - 1, "overflow"
    else:
        return 0, "zero"


def _corrupt_date(value: Any, rng: random.Random) -> tuple[Any, str]:
    strategy = rng.choice(["null", "future", "epoch", "far_past"])
    if strategy == "null":
        return None, "null"
    elif strategy == "future":
        return date(2099, 12, 31), "future_date"
    elif strategy == "epoch":
        return date(1970, 1, 1), "epoch"
    else:
        return date(1900, 1, 1), "far_past"


def _corrupt_timestamp(value: Any, rng: random.Random) -> tuple[Any, str]:
    strategy = rng.choice(["null", "future", "epoch"])
    if strategy == "null":
        return None, "null"
    elif strategy == "future":
        return datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC), "future_timestamp"
    else:
        return datetime(1970, 1, 1, 0, 0, 0, tzinfo=UTC), "epoch_timestamp"


def _corrupt_boolean(value: Any, rng: random.Random) -> tuple[Any, str]:
    return None, "null"


# Map PyIceberg types to corruption functions
_CORRUPTION_MAP: dict[type, CorruptionFn] = {
    StringType: _corrupt_string,
    DoubleType: _corrupt_double,
    FloatType: _corrupt_double,
    IntegerType: _corrupt_integer,
    LongType: _corrupt_integer,
    DateType: _corrupt_date,
    TimestampType: _corrupt_timestamp,
    TimestamptzType: _corrupt_timestamp,
    BooleanType: _corrupt_boolean,
}


# ---------------------------------------------------------------------------
# Schema introspection
# ---------------------------------------------------------------------------

@dataclass
class ColumnProfile:
    """Profile of a single column for corruption targeting."""

    name: str
    iceberg_type: type
    required: bool
    corruption_fn: CorruptionFn | None


class SchemaIntrospector:
    """Reads a PyIceberg schema and maps columns to corruption strategies."""

    def __init__(self, schema: Schema):
        self.schema = schema
        self.columns = self._profile_columns()

    def _profile_columns(self) -> list[ColumnProfile]:
        profiles = []
        for f in self.schema.fields:
            type_class = type(f.field_type)
            profiles.append(
                ColumnProfile(
                    name=f.name,
                    iceberg_type=type_class,
                    required=f.required,
                    corruption_fn=_CORRUPTION_MAP.get(type_class),
                )
            )
        return profiles

    @property
    def corruptible_columns(self) -> list[ColumnProfile]:
        """Columns that have a known corruption strategy."""
        return [c for c in self.columns if c.corruption_fn is not None]


# ---------------------------------------------------------------------------
# Injector
# ---------------------------------------------------------------------------

@dataclass
class InjectionConfig:
    """Configuration for a chaos monkey run."""

    rate: float = 0.07
    """Fraction of rows to corrupt (0.0-1.0)."""

    seed: int | None = None
    """Random seed for reproducibility."""

    max_corruptions_per_row: int = 3
    """Maximum number of columns to corrupt in a single row."""


class ChaosInjector:
    """Copies an Iceberg table to a shadow namespace and injects corruptions."""

    def __init__(self, catalog, config: InjectionConfig | None = None):
        self.catalog = catalog
        self.config = config or InjectionConfig()
        self.rng = random.Random(self.config.seed)

    def inject(
        self,
        source_namespace: str,
        source_table: str,
        records: list[dict],
    ) -> tuple[list[dict], ChaosManifest]:
        """Inject corruptions into a copy of the data.

        Args:
            source_namespace: Original table namespace (e.g., 'silver').
            source_table: Original table name (e.g., 'financial_facts').
            records: Original records read from the source table.

        Returns:
            (corrupted_records, manifest) — the corrupted data and a manifest
            documenting every corruption.

        Raises:
            ShadowRunRefused: another shadow run holds the project's slot, or
                free memory is below the floor (see ``guard``).
        """
        from brightsmith.infra.chaos_monkey.guard import shadow_run_slot

        SafetyGate.check(f"{SHADOW_PREFIX}{source_namespace}")
        with shadow_run_slot(f"chaos inject {source_namespace}.{source_table}"):
            return self._inject(source_namespace, source_table, records)

    def _inject(
        self,
        source_namespace: str,
        source_table: str,
        records: list[dict],
    ) -> tuple[list[dict], ChaosManifest]:
        shadow_ns = f"{SHADOW_PREFIX}{source_namespace}"

        # Load source schema for introspection
        source = self.catalog.load_table(f"{source_namespace}.{source_table}")
        introspector = SchemaIntrospector(source.schema())
        corruptible = introspector.corruptible_columns

        if not corruptible:
            raise ValueError(f"No corruptible columns found in {source_namespace}.{source_table}")

        # Determine which rows to corrupt
        n_corrupt = max(1, int(len(records) * self.config.rate))
        corrupt_indices = set(self.rng.sample(range(len(records)), min(n_corrupt, len(records))))

        manifest = ChaosManifest(
            source_table=f"{source_namespace}.{source_table}",
            shadow_table=f"{shadow_ns}.{source_table}",
            total_rows=len(records),
            corruption_rate=self.config.rate,
            seed=self.config.seed,
        )

        # Apply corruptions
        corrupted = [
            self._corrupt_row(i, record, corruptible, corrupt_indices, manifest)
            for i, record in enumerate(records)
        ]

        # Write to shadow table
        shadow_table = get_or_create_table(
            self.catalog, shadow_ns, source_table, source.schema()
        )
        if corrupted:
            append_data(shadow_table, corrupted)

        return corrupted, manifest

    def inject_table(
        self,
        source_namespace: str,
        source_table: str,
        batch_rows: int | None = None,
        write_rows: int = 250_000,
    ) -> ChaosManifest:
        """Inject corruptions into a shadow copy of a table, reading and writing in batches.

        The streaming form of ``inject``: the source is read one data file at a time, and at
        most ``batch_rows`` rows are held as Python objects at a time. Memory is bounded by the
        largest data file (PyIceberg holds one file's batches in Arrow at once) plus up to
        ``write_rows`` corrupted rows in Arrow, not by the table's size. The same seed corrupts
        the same rows as ``inject`` given the table's rows in scan order. The shadow rows are
        written in one transaction, in appends of about ``write_rows`` rows.

        Args:
            source_namespace: Original table namespace (e.g., 'silver').
            source_table: Original table name (e.g., 'financial_facts').
            batch_rows: Rows converted to Python per batch; default from
                ``BRIGHTSMITH_CHAOS_BATCH_ROWS`` (10,000).
            write_rows: Corrupted rows buffered in Arrow per append to the shadow table
                (250,000). Each append is an Iceberg snapshot, and many snapshots in one
                transaction slow the commit badly, so small batches are buffered.

        Returns:
            The manifest documenting every corruption.

        Raises:
            ShadowRunRefused: another shadow run holds the project's slot, or free memory
                is below the floor (see ``guard``).
        """
        from brightsmith.infra.chaos_monkey.guard import shadow_run_slot

        SafetyGate.check(f"{SHADOW_PREFIX}{source_namespace}")
        with shadow_run_slot(f"chaos inject {source_namespace}.{source_table}"):
            return self._inject_table(
                source_namespace, source_table,
                default_batch_rows() if batch_rows is None else batch_rows, write_rows)

    def _inject_table(
        self, source_namespace: str, source_table: str, batch_rows: int, write_rows: int,
    ) -> ChaosManifest:
        from brightsmith.infra.governance_stamp import clear_dq
        from brightsmith.infra.iceberg_setup import records_to_arrow

        if batch_rows < 1:
            raise ValueError(f"batch_rows must be at least 1, got {batch_rows}")
        if write_rows < 1:
            raise ValueError(f"write_rows must be at least 1, got {write_rows}")
        shadow_ns = f"{SHADOW_PREFIX}{source_namespace}"
        source = self.catalog.load_table(f"{source_namespace}.{source_table}")
        corruptible = SchemaIntrospector(source.schema()).corruptible_columns
        if not corruptible:
            raise ValueError(f"No corruptible columns found in {source_namespace}.{source_table}")

        # Same draws, in the same order, as _inject: the row count first, then per row.
        total = _row_count(source)
        n_corrupt = max(1, int(total * self.config.rate))
        corrupt_indices = set(self.rng.sample(range(total), min(n_corrupt, total)))
        manifest = ChaosManifest(
            source_table=f"{source_namespace}.{source_table}",
            shadow_table=f"{shadow_ns}.{source_table}",
            total_rows=total,
            corruption_rate=self.config.rate,
            seed=self.config.seed,
        )
        if total == 0:
            # inject() with no records writes nothing; it still creates the shadow table.
            get_or_create_table(self.catalog, shadow_ns, source_table, source.schema())
            return manifest

        shadow_table = get_or_create_table(self.catalog, shadow_ns, source_table, source.schema())
        shadow_table.refresh()  # so clear_dq sees a DQ status stamped since this table was loaded
        i = 0
        pending: list = []  # corrupted batches in Arrow, waiting for one append
        pending_rows = 0
        with shadow_table.transaction() as tx:
            for rows in _python_batches(source, batch_rows):
                corrupted = [
                    self._corrupt_row(i + j, record, corruptible, corrupt_indices, manifest)
                    for j, record in enumerate(rows)
                ]
                i += len(rows)
                pending.append(records_to_arrow(shadow_table, corrupted))
                pending_rows += len(corrupted)
                del rows, corrupted
                if pending_rows >= write_rows:
                    tx.append(pa.concat_tables(pending))
                    pending, pending_rows = [], 0
            if pending:
                tx.append(pa.concat_tables(pending))
            clear_dq(tx, shadow_table)  # the last DQ run did not check these rows
        shadow_table.refresh()
        return manifest

    def _corrupt_row(
        self,
        i: int,
        record: dict,
        corruptible: list[ColumnProfile],
        corrupt_indices: set[int],
        manifest: ChaosManifest,
    ) -> dict:
        row = dict(record)  # copy
        if i not in corrupt_indices:
            return row
        n_cols = self.rng.randint(1, min(self.config.max_corruptions_per_row, len(corruptible)))
        targets = self.rng.sample(corruptible, n_cols)
        for col in targets:
            if col.corruption_fn is None:  # corruptible_columns filters these out; guard for the type checker
                continue
            original = row.get(col.name)
            corrupted_val, strategy = col.corruption_fn(original, self.rng)
            # Skip null injection on required fields to avoid schema violations
            if col.required and corrupted_val is None:
                continue
            manifest.add_corruption(CorruptionRecord(
                row_index=i,
                column=col.name,
                original_value=str(original),
                corrupted_value=str(corrupted_val),
                strategy=strategy,
                dimension=_strategy_to_dimension(strategy),
            ))
            row[col.name] = corrupted_val
        return row


DEFAULT_BATCH_ROWS = 10_000


def default_batch_rows() -> int:
    """Rows converted to Python per batch, from BRIGHTSMITH_CHAOS_BATCH_ROWS (default 10,000)."""
    raw = os.environ.get("BRIGHTSMITH_CHAOS_BATCH_ROWS", "")
    if not raw:
        return DEFAULT_BATCH_ROWS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"BRIGHTSMITH_CHAOS_BATCH_ROWS must be a whole number, got {raw!r}") from None
    if value < 1:
        raise ValueError(f"BRIGHTSMITH_CHAOS_BATCH_ROWS must be at least 1, got {value}")
    return value


def _row_count(table) -> int:
    """The table's live row count: the planned files' record counts, or a counting pass
    over the batches when any file carries deletes (record counts would overstate it)."""
    tasks = list(table.scan().plan_files())
    if not any(task.delete_files for task in tasks):
        return sum(task.file.record_count for task in tasks)
    return sum(batch.num_rows for batch in _arrow_batches(table))


def _arrow_batches(table) -> Iterator:
    """The table's record batches in scan order, one data file at a time.

    PyIceberg's own batch reader schedules every file at once, so its memory grows with
    the table; reading task by task keeps one file's batches in flight.
    """
    from pyiceberg.io.pyarrow import ArrowScan

    scan = table.scan()
    for task in scan.plan_files():
        reader = ArrowScan(scan.table_metadata, scan.io, scan.projection(), scan.row_filter, scan.case_sensitive)
        yield from reader.to_record_batches([task])


def _python_batches(table, batch_rows: int) -> Iterator[list[dict]]:
    """The table's rows in scan order, as lists of at most ``batch_rows`` dicts."""
    for batch in _arrow_batches(table):
        for offset in range(0, batch.num_rows, batch_rows):
            yield batch.slice(offset, batch_rows).to_pylist()


def _strategy_to_dimension(strategy: str) -> str:
    """Map a corruption strategy to its DQ dimension.

    Covers all 10 dimensions:
    1. Completeness, 2. Validity, 3. Accuracy, 4. Reasonableness, 5. Freshness,
    6. Uniqueness, 7. Referential Integrity, 8. Coverage, 9. Consistency,
    10. Distribution.
    """
    mapping = {
        # Original 5 dimensions (cell-level)
        "null": "Completeness",
        "empty_string": "Completeness",
        "unicode_garbage": "Validity",
        "truncation": "Accuracy",
        "truncation_to_empty": "Completeness",
        "negative": "Validity",
        "nan": "Validity",
        "extreme_value": "Reasonableness",
        "zero": "Accuracy",
        "overflow": "Reasonableness",
        "future_date": "Freshness",
        "epoch": "Freshness",
        "far_past": "Freshness",
        "future_timestamp": "Freshness",
        "epoch_timestamp": "Freshness",
        # New 5 dimensions (cross-row, semantic, distribution)
        "exact_duplicate": "Uniqueness",
        "near_duplicate": "Uniqueness",
        "orphan_fk": "Referential Integrity",
        "entity_removal": "Coverage",
        "period_removal": "Coverage",
        "column_swap": "Consistency",
        "entity_mix": "Consistency",
        "temporal_shift": "Consistency",
        "value_spike": "Distribution",
        "sign_flip": "Distribution",
        "uniform_dates": "Distribution",
    }
    return mapping.get(strategy, "Validity")
