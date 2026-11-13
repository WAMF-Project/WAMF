"""
Shared fixtures for whosatmyfeeder tests.

Both app.queries and webui.py keep DB paths as module-level globals
(DBPATH / NAMEDBPATH). We patch those so tests never touch the real on-disk
databases.
"""
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from shutil import copyfile, rmtree
from tempfile import TemporaryDirectory, mkdtemp

import pytest
import yaml

from tests.storage_sandbox import (
    bind_writable_storage,
    workspace_database,
    writable_storage,
)


@pytest.fixture(scope="session", autouse=True)
def shared_storage_sandbox(tmp_path_factory):
    """Keep writable defaults isolated before any shared application starts."""
    with writable_storage(tmp_path_factory.mktemp('shared-storage')) as root:
        yield root


@pytest.fixture(autouse=True)
def isolate_default_database_lifecycle(monkeypatch, tmp_path):
    """Lifecycle tests/ mocked supervisors must never lock the deployment DB."""
    import wamf_paths
    monkeypatch.setattr(wamf_paths, 'DEFAULT_DATABASE_PATH', tmp_path / 'default.db')


def _create_synthetic_default_config(root: Path) -> Path:
    """Create a credential-free default config for tests without a workspace."""
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / 'config.yml'
    _create_config(config_path, frigate_url='http://127.0.0.1:9')
    config = yaml.safe_load(config_path.read_text(encoding='utf-8'))
    config['mqtt']['host'] = '127.0.0.1'
    config['mqtt']['port'] = 9
    config['admin'] = {'auth_enabled': False}
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding='utf-8')

    secrets_path = root / 'secrets.yml'
    secrets_path.write_text(yaml.safe_dump({
        'secrets_version': 1,
        'admin': {'session_secret': 'synthetic-test-session-secret'},
    }, sort_keys=False), encoding='utf-8')
    secrets_path.chmod(0o600)
    return config_path


@pytest.fixture(autouse=True)
def synthetic_default_configuration(monkeypatch, tmp_path_factory):
    """Keep unbound tests and inherited child processes off deployment config."""
    with TemporaryDirectory(dir=tmp_path_factory.getbasetemp(), prefix='synthetic-config-') as root:
        config_path = _create_synthetic_default_config(Path(root))
        monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
        monkeypatch.delenv('WAMF_SECRET_KEY', raising=False)
        yield config_path


@pytest.fixture
def standalone_startup_storage(tmp_path, isolate_default_database_lifecycle):
    """Give real startup a private backup and restore namespace."""
    with writable_storage(tmp_path) as root:
        yield root


@pytest.fixture(autouse=True)
def preserve_database_runtime(monkeypatch):
    """Supervisor tests must not leave production bindings in other fixtures."""
    for name, attributes in (
        ('speciesid', ('config', 'DBPATH', 'frigate_client')),
        ('webui', ('config', 'DBPATH')),
        ('app.queries', ('DBPATH',)),
        ('app.health', ('DB_PATH',)),
        ('app.system_events', ('DB_PATH',)),
    ):
        module = sys.modules.get(name)
        if module is not None:
            for attribute in attributes:
                monkeypatch.setattr(module, attribute, getattr(module, attribute))
    if 'webui' in sys.modules:
        app = sys.modules['webui'].app
        # Runtime reload can change the signing key and the client cookie policy.
        for key in ('SECRET_KEY', 'SESSION_COOKIE_HTTPONLY', 'SESSION_COOKIE_SAMESITE',
                    'SESSION_COOKIE_SECURE'):
            monkeypatch.setitem(app.config, key, app.config[key])


@pytest.fixture(autouse=True)
def isolated_frigate_health(monkeypatch):
    """Health rendering must never contact a real Frigate installation."""
    from app.frigate_health import FrigateHealthCache
    monkeypatch.setattr('app.health.frigate_health_cache', FrigateHealthCache(lambda url: {
        'inventory': None, 'stats': None, 'config_code': 'connection_error',
        'stats_code': 'connection_error', 'online': False,
    }))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _create_det_db(path: str | Path) -> None:
    """Create a minimal detections database."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""
            CREATE TABLE detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                detection_time TEXT NOT NULL,
                detection_index INTEGER,
                score REAL,
                display_name TEXT,
                category_name TEXT,
                frigate_event TEXT,
                camera_name TEXT,
                wamf_snapshot_path TEXT,
                wamf_clip_path TEXT
            )
        """)
        conn.execute("""
            INSERT INTO detections
                (detection_time, detection_index, score, display_name, category_name, frigate_event, camera_name, wamf_snapshot_path, wamf_clip_path)
            VALUES
                ('2024-06-01 08:30:00.000000', 1, 0.92, 'Turdus migratorius', 'bird', 'evt-001', 'birdcam', NULL, NULL),
                ('2024-06-01 09:15:00.000000', 2, 0.85, 'Cyanocitta cristata',  'bird', 'evt-002', 'birdcam', NULL, NULL),
                ('2024-06-01 09:45:00.000000', 3, 0.78, 'Turdus migratorius', 'bird', 'evt-003', 'birdcam', NULL, NULL)
        """)
        conn.execute("""
            CREATE TABLE system_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                severity TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE species_info (
                scientific_name TEXT PRIMARY KEY,
                common_name TEXT,
                description TEXT,
                wikipedia_url TEXT,
                ebird_url TEXT,
                inaturalist_url TEXT,
                gbif_url TEXT,
                last_updated TEXT,
                thumbnail_url TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE retention_status (
                last_run TEXT,
                rows_scanned INTEGER,
                orphan_count INTEGER,
                missing_count INTEGER
            )
        """)
        conn.execute("""
            INSERT INTO species_info
                (scientific_name, common_name, description, wikipedia_url, last_updated, thumbnail_url)
            VALUES
                ('Turdus migratorius', 'American Robin', 'A familiar thrush.', 'https://example.com/robin', '2024-06-01 00:00:00', 'https://example.com/robin.jpg'),
                ('Cyanocitta cristata', 'Blue Jay', 'A blue corvid.', 'https://example.com/blue-jay', '2024-06-01 00:00:00', 'https://example.com/blue-jay.jpg')
        """)
        conn.commit()


def _create_name_db(path: str | Path) -> None:
    """Create a minimal birdnames database."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""
            CREATE TABLE birdnames (
                scientific_name TEXT PRIMARY KEY,
                common_name TEXT NOT NULL
            )
        """)
        conn.execute("""
            INSERT INTO birdnames VALUES
                ('Turdus migratorius', 'American Robin'),
                ('Cyanocitta cristata', 'Blue Jay')
        """)
        conn.commit()


def _prepare_database_seeds(destination: Path) -> dict[str, Path]:
    """Build and validate both seeds before exposing their copy sources."""
    from app import db
    from app.database_lifecycle import exclusive_database_lifecycle, maintenance_access
    from app.db_inspection import DatabaseCompatibility, inspect_database

    with TemporaryDirectory(dir=destination.parent, prefix='seed-build-') as temporary:
        staging = Path(temporary)
        paths = {'det_db': staging / 'speciesid.db', 'name_db': staging / 'birdnames.db'}
        _create_det_db(paths['det_db'])
        _create_name_db(paths['name_db'])

        with exclusive_database_lifecycle(paths['det_db']) as lease, maintenance_access(lease):
            db.ensure_schema(paths['det_db'])
        if lease.active or lease.descriptor != -1:
            raise RuntimeError('Seed migration did not release its database lifecycle')

        # These fresh databases use rollback journals. Refuse to publish a
        # file that depends on SQLite sidecars, even if a reader could open it.
        for path, query in (
            (paths['det_db'], 'SELECT 1 FROM detections LIMIT 1'),
            (paths['name_db'], 'SELECT 1 FROM birdnames LIMIT 1'),
        ):
            if any(Path(f'{path}{suffix}').exists() for suffix in ('-journal', '-wal', '-shm')):
                raise RuntimeError(f'SQLite sidecars remain for {path.name}')
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
                if conn.execute('PRAGMA journal_mode').fetchone()[0] != 'delete':
                    raise RuntimeError(f'Unexpected journal mode for {path.name}')
                if not conn.execute(query).fetchone():
                    raise RuntimeError(f'No committed seed records in {path.name}')
        inspection = inspect_database(paths['det_db'])
        if inspection.compatibility != DatabaseCompatibility.CURRENT:
            raise RuntimeError(f'Detections seed schema is not current: {inspection.error_category}')

        # Publish only the two closed files, together. The lifecycle lock
        # belongs to the staging database and is discarded with staging.
        ready = staging / 'ready'
        ready.mkdir()
        for path in paths.values():
            path.rename(ready / path.name)
        ready.rename(destination)

    return {key: destination / path.name for key, path in paths.items()}


@pytest.fixture(scope="session")
def database_seeds(shared_storage_sandbox):
    """Provide closed database copy sources independently of shared startup."""
    return _prepare_database_seeds(shared_storage_sandbox / 'database-seeds')


def _create_config(path: str, frigate_url: str = "http://localhost:5000") -> None:
    """Write a minimal config.yml."""
    cfg = {
        "storage": {
            "database_path": str(Path(path).parent / "database/speciesid.db"),
            "models_path": str(Path(path).parent / "models"),
        },
        "media": {
            "snapshots_path": str(Path(path).parent / "snapshots"),
            "clips_path": str(Path(path).parent / "clips"),
        },
        "config_version": 2,
        "frigate": {
            "frigate_url": frigate_url,
            "camera": ["birdcam"],
            "object": "bird",
        },
        "mqtt": {
            "host": "localhost",
            "topic_prefix": "frigate",
            "authentication": {"enabled": False},
        },
        "classification": {
            "model": "model.tflite",
            "threshold": 0.55,
        },
        "webui": {
            "port": 7766,
            "host": "0.0.0.0",
        },
    }
    with open(path, "w") as f:
        yaml.dump(cfg, f)


@pytest.fixture(scope="session")
def database_workspaces(shared_storage_sandbox):
    """Keep completed workspaces available until function patches have unwound."""
    with TemporaryDirectory(dir=shared_storage_sandbox, prefix='workspaces-') as directory:
        yield Path(directory)


def _create_database_workspace(parent, seeds):
    from app.config_loader import load_runtime_config
    from wamf_paths import ensure_storage_paths

    base = Path(mkdtemp(dir=parent, prefix='db-'))
    try:
        (base / 'database').mkdir()
        det_db = str(base / 'database/speciesid.db')
        name_db = str(base / 'birdnames.db')
        config_path = str(base / 'config.yml')
        copyfile(seeds['det_db'], det_db)
        copyfile(seeds['name_db'], name_db)
        _create_config(config_path)
        secrets_path = base / 'secrets.yml'
        secrets_path.touch(mode=0o600)
        secrets_path.write_text('secrets_version: 1\n', encoding='utf-8')
        ensure_storage_paths(load_runtime_config(config_path))
    except BaseException:
        rmtree(base)
        raise
    return {'det_db': det_db, 'name_db': name_db, 'config': config_path}


@pytest.fixture
def tmp_dbs(database_seeds, database_workspaces, isolate_default_database_lifecycle, monkeypatch):
    """Create and redirect writable storage to this test's private workspace."""
    paths = _create_database_workspace(database_workspaces, database_seeds)
    bind_writable_storage(Path(paths['config']).parent, monkeypatch)
    return paths


@pytest.fixture
def bound_database(tmp_dbs, preserve_database_runtime, monkeypatch):
    with workspace_database(tmp_dbs, monkeypatch) as lease:
        yield lease


@pytest.fixture
def patched_queries(bound_database):
    from app import queries

    return queries


@pytest.fixture(scope="session")
def flask_app(shared_storage_sandbox):
    """Expose the registered singleton without starting a database lifecycle."""
    import webui

    with pytest.MonkeyPatch.context() as patches:
        patches.setitem(webui.app.config, 'TESTING', True)
        yield webui.app


@pytest.fixture
def flask_client(flask_app, bound_database):
    """Give each test a fresh cookie jar with normal request teardown."""
    return flask_app.test_client()
