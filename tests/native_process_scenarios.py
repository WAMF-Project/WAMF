"""Disposable controllers for process-death and repeated-signal regressions."""

import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from app.native_worker import _watch_core
from app.process_control import WorkerSupervisor, initialize_worker


def termination_worker(root, ready):
    initialize_worker('mqtt')
    stopping = False

    def stop(*args):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        os.write(ready, b'1')
        os.close(ready)
        while True:
            time.sleep(.01)
    finally:
        (root / 'cleanup-started').write_text('yes')
        time.sleep(.2)
        (root / 'cleanup-finished').write_text('yes')


def stubborn_worker(ready):
    initialize_worker('mqtt')
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(ready, b'1')
    os.close(ready)
    while True:
        time.sleep(.01)


def controller(root, mode):
    root = Path(root)
    receiver, sender = os.pipe()
    with WorkerSupervisor() as supervisor:
        read_lifeline = supervisor.lifeline[0]
        process = subprocess.Popen([sys.executable, '-B', '-m', 'tests.native_process_scenarios',
                                    str(root), 'worker', mode, str(read_lifeline), str(sender)],
                                   pass_fds=(read_lifeline, sender))
        supervisor.children[process] = .05 if mode == 'stubborn' else 4
        os.close(sender)
        with os.fdopen(receiver, 'rb') as readiness:
            assert readiness.read(1) == b'1'
        (root / 'processes.json').write_text(json.dumps({'worker': process.pid, 'helpers': []}))
        if mode == 'death':
            os._exit(0)
        if mode == 'term':
            process.terminate()
            deadline = time.monotonic() + 3
            while not (root / 'cleanup-started').exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert (root / 'cleanup-started').exists()
    if mode == 'stubborn':
        assert process.returncode == -signal.SIGKILL
        (root / 'kill-confirmed').write_text('yes')
        (root / 'cleanup-finished').write_text('yes')
    else:
        assert process.returncode == 0
        assert (root / 'cleanup-finished').exists()


def _scenario(root, die):
    root = Path(root)
    # Only this disposable controller adopts its own diagnostic descendants.
    # pytest's process ownership and other tests are unaffected.
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    mode = 'death' if die is True else 'term' if die is False else die
    process = subprocess.Popen([sys.executable, '-B', '-m', 'tests.native_process_scenarios',
                                str(root), mode],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    owned = []
    try:
        _, error = process.communicate(timeout=12)
        assert process.returncode == 0, error
        data = json.loads((root / 'processes.json').read_text())
        owned = [data['worker'], *data['helpers']]
        deadline = time.monotonic() + 3
        while not (root / 'cleanup-finished').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (root / 'cleanup-finished').exists()
        for pid in owned:
            while Path(f'/proc/{pid}').exists() and time.monotonic() < deadline:
                try:
                    found, _ = os.waitpid(pid, os.WNOHANG)
                    if found:
                        break
                except ChildProcessError:
                    pass
                time.sleep(.01)
            assert not Path(f'/proc/{pid}').exists(), f'Owned descendant {pid} survived'
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate(timeout=3)
        deadline = time.monotonic() + 2
        for pid in owned:
            while time.monotonic() < deadline:
                try:
                    found, _ = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if found:
                    break
                time.sleep(.01)


def parent_death_scenario(root):
    _scenario(root, True)


def repeated_term_scenario(root):
    _scenario(root, False)


def stubborn_shutdown_scenario(root):
    _scenario(root, 'stubborn')
    assert (Path(root) / 'kill-confirmed').exists()


if __name__ == '__main__':
    root, mode, *child = sys.argv[1:]
    if mode == 'worker':
        scenario, lifeline, sender = child
        threading.Thread(target=_watch_core, args=(int(lifeline),), daemon=True).start()
        if scenario == 'stubborn':
            stubborn_worker(int(sender))
        termination_worker(Path(root), int(sender))
    else:
        controller(root, mode)
