"""Offline bounded-response tests through real aiohttp session lifetimes."""

import pytest

from app.frigate_transport import FrigateTransportError, read_request, request
from tests.frigate_http_mock import make_wire


@pytest.fixture
def offline(monkeypatch):
    return make_wire(monkeypatch)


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


@pytest.mark.parametrize('status', [201, 202, 204, 299])
def test_frigate_status_only_keeps_exact_200_default(offline, status):
    mocked, body, _ = offline(status=status, content=b'ignored')
    with mocked, pytest.raises(FrigateTransportError) as caught:
        read_request('POST', 'http://fixture.invalid/', max_bytes=None, timeout=1)
    assert caught.value.status_code == status
    assert body.reads == 0 and body.was_closed


@pytest.mark.parametrize('max_bytes', [None, 4])
def test_frigate_encoding_default_unchanged(offline, max_bytes):
    mocked, body, _ = offline(content=b'gzip', headers={'Content-Encoding': 'gzip'})
    with mocked, pytest.raises(FrigateTransportError, match='content_encoding'):
        read_request('POST', 'http://fixture.invalid/', max_bytes=max_bytes, timeout=1)
    assert body.reads == 0 and body.was_closed


def test_encoding_opt_in_cannot_enable_encoded_body_reads():
    with pytest.raises(ValueError, match='only allowed for status-only'):
        read_request('POST', 'http://unused.invalid/', max_bytes=4, timeout=1,
                     allow_encoded_status=True)


def test_running_caller_loop_rejected_without_unawaited_coroutines():
    import asyncio

    from app.frigate_transport import read_request

    async def caller():
        with pytest.raises(RuntimeError, match='running event loop'):
            read_request('GET', 'http://unused.invalid', max_bytes=1, timeout=1)
        with (pytest.raises(RuntimeError, match='running event loop'),
              request('GET', 'http://unused.invalid', max_bytes=1, timeout=1)):
            pytest.fail('cannot enter a nested loop')

    asyncio.run(caller())
