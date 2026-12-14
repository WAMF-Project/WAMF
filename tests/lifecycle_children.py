"""Importable child-local replacements around actual native worker entry points."""

import builtins
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


def _restart_state(generation=None):
    log_path = Path(os.environ['LIFECYCLE_LOG'])
    def records():
        return [json.loads(line) for line in log_path.read_text().splitlines()] if log_path.exists() else []
    if generation is None:
        previous = records()
        generation = sum(row['kind'] == 'parent' for row in previous)
        assert generation <= int(os.environ.get('RESTART_COUNT', '1')), 'Restart loop'
        for row in previous:
            if row['kind'] == 'helpers':
                assert all(not Path('/proc/' + str(pid)).exists() for pid in row['pids']), 'Old helper survived exec'
            if row['kind'] == 'worker':
                assert not Path('/proc/' + str(row['pid'])).exists(), 'Old worker survived exec'
    def record(kind, **values):
        value = {'kind': kind, 'pid': os.getpid(), 'ppid': os.getppid(), 'generation': generation, **values}
        fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(value) + '\n').encode())
        finally:
            os.close(fd)
    return generation, record, records


def _restart_fixture(context):
    import time
    from unittest.mock import MagicMock

    import yaml

    generation, record, records = _restart_state(context['generation'])
    import paho.mqtt.client as mqtt
    class Client:
        def __init__(self, *args, **kwargs): pass
        def user_data_set(self, userdata): self._userdata = userdata
        def connect(self, *args): pass
        def disconnect(self): pass
        def loop_forever(self):
            record('worker', role='mqtt')
            while True: time.sleep(1)
    mqtt.Client = Client
    from app.frigate_client import FrigateClient, FrigateReviewError
    def no_review_network(*args, **kwargs):
        raise FrigateReviewError('connection_error')
    FrigateClient._review_request = no_review_network
    from app import health
    health.start_health_monitor = lambda **kwargs: None
    health.frigate_health_cache.get = lambda *args, **kwargs: {'online': True, 'degraded': False}
    health.probe_mqtt_connection = lambda *args, **kwargs: MagicMock(success=True)
    from flask import Flask

    def serve(self, **kwargs):
        import webui
        from app.process_control import INSTANCE_ID
        record('worker', role='flask', instance_id=INSTANCE_ID)
        if not (generation == 0 and os.environ.get('INITIAL_SETUP')):
            deadline = time.monotonic() + 10
            while not any(row.get('role') == 'mqtt' and row['generation'] == generation for row in records()):
                assert time.monotonic() < deadline
                time.sleep(0.02)
        with self.test_client() as client:
            response = client.get('/admin/config')
            assert response.status_code == 200
            if generation < int(os.environ.get('RESTART_COUNT', '1')):
                config_path = Path(os.environ['WHOSATMYFEEDER_CONFIG'])
                config = yaml.safe_load(config_path.read_text())
                config['frigate']['camera'] = ['updated-camera']
                config['mqtt']['host'] = 'mqtt'
                content = yaml.safe_dump(config)
                if os.environ['ADMIN_ACTION'] == 'restart':
                    # Save remains a save-only operation while the original worker runs.
                    saved = client.post('/admin/config/save', json={'config_content': content})
                    assert saved.json['restart_required']
                    assert sum(row['kind'] == 'parent' for row in records()) == generation + 1
                    response = client.post('/admin/config/restart', json={})
                else:
                    response = client.post('/admin/config/save-and-restart', json={'config_content': content})
                assert response.json['success'], response.json
                assert yaml.safe_load(config_path.read_text())['frigate']['camera'] == ['updated-camera']
                record('accepted')
            else:
                assert webui.config['frigate']['camera'] == ['updated-camera']
                assert not health.get_system_health()['setup_required']
                assert b'Setup / configuration required' not in response.data
                status = client.get('/admin/config/restart-status')
                assert status.json['instance_id'] == INSTANCE_ID
                record('ui-ready', instance_id=INSTANCE_ID)
        while True: time.sleep(1)
    Flask.run = serve


def _shutdown_fixture(context):
    import json
    import os
    import signal
    import time
    from pathlib import Path

    import wamf_paths
    # The standalone supervisor must keep backup/restore and model writes temporary.
    wamf_paths.REPO_ROOT = Path(os.environ['WHOSATMYFEEDER_CONFIG']).parent


    def worker(role):
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        assert (callable(signal.getsignal(signal.SIGTERM)) if role == 'mqtt'
                else signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
        record = json.dumps({'role': role, 'pid': os.getpid(), 'ppid': os.getppid()}) + '\n'
        fd = os.open(os.environ['WORKER_PIDS'], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.write(fd, record.encode())
        os.close(fd)
        if role == 'mqtt' and os.environ.get('CRASH_ONCE'):
            try:
                fd = os.open(os.environ['CRASH_ONCE'], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
                return
        try:
            while True:
                time.sleep(1)
        finally:
            if role == 'mqtt' and os.environ.get('REPEAT_TERM'):
                root = Path(os.environ['WORKER_PIDS']).parent
                (root / 'mqtt-cleanup-started').write_text('yes')
                time.sleep(.3)
                (root / 'mqtt-cleanup-finished').write_text('yes')

    from flask import Flask
    Flask.run = lambda self, **kwargs: worker('flask')
    import paho.mqtt.client as mqtt
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        def user_data_set(self, userdata):
            self._userdata = userdata
        def connect(self, *args):
            pass
        def loop_forever(self):
            worker('mqtt')
    mqtt.Client = Client
    from app.frigate_client import FrigateClient, FrigateReviewError
    def no_review_network(*args, **kwargs):
        raise FrigateReviewError('connection_error')
    FrigateClient._review_request = no_review_network
    from app import health
    health.start_health_monitor = lambda **kwargs: None


def _setup_fixture(context):
    from flask import Flask

    passwords = context['passwords']
    original_print = print
    def serve_admin(self, **kwargs):
        assert kwargs['port'] == 7767
        from pathlib import Path

        import yaml

        from app import bootstrap, health
        from app.config_editor import get_config_path
        from app.config_migration import CURRENT_CONFIG_VERSION, LEGACY_MQTT_LEAVES
        # This flag is set by the real run_webui before Flask.run.
        assert health._detection_worker_enabled is False
        password = passwords[0] if passwords else os.environ['TEST_ADMIN_PASSWORD']
        self.config['TESTING'] = True
        with self.test_client() as client:
            assert client.get('/login').status_code == 200
            response = client.post('/login', data={'password': password})
            assert response.status_code == 302
            with client.session_transaction() as session:
                assert session['admin_authenticated']
                csrf = session['csrf_token']
            for route in ('/admin', '/admin/config'):
                response = client.get(route)
                assert response.status_code == 200, response.data
                assert b'Setup / configuration required' in response.data
                assert b'Offline' not in response.data
            status = health.get_system_health()
            assert status['overall_state'] == 'setup_required'
            assert status['frigate_online'] is None
            assert status['mqtt_online'] is None
            config = yaml.safe_load(Path(get_config_path()).read_text())
            assert config['config_version'] == CURRENT_CONFIG_VERSION
            assert isinstance(config['mqtt'], dict)
            assert not {key for key, _ in LEGACY_MQTT_LEAVES}.intersection(config['frigate'])
            if os.environ.get('TEST_APPLY_CONFIG'):
                original_admin = dict(config['admin'])
                config['frigate'].update(frigate_url='http://frigate', camera=['birdcam'])
                config['mqtt']['host'] = 'mqtt'
                config.pop('admin')
                content = yaml.safe_dump(config)
                response = client.post('/admin/config/save', json={'config_content': content}, headers={'X-CSRFToken': csrf})
                assert response.json['success']
                status = health.get_system_health()
                assert status['restart_required'] is True
                assert b'Configuration saved. Restart WAMF' in client.get('/admin/config').data
                with patch('routes.admin.schedule_restart') as restart:
                    response = client.post('/admin/config/save-and-restart', json={'config_content': content}, headers={'X-CSRFToken': csrf})
                    assert response.json['success']
                    restart.assert_called_once()
                saved = yaml.safe_load(Path(get_config_path()).read_text())
                assert saved['admin'] == original_admin
                assert bootstrap.preflight(saved) == []
        original_print('SETUP_UI_VERIFIED', flush=True)
    Flask.run = serve_admin


def child_entry(target_name, args, kind, context):
    import wamf_paths
    config_path = os.environ.get('WHOSATMYFEEDER_CONFIG')
    wamf_paths.REPO_ROOT = Path(config_path).parent if config_path else Path.cwd()
    fixtures = {'restart': _restart_fixture, 'shutdown': _shutdown_fixture, 'setup': _setup_fixture}
    fixtures[kind](context)
    import speciesid
    assert target_name in ('run_webui', 'run_mqtt_client', 'run_scheduler_child')
    getattr(speciesid, target_name)(*args)


def launch(kind):
    from app.process_helpers import reap_reexec_helpers
    reap_reexec_helpers()
    import wamf_paths
    config_path = os.environ.get('WHOSATMYFEEDER_CONFIG')
    wamf_paths.REPO_ROOT = Path(config_path).parent if config_path else Path.cwd()
    context = {}
    if kind == 'restart':
        generation, record, _ = _restart_state()
        record('parent', interpreter=sys.executable, argv=sys.orig_argv,
               config_path=os.environ['WHOSATMYFEEDER_CONFIG'], marker=os.environ['ENV_MARKER'])
        context['generation'] = generation
    from app.bootstrap import prepare_native_startup
    passwords = []
    original_print = print
    def capture_password(*args, **kwargs):
        if args and str(args[0]).startswith('WAMF temporary admin password: '):
            passwords.append(str(args[0]).splitlines()[0].split(': ', 1)[1])
        original_print(*args, **kwargs)
    with patch.object(builtins, 'print', capture_password):
        prepare_native_startup()
    if kind == 'setup':
        context['passwords'] = passwords
    import speciesid
    from app.process_control import APPLICATION_CONTEXT
    def factory(target, args):
        return APPLICATION_CONTEXT.Process(target=child_entry, args=(target.__name__, args, kind, context))
    speciesid.create_worker_process = factory
    if kind == 'setup' and os.environ.get('TEST_NORMAL_START'):
        with patch.object(speciesid, 'create_worker_process') as process:
            process.return_value.is_alive.return_value = False
            speciesid.main()
            assert [call.kwargs['target'].__name__ for call in process.call_args_list] == ['run_webui', 'run_mqtt_client']
            assert process.return_value.start.call_count == 2
        print('NORMAL_WORKERS_VERIFIED', flush=True)
    else:
        if kind == 'restart':
            from app.process_helpers import child_pids
            original_handoff = speciesid.helper_handoff
            @contextmanager
            def handoff(previous):
                record('helpers', pids=sorted(child_pids() - previous))
                with original_handoff(previous):
                    yield
            speciesid.helper_handoff = handoff
        status = speciesid.main()
        if kind == 'restart':
            record('final_helpers', pids=sorted(child_pids()))
        if status:
            raise SystemExit(status)
