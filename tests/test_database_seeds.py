"""Copy sources for future private database workspaces."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from shutil import copyfile

import pytest

from app import db
from app.database_lifecycle import (
    DatabaseLifecycleError,
    _exclusive,
    exclusive_database_lifecycle,
    require_lifecycle_owner,
)
from app.database_restore import _target
from app.database_restore_coordination import (
    queue_restore_request,
    read_restore_request,
)
from app.database_restore_storage import operation_store
from tests.conftest import _prepare_database_seeds
from tests.flask_startup import owned_flask_startup
from tests.storage_sandbox import writable_storage


def test_database_seeds_preserve_standard_data_and_current_schema(
    database_seeds, shared_storage_sandbox,
):
    detections = database_seeds['det_db']
    names = database_seeds['name_db']
    for path in database_seeds.values():
        assert path.resolve(strict=True).is_relative_to(shared_storage_sandbox.resolve())
        assert set(path.parent.iterdir()) == {detections, names}

    with closing(sqlite3.connect(detections.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute(
            'SELECT id, detection_time, detection_index, score, display_name, category_name, '
            'frigate_event, camera_name, wamf_snapshot_path, wamf_clip_path '
            'FROM detections ORDER BY id'
        ).fetchall() == [
            (1, '2024-06-01 08:30:00.000000', 1, 0.92, 'Turdus migratorius', 'bird',
             'evt-001', 'birdcam', None, None),
            (2, '2024-06-01 09:15:00.000000', 2, 0.85, 'Cyanocitta cristata', 'bird',
             'evt-002', 'birdcam', None, None),
            (3, '2024-06-01 09:45:00.000000', 3, 0.78, 'Turdus migratorius', 'bird',
             'evt-003', 'birdcam', None, None),
        ]
        assert conn.execute(
            'SELECT scientific_name, common_name, description, wikipedia_url, ebird_url, '
            'inaturalist_url, gbif_url, last_updated, thumbnail_url '
            'FROM species_info ORDER BY scientific_name'
        ).fetchall() == [
            ('Cyanocitta cristata', 'Blue Jay', 'A blue corvid.', 'https://example.com/blue-jay',
             None, None, None, '2024-06-01 00:00:00', 'https://example.com/blue-jay.jpg'),
            ('Turdus migratorius', 'American Robin', 'A familiar thrush.',
             'https://example.com/robin', None, None, None, '2024-06-01 00:00:00',
             'https://example.com/robin.jpg'),
        ]
        assert conn.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall() == [
            (version,) for version in sorted(migration.migration_id for migration in db.MIGRATIONS)
        ]

    with closing(sqlite3.connect(names.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('SELECT * FROM birdnames ORDER BY scientific_name').fetchall() == [
            ('Cyanocitta cristata', 'Blue Jay'),
            ('Turdus migratorius', 'American Robin'),
        ]


def test_database_seed_copies_can_change_without_changing_sources(database_seeds, tmp_path):
    for key, delete, count in (
        ('det_db', 'DELETE FROM detections WHERE id = 1', 'SELECT COUNT(*) FROM detections'),
        ('name_db', "DELETE FROM birdnames WHERE scientific_name = 'Turdus migratorius'",
         'SELECT COUNT(*) FROM birdnames'),
    ):
        source = database_seeds[key]
        before = source.read_bytes()
        copy = tmp_path / source.name
        copyfile(source, copy)
        with closing(sqlite3.connect(copy)) as conn, conn:
            initial_count = conn.execute(count).fetchone()[0]
            assert conn.execute(delete).rowcount == 1
        with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as conn:
            assert conn.execute(count).fetchone()[0] == initial_count - 1
        assert source.read_bytes() == before


def test_seed_preparation_preserves_standalone_flask_lifecycle_and_bindings(
    tmp_dbs, shared_storage_sandbox, monkeypatch,
):
    import webui
    from app import health, queries, system_events
    from app.config_loader import load_runtime_config

    config = load_runtime_config(tmp_dbs['config'])
    with owned_flask_startup(config) as flask_app:
        owner = _exclusive.get()
        require_lifecycle_owner(owner)
        stacks = tuple(flask_app.extensions['database_lifecycles'])
        config = webui.config
        bindings = (
            (webui, 'DBPATH'), (webui, 'NAMEDBPATH'), (queries, 'DBPATH'), (queries, 'NAMEDBPATH'),
            (db, 'NAMES_DB_PATH'), (health, 'DB_PATH'), (system_events, 'DB_PATH'),
        )
        before = [getattr(module, name) for module, name in bindings]
        migrations = []
        ensure_schema = db.ensure_schema

        def observe_migration(path):
            lease = _exclusive.get()
            assert lease is not owner
            require_lifecycle_owner(lease)
            assert lease.path == path
            migrations.append(lease)
            ensure_schema(path)

        monkeypatch.setattr(db, 'ensure_schema', observe_migration)
        seeds = _prepare_database_seeds(shared_storage_sandbox / 'seeds-with-flask-owner')

        lease, = migrations
        assert not lease.active
        assert lease.descriptor == -1
        assert _exclusive.get() is owner
        require_lifecycle_owner(owner)
        assert tuple(flask_app.extensions['database_lifecycles']) == stacks
        assert webui.config is config
        assert [getattr(module, name) for module, name in bindings] == before
        with exclusive_database_lifecycle(seeds['det_db']) as seed_owner:
            require_lifecycle_owner(seed_owner)
        assert _exclusive.get() is owner
        with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
              exclusive_database_lifecycle(tmp_dbs['det_db'])):
            pytest.fail('Preparing seeds released the shared application lease')


def test_seed_preparation_ignores_pending_restore_request(tmp_path):
    external = tmp_path / 'external'
    external.mkdir()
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
        before = {path: path.read_bytes() for path in external.rglob('*') if path.is_file()}

        # Keep the synthetic request visible to restore helpers during seed prep.
        _prepare_database_seeds(tmp_path / 'seeds')

        assert read_restore_request()['status'] == 'queued'
        assert {path: path.read_bytes() for path in external.rglob('*') if path.is_file()} == before


def test_seed_migration_failure_rolls_back_without_publishing(tmp_path, monkeypatch):
    def fail_after_write(conn):
        assert conn.execute('DELETE FROM detections').rowcount == 3
        raise sqlite3.OperationalError('synthetic seed migration failure')

    migrations = db.MIGRATIONS
    monkeypatch.setattr(db, 'MIGRATIONS', (
        *migrations[:-1], replace(migrations[-1], upgrade=fail_after_write),
    ))
    previous = _exclusive.get()
    leases = []
    ensure_schema = db.ensure_schema

    def observe_rollback(path):
        leases.append(_exclusive.get())
        try:
            ensure_schema(path)
        except sqlite3.OperationalError:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
                assert conn.execute('SELECT COUNT(*) FROM detections').fetchone() == (3,)
                assert conn.execute(
                    "SELECT name FROM sqlite_schema WHERE name = 'schema_migrations'"
                ).fetchone() is None
            raise

    monkeypatch.setattr(db, 'ensure_schema', observe_rollback)
    with pytest.raises(sqlite3.OperationalError, match='synthetic seed migration failure'):
        _prepare_database_seeds(tmp_path / 'seeds')

    lease, = leases
    assert not lease.active
    assert lease.descriptor == -1
    assert _exclusive.get() is previous
    assert list(tmp_path.iterdir()) == []
