"""Test-only writable roots, independent of read-only bundled source assets."""

from contextlib import contextmanager
from pathlib import Path

import pytest

import wamf_paths
from tests.flask_startup import owned_flask_startup, preserve_flask_runtime


@contextmanager
def writable_storage(root):
    """Redirect both path helpers and descriptor-relative backup storage.

    Patch the shared module, rather than imported helper aliases: backup storage
    also reads REPO_ROOT directly. Explicit bundled roots still use the real
    containment validator; the default bundled root remains the source tree.
    """
    with pytest.MonkeyPatch.context() as patches:
        yield bind_writable_storage(root, patches)


def bind_writable_storage(root, patches):
    """Use the caller's undo stack so later test overrides unwind first."""
    root = Path(root).resolve()
    source_root = Path(wamf_paths.__file__).resolve().parent
    bundled_path = wamf_paths.get_bundled_model_path

    def source_asset(value, repo_root=None):
        return bundled_path(value, repo_root=source_root if repo_root is None else repo_root)

    patches.setattr(wamf_paths, 'REPO_ROOT', root)
    patches.setattr(wamf_paths, 'DEFAULT_DATABASE_PATH', root / 'database/speciesid.db')
    patches.setattr(wamf_paths, 'DEFAULT_SNAPSHOTS_PATH', root / 'snapshots')
    patches.setattr(wamf_paths, 'DEFAULT_CLIPS_PATH', root / 'clips')
    patches.setattr(wamf_paths, 'get_bundled_model_path', source_asset)
    return root


def _bind_names_database(names, patches):
    import webui
    from app import db, queries

    for module, attribute in (
        (webui, 'NAMEDBPATH'), (queries, 'NAMEDBPATH'), (db, 'NAMES_DB_PATH'),
    ):
        patches.setattr(module, attribute, names)


def bind_runtime_database(config, target, names, patches):
    """Bind a configured target. The caller owns any database lifetime lease."""
    import webui

    preserve_flask_runtime(patches)
    _bind_names_database(names, patches)
    webui.configure_runtime(config, target)
    webui.app.secret_key = 'test-secret'


@contextmanager
def workspace_database(paths, patches):
    """Bind and lease the ordinary workspace until its consumers finish."""
    import webui
    from app import db, health, queries, system_events
    from app.config_loader import load_runtime_config
    from app.database_lifecycle import database_consumer

    config_path = Path(paths['config'])
    root = config_path.parent.resolve(strict=True)
    target = Path(paths['det_db'])
    names = Path(paths['name_db'])
    assert config_path == config_path.resolve(strict=True)
    assert wamf_paths.REPO_ROOT == root
    for path in (target, names):
        assert path == path.resolve(strict=True) and path.is_relative_to(root)
    patches.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
    config = load_runtime_config()
    assert wamf_paths.get_database_path(config) == wamf_paths.get_database_path() == target
    assert wamf_paths.DEFAULT_DATABASE_PATH == target
    with database_consumer(target) as lease:
        assert lease.path == target and lease.mode == 'shared'
        bind_runtime_database(config, target, str(names), patches)
        assert webui.config is config
        assert webui.DBPATH == queries.DBPATH == health.DB_PATH == system_events.DB_PATH == target
        assert webui.NAMEDBPATH == queries.NAMEDBPATH == db.NAMES_DB_PATH == str(names)
        yield lease


@contextmanager
def shared_flask_application(paths):
    """Exercise real standalone Flask startup with explicit test paths."""
    import webui

    with pytest.MonkeyPatch.context() as patches:
        patches.setenv('WHOSATMYFEEDER_CONFIG', paths['config'])
        config = webui.load_runtime_config()
        target = Path(paths['det_db']).resolve()
        assert wamf_paths.get_database_path(config).resolve() == target, 'Standalone database target mismatch'
        _bind_names_database(paths['name_db'], patches)
        patches.setitem(webui.app.config, 'TESTING', True)
        with owned_flask_startup(config) as app:
            assert webui.DBPATH == target
            # The startup owner already snapshots the signing key.
            app.secret_key = 'test-secret'
            yield app
