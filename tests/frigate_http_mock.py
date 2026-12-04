"""Scoped aiohttp I/O doubles for synchronous Frigate compatibility tests."""

import io
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import requests
from multidict import CIMultiDict


class LegacyResponse:
    """Keep existing client fixtures while exercising the aiohttp transport."""

    def __init__(self, reply):
        self.status, self.headers = reply.status_code, CIMultiDict(reply.headers)
        self.reply = reply
        self.content = self
        self.chunks = None

    async def read(self, size):
        if self.chunks is None:
            self.chunks = iter(self.reply.iter_content(chunk_size=size))
        return next(self.chunks, b'')

    def close(self):
        self.reply.close()


@contextmanager
def mock_request(*, return_value=None, side_effect=None):
    outcomes = iter(side_effect) if isinstance(side_effect, list) else None

    async def send(method, url, **kwargs):
        outcome = next(outcomes) if outcomes is not None else side_effect or return_value
        if isinstance(outcome, BaseException):
            raise outcome
        return LegacyResponse(outcome)

    resolver = Mock(spec=aiohttp.AsyncResolver)
    resolver.close = AsyncMock()
    resolver.resolve = AsyncMock(side_effect=AssertionError('synthetic I/O must not resolve DNS'))
    with (patch('app.frigate_transport.get_netrc_auth', return_value=None),
          patch('app.frigate_transport.get_environ_proxies', return_value={}),
          patch.dict(os.environ, {'REQUESTS_CA_BUNDLE': requests.certs.where()}),
          patch('app.frigate_transport.aiohttp.AsyncResolver', return_value=resolver),
          patch('app.frigate_transport.aiohttp.ClientSession.request', side_effect=send) as call):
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
    actual = kwargs['timeout']
    connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
    assert (actual.connect, actual.sock_read) == (connect, read)
    assert kwargs['data'] == data
    assert kwargs['allow_redirects'] is False
    assert kwargs['headers']['Accept-Encoding'] == 'identity'


def assert_legacy_call(call, url, **expected):
    """Retain client operation assertions across the HTTP library replacement."""
    method = 'POST' if 'data' in expected else 'GET'
    assert_transport_call(call, url, method=method, params=expected.get('params'),
                          timeout=expected.get('timeout'), data=expected.get('data'))
    if 'allow_redirects' in expected:
        assert call.call_args.kwargs['allow_redirects'] == expected['allow_redirects']
    if 'headers' in expected:
        for key, value in expected['headers'].items():
            assert call.call_args.kwargs['headers'][key] == value


class Body(io.BytesIO):
    def __init__(self, data, *, fail=False):
        super().__init__(data)
        self.reads = 0
        self.was_closed = False
        self.fail = fail

    def read(self, *args):
        self.reads += 1
        if self.fail:
            raise OSError('PRIVATE remote error')
        return super().read(*args)

    def close(self):
        self.was_closed = True
        super().close()


def make_wire(monkeypatch):
    """Synthetic bytes and DNS; real session and connector lifetimes."""
    sent, sessions = [], []
    real_session = aiohttp.ClientSession

    def factory(*args, **kwargs):
        session = real_session(*args, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr('app.frigate_transport.aiohttp.ClientSession', factory)
    monkeypatch.setattr('app.frigate_transport.get_netrc_auth', lambda url: None)
    monkeypatch.setattr('app.frigate_transport.get_environ_proxies', lambda url: {})
    monkeypatch.setenv('REQUESTS_CA_BUNDLE', requests.certs.where())
    resolver = Mock(spec=aiohttp.AsyncResolver)
    resolver.close = AsyncMock()
    resolver.resolve = AsyncMock(side_effect=AssertionError('synthetic I/O must not resolve DNS'))
    monkeypatch.setattr('app.frigate_transport.aiohttp.AsyncResolver', lambda: resolver)

    def setup(status=200, content=b'', headers=None, fail=False):
        body = Body(content, fail=fail)

        class Response:
            def __init__(self):
                self.status, self.headers, self.content = status, CIMultiDict(headers or {}), self

            async def read(self, size):
                return body.read(size)

            def close(self):
                body.close()

        async def send(method, url, **kwargs):
            sent.append(SimpleNamespace(method=method, url=url, headers=kwargs['headers'], body=kwargs['data']))
            return Response()

        return patch.object(real_session, 'request', side_effect=send), body, sent

    setup.sessions = sessions
    return setup
