"""Resource guard for shadow (chaos) runs.

An agent-written harness ran six chaos cycles in parallel over a 139k-row
table and crashed the machine twice. Every entry point that copies a table
into memory for a shadow run now takes the project's single slot and checks a
free-memory floor first.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from argparse import Namespace
from unittest.mock import patch

import pytest

import brightsmith.config as cfg
from brightsmith.infra.chaos_monkey import guard
from brightsmith.infra.chaos_monkey.guard import ShadowRunRefused, shadow_run_slot


@pytest.fixture
def project(tmp_path, monkeypatch):
    saved = cfg.get_config()
    cfg.configure(project_root=tmp_path)
    monkeypatch.setattr(guard, "available_mb", lambda: 64_000)
    yield tmp_path
    cfg.configure(
        project_root=saved.project_root,
        project_name=saved.project_name,
        require_human_approval=saved.require_human_approval,
    )


@pytest.fixture
def held_by_other_process(project):
    """A second process holding the slot, as a parallel harness worker would."""
    ready = project / "ready"
    code = textwrap.dedent(f"""
        import time, pathlib
        import brightsmith.config as cfg
        from brightsmith.infra.chaos_monkey import guard
        cfg.configure(project_root=pathlib.Path({str(project)!r}))
        guard.available_mb = lambda: 64_000
        with guard.shadow_run_slot("worker 1"):
            pathlib.Path({str(ready)!r}).write_text("x")
            time.sleep(30)
    """)
    proc = subprocess.Popen([sys.executable, "-c", code])
    deadline = time.time() + 20
    while not ready.exists():
        assert proc.poll() is None, "holder process exited early"
        assert time.time() < deadline, "holder never took the slot"
        time.sleep(0.05)
    yield proc
    proc.kill()
    proc.wait()


def test_a_second_process_is_refused_not_queued(held_by_other_process):
    started = time.time()
    with pytest.raises(ShadowRunRefused, match=rf"another shadow run is in progress \(pid {held_by_other_process.pid}"):
        with shadow_run_slot("worker 2"):
            pass
    assert time.time() - started < 2, "refusal must be immediate, not a wait"


def test_slot_is_free_again_after_release(project):
    with shadow_run_slot("first"):
        pass
    with shadow_run_slot("second"):
        pass


def test_slot_is_reentrant_within_one_process(project):
    """The CLI takes the slot and then calls ChaosInjector.inject, which takes it again."""
    with shadow_run_slot("outer"), shadow_run_slot("inner"):
        pass


def test_low_memory_refuses_with_the_numbers(project, monkeypatch):
    monkeypatch.setattr(guard, "available_mb", lambda: 900)
    with pytest.raises(ShadowRunRefused, match=r"900 MB of memory available, below the 2048 MB floor"):
        with shadow_run_slot("inject"):
            pass


def test_memory_floor_is_configurable(project, monkeypatch):
    monkeypatch.setattr(guard, "available_mb", lambda: 900)
    monkeypatch.setenv("BRIGHTSMITH_CHAOS_MIN_FREE_MB", "512")
    with shadow_run_slot("inject"):
        pass


def test_shadow_dq_run_is_refused_while_another_holds_the_slot(held_by_other_process):
    from brightsmith.infra.dq_runner import run_rules

    with patch("brightsmith.infra.dq_runner.load_rules") as load:
        with pytest.raises(ShadowRunRefused):
            run_rules(shadow=True, catalog=object())
    load.assert_not_called()


def test_real_dq_run_is_not_gated(project, monkeypatch):
    """Only shadow runs copy tables for corruption; a real run is not refused."""
    from brightsmith.infra.dq_runner import run_rules

    monkeypatch.setattr(guard, "available_mb", lambda: 1)
    with patch("brightsmith.infra.dq_runner.load_rules", return_value=[]), \
         patch("brightsmith.infra.dq_runner._write_governance_results"):
        assert run_rules(catalog=object())["rules_total"] == 0


def test_injector_is_refused_while_another_holds_the_slot(held_by_other_process, monkeypatch):
    from brightsmith.infra.chaos_monkey.injector import ChaosInjector

    monkeypatch.setenv("CHAOS_MONKEY_ENABLED", "true")
    monkeypatch.setenv("BRIGHTSMITH_ENV", "dev")
    with pytest.raises(ShadowRunRefused):
        ChaosInjector(catalog=None).inject("silver", "facts", [])


def test_cli_inject_refuses_before_reading_the_table(project, monkeypatch, capsys):
    """Reading the table is what costs the memory, so the check comes first."""
    from brightsmith.infra.chaos_monkey.__main__ import _cmd_inject

    monkeypatch.setenv("CHAOS_MONKEY_ENABLED", "true")
    monkeypatch.setenv("BRIGHTSMITH_ENV", "dev")
    monkeypatch.setattr(guard, "available_mb", lambda: 100)
    with patch("brightsmith.infra.iceberg_setup.read_with_duckdb") as read, \
         patch("brightsmith.infra.iceberg_setup.get_catalog") as get_catalog:
        with pytest.raises(SystemExit) as exit_info:
            _cmd_inject(Namespace(table="silver.facts", rate=0.07, seed=1))
    assert exit_info.value.code == 1
    read.assert_not_called()
    get_catalog.assert_not_called()
    assert "below the 2048 MB floor" in capsys.readouterr().err


def test_lock_file_lives_in_the_gitignored_data_dir(project):
    with shadow_run_slot("x"):
        assert (project / "data" / ".shadow-run.lock").read_text() == f"pid {os.getpid()}: x"
