"""Disposable controllers for process-death and repeated-signal regressions."""

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from app.process_control import APPLICATION_CONTEXT, WorkerSupervisor, initialize_worker
from app.process_helpers import child_pids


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
        ready.send_bytes(b'ready')
        ready.close()
        while True:
            time.sleep(.01)
    finally:
        (root / 'cleanup-started').write_text('yes')
        time.sleep(.2)
        (root / 'cleanup-finished').write_text('yes')


def stubborn_worker(ready):
    initialize_worker('mqtt')
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    ready.send_bytes(b'ready')
    ready.close()
    while True:
        time.sleep(.01)


def controller(root, mode):
    root = Path(root)
    receiver, sender = APPLICATION_CONTEXT.Pipe(duplex=False)
    if mode == 'stubborn':
        with WorkerSupervisor(APPLICATION_CONTEXT.Process) as supervisor:
            process = supervisor.start(stubborn_worker, args=(sender,), shutdown_grace_seconds=.05)
            sender.close()
            assert receiver.poll(8)
            assert receiver.recv_bytes() == b'ready'
            receiver.close()
            (root / 'processes.json').write_text(json.dumps({'worker': process.pid, 'helpers': sorted(child_pids() - {process.pid})}))
        assert process.exitcode == -signal.SIGKILL
        (root / 'kill-confirmed').write_text('yes')
        (root / 'cleanup-finished').write_text('yes')
        return
    process = APPLICATION_CONTEXT.Process(target=termination_worker, args=(root, sender))
    process.start()
    sender.close()
    assert receiver.poll(8)
    assert receiver.recv_bytes() == b'ready'
    receiver.close()
    (root / 'processes.json').write_text(json.dumps({'worker': process.pid, 'helpers': sorted(child_pids() - {process.pid})}))
    if mode == 'death':
        os._exit(0)
    try:
        process.terminate()
        deadline = time.monotonic() + 3
        while not (root / 'cleanup-started').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (root / 'cleanup-started').exists()
        process.terminate()
        process.join(timeout=4)
        assert process.exitcode == 0
        assert (root / 'cleanup-finished').exists()
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=3)
        assert not process.is_alive()


def _scenario(root, die):
    root = Path(root)
    # Only this disposable controller adopts its own diagnostic descendants.
    # pytest's process ownership and other tests are unaffected.
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    mode = 'death' if die is True else 'term' if die is False else die
    process = subprocess.Popen([sys.executable, '-B', '-m', 'tests.spawn_scenarios',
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
    controller(sys.argv[1], sys.argv[2])
