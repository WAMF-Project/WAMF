"""Scoped offline Session.request mock for Frigate client compatibility tests."""

from contextlib import contextmanager
from unittest.mock import Mock, patch

from app.frigate_transport import _check_response


@contextmanager
def mock_request(*, return_value=None, side_effect=None):
    """Exercise the response hook while recording the actual Session call."""
    if isinstance(side_effect, list):
        outcomes = iter(side_effect)

        def next_outcome():
            return next(outcomes)
    elif side_effect is not None:
        def next_outcome():
            raise side_effect
    else:
        def next_outcome():
            return return_value

    def send(method, url, **kwargs):
        outcome = next_outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return _check_response(outcome)

    with patch('app.frigate_transport.requests.Session.request', side_effect=send) as call:
        yield call


def fake_response(*, status=200, body=b''):
    response = Mock()
    response.status_code = status
    response.headers = {}
    response.iter_content.return_value = [body]
    return response


def assert_transport_call(call, url, *, method='GET', params=None, timeout=None, data=None):
    call.assert_called_once()
    args, kwargs = call.call_args
    assert args == (method, url)
    assert kwargs['params'] == params
    assert kwargs['timeout'] == timeout
    assert kwargs['data'] == data
    assert kwargs['stream'] is True
    assert kwargs['allow_redirects'] is False
    assert kwargs['headers']['Accept-Encoding'] == 'identity'


def assert_legacy_call(call, url, **expected):
    """Keep previous request assertions while checking the new session contract."""
    method = 'POST' if 'data' in expected else 'GET'
    assert_transport_call(call, url, method=method, params=expected.get('params'),
                          timeout=expected.get('timeout'), data=expected.get('data'))
    for key in ('stream', 'allow_redirects'):
        if key in expected:
            assert call.call_args.kwargs[key] == expected[key]
    if 'headers' in expected:
        for key, value in expected['headers'].items():
            assert call.call_args.kwargs['headers'][key] == value
