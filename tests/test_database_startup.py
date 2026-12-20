"""Database startup ownership, with no deployment database or live services."""
import importlib
import multiprocessing
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import pytest
import yaml

from app import db
from app.database_restore import _target
from app.database_restore_coordination import (
    queue_restore_request,
    read_restore_request,
)
from app.database_restore_storage import operation_store
from tests.flask_startup import owned_flask_startup
from tests.storage_sandbox import writable_storage

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.usefixtures('standalone_startup_storage')


def runtime_config(tmp_path):
    return {
        'config_version': 2,
        'frigate': {'frigate_url': 'http://fixture', 'camera': ['garden']},
        'mqtt': {'host': 'fixture', 'topic_prefix': 'frigate'},
        'classification': {'model': 'model.tflite', 'threshold': 0.7},
        'admin': {'auth_enabled': False},
        'storage': {'database_path': str(tmp_path / 'database' / 'wamf.db'),
                    'models_path': str(tmp_path / 'models')},
        'media': {'snapshots_path': str(tmp_path / 'snapshots'),
                  'clips_path': str(tmp_path / 'clips')},
        'retention': {'schedule': {'enabled': True, 'time': '03:00', 'timezone': 'UTC'}},
    }


@pytest.mark.parametrize('module_name', ['webui', 'speciesid'])
def test_import_is_inert_even_with_missing_configuration(tmp_path, module_name):
    code = '''
import importlib
import sys
from pathlib import Path
from unittest.mock import patch
from tests.storage_sandbox import writable_storage

with writable_storage(Path(sys.argv[1]).resolve(strict=True)), \\
     patch('app.config_loader.load_runtime_config', side_effect=AssertionError('config read')), \\
     patch('app.db.ensure_schema', side_effect=AssertionError('migration')), \\
     patch('wamf_paths.ensure_storage_paths', side_effect=AssertionError('storage')), \\
     patch('sqlite3.connect', side_effect=AssertionError('database opened')), \\
     patch('threading.Thread.start', side_effect=AssertionError('thread started')), \\
     patch.object(Path, 'mkdir', side_effect=AssertionError('directory created')):
    module = importlib.import_module(MODULE_NAME)
    importlib.reload(module)
'''.replace('MODULE_NAME', repr(module_name))
    env = dict(os.environ, WHOSATMYFEEDER_CONFIG=str(tmp_path / 'missing/config.yml'))
    result = subprocess.run([sys.executable, '-B', '-c', code, str(tmp_path)], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / 'missing').exists()


def supervisor_harness(monkeypatch, candidate):
    import speciesid

    monkeypatch.setattr(speciesid, 'load_runtime_config', MagicMock(return_value=candidate))
    diagnostics = MagicMock()
    monkeypatch.setattr(speciesid, 'MqttRuntimeDiagnostics', diagnostics)
    processes = []
    def process(role, cfg, database, **kwargs):
        child = MagicMock(pid=100 + len(processes), returncode=0)
        child.poll.return_value = 0
        child.wait.return_value = 0
        processes.append((role, cfg, database))
        return child
    factory = MagicMock(side_effect=process)
    monkeypatch.setattr(speciesid.WorkerSupervisor, 'start',
                        lambda self, *args, **kwargs: factory(*args, **kwargs))
    diagnostics.return_value.begin_worker.return_value = ('a' * 32, None)
    health = MagicMock()
    monkeypatch.setattr(speciesid, 'start_health_monitor', health)
    metadata = MagicMock()
    monkeypatch.setattr('app.metadata_tasks.start_metadata_worker', metadata)
    return speciesid, diagnostics, factory, processes, health, metadata


def test_single_parent_barrier_closes_connection_before_event_and_children(tmp_path, monkeypatch):
    candidate = runtime_config(tmp_path)
    original = deepcopy(candidate)
    speciesid, diagnostics, factory, processes, health, metadata = supervisor_harness(monkeypatch, candidate)
    path = Path(candidate['storage']['database_path']).resolve()
    connections = []
    original_connect = db.connect_db
    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        connections.append(conn)
        return conn
    monkeypatch.setattr(db, 'connect_db', connect)
    migrations = MagicMock(wraps=db.ensure_schema)
    monkeypatch.setattr(speciesid, 'ensure_schema', migrations)
    order = []
    def startup_event(**kwargs):
        assert kwargs['db_path'] == path
        migrations.assert_called_once_with(path)
        assert connections
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            connections[0].execute('SELECT 1')
        diagnostics.assert_not_called()
        factory.assert_not_called()
        order.append('event')
    monkeypatch.setattr(speciesid, 'log_system_event', startup_event)
    diagnostics.side_effect = lambda: order.append('diagnostics') or diagnostics.return_value
    speciesid.main()
    assert order == ['event', 'diagnostics']
    migrations.assert_called_once_with(path)
    speciesid.load_runtime_config.assert_called_once_with()
    assert [role for role, _, _ in processes] == ['webui', 'mqtt', 'retention']
    for _, cfg, database in processes:
        assert cfg['storage']['database_path'] == str(path)
        assert database == path
    assert candidate == original
    health.assert_not_called()
    metadata.assert_not_called()


@pytest.mark.parametrize('failure', [
    db.DatabaseNewerError('PRIVATE newer schema'),
    db.SchemaMigrationError('PRIVATE invalid history'),
    sqlite3.OperationalError('PRIVATE locked'),
    sqlite3.DatabaseError('PRIVATE invalid database'),
    OSError('PRIVATE I/O error'),
    RuntimeError('PRIVATE unexpected migration error'),
])
def test_migration_failure_starts_nothing_and_logs_no_exception_values(
    tmp_path, monkeypatch, caplog, failure,
):
    speciesid, diagnostics, factory, _, health, metadata = supervisor_harness(
        monkeypatch, runtime_config(tmp_path))
    migrate = MagicMock(side_effect=failure)
    monkeypatch.setattr(speciesid, 'ensure_schema', migrate)
    event = MagicMock()
    monkeypatch.setattr(speciesid, 'log_system_event', event)
    bind = MagicMock()
    monkeypatch.setattr(speciesid, 'configure_worker_runtime', bind)
    storage = MagicMock()
    monkeypatch.setattr(speciesid, 'ensure_storage_paths', storage)
    with pytest.raises(SystemExit) as exc:
        speciesid.main()
    assert exc.value.code == 1
    assert 'startup refused' in caplog.text
    assert type(failure).__name__ in caplog.text
    assert 'PRIVATE' not in caplog.text
    for mock in (diagnostics, factory, health, metadata, event, bind, storage):
        mock.assert_not_called()
    assert migrate.call_count == 1


@pytest.mark.parametrize('stage', ['load', 'validate', 'path'])
def test_config_or_path_failure_never_initializes_default_database(tmp_path, monkeypatch, stage):
    speciesid, diagnostics, factory, _, _, _ = supervisor_harness(monkeypatch, runtime_config(tmp_path))
    if stage == 'load':
        speciesid.load_runtime_config.side_effect = ValueError('cannot load')
    elif stage == 'validate':
        monkeypatch.setattr(speciesid, 'preflight', MagicMock(side_effect=ValueError('invalid')))
    else:
        monkeypatch.setattr(speciesid, 'get_database_path', MagicMock(side_effect=OSError('path failed')))
    migrate = MagicMock()
    event = MagicMock()
    monkeypatch.setattr(speciesid, 'ensure_schema', migrate)
    monkeypatch.setattr(speciesid, 'log_system_event', event)
    with pytest.raises(SystemExit) as exc:
        speciesid.main()
    assert exc.value.code != 0
    for mock in (migrate, event, diagnostics, factory):
        mock.assert_not_called()


def test_consumers_remain_bound_when_saved_config_changes_or_disappears(tmp_path, monkeypatch):
    import speciesid
    import webui
    from app import health, queries, system_events

    candidate = runtime_config(tmp_path)
    candidate['retention']['schedule']['enabled'] = False
    config_path = tmp_path / 'config.yml'
    config_path.write_text(yaml.safe_dump(candidate))
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
    _, _, _, _, _, _ = supervisor_harness(monkeypatch, candidate)
    speciesid.main()
    path = Path(candidate['storage']['database_path'])
    config_path.write_text('storage: {database_path: /not/the/initialized.db}')
    for target in (speciesid.DBPATH, webui.DBPATH, queries.DBPATH, health.DB_PATH, system_events.DB_PATH):
        assert target == path
        with closing(db.connect_db(target)) as conn:
            assert conn.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0] == 7
    config_path.unlink()
    # These APIs previously resolved paths dynamically; production now pins them.
    assert queries.get_detection_count() == 0
    assert system_events.log_system_event('INFO', 'TEST', 'same database')
    assert not Path('/not/the/initialized.db').exists()


def test_standalone_flask_explicit_initialization(tmp_path, monkeypatch):
    import webui

    candidate = runtime_config(tmp_path)
    monkeypatch.setattr(webui, 'load_runtime_config', MagicMock(return_value=candidate))
    migrations = MagicMock(wraps=db.ensure_schema)
    monkeypatch.setattr(webui, 'ensure_schema', migrations)
    with owned_flask_startup() as app:
        assert app is webui.app
        path = Path(candidate['storage']['database_path'])
        migrations.assert_called_once_with(path)
        assert webui.DBPATH == path
        with app.test_client() as client:
            assert client.get('/login').status_code == 302  # Authentication disabled.


def _run_worker_in_storage(worker, root, send, *args):
    from wamf_paths import get_database_restore_root

    with send, writable_storage(root.resolve(strict=True)):
        restore_root = get_database_restore_root()
        assert restore_root.is_relative_to(root)
        worker(*args, send)
        send.send(restore_root)


def _spawn_import_check(send):
    from unittest.mock import patch
    with patch('app.db.ensure_schema', side_effect=AssertionError('child migration')):
        for name in ('webui', 'speciesid'):
            importlib.reload(importlib.import_module(name))
    send.send('ok')


def _web_worker_check(candidate, path, send):
    from unittest.mock import patch

    import speciesid
    import webui
    from app import health, queries, system_events
    from tests.worker_subprocess import mock_web_listener

    def monitor(**kwargs):
        assert speciesid.DBPATH == path
        assert webui.DBPATH == queries.DBPATH == health.DB_PATH == system_events.DB_PATH == path
        with closing(db.connect_db(queries.DBPATH)) as conn:
            assert conn.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()[0] == 7
        send.send('health')
    def serve(*args):
        send.send('flask')
    with patch('speciesid.ensure_schema', side_effect=AssertionError('child migration')), \
         patch('webui.ensure_schema', side_effect=AssertionError('child migration')), \
         patch('speciesid.load_runtime_config', side_effect=AssertionError('child reload')), \
         patch('webui.load_runtime_config', side_effect=AssertionError('child reload')), \
         patch('speciesid.start_health_monitor', side_effect=monitor), \
         mock_web_listener(serve):
        speciesid.run_webui(None, candidate, path)


def _mqtt_worker_check(candidate, path, send):
    from unittest.mock import patch

    import speciesid
    from app import queries, system_events

    def classifier(writer):
        assert speciesid.DBPATH == queries.DBPATH == system_events.DB_PATH == path
        send.send('classifier')
    client = MagicMock()
    client.loop_forever.side_effect = lambda: send.send('mqtt')
    with patch('speciesid.ensure_schema', side_effect=AssertionError('child migration')), \
         patch('speciesid.load_runtime_config', side_effect=AssertionError('child reload')), \
         patch('speciesid.initialize_worker_classifier', side_effect=classifier), \
         patch('app.frigate_client.FrigateClient._review_request', side_effect=RuntimeError('network disabled')), \
         patch('speciesid.mqtt.Client', return_value=client):
        speciesid.run_mqtt_client(None, candidate, path)


@pytest.mark.parametrize('method', ['fork', 'spawn'])
@pytest.mark.parametrize('worker', ['import', 'flask', 'mqtt'])
def test_fork_and_spawn_do_not_migrate_or_reload(standalone_startup_storage, monkeypatch, method, worker):
    from wamf_paths import get_database_restore_root

    tmp_path = standalone_startup_storage
    context = multiprocessing.get_context(method)
    if worker == 'import':
        monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(tmp_path / 'missing.yml'))
        target, args, expected = _spawn_import_check, (), ['ok']
    else:
        candidate = runtime_config(tmp_path)
        path = Path(candidate['storage']['database_path'])
        db.ensure_schema(path)
        monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(tmp_path / 'missing.yml'))
        target = _web_worker_check if worker == 'flask' else _mqtt_worker_check
        expected = ['health', 'flask'] if worker == 'flask' else ['classifier', 'mqtt']
        args = (candidate, path)
    read, send = context.Pipe(duplex=False)
    with read, send:
        process = context.Process(target=_run_worker_in_storage, args=(target, tmp_path, send, *args))
        try:
            process.start()
            send.close()
            for message in expected:
                assert read.poll(15)
                assert read.recv() == message
            process.join(timeout=10)
            assert process.exitcode == 0
            assert read.poll(0)
            assert read.recv() == get_database_restore_root()
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            assert not process.is_alive(), 'Startup worker did not exit'
            process.close()


def test_snapshot_survives_configuration_disappearing_before_migration(tmp_path, monkeypatch):
    import wamf_paths
    from app.config_loader import load_runtime_config

    candidate = runtime_config(tmp_path)
    config_path = tmp_path / 'config.yml'
    config_path.write_text(yaml.safe_dump(candidate))
    (tmp_path / 'secrets.yml').write_text('secrets_version: 1\n')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
    speciesid, _, _, _, _, _ = supervisor_harness(monkeypatch, candidate)
    def load_then_remove():
        loaded = load_runtime_config()
        config_path.unlink()
        return loaded
    monkeypatch.setattr(speciesid, 'load_runtime_config', load_then_remove)
    monkeypatch.setattr(wamf_paths, '_load_config', MagicMock(side_effect=AssertionError('path reload')))
    speciesid.main()
    assert not config_path.exists()
    assert Path(candidate['storage']['database_path']).is_file()
    wamf_paths._load_config.assert_not_called()


def _run_cli_migration_failure(root, *, external_root=None):
    from wamf_paths import get_database_restore_root

    candidate = runtime_config(root)
    target = Path(candidate['storage']['database_path'])
    code = '''
import sys
from pathlib import Path
from unittest.mock import patch
import wamf_paths
from tests.storage_sandbox import writable_storage

root = Path(sys.argv[1]).resolve(strict=True)
target = Path(sys.argv[2])
if len(sys.argv) > 3:
    # Simulate a deployment default using only the synthetic external root.
    wamf_paths.REPO_ROOT = Path(sys.argv[3]).resolve(strict=True)

def fail_migration(path):
    assert path == target
    print(wamf_paths.get_database_restore_root(), flush=True)
    raise RuntimeError('PRIVATE SQL parameter')

with writable_storage(root):
    assert target.is_relative_to(root)
    assert wamf_paths.get_database_restore_root().is_relative_to(root)
    import speciesid
    with patch('speciesid.load_runtime_config', return_value=CANDIDATE), \\
         patch('speciesid.ensure_schema', side_effect=fail_migration), \\
         patch('speciesid.MqttRuntimeDiagnostics', side_effect=AssertionError('child created')):
        speciesid.main()
'''.replace('CANDIDATE', repr(candidate))
    args = [sys.executable, '-B', '-c', code, str(root), str(target)]
    if external_root is not None:
        args.append(str(external_root))
    with writable_storage(root):
        restore_root = get_database_restore_root()
    result = subprocess.run(args, cwd=ROOT,
                            capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 1
    assert result.stdout.strip() == str(restore_root)
    assert 'startup refused' in result.stderr
    assert 'RuntimeError' in result.stderr
    assert 'PRIVATE' not in result.stderr + result.stdout
    assert 'Traceback' not in result.stderr
    assert not target.exists()
    assert Path(f'{target}.lifecycle.lock').is_file()
    assert not restore_root.exists()


def test_cli_migration_error_exits_nonzero_without_sensitive_traceback(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as root:
        _run_cli_migration_failure(Path(root))


def test_cli_migration_failure_preserves_external_pending_restore_request(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as external, TemporaryDirectory(dir=tmp_path) as private:
        external = Path(external)
        with writable_storage(external):
            target = external / 'active.db'
            db.ensure_schema(target)
            token = 'b' * 64
            with operation_store(create=True) as store:
                store.write({'record_version': 1, 'operation_id': store.identifier,
                             'phase': 'confirmed', 'target': _target(target),
                             'application': None, 'plan': {'confirmation_token': token}})
                identifier = store.identifier
            assert queue_restore_request(identifier, token, target)
            assert read_restore_request()['status'] == 'queued'

        before = {path: path.read_bytes() if path.is_file() else None for path in external.rglob('*')}
        _run_cli_migration_failure(Path(private), external_root=external)
        with writable_storage(external):
            assert read_restore_request()['status'] == 'queued'
        assert {path: path.read_bytes() if path.is_file() else None
                for path in external.rglob('*')} == before
