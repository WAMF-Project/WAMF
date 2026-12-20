"""Importable child-local replacements around actual native worker entry points."""

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests.worker_subprocess import mock_web_listener, mock_worker_start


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
    from datetime import date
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
            if context['exit_mqtt']:
                raise SystemExit(17)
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
    def serve(self, host, port):
        import webui
        from app.process_control import INSTANCE_ID

        assert webui.config['local_metadata']['installed_on'] == date(2026, 12, 20)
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
    return mock_web_listener_once(serve, persistent=True)


def _assert_no_snapshot_descriptor():
    for fd in os.listdir('/proc/self/fd'):
        try:
            target = os.readlink('/proc/self/fd/' + fd)
        except FileNotFoundError:
            continue
        assert not target.startswith('/memfd:wamf-worker-config')


def _shutdown_fixture(context):
    import json
    import os
    import signal
    import time
    from pathlib import Path

    import wamf_paths
    # The standalone supervisor must keep backup/restore and model writes temporary.
    wamf_paths.REPO_ROOT = Path(os.environ['WHOSATMYFEEDER_CONFIG']).parent


    recover = os.environ.get('RECOVER_SNAPSHOTS') == '1'

    def record_worker(role, active):
        if recover:
            _assert_no_snapshot_descriptor()
            repo = Path(__file__).resolve().parents[1]
            check = (f'import sys; sys.path.insert(0, {str(repo)!r}); '
                     'from tests.lifecycle_children import _assert_no_snapshot_descriptor; '
                     '_assert_no_snapshot_descriptor()')
            subprocess.run([sys.executable, '-I', '-B', '-c', check],
                           close_fds=False, check=True, timeout=3)
        record = json.dumps({'role': role, 'pid': os.getpid(), 'ppid': os.getppid(), 'active': active}) + '\n'
        fd = os.open(os.environ['WORKER_PIDS'], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'w') as output:
            output.write(record)

    def worker(role, active=None):
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        assert callable(signal.getsignal(signal.SIGTERM))
        record_worker(role, active)
        if role == 'mqtt' and os.environ.get('CRASH_ONCE'):
            try:
                fd = os.open(os.environ['CRASH_ONCE'], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
                return
        if role == 'flask':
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

    import paho.mqtt.client as mqtt
    class Client:
        def __init__(self, *args, **kwargs):
            pass
        def user_data_set(self, userdata):
            self._userdata = userdata
        def connect(self, *args):
            pass
        def loop_forever(self):
            import speciesid

            worker('mqtt', speciesid.config['frigate']['camera'])
    mqtt.Client = Client
    from app.frigate_client import FrigateClient, FrigateReviewError
    def no_review_network(*args, **kwargs):
        raise FrigateReviewError('connection_error')
    FrigateClient._review_request = no_review_network
    from app import health
    health.start_health_monitor = lambda **kwargs: None
    if recover:
        from threading import Event

        from app import retention_scheduler

        class Scheduler:
            next_run_time = None

            def __init__(self, schedule, config, *, work_tracker):
                self.active = config['retention']['schedule']['time']
                self.stopped = Event()

            def get_job(self, job_id):
                return self

            def start(self):
                record_worker('retention', self.active)
                assert self.stopped.wait(25)

            def shutdown(self, wait):
                self.stopped.set()

        run_scheduler_child = retention_scheduler.run_scheduler_child
        retention_scheduler.run_scheduler_child = lambda config: run_scheduler_child(
            config, scheduler_factory=Scheduler,
        )
    return mock_web_listener_once(lambda *_: worker('flask'), persistent=True)


def _setup_fixture(context):
    passwords = context['passwords']
    original_print = print
    def serve_admin(self, host, port):
        assert port == 7767
        from pathlib import Path

        import yaml

        from app import bootstrap, health
        from app.config_editor import get_config_path
        from app.config_migration import CURRENT_CONFIG_VERSION, LEGACY_MQTT_LEAVES
        # This flag is set by the real run_webui before entering the request loop.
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
    return mock_web_listener(serve_admin)


def mock_web_listener_once(serve, *, persistent=False):
    import signal
    import time

    class Listener:
        def __init__(self, host, port, app):
            self.args = app, host, port
            self.served = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def handle_request(self):
            if not self.served:
                self.served = True
                serve(*self.args)
                if not persistent:
                    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            time.sleep(0.02)

    return patch('werkzeug.serving.ThreadedWSGIServer', Listener)


def child_entry():
    import wamf_paths
    from app import native_worker
    from app.classifier_runtime import ClassifierRuntimeSnapshot

    context = json.loads(os.environ['LIFECYCLE_FIXTURE'])
    wamf_paths.REPO_ROOT = Path(context['storage'])
    fixtures = {'restart': _restart_fixture, 'shutdown': _shutdown_fixture, 'setup': _setup_fixture}
    listener = fixtures[context['kind']](context)
    import speciesid
    with listener, patch.object(speciesid, 'initialize_worker_classifier',
                                return_value=ClassifierRuntimeSnapshot()):
        return native_worker.main()


def child_pids():
    return set(map(int, Path(f'/proc/self/task/{os.getpid()}/children').read_text().split()))


def launch(kind):
    import wamf_paths

    config_path = os.environ.get('WHOSATMYFEEDER_CONFIG')
    wamf_paths.REPO_ROOT = Path(config_path).parent if config_path else Path.cwd()
    context = {'kind': kind, 'storage': str(wamf_paths.REPO_ROOT)}
    if kind == 'restart':
        generation, record, _ = _restart_state()
        record('parent', interpreter=sys.executable, argv=sys.orig_argv,
               config_path=os.environ['WHOSATMYFEEDER_CONFIG'], marker=os.environ['ENV_MARKER'])
        context['generation'] = generation
        context['exit_mqtt'] = generation == 0 and os.environ.get('MQTT_EXIT_BEFORE_RESTART') == '1'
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

    if kind == 'setup' and os.environ.get('TEST_NORMAL_START'):
        factory = MagicMock(side_effect=lambda *a, **k: MagicMock(
            poll=MagicMock(return_value=0), wait=MagicMock(return_value=0), returncode=0))
        with mock_worker_start(factory):
            speciesid.main()
        assert [call.args[0] for call in factory.call_args_list] == ['webui', 'mqtt']
        print('NORMAL_WORKERS_VERIFIED', flush=True)
        return

    original_popen = subprocess.Popen
    module = __name__
    repo = str(Path(speciesid.__file__).parent)
    def popen(command, **kwargs):
        if len(command) > 3 and command[3].endswith('/app/native_worker.py'):
            # Fixture bindings enter the test child only. The production launcher,
            # bootstrap, worker dispatch and capability handling still execute.
            code = (f'import sys; sys.path.insert(0, {repo!r}); '
                    f'from {module} import child_entry; raise SystemExit(child_entry() or 0)')
            command = [*command[:3], '-c', code, *command[4:]]
            keys = ('LIFECYCLE_LOG', 'RESTART_COUNT', 'ADMIN_ACTION', 'INITIAL_SETUP',
                    'WORKER_PIDS', 'CRASH_ONCE', 'REPEAT_TERM', 'RECOVER_SNAPSHOTS',
                    'TEST_ADMIN_PASSWORD', 'TEST_APPLY_CONFIG')
            kwargs['env'].update({key: os.environ[key] for key in keys if key in os.environ},
                                 LIFECYCLE_FIXTURE=json.dumps(context))
        return original_popen(command, **kwargs)

    def reexec():
        record('helpers', pids=sorted(child_pids()))
        from app.process_control import reexec_application
        reexec_application()

    if kind == 'restart':
        speciesid.reexec_application = reexec

    def restart_after_exit(supervisor):
        from select import select

        mqtt = next(child for child in supervisor.children if child is not supervisor.web_worker)
        pidfd = os.pidfd_open(mqtt.pid)
        try:
            assert select([pidfd], [], [], 10)[0], 'MQTT child did not exit'
        finally:
            os.close(pidfd)
        assert mqtt.returncode is None, 'MQTT should still be tracked and unreaped'
        assert select([supervisor.restart_receiver], [], [], 10)[0], 'Admin restart was not sent'
        poll_restart(supervisor)
        assert supervisor.restart_requested

    with patch('app.process_control.subprocess.Popen', side_effect=popen):
        if context.get('exit_mqtt'):
            poll_restart = speciesid.WorkerSupervisor.poll_restart
            with patch.object(speciesid.WorkerSupervisor, 'poll_restart', restart_after_exit):
                status = speciesid.main()
        else:
            status = speciesid.main()
    if kind == 'restart':
        record('final_helpers', pids=sorted(child_pids()))
    if status:
        raise SystemExit(status)
