"""Spawn ownership and bounded private restart requests."""

import json
import multiprocessing
import os
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from app import process_control as control
from app import process_helpers as helpers
from tests.worker_subprocess import run_worker_scenario


def channel(monkeypatch):
    supervisor = control.WorkerSupervisor(MagicMock())
    capability = supervisor.create_restart_capability()
    # Model spawn's duplicated endpoint; registering closes the parent's copy.
    endpoint = capability.endpoint.dup()
    child = control.RestartCapability(endpoint, capability.generation)
    parent = MagicMock()
    parent.is_alive.return_value = True
    monkeypatch.setattr(control.multiprocessing, 'parent_process', lambda: parent)
    child.bind()
    process = MagicMock(pid=123, exitcode=None)
    supervisor.register_web_worker(process)
    return supervisor, child


def test_context_is_explicit_spawn_without_changing_default():
    default = multiprocessing.get_start_method(allow_none=True)
    assert control.APPLICATION_CONTEXT.get_start_method() == 'spawn'
    assert multiprocessing.get_start_method(allow_none=True) == default
    from app.mqtt_runtime import MqttRuntimeDiagnostics
    with patch('app.mqtt_runtime._RuntimeManager') as manager:
        MqttRuntimeDiagnostics().close()
    assert manager.call_args.kwargs['ctx'] is control.APPLICATION_CONTEXT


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
        assert supervisor.restart_generation is None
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
        supervisor.web_worker.exitcode = 1
        supervisor.poll_restart()
        assert supervisor.restart_receiver is None
        assert not supervisor.restart_requested
        capability.parent.is_alive.return_value = False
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
    monkeypatch.setattr(control.multiprocessing, 'parent_process', lambda: None)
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


def test_parent_monitor_has_a_hard_cleanup_deadline(monkeypatch):
    parent = MagicMock()
    monkeypatch.setattr(control.multiprocessing, 'parent_process', lambda: parent)
    monkeypatch.setattr(control, '_parent_monitor', None)
    with (patch.object(control.signal, 'signal'),
          patch.object(control.threading, 'Thread') as thread,
          patch('multiprocessing.connection.wait') as wait,
          patch.object(control.os, 'kill') as kill,
          patch.object(control.os, '_exit') as exit_process,
          patch.object(control.time, 'sleep') as sleep):
        control.initialize_worker('mqtt')
        thread.call_args.kwargs['target']()
        wait.assert_called_once_with([parent.sentinel])
        kill.assert_called_once_with(os.getpid(), control.signal.SIGTERM)
        sleep.assert_called_once_with(control.PARENT_DEATH_GRACE_SECONDS)
        exit_process.assert_called_once_with(1)


def test_mqtt_initialization_failure_restores_signal_handler(monkeypatch):
    import speciesid
    monkeypatch.setattr(speciesid, 'initialize_worker', lambda *args: None)
    monkeypatch.setattr(speciesid, '_mqtt_runtime_settings', MagicMock())
    monkeypatch.setattr(speciesid, 'initialize_worker_classifier', MagicMock(side_effect=RuntimeError('synthetic')))
    previous = control.signal.getsignal(control.signal.SIGTERM)
    with pytest.raises(RuntimeError, match='synthetic'):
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


def test_unresolved_worker_prevents_exec():
    child = MagicMock(pid=123, exitcode=None)
    child.is_alive.return_value = True
    with patch.object(control, 'reexec_application') as execute:
        with (pytest.raises(RuntimeError, match='did not terminate'),
              control.WorkerSupervisor(MagicMock(return_value=child)) as supervisor):
            supervisor.start(lambda: None, shutdown_grace_seconds=.01)
            supervisor._request_shutdown(control.signal.SIGUSR1, None)
        execute.assert_not_called()
    assert child.join.call_args_list[-1].kwargs == {'timeout': 5}


def test_exec_failure_closes_helper_handoff(monkeypatch):
    monkeypatch.setattr(helpers, 'child_pids', lambda: set())
    monkeypatch.delenv(helpers.HANDOFF_ENV, raising=False)
    descriptor = None
    with pytest.raises(OSError), helpers.helper_handoff(set()):
        descriptor = int(os.environ[helpers.HANDOFF_ENV])
        assert os.get_inheritable(descriptor)
        raise OSError('synthetic exec failure')
    assert helpers.HANDOFF_ENV not in os.environ
    with pytest.raises(OSError):
        os.fstat(descriptor)


def test_handoff_refuses_unowned_or_reused_identity(monkeypatch):
    fd = os.memfd_create('wamf-reexec-helpers')
    try:
        os.write(fd, json.dumps({'owner': os.getpid(), 'helpers': [[os.getpid(), 0]]}).encode())
        os.lseek(fd, 0, os.SEEK_SET)
        monkeypatch.setenv(helpers.HANDOFF_ENV, str(fd))
        with patch.object(helpers.os, 'waitpid') as wait:
            with pytest.raises(RuntimeError, match='identity mismatch'):
                helpers.reap_reexec_helpers(timeout=.01)
            wait.assert_not_called()
    finally:
        # reap_reexec_helpers owns and closes the validated descriptor.
        monkeypatch.delenv(helpers.HANDOFF_ENV, raising=False)


def test_unknown_child_prevents_restart():
    before = helpers.child_pids()
    child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(20)'])
    try:
        with pytest.raises(RuntimeError, match='Unresolved child'), helpers.helper_handoff(before):
            pytest.fail('Unexpected helper handoff')
    finally:
        child.kill()
        child.wait(timeout=3)


def test_live_helper_handoff_has_a_deadline(monkeypatch):
    child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(20)'])
    descriptor = os.memfd_create('wamf-reexec-helpers')
    try:
        parent, started = helpers._identity(child.pid)
        assert parent == os.getpid()
        os.write(descriptor, json.dumps({'owner': os.getpid(), 'helpers': [[child.pid, started]]}).encode())
        os.lseek(descriptor, 0, os.SEEK_SET)
        monkeypatch.setenv(helpers.HANDOFF_ENV, str(descriptor))
        start = time.monotonic()
        with pytest.raises(RuntimeError, match='did not terminate'):
            helpers.reap_reexec_helpers(timeout=.03)
        assert time.monotonic() - start < 1
    finally:
        child.kill()
        child.wait(timeout=3)


def test_supervisor_death_stops_worker_and_helpers(tmp_path):
    from tests.spawn_scenarios import parent_death_scenario
    run_worker_scenario(parent_death_scenario, tmp_path, timeout=18)


def test_repeated_termination_completes_cleanup(tmp_path):
    from tests.spawn_scenarios import repeated_term_scenario
    run_worker_scenario(repeated_term_scenario, tmp_path, timeout=18)


def test_stubborn_worker_is_killed_and_reaped_within_bounds(tmp_path):
    from tests.spawn_scenarios import stubborn_shutdown_scenario
    run_worker_scenario(stubborn_shutdown_scenario, tmp_path, timeout=18)
