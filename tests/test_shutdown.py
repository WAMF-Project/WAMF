"""Parent-owned shutdown, including real isolated process groups and workers."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from app.process_control import WorkerSupervisor


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
def test_supervisor_stops_all_children_before_joining_and_restores_handlers(signum):
    calls = []
    children = [MagicMock(pid=101), MagicMock(pid=102)]
    for index, child in enumerate(children):
        child.terminate.side_effect = lambda index=index: calls.append(('terminate', index))
        child.wait.side_effect = lambda timeout, index=index: calls.append(('join', index)) or 0
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    with WorkerSupervisor() as workers:
        workers.children.update(dict.fromkeys(children, 10))
        signal.getsignal(signum)(signum, None)
        assert workers.stopping
        assert workers.start('mqtt', {}, '/') is None
    assert calls == [('terminate', 0), ('terminate', 1), ('join', 0), ('join', 1)]
    assert all(signal.getsignal(sig) == handler for sig, handler in previous.items())


def test_startup_failure_cleans_up_already_started_children(monkeypatch):
    running = MagicMock(pid=101)
    monkeypatch.setattr('app.process_control.subprocess.Popen', MagicMock(side_effect=RuntimeError('launch failure')))
    with pytest.raises(RuntimeError, match='launch failure'), WorkerSupervisor() as workers:
        workers.children[running] = 10
        workers.start('retention', {}, '/')
    running.terminate.assert_called_once()
    running.wait.assert_called_once()


def test_signal_during_start_keeps_child_tracked(monkeypatch):
    child = MagicMock(pid=101)
    child.poll.return_value = None
    with WorkerSupervisor() as workers:
        def popen(*args, **kwargs):
            workers._request_shutdown(signal.SIGINT, None)
            return child
        launch = MagicMock(side_effect=popen)
        monkeypatch.setattr('app.process_control.subprocess.Popen', launch)
        assert workers.start('mqtt', {}, '/') is child
        assert workers.children[child] == 10
        assert workers.start('mqtt', {}, '/') is None
    launch.assert_called_once()
    child.terminate.assert_called_once()
    child.wait.assert_called_once()


def test_supervisor_kills_stalled_workers_and_shares_the_reap_deadline(monkeypatch):
    now = 0.0
    monkeypatch.setattr('app.process_control.time', SimpleNamespace(monotonic=lambda: now))
    flask, mqtt, retention = [MagicMock(pid=pid) for pid in (101, 102, 103)]
    mqtt.poll.return_value = None
    events = []

    def wait_for_exit(worker, timeout):
        nonlocal now
        if worker.kill.called:
            events.append(('reap', worker.pid, timeout))
            now += 1
            return -signal.SIGKILL
        events.append(('wait', worker.pid, timeout))
        now += timeout
        raise subprocess.TimeoutExpired('worker', timeout)

    for worker in (flask, mqtt, retention):
        worker.terminate.side_effect = lambda worker=worker: events.append(('term', worker.pid, now))
        worker.kill.side_effect = lambda worker=worker: events.append(('kill', worker.pid, now))
        worker.wait.side_effect = lambda timeout, worker=worker: wait_for_exit(worker, timeout)
    with WorkerSupervisor() as workers:
        workers.children.update({flask: 30, mqtt: 10, retention: 32})
        workers.mqtt_worker = mqtt
    assert events[:3] == [('term', 101, 0), ('term', 102, 0), ('term', 103, 0)]
    assert [event for event in events if event[0] == 'kill'] == [
        ('kill', 102, 10), ('kill', 101, 30), ('kill', 103, 32),
    ]
    assert [event for event in events if event[0] == 'reap'] == [
        ('reap', 102, 5), ('reap', 101, 4), ('reap', 103, 3),
    ]
    assert not workers.children


def test_supervisor_checks_exited_workers_with_equal_deadlines(monkeypatch):
    now = 0.0
    monkeypatch.setattr('app.process_control.time', SimpleNamespace(monotonic=lambda: now))
    flask, mqtt, retention = [MagicMock(pid=pid) for pid in (101, 102, 103)]
    mqtt.poll.return_value = 0
    waits = []

    def wait_for_flask(timeout):
        nonlocal now
        waits.append(('flask', timeout))
        if flask.kill.called:
            return -signal.SIGKILL
        now += timeout
        raise subprocess.TimeoutExpired('flask', timeout)

    def wait_for_retention(timeout):
        waits.append(('retention', timeout))
        return 0

    flask.wait.side_effect = wait_for_flask
    retention.wait.side_effect = wait_for_retention
    with WorkerSupervisor() as workers:
        workers.children.update({flask: 30, mqtt: 30, retention: 30})
        workers.mqtt_worker = mqtt
    assert waits == [('flask', 30), ('retention', 0), ('flask', 5)]
    flask.kill.assert_called_once()
    mqtt.terminate.assert_not_called()
    mqtt.wait.assert_not_called()
    mqtt.kill.assert_not_called()
    retention.kill.assert_not_called()
    assert not workers.children


def watchdog_signal(monkeypatch, signum):
    import speciesid
    from tests.worker_subprocess import mock_worker_start

    monkeypatch.setattr(speciesid, 'config', {
        'frigate': {'frigate_url': 'http://frigate', 'camera': ['birdcam']},
        'mqtt': {'host': 'mqtt', 'topic_prefix': 'frigate'},
        'classification': {'model': 'model.tflite', 'threshold': 0.7},
    })
    for name in ('load_config', 'ensure_schema', 'log_system_event'):
        monkeypatch.setattr(speciesid, name, MagicMock())
    flask, mqtt = [MagicMock(pid=pid, wait=MagicMock(return_value=0)) for pid in (101, 102)]
    flask.poll.return_value = mqtt.poll.return_value = None
    factory = MagicMock(side_effect=[flask, mqtt])
    def request_shutdown(seconds):
        signal.getsignal(signum)(signum, None)
    with (mock_worker_start(factory), patch('speciesid.time.sleep', side_effect=request_shutdown),
          patch('speciesid.reexec_application') as execute):
        speciesid.main()
    assert factory.call_count == 2
    assert factory.call_args_list[0].args[0] == 'webui'
    assert factory.call_args_list[0].kwargs['grace'] == 30
    assert factory.call_args_list[1].args[0] == 'mqtt'
    assert 'grace' not in factory.call_args_list[1].kwargs
    flask.terminate.assert_called_once()
    flask.wait.assert_called_once()
    mqtt.wait.assert_called_once()
    assert execute.call_count == (signum == signal.SIGUSR1)


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
@pytest.mark.usefixtures('standalone_startup_storage')
def test_watchdog_does_not_respawn_when_shutdown_requested_during_wait(monkeypatch, signum):
    watchdog_signal(monkeypatch, signum)


# Execute the actual native entry point and actual worker entry functions. Only
# ML inference, external services, and Flask's socket-serving loop are replaced.
# Signal handlers, subprocess launch, watchdog, and reaping are real.
RUNNER = 'from tests.lifecycle_children import launch\nif __name__ == "__main__":\n    launch(\'shutdown\')\n'


def _records(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _wait_for_workers(process, path, count):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        records = _records(path)
        if len(records) >= count:
            return records
        if process.poll() is not None:
            _, stderr = process.communicate()
            pytest.fail(f'Parent exited before workers were ready: {stderr}')
        time.sleep(0.02)
    pytest.fail('Workers did not become ready')


def _run_signal_test(tmp_path, signum, setup, group_signal, crash_once=False, repeat=False, recover=False):
    config = {
        'admin': {'auth_enabled': False},
        'frigate': {'frigate_url': 'http://frigate',
                    'mqtt_server': 'your-mqtt-server' if setup else 'mqtt',
                    'main_topic': 'frigate', 'camera': ['birdcam']},
        'classification': {'model': 'model.tflite', 'threshold': 0.7},
        'storage': {'database_path': str(tmp_path / 'data/speciesid.db')},
        'media': {'snapshots_path': str(tmp_path / 'snapshots'),
                  'clips_path': str(tmp_path / 'clips')},
    }
    if recover:
        config['retention'] = {'schedule': {'enabled': True, 'time': '03:00', 'timezone': 'UTC'}}
    config_path = tmp_path / 'config.yml'
    config_path.write_text(yaml.safe_dump(config))
    pid_path = tmp_path / 'workers.jsonl'
    env = dict(os.environ, WHOSATMYFEEDER_CONFIG=str(config_path), WORKER_PIDS=str(pid_path))
    if crash_once:
        env['CRASH_ONCE'] = str(tmp_path / 'crashed')
    if repeat:
        env['REPEAT_TERM'] = '1'
    if recover:
        env['RECOVER_SNAPSHOTS'] = '1'
    root = Path(__file__).resolve().parent.parent
    process = subprocess.Popen([sys.executable, '-c', RUNNER], cwd=root, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        expected = 1 if setup else (3 if crash_once or recover else 2)
        records = _wait_for_workers(process, pid_path, expected)
        if recover:
            assert {row['role'] for row in records} == {'flask', 'mqtt', 'retention'}
            config['frigate']['camera'] = ['saved-only']
            config['retention']['schedule']['time'] = '04:00'
            config_path.write_text(yaml.safe_dump(config))
            for row in records:
                if row['role'] != 'flask':
                    os.kill(row['pid'], signal.SIGTERM)
            expected = 5
            records = _wait_for_workers(process, pid_path, expected)
            assert {row['role'] for row in records[3:]} == {'mqtt', 'retention'}
            assert len({row['pid'] for row in records}) == expected
            assert [row['active'] for row in records if row['role'] == 'mqtt'] == [['birdcam']] * 2
            assert [row['active'] for row in records if row['role'] == 'retention'] == ['03:00'] * 2
        assert all(record['ppid'] == process.pid for record in records)
        assert [record['role'] for record in records].count('flask') == 1
        if group_signal:
            os.killpg(process.pid, signum)
        else:
            process.send_signal(signum)
        if repeat:
            deadline = time.monotonic() + 3
            while not (tmp_path / 'mqtt-cleanup-started').exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert (tmp_path / 'mqtt-cleanup-started').exists()
            assert process.poll() is None
            # A second group TERM reaches the actual MQTT termination handler
            # while its fixture client's finally block is still unwinding.
            os.killpg(process.pid, signal.SIGTERM)
        _, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stderr
        assert 'stopping all workers' in stderr
        assert 'KeyboardInterrupt' not in stderr
        assert len(_records(pid_path)) == expected, 'Watchdog respawned during shutdown'
        for record in records:
            assert not Path(f"/proc/{record['pid']}").exists(), 'Child survived or was not reaped'
        if crash_once or recover:
            assert 'MQTT subprocess exited unexpectedly (code=0); retrying in 1.0 seconds' in stderr
        else:
            assert 'MQTT subprocess exited unexpectedly' not in stderr
        if repeat:
            assert (tmp_path / 'mqtt-cleanup-finished').exists()
        if recover:
            assert 'Restarting retention scheduler subprocess' in stderr
    finally:
        # Isolated session: this cannot signal the user's WAMF or pytest itself.
        # Teardown also prevents a broken regression from leaving orphan workers.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize('setup', [False, True], ids=['configured', 'setup'])
@pytest.mark.parametrize('group_signal', [False, True], ids=['parent-only', 'process-group'])
def test_native_process_tree_shutdown(tmp_path, signum, setup, group_signal):
    _run_signal_test(tmp_path, signum, setup, group_signal)


def test_watchdog_recovers_worker_then_shutdown_reaps_replacement(tmp_path):
    _run_signal_test(tmp_path, signal.SIGTERM, False, False, crash_once=True)


def test_direct_exec_recovery_keeps_core_snapshots_after_saved_configuration_changes(tmp_path):
    _run_signal_test(tmp_path, signal.SIGTERM, False, False, recover=True)


@pytest.mark.parametrize('group_signal', [False, True])
def test_repeated_term_finishes_actual_mqtt_cleanup(tmp_path, group_signal):
    _run_signal_test(tmp_path, signal.SIGTERM, False, group_signal, repeat=True)
