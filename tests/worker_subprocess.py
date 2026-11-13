"""Bound test scenarios that own threads and process-local state."""

import subprocess
import sys
from pathlib import Path


def run_worker_scenario(scenario, *args, timeout=12):
    """Run a thread-only scenario in a fresh interpreter and surface its diagnostics."""
    code = """
import importlib
import sys

scenario = getattr(importlib.import_module(sys.argv[1]), sys.argv[2])
scenario(*sys.argv[3:])
"""
    try:
        result = subprocess.run(
            [sys.executable, '-B', '-c', code, scenario.__module__, scenario.__name__, *map(str, args)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # subprocess.run has killed and reaped the child before raising.
        stderr = (exc.stderr or b'').decode(errors='replace')
        raise TimeoutError(f'{scenario.__name__} exceeded {timeout}s. Child killed and reaped.\n{stderr}') from exc
    assert result.returncode == 0, (
        f'{scenario.__name__} exited with status {result.returncode}\n{result.stdout}{result.stderr}'
    )
