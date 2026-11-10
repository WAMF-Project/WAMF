"""Exercise cookie and request-context boundaries on the shared test app."""

from contextlib import nullcontext

import pytest
from flask import has_app_context, has_request_context, request

import webui
from app.database_lifecycle import DatabaseLifecycleError, exclusive_database_lifecycle
from tests.test_routes import _set_admin_api_auth, _stub_admin_api_dependencies


@pytest.mark.parametrize('visit', [1, 2], ids=['first-client', 'second-client'])
def test_each_client_starts_without_authentication_or_csrf(flask_client, monkeypatch, visit):
    # Each case checks an empty client and then leaves it authenticated.
    # Either order detects reuse of the previous case's client.
    assert not has_request_context()
    assert not has_app_context()
    cookie_name = flask_client.application.config['SESSION_COOKIE_NAME']
    assert flask_client.get_cookie(cookie_name) is None, visit
    with flask_client.session_transaction() as session:
        assert 'admin_authenticated' not in session
        assert 'csrf_token' not in session

    assert webui.app.config['SESSION_COOKIE_SAMESITE'] == 'Lax'
    _set_admin_api_auth(webui, monkeypatch)
    _stub_admin_api_dependencies(webui, monkeypatch)
    assert flask_client.get('/admin/api/health').status_code == 401
    assert flask_client.post('/login', data={'password': 'secret'}).status_code == 302
    assert flask_client.get('/admin/api/health').status_code == 200
    with flask_client.session_transaction() as session:
        assert session['admin_authenticated'] is True
        csrf = session['csrf_token']
    missing_event = '/detections/evt-client-isolation-missing'
    assert flask_client.delete(missing_event).status_code == 400
    assert flask_client.delete(missing_event, headers={'X-CSRF-Token': csrf}).status_code == 404
    assert flask_client.get_cookie(cookie_name) is not None
    assert not has_request_context()
    assert not has_app_context()

    # Simulate a change to the shared app's cookie policy between tests.
    webui.app.config['SESSION_COOKIE_SAMESITE'] = 'Strict'


@pytest.mark.parametrize('fail', [False, True], ids=['normal-exit', 'exceptional-exit'])
def test_explicit_client_context_closes_without_releasing_workspace_lease(
    flask_client, bound_database, fail,
):
    assert not has_request_context()
    assert not has_app_context()
    boundary = pytest.raises(RuntimeError, match='synthetic request failure') if fail else nullcontext()

    with boundary, flask_client:
        assert flask_client.get('/api/detections/recent').status_code == 200
        assert request.path == '/api/detections/recent'
        assert has_app_context()
        if fail:
            raise RuntimeError('synthetic request failure')

    assert not has_request_context()
    assert not has_app_context()
    assert bound_database.active
    with (pytest.raises(DatabaseLifecycleError, match='lifecycle is in use'),
          exclusive_database_lifecycle(bound_database.path)):
        pytest.fail('Client context released the workspace lease')
