"""Fault-injection regressions for bounded, owned lifecycle cleanup."""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app import mqtt_runtime as runtime
from app import process_control as control
from app import process_helpers as helpers
from tests.worker_subprocess import run_worker_scenario


class BlockedStore(runtime._RuntimeStore):
    def stop(self, generation):
        while True:
            time.sleep(.1)


class BlockedManager(runtime._RuntimeManager):
    pass


logger = logging.getLogger(__name__)


BlockedManager.register('MqttRuntimeStore', BlockedStore)


def manager_fault_scenario(mode):
    factory = BlockedManager if mode == 'rpc' else runtime._RuntimeManager
    with patch.object(runtime, '_RuntimeManager', factory):
        owner = runtime.MqttRuntimeDiagnostics()
    writer = owner.begin_worker()
    process = owner._manager._process
    descriptor = os.pidfd_open(process.pid)
    stopped = False
    try:
        if mode == 'paused':
            signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
            stopped = True
        elif mode == 'dead':
            process.kill()
            process.join(timeout=2)
        start = time.monotonic()
        owner.stop_worker(writer)
        withdrawn = time.monotonic() - start
        if mode == 'paused':
            start = time.monotonic()
            with pytest.raises(RuntimeError, match='Could not initialise'):
                owner.begin_worker()
            assert time.monotonic() - start < 4
        # Never read a paused manager from the controller merely to inspect it.
        start = time.monotonic()
        owner.close()
        closed = time.monotonic() - start
        assert withdrawn < 4, withdrawn
        assert closed < 8, closed
        assert process.exitcode is not None
        assert not Path(f'/proc/{process.pid}').exists()
        assert not Path(owner._directory.name).exists()
        # Repeated close is a local no-op, including after forced termination.
        owner.close()
        with pytest.raises(RuntimeError, match='manager is closed'):
            owner.begin_worker()
        assert helpers.child_pids() <= {helpers.resource_tracker._resource_tracker._pid}
        print(json.dumps({'mode': mode, 'stop_seconds': withdrawn,
                          'close_seconds': closed, 'exitcode': process.exitcode}))
    finally:
        if process.is_alive():
            if stopped:
                signal.pidfd_send_signal(descriptor, signal.SIGCONT)
            process.kill()
        process.join(timeout=2)
        os.close(descriptor)
        owner.close()


@pytest.mark.parametrize('mode', ['paused', 'rpc', 'dead'])
def test_manager_fault_is_bounded_and_reaped(mode):
    run_worker_scenario(manager_fault_scenario, mode, timeout=22)


def test_manager_control_is_owner_only(monkeypatch):
    owner = runtime.MqttRuntimeDiagnostics()
    try:
        with monkeypatch.context() as local:
            local.setattr(owner, '_owner_pid', -1)
            with pytest.raises(RuntimeError, match='Only the diagnostics owner'):
                owner.close()
            with pytest.raises(RuntimeError, match='Only the diagnostics owner'):
                owner.stop_worker(MagicMock())
    finally:
        owner.close()


@pytest.mark.parametrize('arguments', [
    ['-c', 'import time;time.sleep(.2);raise SystemExit(7)',
     'from multiprocessing.resource_tracker import main;main(123)'],
    ['-c', 'import time;time.sleep(.2);raise SystemExit(7)', '-c',
     'from multiprocessing.resource_tracker import main;main(123)'],
])
def test_tracker_marker_cannot_consume_unrelated_popen_status(arguments):
    before = helpers.child_pids()
    child = subprocess.Popen([sys.executable, *arguments])
    try:
        with pytest.raises(RuntimeError, match='Unresolved child'), helpers.helper_handoff(before):
            pytest.fail('Unrelated child was granted helper identity')
        assert helpers.HANDOFF_ENV not in os.environ
        assert child.wait(timeout=3) == 7
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=3)


def test_genuine_tracker_identity_and_pipe_are_required(monkeypatch):
    helpers.resource_tracker.ensure_running()
    tracker = helpers.resource_tracker._resource_tracker
    assert helpers._owned_tracker(tracker._pid)
    real_read_bytes = Path.read_bytes
    command = Path(f'/proc/{tracker._pid}/cmdline')
    for malformed in [b'python\0-c\0not-a-tracker\0',
                      real_read_bytes(command) + b'extra\0',
                      real_read_bytes(command).replace(b'main(', b'main(+')]:
        with monkeypatch.context() as local:
            local.setattr(Path, 'read_bytes', lambda p, malformed=malformed: malformed if p == command else real_read_bytes(p))
            assert not helpers._owned_tracker(tracker._pid)
    with monkeypatch.context() as local:
        local.setattr(tracker, '_fd', -1)
        with pytest.raises(OSError):
            helpers._owned_tracker(tracker._pid)
    with monkeypatch.context() as local:
        local.setattr(tracker, '_pid', -1)
        assert not helpers._owned_tracker(os.getpid())


def test_cleanup_failures_are_aggregated_without_skipping_workers(monkeypatch):
    children = [MagicMock(pid=101, exitcode=0), MagicMock(pid=102, exitcode=0)]
    children[0].terminate.side_effect = RuntimeError('terminate fault')
    children[0].join.side_effect = RuntimeError('join fault')
    callback = MagicMock(side_effect=RuntimeError('callback fault'))
    close = MagicMock(side_effect=RuntimeError('close fault'))
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1)}
    with patch.object(control, 'reexec_application') as execute:
        with (pytest.raises(RuntimeError, match='restart refused') as error,
              control.WorkerSupervisor(MagicMock(side_effect=children), on_workers_stopped=close) as supervisor):
            supervisor.start(lambda: None, on_exit=callback)
            supervisor.start(lambda: None, on_exit=callback)
            supervisor._request_shutdown(signal.SIGUSR1, None)
        execute.assert_not_called()
    for child in children:
        child.terminate.assert_called_once()
        child.join.assert_called_once()
    assert callback.call_count == 2
    close.assert_called_once()
    for detail in ['terminate fault', 'join fault', 'callback fault', 'close fault']:
        assert detail in str(error.value)
    assert len(supervisor.cleanup_errors) == 5
    assert not supervisor.children_joined
    assert {s: signal.getsignal(s) for s in previous} == previous
    # No second callback, close or re-exec after an unsuccessful cleanup.
    with pytest.raises(RuntimeError, match='restart refused'):
        supervisor.__exit__(None, None, None)
    assert callback.call_count == 2
    close.assert_called_once()


def test_callback_failure_still_joins_each_worker():
    children = [MagicMock(pid=101, exitcode=0), MagicMock(pid=102, exitcode=None)]
    children[1].join.side_effect = [None, None]
    supervisor = control.WorkerSupervisor(MagicMock(side_effect=children))
    supervisor.start(lambda: None, on_exit=MagicMock(side_effect=ValueError('callback fault')))
    supervisor.start(lambda: None)
    with pytest.raises(RuntimeError, match='did not terminate') as error:
        supervisor.__exit__(None, None, None)
    assert 'callback fault' in str(error.value)
    assert children[0].join.call_count == 1
    assert children[1].join.call_count == 2
    children[1].kill.assert_called_once()
    assert not supervisor.children_joined


@pytest.mark.parametrize('failure', ['construction', 'start'])
def test_failed_restart_start_can_be_retried(monkeypatch, failure):
    capability = MagicMock()
    monkeypatch.setattr(control, '_restart_capability', capability)
    monkeypatch.setattr(control, '_restart_scheduled', False)
    with patch.object(control.threading, 'Thread') as thread, patch.object(control.time, 'sleep'):
        if failure == 'construction':
            thread.side_effect = RuntimeError('construction fault')
        else:
            thread.return_value.start.side_effect = RuntimeError('start fault')
        with pytest.raises(RuntimeError, match='fault'):
            control.schedule_restart(0)
        assert not control._restart_scheduled
        thread.side_effect = None
        thread.return_value.start.side_effect = None
        control.schedule_restart(0)
        assert control._restart_scheduled
        thread.call_args.kwargs['target']()
        capability.request.assert_called_once()
        control.schedule_restart(0)
        assert thread.call_count == 2


def test_concurrent_restart_requests_start_one_thread(monkeypatch):
    capability = MagicMock()
    monkeypatch.setattr(control, '_restart_capability', capability)
    monkeypatch.setattr(control, '_restart_scheduled', False)
    barrier = threading.Barrier(9)
    errors = []

    def request():
        try:
            barrier.wait(timeout=3)
            control.schedule_restart(0)
        except Exception as error:
            errors.append(error)
            logger.exception('Concurrent restart request failed')

    # Construct real calling threads before replacing only the scheduled one.
    callers = [threading.Thread(target=request) for _ in range(8)]
    with patch.object(control.threading, 'Thread') as scheduled:
        for caller in callers:
            caller.start()
        barrier.wait(timeout=3)
        for caller in callers:
            caller.join(timeout=3)
            assert not caller.is_alive()
        assert not errors
        assert scheduled.call_count == 1
        scheduled.return_value.start.assert_called_once()
        scheduled.call_args.kwargs['target']()
    capability.request.assert_called_once()


def paused_manager_worker_scenario(root):
    from tests.spawn_scenarios import termination_worker
    root = Path(root)
    owner = runtime.MqttRuntimeDiagnostics()
    writer = owner.begin_worker()
    manager = owner._manager._process
    descriptor = os.pidfd_open(manager.pid)
    receiver, sender = control.APPLICATION_CONTEXT.Pipe(duplex=False)
    child = None
    try:
        start = time.monotonic()
        with control.WorkerSupervisor(control.APPLICATION_CONTEXT.Process,
                                      on_workers_stopped=owner.close) as supervisor:
            child = supervisor.start(termination_worker, args=(root, sender),
                                     on_exit=lambda: owner.stop_worker(writer))
            sender.close()
            assert receiver.poll(8)
            assert receiver.recv_bytes() == b'ready'
            signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
            supervisor._request_shutdown(signal.SIGTERM, None)
        assert time.monotonic() - start < 15
        assert child.exitcode == 0
        assert (root / 'cleanup-finished').exists()
        assert not Path(f'/proc/{child.pid}').exists()
        assert not Path(f'/proc/{manager.pid}').exists()
        assert helpers.child_pids() <= {helpers.resource_tracker._resource_tracker._pid}
    finally:
        sender.close()
        receiver.close()
        if child is not None:
            if child.is_alive():
                child.kill()
            child.join(timeout=2)
        if manager.is_alive():
            signal.pidfd_send_signal(descriptor, signal.SIGCONT)
        owner.close()
        os.close(descriptor)


def test_paused_manager_does_not_prevent_real_worker_cleanup(tmp_path):
    run_worker_scenario(paused_manager_worker_scenario, tmp_path, timeout=25)


def test_manager_cleanup_continues_after_control_failure(monkeypatch):
    owner = runtime.MqttRuntimeDiagnostics()
    process = owner._manager._process
    try:
        with (patch.object(runtime, '_bounded_control', side_effect=RuntimeError('control fault')),
              pytest.raises(RuntimeError, match='restart refused') as error):
            owner.close()
        assert 'control fault' in str(error.value.__cause__.exceptions[0])
        assert process.exitcode is not None
        assert not Path(f'/proc/{process.pid}').exists()
    finally:
        owner.close()


@pytest.mark.parametrize('failure', ['start', 'store'])
def test_manager_partial_initialisation_removes_owned_socket_directory(tmp_path, monkeypatch, failure):
    directory_factory = runtime.TemporaryDirectory
    directories = []

    def directory(**kwargs):
        result = directory_factory(dir=tmp_path, **kwargs)
        directories.append(Path(result.name))
        return result

    monkeypatch.setattr(runtime, 'TemporaryDirectory', directory)
    method = 'start' if failure == 'start' else 'MqttRuntimeStore'
    with (patch.object(runtime._RuntimeManager, method, side_effect=RuntimeError('initialisation fault')),
          pytest.raises(RuntimeError, match='initialisation fault')):
        runtime.MqttRuntimeDiagnostics()
    assert directories
    assert all(not path.exists() for path in directories)
