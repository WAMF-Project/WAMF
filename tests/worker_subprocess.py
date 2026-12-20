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


def mock_web_listener(serve=lambda app, host, port: None):
    """Use a request-loop boundary while avoiding an actual listener."""
    import signal
    from contextlib import ExitStack
    from unittest.mock import patch

    import webui

    class Listener:
        def __init__(self, host, port, app):
            self.address = host, port
            self.app = app

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def handle_request(self):
            serve(self.app, *self.address)
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    class Fixture(ExitStack):
        def __enter__(self):
            self.enter_context(patch.dict(webui.app.extensions))
            self.enter_context(patch('werkzeug.serving.ThreadedWSGIServer', Listener))
            return self

    return Fixture()


def mock_worker_start(factory):
    """Exercise Core's orchestration without booting resident workers."""
    from unittest.mock import patch

    def start(supervisor, role, config, database, **options):
        if supervisor.stopping:
            return None
        child = factory(role, config, database, **options)
        supervisor.children[child] = options.get('grace', 10)
        return child

    return patch('app.process_control.WorkerSupervisor.start', start)
