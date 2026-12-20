"""Direct worker ownership and bounded private restart requests."""

import json
import os
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from app import process_control as control
from tests.worker_subprocess import run_worker_scenario


def channel(monkeypatch):
    supervisor = control.WorkerSupervisor()
    capability = supervisor.create_restart_capability()
    endpoint = capability.endpoint.dup()
    monkeypatch.setattr(control.os, 'getppid', lambda: capability.core_pid)
    child = control.RestartCapability(endpoint, capability.generation, capability.core_pid)
    child.bind()
    process = MagicMock(pid=123, poll=lambda: None)
    supervisor.register_web_worker(process)
    return supervisor, child


@pytest.mark.parametrize('payload', [b'not-json', b'[]', b'null', b'\xff', b'x' * 600,
    b'{"version":true,"operation":"restart","generation":"wrong"}',
    b'{"version":1,"operation":"stop","generation":"wrong"}'])
def test_malformed_messages_do_not_restart(monkeypatch, payload):
    supervisor, capability = channel(monkeypatch)
    try:
        capability.endpoint.send(payload)
        supervisor.poll_restart()
        assert not supervisor.stopping
        assert not supervisor.restart_requested
    finally:
        capability.close()
        supervisor.invalidate_restart()


def test_generation_role_and_duplicate_requests(monkeypatch):
    supervisor, capability = channel(monkeypatch)
    try:
        capability.endpoint.send(json.dumps({'version': 1, 'operation': 'restart', 'generation': 'stale'}).encode())
        supervisor.poll_restart()
        assert not supervisor.restart_requested
        assert capability.request()
        assert capability.request()
        supervisor.poll_restart()
        assert supervisor.restart_requested and supervisor.stopping
        # Operator stop overrides both the accepted and queued duplicate request.
        supervisor._request_shutdown(__import__('signal').SIGTERM, None)
        supervisor.poll_restart()
        assert not supervisor.restart_requested
    finally:
        capability.close()
        supervisor.invalidate_restart()


def test_duplicate_json_fields_are_rejected(monkeypatch):
    supervisor, capability = channel(monkeypatch)
    try:
        capability.endpoint.send((
            '{"version":2,"version":1,"operation":"restart","generation":"'
            + capability.generation + '"}').encode())
        supervisor.poll_restart()
        assert not supervisor.restart_requested
    finally:
        capability.close()
        supervisor.invalidate_restart()


def test_worker_replacement_invalidates_old_capability(monkeypatch):
    supervisor, old = channel(monkeypatch)
    try:
        replacement = supervisor.create_restart_capability()
        assert replacement.generation != old.generation
        assert not old.request()
        assert not supervisor.restart_requested
        # No registered Flask process: even a valid generation has no authority.
        replacement.endpoint.send(json.dumps({'version': 1, 'operation': 'restart', 'generation': replacement.generation}).encode())
        supervisor.poll_restart()
        assert not supervisor.restart_requested
    finally:
        old.close()
        supervisor.invalidate_restart()


def test_registration_cannot_transfer_an_old_workers_authority(monkeypatch):
    supervisor, old = channel(monkeypatch)
    try:
        with pytest.raises(RuntimeError, match='fresh restart capability'):
            supervisor.register_web_worker(MagicMock(pid=124, exitcode=None))
        assert supervisor.web_worker is None
        assert supervisor.restart_receiver is None
        assert not old.request()
        assert not supervisor.restart_requested
    finally:
        old.close()
        supervisor.invalidate_restart()


def test_dead_worker_cannot_restart(monkeypatch):
    supervisor, capability = channel(monkeypatch)
    try:
        assert capability.request()
        supervisor.web_worker.poll = lambda: 1
        supervisor.poll_restart()
        assert supervisor.restart_receiver is None
        assert not supervisor.restart_requested
        monkeypatch.setattr(control.os, 'getppid', lambda: 1)
        assert not capability.available()
    finally:
        capability.close()
        supervisor.invalidate_restart()


def test_saturated_channel_does_not_block(monkeypatch):
    supervisor, capability = channel(monkeypatch)
    try:
        start = time.monotonic()
        for _ in range(1000):
            if not capability.request():
                break
        else:
            pytest.fail('Expected bounded datagram queue to fill')
        assert time.monotonic() - start < 1
    finally:
        capability.close()
        supervisor.invalidate_restart()


def test_delayed_request_keeps_its_original_capability(monkeypatch):
    old, new = MagicMock(), MagicMock()
    monkeypatch.setattr(control, '_restart_capability', old)
    monkeypatch.setattr(control, '_restart_scheduled', False)
    with patch.object(control.threading, 'Thread') as thread, patch.object(control.time, 'sleep'):
        control.schedule_restart()
        monkeypatch.setattr(control, '_restart_capability', new)
        thread.call_args.kwargs['target']()
    old.request.assert_called_once()
    new.request.assert_not_called()


def test_worker_initialization_installs_its_own_state(monkeypatch):
    handlers = {}
    monkeypatch.setattr(control.signal, 'signal', lambda s, h: handlers.__setitem__(s, h))
    monkeypatch.setattr(control, 'INSTANCE_ID', 'old')
    monkeypatch.setattr(control, '_restart_capability', None)
    monkeypatch.setattr(control, '_restart_scheduled', True)
    control.initialize_worker('webui')
    assert control.INSTANCE_ID != 'old'
    assert not control._restart_scheduled
    assert not control.native_restart_available()
    assert handlers[control.signal.SIGINT] == control.signal.SIG_IGN
    assert handlers[control.signal.SIGUSR1] == control.signal.SIG_IGN
    with pytest.raises(RuntimeError, match='restricted'):
        control.initialize_worker('mqtt', MagicMock())


def test_parent_monitor_has_a_hard_cleanup_deadline():
    from app import native_worker

    fd, write = os.pipe()
    os.close(write)
    with (patch.object(native_worker.os, 'kill') as kill,
          patch.object(native_worker.os, '_exit') as exit_process,
          patch.object(native_worker.time, 'sleep') as sleep):
        native_worker._watch_core(fd)
        kill.assert_called_once_with(os.getpid(), control.signal.SIGTERM)
        sleep.assert_called_once_with(35)
        exit_process.assert_called_once_with(1)
    with pytest.raises(OSError):
        os.fstat(fd)


def test_mqtt_initialization_failure_restores_signal_handler(monkeypatch):
    import speciesid
    monkeypatch.setattr(speciesid, 'initialize_worker', lambda *args: None)
    monkeypatch.setattr(speciesid, '_mqtt_runtime_settings', MagicMock())
    monkeypatch.setattr(speciesid, 'initialize_worker_classifier', MagicMock(side_effect=RuntimeError('synthetic')))
    previous = control.signal.getsignal(control.signal.SIGTERM)
    with patch('speciesid.mqtt.Client'), pytest.raises(RuntimeError, match='synthetic'):
        speciesid.run_mqtt_client()
    assert control.signal.getsignal(control.signal.SIGTERM) is previous


def test_scheduler_restores_disabled_wakeup_descriptor(monkeypatch):
    from app import retention_scheduler as scheduler
    handlers = {}
    monkeypatch.setattr(scheduler, 'initialize_worker', lambda *args: None)
    monkeypatch.setattr(scheduler.signal, 'signal', lambda signum, handler: handlers.__setitem__(signum, handler))
    previous = scheduler.signal.set_wakeup_fd(-1)
    fake = MagicMock()
    fake.start.side_effect = lambda: handlers[control.signal.SIGTERM](control.signal.SIGTERM, None)
    config = {'retention': {'schedule': {'enabled': True, 'time': '03:00', 'timezone': 'UTC'}}}
    try:
        scheduler.run_scheduler_child(config, scheduler_factory=lambda *args, **kwargs: fake)
        assert scheduler.signal.set_wakeup_fd(-1) == -1
    finally:
        scheduler.signal.set_wakeup_fd(previous)


@pytest.mark.parametrize('result', ['stalled', 'forced', 'unclean', 'poll-failed', 'unowned'])
def test_unresolved_or_unclean_worker_prevents_exec(monkeypatch, result):
    import speciesid

    timeout = subprocess.TimeoutExpired('worker', 0)
    waits = {'stalled': [timeout, timeout], 'forced': [timeout, -9], 'unclean': [1], 'poll-failed': [0]}
    child = MagicMock(pid=123, wait=MagicMock(side_effect=waits.get(result, [])))
    child.poll.return_value = None
    if result == 'poll-failed':
        child.poll.side_effect = OSError('cannot confirm process state')
    reexec = MagicMock()
    def supervise(lifecycle, workers):
        if result != 'unowned':
            workers.children[child] = 0
        workers.mqtt_worker = child
        workers._request_shutdown(control.signal.SIGUSR1, None)
    monkeypatch.setattr(speciesid, '_main', supervise)
    monkeypatch.setattr(speciesid, 'reexec_application', reexec)
    with pytest.raises(RuntimeError, match='restart refused'):
        speciesid.main()
    reexec.assert_not_called()
    assert child.terminate.call_count == (result != 'unowned')
    assert child.kill.call_count == (result in {'stalled', 'forced'})


def test_supervisor_death_stops_worker_and_helpers(tmp_path):
    from tests.native_process_scenarios import parent_death_scenario
    run_worker_scenario(parent_death_scenario, tmp_path, timeout=18)


def test_repeated_termination_completes_cleanup(tmp_path):
    from tests.native_process_scenarios import repeated_term_scenario
    run_worker_scenario(repeated_term_scenario, tmp_path, timeout=18)


def test_stubborn_worker_is_killed_and_reaped_within_bounds(tmp_path):
    from tests.native_process_scenarios import stubborn_shutdown_scenario
    run_worker_scenario(stubborn_shutdown_scenario, tmp_path, timeout=18)
