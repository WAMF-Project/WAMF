"""Offline tests through Requests Session and HTTPAdapter with synthetic I/O."""

import io
from unittest.mock import patch

import pytest
import requests
import urllib3
from requests.adapters import HTTPAdapter

from app.frigate_transport import FrigateTransportError, request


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


@pytest.fixture
def offline(monkeypatch):
    pool = urllib3.HTTPConnectionPool('fixture.invalid')
    body = Body(b'')
    sent = []
    real_session = requests.Session

    class Adapter(HTTPAdapter):
        def get_connection_with_tls_context(self, *args, **kwargs):
            return pool

        def cert_verify(self, *args, **kwargs):
            pass  # Synthetic connection; TLS is never invoked.

        def send(self, prepared, **kwargs):
            sent.append(prepared)
            return super().send(prepared, **kwargs)

    def session_factory():
        session = real_session()
        session.trust_env = False
        session.mount('http://', Adapter())
        session.mount('https://', Adapter())
        return session

    monkeypatch.setattr('app.frigate_transport.requests.Session', session_factory)

    def run(status=200, content=b'', headers=None, fail=False):
        nonlocal body
        body = Body(content, fail=fail)
        response = urllib3.HTTPResponse(body=body, status=status, headers=headers or {},
                                        preload_content=False)
        return patch.object(pool, '_make_request', return_value=response), body, sent

    yield run
    pool.close()


@pytest.mark.parametrize('method', ['GET', 'POST'])
@pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
@pytest.mark.parametrize('location', ['/relative', 'https://other.invalid/',
                                      'http://127.0.0.1/', 'http://10.0.0.1/', None])
def test_redirect_is_rejected_before_body_read(offline, method, status, location):
    headers = {} if location is None else {'Location': location}
    mocked, body, sent = offline(status, b'x' * (1024 * 1024), headers)
    with (mocked, pytest.raises(FrigateTransportError) as caught,
          request(method, 'https://user:password@fixture.invalid/prefix', max_bytes=8, timeout=2)):
        pytest.fail('redirect must not be returned')
    assert caught.value.status_code == status
    assert 'password' not in str(caught.value)
    assert body.reads == 0 and body.was_closed
    assert len(sent) == 1
    assert sent[0].headers['Accept-Encoding'] == 'identity'


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '4'},
                                     {'Transfer-Encoding': 'chunked'}])
def test_success_at_limit(offline, headers):
    mocked, body, sent = offline(content=b'abcd', headers=headers)
    with mocked, request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response:
        assert response.read() == b'abcd'
    assert body.was_closed and len(sent) == 1


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '5'},
                                     {'Content-Length': '3'}, {'Transfer-Encoding': 'chunked'}])
def test_oversized_never_forwards_overflow_chunk(offline, headers):
    mocked, body, _ = offline(content=b'abcde', headers=headers)
    chunks = []
    with (mocked, pytest.raises(FrigateTransportError),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        chunks.extend(response.iter_chunks(chunk_size=2))
    assert b''.join(chunks) in (b'', b'abcd')
    assert body.was_closed


def test_short_response_is_rejected(offline):
    mocked, body, _ = offline(content=b'ab', headers={'Content-Length': '3'})
    with (mocked, pytest.raises(FrigateTransportError),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        response.read()
    assert body.was_closed


def test_encoding_rejected_without_read(offline):
    mocked, body, _ = offline(content=b'compressed', headers={'Content-Encoding': 'gzip'})
    with (mocked, pytest.raises(FrigateTransportError, match='content_encoding'),
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2)):
        pass
    assert body.reads == 0 and body.was_closed


def test_read_error_is_safe_and_closes(offline):
    mocked, body, _ = offline(content=b'abc', fail=True)
    with (mocked, pytest.raises(FrigateTransportError) as caught,
          request('GET', 'http://fixture.invalid/', max_bytes=4, timeout=2) as response):
        response.read()
    assert 'PRIVATE' not in str(caught.value)
    assert body.was_closed


def test_post_status_only_does_not_read_body(offline):
    mocked, body, _ = offline(content=b'ignored response')
    with mocked, request('POST', 'http://fixture.invalid/', max_bytes=100, timeout=2) as response:
        assert response.status_code == 200
    assert body.reads == 0 and body.was_closed
