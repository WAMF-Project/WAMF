"""Authenticated database workflow; all DBs, packages and restart owners are fake/disposable."""

import io
import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import wamf_paths
from app import database_restore as staging
from app import database_restore_application as application
from app import database_restore_coordination as coordination
from app import db
from app.database_admin import DatabaseJobs
from app.database_backup_service import BackupPhase
from app.database_backup_storage import reserve_backup
from app.database_lifecycle import (
    database_consumer,
    exclusive_database_lifecycle,
    maintenance_access,
)
from app.database_restore_storage import RestoreStorageError, operation_store
from tests.storage_sandbox import bind_runtime_database, writable_storage
from tests.test_database_backup import manifest_for
from tests.test_database_backup import package as write_package
from tests.test_database_startup import runtime_config
from tests.test_db_migrations import add_history, current_prebaseline

BASE = '/admin/database'
HEADERS = {'X-CSRF-Token': 'database-csrf'}


@pytest.fixture
def admin_db(flask_app, tmp_dbs, tmp_path, monkeypatch):
    with admin_database(flask_app, tmp_dbs, tmp_path, monkeypatch) as resources:
        yield resources


@contextmanager
def owned_database_jobs(patches, *, join_timeout=10):
    from app import database_admin

    workers = []

    def tracked_thread(**kwargs):
        worker = threading.Thread(**kwargs)
        workers.append(worker)
        return worker

    # Replace only this module's reference. Other users of threading stay real.
    patches.setattr(database_admin, 'threading', SimpleNamespace(
        Lock=threading.Lock, Event=threading.Event, Thread=tracked_thread,
    ))
    manager = DatabaseJobs()
    try:
        yield manager, workers
    finally:
        try:
            with manager.lock:
                active = manager.active
            if active is not None:
                manager.cancel(active)
        finally:
            deadline = time.monotonic() + join_timeout
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=max(0, deadline - time.monotonic()))
            running = [worker.name for worker in workers if worker.is_alive()]
            if running:
                raise TimeoutError(f'Database job worker did not exit before teardown deadline: {running}')
            assert manager.active is None, 'Database job manager retained an active job after worker exit'


@contextmanager
def admin_database(flask_app, tmp_dbs, tmp_path, monkeypatch):
    from routes import database_admin

    # The dedicated target deliberately crosses online/offline boundaries.
    # Bind its runtime without an ordinary workspace lifetime lease.
    monkeypatch.setattr(wamf_paths, 'REPO_ROOT', tmp_path)
    target = tmp_path / 'active.db'
    db.ensure_schema(target)
    config = runtime_config(tmp_path)
    config['storage']['database_path'] = str(target)
    config['admin'] = {'auth_enabled': True, 'password_hash': 'unused-test-hash', 'session_secret': 'database-session'}
    saved = tmp_path / 'config.yml'
    saved.write_text(yaml.safe_dump(config))
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(saved))
    monkeypatch.setattr(wamf_paths, 'DEFAULT_DATABASE_PATH', target)
    bind_runtime_database(config, target, tmp_dbs['name_db'], monkeypatch)
    monkeypatch.setattr(flask_app, 'secret_key', 'database-session')
    restart = Mock()
    monkeypatch.setattr(database_admin, 'native_restart_available', lambda: True)
    monkeypatch.setattr(database_admin, 'schedule_restart', restart)
    client = flask_app.test_client()
    with client.session_transaction() as session:
        session['admin_authenticated'] = True
        session['csrf_token'] = 'database-csrf'
    with owned_database_jobs(monkeypatch) as (manager, _):
        monkeypatch.setitem(flask_app.extensions, 'database_jobs', manager)
        yield client, target, restart, manager


@pytest.fixture
def managed(admin_db, tmp_path):
    source = tmp_path / 'input.db'
    db.ensure_schema(source)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("INSERT INTO system_events(timestamp,severity,event_type,message) VALUES ('t','i','TEST','restored-row')")
    return write_package(source.read_bytes(), manifest_for(source), staged=False)


def wait_job(client, identifier):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        response = client.get(f'{BASE}/jobs/{identifier}')
        assert response.status_code == 200
        if response.json['done']:
            return response.json
        time.sleep(0.02)
    pytest.fail('Database job did not finish')


def stage(client, identity):
    response = client.post(BASE + '/restore/stage', json={'backup_id': identity.backup_id}, headers=HEADERS)
    assert response.status_code == 202
    return wait_job(client, response.json['job_id'])['result']


def test_auth_disabled_blocks_every_artifact_action(admin_db, managed, monkeypatch):
    import webui

    client, _, _, _ = admin_db
    monkeypatch.setattr(webui, 'config', {'admin': {'auth_enabled': False}})
    paths = ['/status', '/backups', f'/backups/{managed.backup_id}/download', '/restore/upload',
             '/restore/stage', '/operations/restore-123/restart', '/retention-hold/acknowledge']
    for path in paths:
        response = client.get(BASE + path) if path in paths[:3] else client.post(BASE + path, headers=HEADERS)
        assert response.status_code == 403 and response.json['code'] == 'admin_auth_required'
    html = client.get('/admin').get_data(as_text=True)
    assert 'Database tools are disabled' in html and 'id="database-create"' not in html


def test_session_auth_and_csrf_are_required(admin_db, managed):
    client, _, _, _ = admin_db
    with client.session_transaction() as session:
        session['admin_authenticated'] = False
    for path in ('/status', '/backups', f'/backups/{managed.backup_id}/download'):
        assert client.get(BASE + path, headers={'X-WAMF-API-Key': 'not-a-session'}).status_code == 401
    with client.session_transaction() as session:
        session['admin_authenticated'] = True
    for path in ('/backups', '/restore/upload', '/restore/stage', '/retention-hold/acknowledge',
                 '/operations/restore-123/restart', '/operations/restore-123/cancel', '/jobs/job/cancel'):
        assert client.post(BASE + path, json={}).status_code == 400


def test_backup_creation_progress_listing_and_pinned_download(admin_db):
    client, _, _, _ = admin_db
    response = client.post(BASE + '/backups', json={}, headers=HEADERS)
    assert response.status_code == 202
    job = wait_job(client, response.json['job_id'])
    assert job['result']['success'] and job['phase'] == 'complete'
    listed = client.get(BASE + '/backups')
    assert listed.status_code == 200 and len(listed.json['backups']) == 1
    entry = listed.json['backups'][0]
    assert entry['valid'] and entry['compatibility'] == 'current'
    response = client.get(f"{BASE}/backups/{entry['backup_id']}/download")
    try:
        assert response.status_code == 200 and response.data.startswith(b'PK')
        assert response.mimetype == 'application/zip'
        assert entry['backup_id'] + '.zip' in response.headers['Content-Disposition']
        assert response.headers['Cache-Control'] == 'no-store'
    finally:
        response.close()


def test_corrupt_artifact_isolated_and_refused_at_download(admin_db, managed):
    client, _, _, _ = admin_db
    with reserve_backup(staged=False) as (bad, file):
        file.write(b'bad ZIP')
    entries = client.get(BASE + '/backups').json['backups']
    assert len(entries) == 2
    assert any(row['valid'] for row in entries)
    assert any(not row['valid'] for row in entries)
    assert client.get(f'{BASE}/backups/{bad.backup_id}/download').status_code == 404
    assert client.get(BASE + '/backups/not-a-managed-id/download').status_code == 404


@pytest.mark.parametrize('kind', ['current', 'upgradeable', 'newer', 'invalid'])
def test_preview_compatibility_and_package_only_upload(admin_db, tmp_path, kind):
    client, target, _, _ = admin_db
    source = tmp_path / 'input.db'
    if kind == 'upgradeable':
        current_prebaseline(source)
    else:
        db.ensure_schema(source)
    manifest = manifest_for(source)
    if kind == 'newer':
        add_history(source, ['008_future'])
    payload = source.read_bytes() if kind != 'invalid' else b'not sqlite'
    import hashlib
    from dataclasses import replace

    manifest = replace(manifest, database_size=len(payload), database_sha256=hashlib.sha256(payload).hexdigest())
    backup = write_package(payload, manifest, staged=False)
    before = target.read_bytes()
    result = stage(client, backup)
    if kind in ('current', 'upgradeable'):
        assert result['success'] and result['plan']['compatibility'] == kind
        assert result['plan']['migration_required'] == (kind == 'upgradeable')
        assert client.get(BASE + '/operations/' + result['operation_id']).json['plan'] == result['plan']
    else:
        assert not result['success'] and result['phase'] == 'rejected' and result['plan'] is None
    assert target.read_bytes() == before


def test_upload_ignores_name_limits_bytes_and_preserves_source(admin_db, managed, monkeypatch):
    import webui
    from app import database_admin

    client, target, _, _ = admin_db
    path = wamf_paths.get_database_backup_root() / managed.filename
    before = path.read_bytes(), target.read_bytes()
    response = client.post(BASE + '/restore/upload', data={'package': (io.BytesIO(before[0]), '../../evil.zip')},
                           headers=HEADERS, content_type='multipart/form-data')
    assert response.status_code == 202
    assert wait_job(client, response.json['job_id'])['result']['success']
    assert (path.read_bytes(), target.read_bytes()) == before
    monkeypatch.setattr(database_admin, 'MAX_UPLOAD_REQUEST_BYTES', 64)
    response = client.post(BASE + '/restore/upload', data=b'x' * 65, content_type='application/zip', headers=HEADERS)
    assert response.status_code == 413
    assert client.post(BASE + '/restore/stage', json={'backup_id': '/arbitrary/path'}, headers=HEADERS).status_code == 202
    assert webui.DBPATH == target


@pytest.mark.parametrize('failure', ['constructor', 'start', 'memory', 'after-launch'])
def test_upload_job_start_failure_rolls_back_registration(admin_db, managed, monkeypatch, failure):
    from app import database_admin as jobs_module
    from routes import database_admin as routes

    client, target, _, manager = admin_db
    uploads, constructed = [], []
    create_thread = jobs_module.threading.Thread
    error = (MemoryError if failure in {'memory', 'after-launch'} else RuntimeError)('injected startup failure')
    stage_upload = Mock(wraps=jobs_module.stage_restore_from_stream)

    @contextmanager
    def track_upload():
        with reserve_backup() as (identity, file):
            uploads.append((wamf_paths.get_database_backup_root() / '.staging' / identity.filename, file))
            yield identity, file

    def fail_thread(**kwargs):
        if failure == 'constructor':
            raise error
        worker = create_thread(**kwargs)
        constructed.append(worker)
        start = worker.start

        def fail_start():
            assert manager.worker is None
            if failure == 'after-launch':
                start()
            raise error

        worker.start = fail_start
        return worker

    def upload():
        package = wamf_paths.get_database_backup_root() / managed.filename
        return client.post(BASE + '/restore/upload', data=package.read_bytes(),
                           content_type='application/zip', headers=HEADERS)

    with monkeypatch.context() as patches:
        patches.setattr(routes, 'reserve_backup', track_upload)
        patches.setattr(jobs_module.threading, 'Thread', fail_thread)
        patches.setattr(jobs_module, 'stage_restore_from_stream', stage_upload)
        if isinstance(error, MemoryError):
            with pytest.raises(MemoryError) as raised:
                upload()
            assert raised.value is error
        else:
            response = upload()
            assert response.status_code == 409
            assert response.json['code'] == 'operation_unavailable'

        if failure == 'after-launch':
            worker, = constructed
            worker.join(timeout=5)
            assert not worker.is_alive()
        else:
            assert all(worker.ident is None for worker in constructed)
        stage_upload.assert_not_called()
        (path, file), = uploads
        assert file.closed and not path.exists()
        assert manager.snapshot() is manager.active is manager.worker is None
        assert not manager.cleanup_failed
        with manager.reserve_restart(), exclusive_database_lifecycle(target):
            pass

    if failure == 'memory':
        response = upload()
        assert response.status_code == 202
        worker = manager.worker
        worker.join(timeout=10)
        assert not worker.is_alive()
        assert manager.snapshot(response.json['job_id'])['result']['success']
        assert manager.stop() is worker
    else:
        assert manager.stop() is None


def test_confirm_queues_one_restart_no_application_before_restart(admin_db, managed):
    client, target, restart, _ = admin_db
    preview = stage(client, managed)
    identifier, plan = preview['operation_id'], preview['plan']
    before = target.stat().st_ino
    body = {'confirmation_token': plan['confirmation_token'], 'destructive_confirmation': True}
    for _ in range(2):
        response = client.post(f'{BASE}/operations/{identifier}/restart', json=body, headers=HEADERS)
        assert response.status_code == 200 and response.json['phase'] == 'pending_restart'
    assert restart.call_count == 1 and target.stat().st_ino == before
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT count(*) FROM system_events WHERE message='restored-row'").fetchone()[0] == 0
    assert client.get(BASE + '/status').json['operation']['phase'] == 'pending_restart'
    assert client.post(BASE + '/backups', json={}, headers=HEADERS).status_code == 409
    with application.database_startup(target) as startup:
        with maintenance_access(startup.lease):
            db.ensure_schema(target)
        startup.allow_consumers()
        startup.mark_succeeded()
    assert client.get(BASE + '/status').json['operation']['phase'] == 'complete'
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT count(*) FROM system_events WHERE message='restored-row'").fetchone()[0] == 1
    with application.database_startup(target) as startup:
        startup.allow_consumers()
        startup.mark_succeeded()
    assert coordination.read_restore_request()['status'] == 'consumed'


def test_restart_rejects_changed_saved_database_path(admin_db, managed):
    import webui
    from app.config_loader import load_runtime_config
    from app.config_validation import validate_config

    client, target, restart, _ = admin_db
    preview = stage(client, managed)
    assert coordination.read_restore_request() is None
    restore_root = wamf_paths.get_database_restore_root()
    before = {path: path.read_bytes() if path.is_file() else None for path in restore_root.rglob('*')}
    database_before = target.stat().st_ino, target.read_bytes()

    saved = target.parent / 'config.yml'
    config = yaml.safe_load(saved.read_text())
    other = target.parent / 'saved-only.db'
    config['storage']['database_path'] = str(other)
    saved.write_text(yaml.safe_dump(config))
    saved_runtime = load_runtime_config()
    assert validate_config(saved_runtime).is_valid
    assert wamf_paths.get_database_path(saved_runtime) == other

    body = {'confirmation_token': preview['plan']['confirmation_token'], 'destructive_confirmation': True}
    response = client.post(f"{BASE}/operations/{preview['operation_id']}/restart", json=body, headers=HEADERS)

    assert response.status_code == 409
    assert response.json['code'] == 'configuration_changed'
    assert webui.DBPATH == target
    assert (target.stat().st_ino, target.read_bytes()) == database_before
    assert not other.exists()
    assert coordination.read_restore_request() is None
    restart.assert_not_called()
    assert {path: path.read_bytes() if path.is_file() else None
            for path in restore_root.rglob('*')} == before


def test_bad_confirmation_and_standalone_owner_never_queue(admin_db, managed, monkeypatch):
    from routes import database_admin

    client, _target, restart, _ = admin_db
    preview = stage(client, managed)
    url = f"{BASE}/operations/{preview['operation_id']}/restart"
    assert client.post(url, json={'confirmation_token': '0' * 64, 'destructive_confirmation': True}, headers=HEADERS).status_code == 409
    assert coordination.read_restore_request() is None
    monkeypatch.setattr(database_admin, 'native_restart_available', lambda: False)
    assert client.post(url, json={}, headers=HEADERS).status_code == 409
    restart.assert_not_called()


def test_acknowledgement_is_bound_durable_and_does_not_change_retention_history(admin_db, managed):
    from app.retention_service import run_retention
    from tests.test_retention_service import retention_config

    client, target, _, _ = admin_db
    preview = stage(client, managed)
    identifier = preview['operation_id']
    confirmed = staging.confirm_restore_plan(identifier, preview['plan']['confirmation_token'], bound_target_path=target)
    assert confirmed.success
    with exclusive_database_lifecycle(target) as lease:
        assert application.apply_restore(lease, identifier, preview['plan']['confirmation_token']).success
    with application.database_startup(target) as startup:
        startup.allow_consumers()
        startup.mark_succeeded()
    status = client.get(BASE + '/status').json
    assert status['retention_hold'] and status['hold_operation_id'] == identifier
    with sqlite3.connect(target) as conn:
        history = conn.execute('SELECT * FROM retention_status').fetchall()
    body = {'operation_id': identifier, 'acknowledge_media_mismatch': True}
    assert client.post(BASE + '/retention-hold/acknowledge', json=body).status_code == 400
    assert client.post(BASE + '/retention-hold/acknowledge', json={**body, 'operation_id': 'restore-' + '0' * 32}, headers=HEADERS).status_code == 409
    assert client.post(BASE + '/retention-hold/acknowledge', json=body, headers=HEADERS).status_code == 200
    assert not application.retention_hold_active(target)
    with sqlite3.connect(target) as conn:
        assert conn.execute('SELECT * FROM retention_status').fetchall() == history
    cfg = retention_config(target.parent)
    cfg['storage']['database_path'] = str(target)
    assert run_retention(config=cfg).outcome != 'held'


def test_claimed_request_without_apply_never_retries(admin_db, managed):
    from app.database_restore_storage import restore_request_store

    client, target, _, _ = admin_db
    preview = stage(client, managed)
    staging.confirm_restore_plan(preview['operation_id'], preview['plan']['confirmation_token'], bound_target_path=target)
    coordination.queue_restore_request(preview['operation_id'], preview['plan']['confirmation_token'], target)
    with restore_request_store() as store:
        data = store.read()
        data['status'] = 'claimed'
        store.write(data)
    before = target.read_bytes()
    with application.database_startup(target) as startup:
        startup.allow_consumers()
        startup.mark_succeeded()
    assert target.read_bytes() == before and coordination.read_restore_request()['status'] == 'failed'


def test_different_restart_target_fails_closed(admin_db, managed, tmp_path):
    client, target, _, _ = admin_db
    preview = stage(client, managed)
    staging.confirm_restore_plan(preview['operation_id'], preview['plan']['confirmation_token'], bound_target_path=target)
    coordination.queue_restore_request(preview['operation_id'], preview['plan']['confirmation_token'], target)
    other = tmp_path / 'other.db'
    db.ensure_schema(other)
    with pytest.raises(RestoreStorageError), application.database_startup(other):
        pytest.fail('A pending restore cannot target a different runtime DB')
    assert coordination.read_restore_request()['code'] == 'target_changed'


def test_native_startup_applies_before_schema_event_and_workers(admin_db, managed, tmp_path, monkeypatch):
    from tests.test_database_startup import supervisor_harness

    client, target, _, _ = admin_db
    preview = stage(client, managed)
    staging.confirm_restore_plan(preview['operation_id'], preview['plan']['confirmation_token'], bound_target_path=target)
    coordination.queue_restore_request(preview['operation_id'], preview['plan']['confirmation_token'], target)
    cfg = runtime_config(tmp_path)
    cfg['storage']['database_path'] = str(target)
    core, diagnostics, factory, _, _, _ = supervisor_harness(monkeypatch, cfg)
    order = []
    original_apply = coordination.apply_restore

    def apply(*args):
        order.append('apply')
        return original_apply(*args)

    def schema(path):
        order.append('schema')
        db.ensure_schema(path)

    monkeypatch.setattr(coordination, 'apply_restore', apply)
    monkeypatch.setattr(core, 'ensure_schema', schema)
    monkeypatch.setattr(core, 'log_system_event', lambda **kwargs: order.append('event'))
    diagnostics.side_effect = lambda: order.append('diagnostics') or diagnostics.return_value
    original_factory = factory.side_effect
    factory.side_effect = lambda *args, **kwargs: order.append('worker') or original_factory(*args, **kwargs)
    core.main()
    assert order[:4] == ['apply', 'schema', 'event', 'diagnostics']
    assert order[4:] and all(item == 'worker' for item in order[4:])
    assert application.get_application_status(preview['operation_id']).phase is staging.RestorePhase.COMPLETE


def test_old_consumer_excludes_startup_application(admin_db, managed, monkeypatch):
    from app.database_lifecycle import DatabaseLifecycleError, database_consumer

    client, target, _, _ = admin_db
    preview = stage(client, managed)
    staging.confirm_restore_plan(preview['operation_id'], preview['plan']['confirmation_token'], bound_target_path=target)
    coordination.queue_restore_request(preview['operation_id'], preview['plan']['confirmation_token'], target)
    apply = Mock(wraps=coordination.apply_restore)
    monkeypatch.setattr(coordination, 'apply_restore', apply)
    with database_consumer(target), pytest.raises(DatabaseLifecycleError), application.database_startup(target):
        pytest.fail('Old workers must release their lifetime leases first')
    apply.assert_not_called()
    with application.database_startup(target) as startup:
        startup.allow_consumers()
        startup.mark_succeeded()
    assert apply.call_count == 1


def test_failed_startup_after_request_is_durable_and_never_reapplied(admin_db, managed, monkeypatch):
    client, target, _, _ = admin_db
    preview = stage(client, managed)
    staging.confirm_restore_plan(preview['operation_id'], preview['plan']['confirmation_token'], bound_target_path=target)
    coordination.queue_restore_request(preview['operation_id'], preview['plan']['confirmation_token'], target)
    apply = Mock(wraps=coordination.apply_restore)
    monkeypatch.setattr(coordination, 'apply_restore', apply)
    with pytest.raises(RuntimeError), application.database_startup(target):
        raise RuntimeError('fake normal startup validation failure')
    with pytest.raises(RestoreStorageError), application.database_startup(target):
        pytest.fail('A failed startup must not reapply or start workers')
    assert apply.call_count == 1
    status = client.get(BASE + '/status').json['operation']
    assert status['phase'] == 'recovery_required' and status['application']['rollback_artifact_id']


def _join_restore_race_workers(workers):
    deadline = time.monotonic() + 5
    for worker in workers:
        worker.join(timeout=max(0, deadline - time.monotonic()))
    running = [worker.name for worker in workers if worker.is_alive()]
    if running:
        raise TimeoutError(f'Restore race workers did not exit: {running}')


def _run_restore_race_threads(barrier, workers):
    started = []
    try:
        for worker in workers:
            worker.start()
            started.append(worker)
        _join_restore_race_workers(started)
    except BaseException:
        barrier.abort()
        _join_restore_race_workers(started)
        raise


def _restore_race_child(target, requests, fail_second_start):
    results = SimpleQueue()
    barrier = threading.Barrier(2)
    entered = threading.Event()

    def queue_request(identifier, token):
        entered.set()
        try:
            barrier.wait(timeout=5)
            try:
                outcome = coordination.queue_restore_request(identifier, token, target)
            except RestoreStorageError as exc:
                if str(exc) != 'Another restore request is pending':
                    raise
                outcome = 'rejected'
            results.put((identifier, outcome))
        except threading.BrokenBarrierError as exc:
            results.put(exc)
        except BaseException as exc:
            results.put(exc)
            raise

    workers = [threading.Thread(target=queue_request, args=request, name=f'restore-race-{index}')
               for index, request in enumerate(requests)]
    if fail_second_start:
        def fail_start():
            assert entered.wait(5)
            raise RuntimeError('synthetic second worker start failure')

        with pytest.MonkeyPatch.context() as patches:
            patches.setattr(workers[1], 'start', fail_start)
            with pytest.raises(RuntimeError, match='synthetic second worker start failure'):
                _run_restore_race_threads(barrier, workers)
        assert [worker.ident is not None for worker in workers] == [True, False]
        assert barrier.broken and not any(worker.is_alive() for worker in workers)
        assert isinstance(results.get_nowait(), threading.BrokenBarrierError)
        assert results.empty()
        assert coordination.read_restore_request() is None
        return 'first worker joined after second start failed'

    _run_restore_race_threads(barrier, workers)
    outcomes = []
    for _ in workers:
        result = results.get_nowait()
        if isinstance(result, BaseException):
            raise result
        outcomes.append(result)
    return outcomes


def _run_restore_race_process(target, requests, *, fail_second_start=False):
    # The child owns the root for its entire process lifetime. A stuck worker
    # cannot follow a restored parent root, and subprocess.run kills/reaps on timeout.
    code = """
import json
import sys
from pathlib import Path

import pytest

import wamf_paths
from tests.storage_sandbox import bind_writable_storage

target = Path(sys.argv[1]).resolve(strict=True)
root = Path(sys.argv[2]).resolve(strict=True)
assert target.is_relative_to(root)
patches = pytest.MonkeyPatch()
bind_writable_storage(root, patches)
patches.setenv('WHOSATMYFEEDER_CONFIG', str(root / 'config.yml'))
for path in (wamf_paths.get_database_backup_root(), wamf_paths.get_database_restore_root()):
    assert path.resolve().is_relative_to(root)
assert wamf_paths.get_database_path().resolve() == target

from tests.test_database_admin import _restore_race_child

requests, fail_second_start = json.load(sys.stdin)
print(json.dumps(_restore_race_child(target, requests, fail_second_start)))
"""
    try:
        result = subprocess.run(
            [sys.executable, '-B', '-c', code, str(target), str(target.parent)],
            cwd=Path(__file__).resolve().parents[1],
            input=json.dumps((requests, fail_second_start)), capture_output=True,
            text=True, timeout=20, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f'Restore race child was killed and reaped after timeout: {exc.stderr!r}') from exc
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _confirmed_race_requests(client, managed, target):
    requests = []
    for _ in range(2):
        preview = stage(client, managed)
        identifier, token = preview['operation_id'], preview['plan']['confirmation_token']
        assert staging.confirm_restore_plan(identifier, token, bound_target_path=target).success
        requests.append((identifier, token))
    return requests


def test_two_requests_cannot_race(admin_db, managed):
    client, target, restart, _ = admin_db
    requests = _confirmed_race_requests(client, managed, target)
    outcomes = dict(_run_restore_race_process(target, requests))
    assert outcomes.keys() == {identifier for identifier, _ in requests}
    assert list(outcomes.values()).count(True) == 1
    assert list(outcomes.values()).count('rejected') == 1
    request = coordination.read_restore_request()
    assert request['status'] == 'queued'
    assert outcomes[request['restore_operation']] is True
    assert request['target_path'] == str(target)
    restart.assert_not_called()


def test_restore_race_start_failure_joins_worker_and_preserves_external_request(admin_db, managed, tmp_path_factory):
    client, target, restart, _ = admin_db
    requests = _confirmed_race_requests(client, managed, target)
    active_before = target.stat().st_ino, target.read_bytes()
    external = tmp_path_factory.mktemp('external-restore')
    with writable_storage(external):
        external_target = external / 'active.db'
        db.ensure_schema(external_target)
        token = 'b' * 64
        with operation_store(create=True) as store:
            store.write({'record_version': 1, 'operation_id': store.identifier,
                         'phase': 'confirmed', 'target': staging._target(external_target),
                         'application': None, 'plan': {'confirmation_token': token}})
            identifier = store.identifier
        assert coordination.queue_restore_request(identifier, token, external_target)
        pending = coordination.read_restore_request()
        assert pending['status'] == 'queued'
        before = {path: path.read_bytes() if path.is_file() else None for path in external.rglob('*')}

        assert _run_restore_race_process(target, requests, fail_second_start=True) == (
            'first worker joined after second start failed'
        )
        assert coordination.read_restore_request() == pending
        assert {path: path.read_bytes() if path.is_file() else None
                for path in external.rglob('*')} == before

    assert coordination.read_restore_request() is None
    assert (target.stat().st_ino, target.read_bytes()) == active_before
    restart.assert_not_called()


def test_progress_and_cancellation_endpoint(admin_db, monkeypatch):
    from app import database_admin

    client, _, _, _ = admin_db
    entered = threading.Event()

    def backup(path, root, *, progress, cancelled):
        progress(SimpleNamespace(phase=BackupPhase.BACKING_UP, percent=50))
        entered.set()
        while not cancelled():
            time.sleep(0.01)
        return SimpleNamespace(phase=BackupPhase.CANCELLED, success=False, code=BackupPhase.CANCELLED,
                               summary='Backup cancelled.', backup_id=None, final_size=None)

    monkeypatch.setattr(database_admin, 'create_backup', backup)
    response = client.post(BASE + '/backups', json={}, headers=HEADERS)
    identifier = response.json['job_id']
    assert entered.wait(5)
    assert client.get(f'{BASE}/jobs/{identifier}').json['percent'] == 50
    assert client.post(f'{BASE}/jobs/{identifier}/cancel', json={}, headers=HEADERS).json['success']
    assert wait_job(client, identifier)['phase'] == 'cancelled'


@pytest.mark.parametrize('failure', [None, 'worker', 'body'], ids=['cancelled', 'worker-failed', 'body-failed'])
def test_admin_teardown_waits_for_worker_cleanup(flask_app, tmp_dbs, tmp_path, failure):
    import webui
    from app import database_admin
    from app.config_editor import get_config_path

    enclosing_config = webui.config
    enclosing_target = webui.DBPATH
    enclosing_root = wamf_paths.REPO_ROOT
    enclosing_path = get_config_path()
    entered, cancellation, cleaned = threading.Event(), threading.Event(), threading.Event()
    workers = []

    body = pytest.raises(RuntimeError, match='synthetic test body error') if failure == 'body' else nullcontext()
    with (body, pytest.MonkeyPatch.context() as patches,
          admin_database(flask_app, tmp_dbs, tmp_path, patches) as resources):
        _, target, _, manager = resources
        original_cancel = manager.cancel

        def cancel(identifier):
            result = original_cancel(identifier)
            cancellation.set()
            return result

        def backup(path, root, *, progress, cancelled):
            with database_consumer(path):
                workers.append(threading.current_thread())
                entered.set()
                assert cancellation.wait(5)
                assert cancelled()
                assert root == wamf_paths.get_database_backup_root()
                assert webui.DBPATH == target
                assert get_config_path() == str(tmp_path / 'config.yml')
                if failure == 'worker':
                    raise OSError('synthetic worker error')
                return SimpleNamespace(phase=BackupPhase.CANCELLED, success=False, code=BackupPhase.CANCELLED,
                                       summary='Backup cancelled.', backup_id=None, final_size=None)

        def cleanup():
            assert webui.DBPATH == target
            assert wamf_paths.REPO_ROOT == tmp_path
            with exclusive_database_lifecycle(target):
                cleaned.set()

        patches.setattr(manager, 'cancel', cancel)
        patches.setattr(database_admin, 'create_backup', backup)
        identifier = manager.start('backup', target, cleanup=cleanup)
        assert entered.wait(5)
        worker, = workers
        join = Mock(wraps=worker.join)
        patches.setattr(worker, 'join', join)
        assert worker.is_alive()
        if failure == 'body':
            raise RuntimeError('synthetic test body error')

    join.assert_called_once()
    assert cleaned.is_set() and not worker.is_alive()
    assert manager.active is None
    result = manager.snapshot(identifier)
    assert result['done']
    assert result['phase'] == ('failed' if failure == 'worker' else 'cancelled')
    assert result['result']['code'] == ('storage_error' if failure == 'worker' else 'cancelled')
    assert webui.config is enclosing_config
    assert webui.DBPATH == enclosing_target
    assert wamf_paths.REPO_ROOT == enclosing_root
    assert get_config_path() == enclosing_path


def test_admin_worker_timeout_is_reported(tmp_path, monkeypatch):
    from app import database_admin

    terminal, release = threading.Event(), threading.Event()
    monkeypatch.setattr(database_admin, 'create_backup', Mock(side_effect=OSError('synthetic backup failure')))
    workers = []
    try:
        with (pytest.raises(TimeoutError, match='Database job worker did not exit'),
              owned_database_jobs(monkeypatch, join_timeout=0) as (manager, workers)):
            create_thread = database_admin.threading.Thread

            def delayed_exit(*, target, **kwargs):
                def run():
                    target()
                    terminal.set()
                    release.wait(5)

                return create_thread(target=run, **kwargs)

            monkeypatch.setattr(database_admin.threading, 'Thread', delayed_exit)
            identifier = manager.start('backup', tmp_path / 'active.db')
            assert terminal.wait(5)
            assert manager.snapshot(identifier)['done']
            assert manager.active is None
    finally:
        release.set()
        for worker in workers:
            if worker.ident is not None:
                worker.join(timeout=5)
            assert not worker.is_alive()
    assert manager.active is None
    assert manager.snapshot(identifier)['done']


def test_shutdown_cancels_owned_job_and_closes_admission(monkeypatch, tmp_path):
    import threading

    from app import database_admin

    started = threading.Event()
    cleaned = threading.Event()

    def backup(path, root, *, progress, cancelled):
        started.set()
        deadline = threading.Event()
        for _ in range(200):
            if cancelled():
                break
            deadline.wait(.01)
        else:
            raise AssertionError('Backup was not cancelled')
        raise ValueError('cancelled')

    monkeypatch.setattr(database_admin, 'create_backup', backup)
    monkeypatch.setattr(database_admin, 'get_database_backup_root', lambda: tmp_path)
    jobs = database_admin.DatabaseJobs()
    identifier = jobs.start('backup', tmp_path / 'synthetic.db', cleanup=cleaned.set)
    try:
        assert started.wait(2)
    finally:
        worker = jobs.stop()
        worker.join(timeout=3)
    assert not worker.is_alive()
    assert cleaned.is_set()
    assert jobs.snapshot(identifier)['done']
    assert not jobs.cleanup_failed
    with pytest.raises(ValueError, match='still active'):
        jobs.start('backup', tmp_path / 'synthetic.db')


def test_failed_job_cleanup_is_recorded_for_shutdown(monkeypatch, tmp_path):
    import threading

    from app import database_admin

    errors = []
    monkeypatch.setattr(threading, 'excepthook', errors.append)
    monkeypatch.setattr(database_admin, 'get_database_backup_root', lambda: tmp_path)

    def failed_backup(*args, **kwargs):
        raise ValueError('cancelled')

    def failed_cleanup():
        raise OSError('synthetic cleanup failure')

    monkeypatch.setattr(database_admin, 'create_backup', failed_backup)
    jobs = database_admin.DatabaseJobs()
    jobs.start('backup', tmp_path / 'synthetic.db', cleanup=failed_cleanup)
    worker = jobs.stop()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert jobs.cleanup_failed
    assert len(errors) == 1 and isinstance(errors[0].exc_value, OSError)
