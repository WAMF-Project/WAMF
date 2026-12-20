"""Setup UI, startup selection, and configuration activation regressions."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from app import bootstrap, health
from tests.worker_subprocess import mock_worker_start


@pytest.fixture(autouse=True)
def reset_worker_state(monkeypatch):
    monkeypatch.setattr(health, '_detection_worker_enabled', None)


def configured():
    return {
        'frigate': {'frigate_url': 'http://frigate', 'camera': ['birdcam']},
        'mqtt': {'host': 'mqtt', 'topic_prefix': 'frigate'},
        'classification': {'model': 'model.tflite', 'threshold': 0.7},
    }


@pytest.mark.parametrize('config,targets', [({}, ['webui']), (configured(), ['webui', 'mqtt'])])
@pytest.mark.usefixtures('standalone_startup_storage')
def test_startup_selects_only_required_workers(config, targets, monkeypatch, caplog):
    import speciesid
    monkeypatch.setattr(speciesid, 'config', config)
    process = MagicMock(side_effect=lambda *a, **k: MagicMock(poll=lambda: 0, wait=lambda **kw: 0, returncode=0))
    with patch('speciesid.load_config'), patch('speciesid.ensure_schema'), patch('speciesid.log_system_event'), mock_worker_start(process):
        speciesid.main()
    assert [call.args[0] for call in process.call_args_list] == targets
    if len(targets) == 1:
        assert 'setup/configuration required' in caplog.text
        assert 'MQTT/classification worker is disabled' in caplog.text


@pytest.mark.usefixtures('standalone_startup_storage')
def test_web_initialization_failure_is_reported_and_stops_supervisor(monkeypatch, caplog):
    import speciesid
    from app import process_control

    monkeypatch.setattr(speciesid, 'config', {})
    child = MagicMock(pid=123, returncode=1, poll=lambda: 1)
    clock = SimpleNamespace(monotonic=MagicMock(side_effect=(100, 102, 102)))
    monkeypatch.setattr(process_control, 'time', clock)
    with (patch('speciesid.load_config'), patch('speciesid.ensure_schema'),
          patch('speciesid.log_system_event'), mock_worker_start(MagicMock(return_value=child))):
        assert speciesid.main() == 1
    assert 'Web worker exited unexpectedly (code=1)' in caplog.text
    child.wait.assert_called_once_with(timeout=speciesid.WEBUI_SHUTDOWN_GRACE_SECONDS - 2)
    child.kill.assert_not_called()


@pytest.mark.parametrize('config,expected', [({}, 'setup_required'), (configured(), 'degraded')])
def test_health_distinguishes_setup_from_real_outages(config, expected):
    with patch('app.health.frigate_health_cache') as frigate_cache, patch('app.mqtt_connection.probe_mqtt_connection') as mqtt, patch('app.health.connect_db'), patch('app.health.shutil.disk_usage', return_value=(100, 10, 90)), patch('app.health.get_snapshots_path'), patch('app.health.get_clips_path'):
        frigate_cache.get.return_value = {'online': False, 'degraded': False}
        mqtt.return_value.success = False
        result = health.calculate_system_health(config)
    assert result['overall_state'] == expected
    assert result['setup_required'] is (expected == 'setup_required')
    if expected == 'setup_required':
        frigate_cache.get.assert_not_called()
        mqtt.assert_not_called()
        assert result['frigate_online'] is None
        assert result['mqtt_online'] is None
        assert 'offline' not in health._health_details(result).lower()
    else:
        frigate_cache.get.assert_called_once_with(config, refresh=True, interval=60)
        mqtt.assert_not_called()
        assert result['frigate_online'] is False
        assert result['mqtt_online'] is None


def test_saved_configuration_requires_restart_of_setup_process():
    health.set_detection_worker_enabled(False)
    with patch('app.health.frigate_health_cache') as frigate_cache, patch('app.mqtt_connection.probe_mqtt_connection') as mqtt, patch('app.health.connect_db'), patch('app.health.shutil.disk_usage', return_value=(100, 10, 90)), patch('app.health.get_snapshots_path'), patch('app.health.get_clips_path'):
        result = health.calculate_system_health(configured())
    assert result['configuration_issues'] == []
    assert result['restart_required'] is True
    assert result['overall_state'] == 'setup_required'
    frigate_cache.get.assert_not_called()
    mqtt.assert_not_called()


@pytest.mark.parametrize('section,value', [('webui', {'port': 'invalid'}), ('storage', []), ('frigate', 'invalid')])
def test_unsafe_configuration_still_fails_fast(section, value):
    config = configured()
    config[section] = value
    with pytest.raises(ValueError, match=section):
        bootstrap.preflight(config)


def test_placeholder_webui_host_is_incomplete_not_malformed():
    config = configured()
    config['webui'] = {'host': '<bind-address>'}

    assert bootstrap.preflight(config) == ['webui.host']


# Run the real native entry point and real Flask routes in an isolated checkout.
# Only ML dependencies, socket serving, and the process-stopping restart hook are
# replaced. Flask still starts in its real child process; no broker is contacted.
CLI_RUNNER = 'from lifecycle_fixture import launch\nif __name__ == "__main__":\n    launch(\'setup\')\n'


def test_fresh_native_start_serves_admin_then_accepts_configuration(tmp_path):
    root = tmp_path / 'fresh-clone'
    root.mkdir()
    for directory in ('app', 'routes', 'templates', 'static', 'integrations'):
        shutil.copytree(bootstrap.REPO_ROOT / directory, root / directory, ignore=shutil.ignore_patterns('__pycache__'))
    (root / 'config').mkdir()
    shutil.copy2(Path(__file__).with_name('lifecycle_children.py'), root / 'lifecycle_fixture.py')
    (root / 'tests').mkdir()
    for filename in ('__init__.py', 'worker_subprocess.py'):
        shutil.copy2(Path(__file__).with_name(filename), root / 'tests' / filename)
    for name in ('speciesid.py', 'webui.py', 'wamf_paths.py', 'version.py', 'birdnames.db', 'config/config.yml.example'):
        shutil.copy2(bootstrap.REPO_ROOT / name, root / name)
    env = {key: value for key, value in os.environ.items() if key not in ('WHOSATMYFEEDER_CONFIG', 'WAMF_SECRET_KEY', 'PYTHONPATH')}
    command = [sys.executable, '-c', CLI_RUNNER]
    first = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert first.returncode == 0, first.stderr
    assert 'SETUP_UI_VERIFIED' in first.stdout, first.stderr
    assert 'Created ' in first.stdout
    assert first.stdout.count('WAMF temporary admin password:') == 1
    assert 'MQTT/classification worker is disabled' in first.stderr
    assert (root / 'data/speciesid.db').is_file()
    password = re.search(r'temporary admin password: (\S+)', first.stdout).group(1)
    env.update(TEST_ADMIN_PASSWORD=password, TEST_APPLY_CONFIG='1')
    second = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert second.returncode == 0, second.stderr
    assert 'SETUP_UI_VERIFIED' in second.stdout, second.stderr
    assert 'temporary admin password:' not in second.stdout
    assert bootstrap.preflight(yaml.safe_load((root / 'config/config.yml').read_text())) == []

    env['TEST_NORMAL_START'] = '1'
    third = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert third.returncode == 0, third.stderr
    assert 'NORMAL_WORKERS_VERIFIED' in third.stdout
    assert 'temporary admin password:' not in third.stdout
    assert 'MQTT/classification worker is disabled' not in third.stderr


def test_real_native_listener_and_authenticated_session_survive_same_pid_restart(tmp_path):
    import http.client
    import json
    import signal
    import socket
    import time
    from urllib.parse import urlencode

    from werkzeug.security import generate_password_hash

    root = tmp_path / 'isolated-native'
    root.mkdir()
    for directory in ('app', 'routes', 'templates', 'static', 'integrations'):
        shutil.copytree(bootstrap.REPO_ROOT / directory, root / directory, ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('speciesid.py', 'webui.py', 'wamf_paths.py', 'version.py', 'birdnames.db'):
        shutil.copy2(bootstrap.REPO_ROOT / name, root / name)
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        port = reserved.getsockname()[1]
    password = 'test-password-for-native-listener'
    (root / 'config.yml').write_text(yaml.safe_dump({
        'admin': {'auth_enabled': True, 'password_hash': generate_password_hash(
            password, method='pbkdf2:sha256:600000'), 'session_secret': 'different-persisted-test-key'},
        'webui': {'host': '127.0.0.1', 'port': port},
    }) + 'local_metadata:\n  installed_on: 2026-12-20\n  padding: ' + 'x' * (1024 * 1024) + '\n')
    env = dict(os.environ, WHOSATMYFEEDER_CONFIG='config.yml', WAMF_SECRET_KEY='native-env-test-key')
    log = tmp_path / 'native.log'
    with log.open('wb') as output:
        process = subprocess.Popen([sys.executable, '-B', 'speciesid.py'], cwd=root, env=env,
                                   start_new_session=True, stdout=output, stderr=output)

    def request(path, *, cookie='', form=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
        try:
            conn.request('GET' if form is None else 'POST', path, body=form,
                         headers={'Cookie': cookie, 'Content-Type': 'application/x-www-form-urlencoded'})
            response = conn.getresponse()
            return response.status, response.read(), response.getheader('Set-Cookie')
        finally:
            conn.close()

    def wait_for(path, predicate, *, cookie=''):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert process.poll() is None, log.read_text()
            try:
                status, body, _ = request(path, cookie=cookie)
                if predicate(status, body):
                    return body
            except OSError:
                pass
            time.sleep(.05)
        pytest.fail(f'Expected response from {path}: {log.read_text()}')

    try:
        wait_for('/login', lambda status, _: status == 200)
        assert request('/admin/config/restart-status')[0] == 302
        status, _, cookie = request('/login', form=urlencode({'password': password}))
        assert status == 302 and cookie
        cookie = cookie.split(';', 1)[0]
        status_path = '/admin/config/restart-status'
        original = json.loads(wait_for(status_path, lambda status, _: status == 200, cookie=cookie))
        (root / 'secrets.yml').write_text(yaml.safe_dump({
            'secrets_version': 1, 'admin': {
                'password_hash': generate_password_hash(password, method='pbkdf2:sha256:600000'),
                'session_secret': 'updated-persisted-test-key',
            },
        }))
        process.send_signal(signal.SIGUSR1)
        replacement = wait_for(status_path, lambda status, body: status == 200 and json.loads(body) != original,
                               cookie=cookie)
        assert json.loads(replacement)['instance_id'] != original['instance_id']
        process.terminate()
        assert process.wait(timeout=12) == 0, log.read_text()
        assert log.read_text().count('re-executing WAMF') == 1
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
