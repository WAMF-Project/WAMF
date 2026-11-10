"""Own the database lease and runtime of one standalone Flask startup."""

from contextlib import contextmanager

import pytest


def preserve_flask_runtime(patches):
    """Snapshot the aliases and Flask settings changed by configure_runtime."""
    import webui
    from app import health, queries, system_events

    for module, attribute in (
        (webui, 'config'), (webui, 'DBPATH'), (queries, 'DBPATH'),
        (health, 'DB_PATH'), (system_events, 'DB_PATH'),
    ):
        patches.setattr(module, attribute, getattr(module, attribute))
    for key in ('SECRET_KEY', 'SESSION_COOKIE_HTTPONLY', 'SESSION_COOKIE_SAMESITE',
                'SESSION_COOKIE_SECURE'):
        patches.setitem(webui.app.config, key, webui.app.config.get(key))


@contextmanager
def owned_flask_startup(runtime_config=None):
    import webui

    with pytest.MonkeyPatch.context() as patches:
        preserve_flask_runtime(patches)
        had_lifecycles = 'database_lifecycles' in webui.app.extensions
        app = webui.initialize_app(runtime_config)
        lifecycles = app.extensions['database_lifecycles']
        lifecycle = lifecycles[-1]
        try:
            # Close in the acquiring context before restoring the outer runtime.
            # Passing the body exception through ExitStack keeps both failures visible.
            with lifecycle:
                yield app
        finally:
            lifecycles.remove(lifecycle)
            if not had_lifecycles and not lifecycles:
                del app.extensions['database_lifecycles']
