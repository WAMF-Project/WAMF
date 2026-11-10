"""Private database data, path bindings and lifecycle ownership."""

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

import wamf_paths
import webui
from app import database_lifecycle, db, health, queries, system_events
from app.database_lifecycle import DatabaseLifecycleError, exclusive_database_lifecycle
from app.database_restore_coordination import read_restore_request
from app.database_restore_storage import restore_request_store
from tests import conftest
from tests.storage_sandbox import bind_writable_storage, workspace_database


def test_queries_and_flask_use_the_same_workspace(database_seeds, monkeypatch, request):
    def unexpected_migration(*args, **kwargs):
        pytest.fail('An ordinary database consumer must use the migrated seed copy')

    monkeypatch.setattr(db, 'ensure_schema', unexpected_migration)
    monkeypatch.setattr(webui, 'ensure_schema', unexpected_migration)
    monkeypatch.setattr(webui, 'initialize_app', unexpected_migration)
    flask_client = request.getfixturevalue('flask_client')
    tmp_dbs = request.getfixturevalue('tmp_dbs')
    patched_queries = request.getfixturevalue('patched_queries')
    bound_database = request.getfixturevalue('bound_database')
    target = Path(tmp_dbs['det_db'])
    assert bound_database.path == target == webui.DBPATH == patched_queries.DBPATH
    assert target != database_seeds['det_db']
    assert tmp_dbs['name_db'] == webui.NAMEDBPATH == patched_queries.NAMEDBPATH == db.NAMES_DB_PATH
    assert patched_queries.get_common_name('Turdus migratorius') == 'American Robin'
    assert patched_queries.get_detection_count() == 3
    with closing(db.connect_db(row_factory=False)) as conn, conn:
        assert conn.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall() == [
            (version,) for version in sorted(migration.migration_id for migration in db.MIGRATIONS)
        ]
        conn.execute("UPDATE detections SET frigate_event = 'workspace-update' WHERE id = 1")
    for _ in range(2):
        response = flask_client.get('/api/detections/recent')
        assert response.status_code == 200
        assert {row['frigate_event'] for row in response.json} == {
            'workspace-update', 'evt-002', 'evt-003',
        }
    assert not flask_client.application.extensions.get('database_lifecycles')


def test_query_only_workspace_is_migrated(patched_queries, database_seeds, bound_database):
    assert patched_queries.get_detection_count() == 3
    assert bound_database.path != database_seeds['det_db']
    with closing(sqlite3.connect(bound_database.path)) as workspace, closing(
        sqlite3.connect(database_seeds['det_db'].as_uri() + '?mode=ro', uri=True)
    ) as seed:
        assert workspace.execute('SELECT * FROM schema_migrations').fetchall() == seed.execute(
            'SELECT * FROM schema_migrations'
        ).fetchall()


def test_nested_workspaces_isolate_commits_restore_controls_and_leases(
    database_workspaces, database_seeds,
):
    outer = conftest._create_database_workspace(database_workspaces, database_seeds)
    inner = conftest._create_database_workspace(database_workspaces, database_seeds)
    seed_bytes = {path: path.read_bytes() for path in database_seeds.values()}
    with pytest.MonkeyPatch.context() as outer_patches:
        bind_writable_storage(Path(outer['config']).parent, outer_patches)
        with workspace_database(outer, outer_patches) as outer_lease:
            assert not Path(f"{database_seeds['det_db']}.lifecycle.lock").exists()
            assert queries.get_detection_count() == 3
            with closing(db.connect_db()) as conn, conn:
                conn.execute('DELETE FROM detections WHERE id = 1')
                conn.execute(
                    "INSERT INTO detections(detection_time, score, display_name, frigate_event) "
                    "VALUES ('2024-06-01 10:00:00.000000', 0.9, 'Turdus migratorius', 'private')"
                )
            with restore_request_store(create=True) as store:
                store.write({'record_version': 1, 'operation_id': store.identifier, 'status': 'failed'})
            outer_request = read_restore_request()
            assert outer_request['status'] == 'failed'
            assert {row['frigate_event'] for row in queries.recent_detections(10)} == {
                'private', 'evt-002', 'evt-003',
            }

            with pytest.MonkeyPatch.context() as inner_patches:
                bind_writable_storage(Path(inner['config']).parent, inner_patches)
                with workspace_database(inner, inner_patches) as inner_lease:
                    assert read_restore_request() is None
                    assert queries.get_detection_count() == 3
                    assert {row['frigate_event'] for row in queries.recent_detections(10)} == {
                        'evt-001', 'evt-002', 'evt-003',
                    }
                    with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
                          exclusive_database_lifecycle(inner_lease.path)):
                        pytest.fail('Inner workspace is available for offline maintenance')
            assert not inner_lease.active
            assert queries.DBPATH == outer_lease.path
            assert read_restore_request() == outer_request
            with exclusive_database_lifecycle(inner_lease.path):
                assert outer_lease.active
            with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
                  exclusive_database_lifecycle(outer_lease.path)):
                pytest.fail('Closing the inner lease released the outer lease')

    assert not outer_lease.active
    with exclusive_database_lifecycle(outer_lease.path):
        pass
    assert {path: path.read_bytes() for path in database_seeds.values()} == seed_bytes


@pytest.mark.parametrize('failure', ['setup', 'body', 'cleanup'])
def test_workspace_failure_releases_lease_and_restores_bindings(
    failure, database_workspaces, database_seeds, monkeypatch,
):
    paths = conftest._create_database_workspace(database_workspaces, database_seeds)
    root = Path(paths['config']).parent
    original = (
        (wamf_paths, 'REPO_ROOT'), (wamf_paths, 'DEFAULT_DATABASE_PATH'),
        (webui, 'config'), (webui, 'DBPATH'), (webui, 'NAMEDBPATH'),
        (queries, 'DBPATH'), (queries, 'NAMEDBPATH'), (db, 'NAMES_DB_PATH'),
        (health, 'DB_PATH'), (system_events, 'DB_PATH'),
    )
    values = [getattr(module, name) for module, name in original]
    env = os.environ.get('WHOSATMYFEEDER_CONFIG')
    cookie_policy = tuple(webui.app.config[key] for key in (
        'SECRET_KEY', 'SESSION_COOKIE_HTTPONLY', 'SESSION_COOKIE_SAMESITE', 'SESSION_COOKIE_SECURE',
    ))
    leases = []
    consumer = database_lifecycle.database_consumer
    configure = webui.configure_runtime

    @contextmanager
    def observe_lease(target):
        with consumer(target) as lease:
            leases.append(lease)
            yield lease
        if failure == 'cleanup':
            raise RuntimeError('synthetic cleanup failure')

    def configure_then_fail(config, target):
        configure(config, target)
        raise RuntimeError('synthetic setup failure')

    monkeypatch.setattr(database_lifecycle, 'database_consumer', observe_lease)
    if failure == 'setup':
        monkeypatch.setattr(webui, 'configure_runtime', configure_then_fail)
    with pytest.raises(RuntimeError, match=f'synthetic {failure} failure'), pytest.MonkeyPatch.context() as patches:
        bind_writable_storage(root, patches)
        with workspace_database(paths, patches):
            if failure == 'body':
                raise RuntimeError('synthetic body failure')

    lease, = leases
    assert not lease.active
    assert lease.descriptor == -1
    assert [getattr(module, name) for module, name in original] == values
    assert os.environ.get('WHOSATMYFEEDER_CONFIG') == env
    assert tuple(webui.app.config[key] for key in (
        'SECRET_KEY', 'SESSION_COOKIE_HTTPONLY', 'SESSION_COOKIE_SAMESITE', 'SESSION_COOKIE_SECURE',
    )) == cookie_policy
    with exclusive_database_lifecycle(lease.path):
        pass


def test_partial_workspace_is_removed_after_copy_error(database_workspaces, database_seeds, monkeypatch):
    before = set(database_workspaces.iterdir())
    copyfile = conftest.copyfile

    def fail_second_copy(source, destination):
        if source == database_seeds['name_db']:
            Path(destination).touch()
            raise OSError('synthetic copy failure')
        return copyfile(source, destination)

    monkeypatch.setattr(conftest, 'copyfile', fail_second_copy)
    with pytest.raises(OSError, match='synthetic copy failure'):
        conftest._create_database_workspace(database_workspaces, database_seeds)
    assert set(database_workspaces.iterdir()) == before
