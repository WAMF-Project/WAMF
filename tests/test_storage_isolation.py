"""Shared startup must never use deployment writable storage."""

import os
import stat
from pathlib import Path

import pytest

import wamf_paths
from app import config_persistence, db
from app.config_editor import get_config_path
from app.config_loader import load_runtime_config
from app.config_secrets import get_secrets_path
from app.database_backup_storage import backup_workspace, reserve_backup
from app.database_restore import _target
from app.database_restore_coordination import (
    queue_restore_request,
    read_restore_request,
)
from app.database_restore_storage import operation_store, restore_request_store
from tests.conftest import _create_config, _create_det_db, _create_name_db
from tests.storage_sandbox import shared_flask_application, writable_storage


def assert_contained(root, path):
    assert Path(path).resolve().is_relative_to(Path(root).resolve())


def replacement_path(path, directory):
    """Resolve the actual operand without treating dir-fd names as cwd-relative."""
    path = Path(path)
    if path.is_absolute() or directory is None:
        return path.resolve()
    opened = os.fstat(directory)
    assert stat.S_ISDIR(opened.st_mode), 'Replacement descriptor must name a directory'
    parent = Path(os.readlink(f'/proc/self/fd/{directory}')).resolve(strict=True)
    named = parent.stat()
    assert (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
    return (parent / path).resolve()


def contained_replace(root, original, observed, source, destination, *,
                      src_dir_fd=None, dst_dir_fd=None):
    source_path = replacement_path(source, src_dir_fd)
    destination_path = replacement_path(destination, dst_dir_fd)
    assert_contained(root, source_path)
    assert_contained(root, destination_path)
    assert source_path.is_file()
    actual = os.stat(source, dir_fd=src_dir_fd)
    inspected = source_path.stat()
    assert (actual.st_dev, actual.st_ino) == (inspected.st_dev, inspected.st_ino)
    observed.append((source_path, destination_path, src_dir_fd, dst_dir_fd))
    return original(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)


def test_shared_fixture_paths_are_contained(flask_client, tmp_dbs, shared_storage_sandbox,
                                           monkeypatch):
    import webui
    from app import queries

    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', tmp_dbs['config'])
    config = load_runtime_config()
    root = Path(tmp_dbs['config']).parent
    assert_contained(shared_storage_sandbox, root)
    paths = [*tmp_dbs.values(), get_config_path(), get_secrets_path(get_config_path()),
             webui.DBPATH, webui.NAMEDBPATH, queries.DBPATH, queries.NAMEDBPATH,
             db.NAMES_DB_PATH, wamf_paths.get_database_backup_root(),
             wamf_paths.get_database_backup_staging_root(), wamf_paths.get_database_restore_root()]
    for getter in (wamf_paths.get_database_path, wamf_paths.get_snapshots_path,
                   wamf_paths.get_clips_path, wamf_paths.get_models_path):
        assert getter() == getter(config)
        paths.extend((getter(), getter(config)))
    for path in paths:
        assert Path(path).is_absolute()
        assert_contained(root, path)
    assert Path(f"{tmp_dbs['det_db']}.lifecycle.lock").is_file()
    for path in root.rglob('*'):
        assert_contained(root, path)


def test_shared_fallbacks_stay_temporary(shared_storage_sandbox, tmp_path, monkeypatch):
    # A Settings test can temporarily save a document without storage sections.
    config = tmp_path / 'minimal.yml'
    config.write_text('config_version: 2\n')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config))
    for getter in (wamf_paths.get_snapshots_path, wamf_paths.get_clips_path,
                   wamf_paths.get_models_path):
        assert_contained(shared_storage_sandbox, getter())
    # The existing per-test lifecycle guard deliberately owns this default.
    assert_contained(tmp_path, wamf_paths.get_database_path())


def test_real_backup_and_restore_writes_stay_in_sandbox(tmp_path):
    with writable_storage(tmp_path):
        for staged in (False, True):
            with reserve_backup(staged=staged) as (identity, file):
                file.write(b'synthetic backup')
            parent = (wamf_paths.get_database_backup_staging_root() if staged
                      else wamf_paths.get_database_backup_root())
            assert (parent / identity.filename).is_file()
        with backup_workspace() as (_, candidate):
            assert_contained(tmp_path, candidate)
            candidate.write_bytes(b'synthetic candidate')
        with operation_store(create=True) as store:
            store.write({'record_version': 1, 'operation_id': store.identifier})
        with restore_request_store(create=True) as store:
            store.write({'record_version': 1, 'operation_id': store.identifier,
                         'status': 'failed'})
        assert read_restore_request()['status'] == 'failed'
        for path in tmp_path.rglob('*'):
            assert_contained(tmp_path, path)
        assert list(tmp_path.rglob('.lock'))
        assert list(tmp_path.rglob('operation.json'))


def test_database_sidecars_and_lifecycle_lock_are_contained(tmp_path):
    with writable_storage(tmp_path):
        target = tmp_path / 'database/sidecars.db'
        connection = db.connect_db(target)
        try:
            assert connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
            connection.execute('CREATE TABLE synthetic (value TEXT)')
            connection.commit()
            for suffix in ('', '-wal', '-shm', '.lifecycle.lock'):
                path = Path(f'{target}{suffix}')
                assert path.is_file()
                assert_contained(tmp_path, path)
        finally:
            connection.close()


def test_startup_preserves_external_pending_restore_request(tmp_path):
    external, sandbox = tmp_path / 'external', tmp_path / 'sandbox'
    external.mkdir()
    sandbox.mkdir()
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
    before = {path.relative_to(external): path.read_bytes()
              for path in external.rglob('*') if path.is_file()}
    (sandbox / 'database').mkdir()
    paths = {'det_db': str(sandbox / 'database/speciesid.db'),
             'name_db': str(sandbox / 'birdnames.db'), 'config': str(sandbox / 'config.yml')}
    _create_det_db(paths['det_db'])
    _create_name_db(paths['name_db'])
    _create_config(paths['config'])
    with writable_storage(sandbox), shared_flask_application(paths) as app:
        client = app.test_client()
        assert client.get('/api/detections/recent').status_code == 200
        assert read_restore_request() is None
        with restore_request_store(create=True) as store:
            store.write({'record_version': 1, 'operation_id': store.identifier,
                         'status': 'failed'})
        assert_contained(sandbox, wamf_paths.get_database_restore_root())
        assert read_restore_request()['status'] == 'failed'
    assert before == {path.relative_to(external): path.read_bytes()
                      for path in external.rglob('*') if path.is_file()}


def test_persistence_temporary_files_and_locks_are_contained(tmp_path, monkeypatch):
    observed = []
    original_replace = os.replace

    def replace(source, destination, *, src_dir_fd=None, dst_dir_fd=None):
        return contained_replace(tmp_path, original_replace, observed, source, destination,
                                 src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(config_persistence.os, 'replace', replace)
    for name in ('config.yml', 'secrets.yml'):
        path = tmp_path / name
        path.write_text('value: initial\n')
        with config_persistence.ConfigPersistenceTransaction(path) as transaction:
            assert_contained(tmp_path, transaction.lock_path)
            result = transaction.write({'value': 'updated'})
            assert_contained(tmp_path, result.config_path)
        assert Path(f'{path}.lock').is_file()
        assert path.read_text() == 'value: updated\n'
    assert len(observed) == 2
    assert {destination.name for _, destination, _, _ in observed} == {'config.yml', 'secrets.yml'}
    assert all(src_fd is not None and dst_fd is not None for _, _, src_fd, dst_fd in observed)
    assert all(not source.exists() for source, _, _, _ in observed)


@pytest.mark.parametrize('operand', ['source', 'destination'])
@pytest.mark.parametrize('escape', ['descriptor', 'traversal', 'symlink'])
def test_descriptor_replace_rejects_outside_operands(tmp_path, operand, escape):
    root, outside = tmp_path / 'root', tmp_path / 'outside'
    root.mkdir()
    outside.mkdir()
    (root / 'source').write_text('inside synthetic')
    (outside / 'source').write_text('outside synthetic')
    (outside / 'destination').write_text('outside original')
    source, destination = 'source', 'destination'
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    outside_fd = os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
    observed = []

    def unexpected_replace(*args, **kwargs):
        pytest.fail('An outside operation must not reach the real replacement')

    try:
        source_fd = destination_fd = root_fd
        if escape == 'descriptor':
            if operand == 'source':
                source_fd = outside_fd
            else:
                destination_fd = outside_fd
        else:
            (root / 'alias').symlink_to(outside, target_is_directory=True)
            prefix = '../outside' if escape == 'traversal' else 'alias'
            if operand == 'source':
                source = f'{prefix}/source'
            else:
                destination = f'{prefix}/destination'
        with pytest.raises(AssertionError):
            contained_replace(root, unexpected_replace, observed, source, destination,
                              src_dir_fd=source_fd, dst_dir_fd=destination_fd)
        assert observed == []
        assert (root / 'source').read_text() == 'inside synthetic'
        assert (outside / 'source').read_text() == 'outside synthetic'
        assert (outside / 'destination').read_text() == 'outside original'
        assert not (root / 'destination').exists()
    finally:
        os.close(outside_fd)
        os.close(root_fd)


def test_descriptor_replace_preserves_arguments_and_failure(tmp_path):
    (tmp_path / 'source').write_text('synthetic')
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    observed, calls = [], []

    def fail(source, destination, **kwargs):
        calls.append((source, destination, kwargs))
        raise OSError('synthetic replacement failure')

    try:
        with pytest.raises(OSError, match='synthetic replacement failure'):
            contained_replace(tmp_path, fail, observed, 'source', 'destination',
                              src_dir_fd=directory, dst_dir_fd=directory)
        assert calls == [('source', 'destination', {'src_dir_fd': directory, 'dst_dir_fd': directory})]
        assert observed == [(tmp_path / 'source', tmp_path / 'destination', directory, directory)]
        assert (tmp_path / 'source').read_text() == 'synthetic'
        assert not (tmp_path / 'destination').exists()
    finally:
        os.close(directory)


def test_descriptor_replace_rejects_unknown_directory_identity(tmp_path, monkeypatch):
    root, outside = tmp_path / 'root', tmp_path / 'outside'
    root.mkdir()
    outside.mkdir()
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        monkeypatch.setattr(os, 'readlink', lambda path: str(outside))
        with pytest.raises(AssertionError):
            replacement_path('source', directory)
    finally:
        os.close(directory)


def test_descriptor_replace_accepts_original_absolute_convention(tmp_path):
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    source.write_text('synthetic')
    observed = []
    contained_replace(tmp_path, os.replace, observed, source, destination)
    assert observed == [(source, destination, None, None)]
    assert not source.exists()
    assert destination.read_text() == 'synthetic'


@pytest.mark.parametrize('escape', ['traversal', 'symlink'])
def test_containment_assertion_detects_escape(tmp_path, escape):
    root, outside = tmp_path / 'sandbox', tmp_path / 'outside'
    root.mkdir()
    outside.mkdir()
    if escape == 'symlink':
        (root / 'link').symlink_to(outside, target_is_directory=True)
        path = root / 'link/file'
    else:
        path = root / '../outside/file'
    with pytest.raises(AssertionError):
        assert_contained(root, path)


def test_storage_boundary_restores_paths_on_failure(tmp_path):
    original = (wamf_paths.REPO_ROOT, wamf_paths.DEFAULT_DATABASE_PATH,
                wamf_paths.DEFAULT_SNAPSHOTS_PATH, wamf_paths.DEFAULT_CLIPS_PATH,
                wamf_paths.get_bundled_model_path)
    with pytest.raises(RuntimeError, match='synthetic failure'), writable_storage(tmp_path):
        raise RuntimeError('synthetic failure')
    assert original == (wamf_paths.REPO_ROOT, wamf_paths.DEFAULT_DATABASE_PATH,
                        wamf_paths.DEFAULT_SNAPSHOTS_PATH, wamf_paths.DEFAULT_CLIPS_PATH,
                        wamf_paths.get_bundled_model_path)


def test_bundled_assets_remain_separate_from_writable_models(shared_storage_sandbox):
    bundled = wamf_paths.get_bundled_model_path('model.tflite')
    assert bundled == Path(wamf_paths.__file__).resolve().parent / 'model.tflite'
    assert bundled.is_file()
    assert not bundled.is_relative_to(shared_storage_sandbox)
    assert_contained(shared_storage_sandbox, wamf_paths.get_models_path({}))
