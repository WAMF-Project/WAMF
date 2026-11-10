"""Check test-owned Flask startup leases and runtime with synthetic databases."""

import os
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest

import wamf_paths
import webui
from app import db, health, queries, system_events
from app.database_lifecycle import (
    DatabaseLifecycleError,
    _exclusive,
    exclusive_database_lifecycle,
    require_lifecycle_owner,
)
from app.database_restore_application import DatabaseStartup
from tests.conftest import _create_config, _create_name_db
from tests.flask_startup import owned_flask_startup
from tests.storage_sandbox import shared_flask_application, writable_storage
from tests.test_database_startup import runtime_config


def runtime_snapshot():
    return (
        webui.config,
        (webui.DBPATH, queries.DBPATH, health.DB_PATH, system_events.DB_PATH),
        (webui.NAMEDBPATH, queries.NAMEDBPATH, db.NAMES_DB_PATH),
        {key: webui.app.config[key] for key in (
            'SECRET_KEY', 'SESSION_COOKIE_HTTPONLY', 'SESSION_COOKIE_SAMESITE',
            'SESSION_COOKIE_SECURE', 'TESTING',
        ) if key in webui.app.config},
        os.environ.get('WHOSATMYFEEDER_CONFIG'),
        wamf_paths.REPO_ROOT,
    )


def assert_runtime(expected):
    current = runtime_snapshot()
    assert current[0] is expected[0]
    assert current[1:] == expected[1:]


def standalone_paths(root):
    config = str(root / 'config.yml')
    names = str(root / 'birdnames.db')
    _create_config(config)
    _create_name_db(names)
    return {'config': config, 'name_db': names, 'det_db': str(root / 'database/speciesid.db')}


@pytest.mark.parametrize('visit', [1, 2], ids=['first-consumer', 'next-consumer'])
def test_client_owns_its_private_database_lease(flask_client, tmp_dbs, bound_database, visit):
    # Exercise two function owners on the same session Flask singleton.
    assert _exclusive.get() is None
    assert not flask_client.application.extensions.get('database_lifecycles')
    assert bound_database.active and bound_database.mode == 'shared'
    with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
          exclusive_database_lifecycle(tmp_dbs['det_db'])):
        pytest.fail(f'Client lost its workspace lease at visit {visit}')
    assert flask_client.get('/api/detections/recent').status_code == 200


@pytest.mark.parametrize('fail', [False, True], ids=['normal-exit', 'failed-assertion'])
def test_nested_startup_restores_outer_lease_and_runtime(tmp_path, monkeypatch, fail):
    monkeypatch.delenv('WAMF_SECRET_KEY', raising=False)
    monkeypatch.setitem(webui.app.config, 'SECRET_KEY', 'enclosing-test-key')
    monkeypatch.setitem(webui.app.config, 'SESSION_COOKIE_HTTPONLY', False)
    outer = runtime_config(tmp_path / 'outer')
    inner = runtime_config(tmp_path / 'inner')
    outer['admin'].update(session_secret='outer-test-key', session_cookie_samesite='Lax')
    inner['admin'].update(session_secret='inner-test-key', session_cookie_samesite='Strict',
                          session_cookie_secure=True)
    outer_path = Path(outer['storage']['database_path'])
    inner_path = Path(inner['storage']['database_path'])
    previous = _exclusive.get()
    original_runtime = runtime_snapshot()
    extension_present = 'database_lifecycles' in webui.app.extensions
    body = pytest.raises(AssertionError, match='synthetic assertion failure') if fail else nullcontext()

    with writable_storage(tmp_path), owned_flask_startup(outer) as app:
        lifecycles = app.extensions['database_lifecycles']
        outer_stacks = tuple(lifecycles)
        outer_lease = _exclusive.get()
        outer_runtime = runtime_snapshot()
        assert outer_runtime[0] is outer
        assert outer_runtime[1] == (outer_path,) * 4
        assert app.secret_key == 'outer-test-key'
        assert app.config['SESSION_COOKIE_HTTPONLY'] is True
        assert app.config['SESSION_COOKIE_SAMESITE'] == 'Lax'
        assert app.config['SESSION_COOKIE_SECURE'] is False
        with body, owned_flask_startup(inner):
            inner_lease = _exclusive.get()
            assert inner_lease is not outer_lease
            require_lifecycle_owner(inner_lease)
            assert inner_lease.path == inner_path
            assert len(lifecycles) == len(outer_stacks) + 1
            assert webui.config is inner
            assert runtime_snapshot()[1] == (inner_path,) * 4
            assert app.secret_key == 'inner-test-key'
            assert app.config['SESSION_COOKIE_SAMESITE'] == 'Strict'
            assert app.config['SESSION_COOKIE_SECURE'] is True
            if fail:
                raise AssertionError('synthetic assertion failure')

        assert_runtime(outer_runtime)
        assert tuple(lifecycles) == outer_stacks
        assert _exclusive.get() is outer_lease
        require_lifecycle_owner(outer_lease)
        assert not inner_lease.active
        with exclusive_database_lifecycle(inner_path):
            pass
        with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
              exclusive_database_lifecycle(outer_path)):
            pytest.fail('Inner owner released the outer lease')

    assert tuple(lifecycles) == outer_stacks[:-1]
    assert _exclusive.get() is previous
    assert ('database_lifecycles' in app.extensions) is extension_present
    assert_runtime(original_runtime)
    with exclusive_database_lifecycle(outer_path):
        pass


@pytest.mark.parametrize('failure_point', ['initialization', 'after-binding', 'client-setup'])
def test_startup_failure_leaves_no_owned_lease(tmp_path, monkeypatch, failure_point):
    config = runtime_config(tmp_path)
    target = config['storage']['database_path']
    previous = _exclusive.get()
    before = tuple(webui.app.extensions.get('database_lifecycles', ()))
    original_runtime = runtime_snapshot()
    failure = Mock(side_effect=RuntimeError('synthetic setup failure'))
    monkeypatch.setattr(webui, 'load_runtime_config', lambda: config)
    if failure_point == 'initialization':
        monkeypatch.setattr(webui, 'ensure_storage_paths', failure)
    elif failure_point == 'after-binding':
        def fail_after_binding(startup):
            require_lifecycle_owner(startup.lease)
            assert webui.config is config
            assert runtime_snapshot()[1] == (Path(target),) * 4
            failure()

        monkeypatch.setattr(DatabaseStartup, 'allow_consumers', fail_after_binding)
    else:
        monkeypatch.setattr(webui.app, 'test_client', failure)

    paths = {'config': str(tmp_path / 'config.yml'), 'det_db': target,
             'name_db': str(tmp_path / 'birdnames.db')}
    with (writable_storage(tmp_path), pytest.raises(RuntimeError, match='synthetic setup failure'),
          shared_flask_application(paths) as app):
        app.test_client()

    failure.assert_called_once()
    assert_runtime(original_runtime)
    assert tuple(webui.app.extensions.get('database_lifecycles', ())) == before
    assert _exclusive.get() is previous
    with exclusive_database_lifecycle(target):
        pass


@pytest.mark.parametrize('body_fails', [False, True], ids=['cleanup-only', 'body-and-cleanup'])
def test_cleanup_failure_propagates_and_releases_lease(tmp_path, body_fails):
    config = runtime_config(tmp_path)
    target = config['storage']['database_path']
    previous = _exclusive.get()
    original_runtime = runtime_snapshot()

    def fail_cleanup():
        require_lifecycle_owner(_exclusive.get())
        assert webui.config is config
        assert runtime_snapshot()[1] == (Path(target),) * 4
        raise RuntimeError('synthetic cleanup failure')

    with (writable_storage(tmp_path), pytest.raises(RuntimeError, match='synthetic cleanup failure') as error,
          owned_flask_startup(config) as app):
        lifecycles = app.extensions['database_lifecycles']
        before = tuple(lifecycles[:-1])
        lifecycles[-1].callback(fail_cleanup)
        if body_fails:
            raise ValueError('synthetic body failure')

    if body_fails:
        assert isinstance(error.value.__context__, ValueError)
        assert str(error.value.__context__) == 'synthetic body failure'
    assert_runtime(original_runtime)
    assert tuple(lifecycles) == before
    assert _exclusive.get() is previous
    with exclusive_database_lifecycle(target):
        pass


def test_shared_startup_restores_its_own_bindings(tmp_path, monkeypatch):
    monkeypatch.setitem(webui.app.config, 'TESTING', False)
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(tmp_path / 'original.yml'))
    paths = standalone_paths(tmp_path)
    original_runtime = runtime_snapshot()

    with writable_storage(tmp_path), shared_flask_application(paths) as app:
        assert runtime_snapshot()[1] == (Path(paths['det_db']),) * 4
        assert runtime_snapshot()[2] == (paths['name_db'],) * 3
        assert app.testing is True
        assert app.secret_key == 'test-secret'
        assert os.environ['WHOSATMYFEEDER_CONFIG'] == paths['config']

    assert_runtime(original_runtime)


def test_shared_startup_rejects_target_mismatch_before_initialization(tmp_path, monkeypatch):
    paths = standalone_paths(tmp_path)
    paths['det_db'] = str(tmp_path / 'different.db')
    initialize = Mock(wraps=webui.initialize_app)
    monkeypatch.setattr(webui, 'initialize_app', initialize)
    original_runtime = runtime_snapshot()
    owner = _exclusive.get()
    before = set(tmp_path.rglob('*'))

    with (writable_storage(tmp_path), pytest.raises(AssertionError, match='Standalone database target mismatch'),
          shared_flask_application(paths)):
        pytest.fail('Mismatched standalone target reached the application')

    initialize.assert_not_called()
    assert_runtime(original_runtime)
    assert _exclusive.get() is owner
    assert set(tmp_path.rglob('*')) == before


def test_standalone_startup_restores_bound_workspace(
    flask_client, patched_queries, bound_database, tmp_dbs, database_seeds, tmp_path,
):
    paths = standalone_paths(tmp_path)
    workspace_runtime = runtime_snapshot()
    target = Path(tmp_dbs['det_db'])
    assert patched_queries.get_detection_count() == 3

    with writable_storage(tmp_path), shared_flask_application(paths) as app:
        assert app is flask_client.application
        assert runtime_snapshot()[1] == (Path(paths['det_db']),) * 4
        assert runtime_snapshot()[2] == (paths['name_db'],) * 3
        assert patched_queries.get_detection_count() == 0
        assert bound_database.active

    assert_runtime(workspace_runtime)
    assert runtime_snapshot()[1] == (target,) * 4
    assert runtime_snapshot()[2] == (tmp_dbs['name_db'],) * 3
    assert target != database_seeds['det_db']
    assert Path(tmp_dbs['name_db']) != database_seeds['name_db']
    assert bound_database.active and bound_database.path == target
    with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
          exclusive_database_lifecycle(target)):
        pytest.fail('Standalone startup released the workspace lease')
    assert patched_queries.get_detection_count() == 3
    response = flask_client.get('/api/detections/recent')
    assert response.status_code == 200
    assert {row['frigate_event'] for row in response.json} == {'evt-001', 'evt-002', 'evt-003'}
