"""Resource guard for shadow (chaos monkey) runs.

A chaos cycle copies a table, corrupts it, writes a shadow table and runs every
DQ rule against it. The CLI streams the table in batches (``inject_table``), but
``inject(records)`` and the DQ run still cost memory in proportion to the table.
Run several at once and a laptop runs out of memory: an agent once improvised a harness that ran six cycles in parallel over
a 139k-row table, about a dozen Python processes at 3-4 GB each, and took the
machine down twice.

Two guards, applied by every entry point that does that work
(``ChaosInjector.inject``, the ``chaos_monkey inject`` CLI and
``dq_runner.run_rules(shadow=True)``), so a harness that calls the Python API
directly is held to them too:

1. One shadow run at a time per project. A second one is refused, not
   queued: a queued worker would already hold its copy of the table while it
   waited.
2. A free-memory floor. Below it the run refuses to start, with a message,
   instead of starting and taking the machine down.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Iterator
from pathlib import Path

try:  # Unix only; elsewhere the single-run guard is skipped.
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

DEFAULT_MIN_FREE_MB = 2048
_LOCK_NAME = ".shadow-run.lock"

# Re-entrant within one process: the CLI takes the slot and then calls
# ChaosInjector.inject, which takes it again.
_local = threading.local()


class ShadowRunRefused(RuntimeError):
    """A shadow run was refused: another is running, or memory is too low."""


def min_free_mb() -> int:
    """The free-memory floor, from BRIGHTSMITH_CHAOS_MIN_FREE_MB (default 2048)."""
    raw = os.environ.get("BRIGHTSMITH_CHAOS_MIN_FREE_MB", "")
    try:
        return int(raw) if raw else DEFAULT_MIN_FREE_MB
    except ValueError:
        return DEFAULT_MIN_FREE_MB


def available_mb() -> int:
    """Memory available to a new process, in MB."""
    import psutil

    return int(psutil.virtual_memory().available // (1024 * 1024))


def check_memory(what: str) -> None:
    """Refuse to start when available memory is below the floor."""
    floor = min_free_mb()
    free = available_mb()
    if free < floor:
        raise ShadowRunRefused(
            f"{what} refused: {free} MB of memory available, below the {floor} MB floor. "
            "A chaos cycle needs memory for the table's largest data file and its DQ run. Close other work or "
            "wait for other runs to finish, then retry. (Floor: BRIGHTSMITH_CHAOS_MIN_FREE_MB.)"
        )


def _lock_path() -> Path:
    from brightsmith import config

    return Path(config.PROJECT_ROOT) / "data" / _LOCK_NAME


@contextlib.contextmanager
def shadow_run_slot(what: str) -> Iterator[None]:
    """Hold the project's single shadow-run slot, after the memory check.

    Raises:
        ShadowRunRefused: another process holds the slot, or memory is too low.
    """
    depth = getattr(_local, "depth", 0)
    if depth:
        _local.depth = depth + 1
        try:
            yield
        finally:
            _local.depth -= 1
        return

    check_memory(what)
    if fcntl is None:  # pragma: no cover - Windows
        _local.depth = 1
        try:
            yield
        finally:
            _local.depth = 0
        return

    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            holder = handle.read().strip() or "another process"
            raise ShadowRunRefused(
                f"{what} refused: another shadow run is in progress ({holder}). "
                "Chaos cycles run one at a time: wait for it to finish. Never run "
                "cycles in parallel; each needs its own memory for the copy and its DQ run."
            ) from None
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid {os.getpid()}: {what}")
        handle.flush()
        _local.depth = 1
        try:
            yield
        finally:
            _local.depth = 0
            handle.seek(0)
            handle.truncate()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()
