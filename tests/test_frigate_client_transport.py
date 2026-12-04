"""Production FrigateClient through aiohttp lifetimes with synthetic response I/O."""

import json

import aiohttp
import pytest

from app.frigate_client import FrigateClient, FrigateError, FrigateReviewError
from tests.frigate_http_mock import make_wire


@pytest.fixture
def wire(monkeypatch):
    return make_wire(monkeypatch)


def test_metadata_and_prefix_with_url_authentication(wire):
    mocked, body, sent = wire(content=b'{"id":"e1"}')
    with mocked:
        assert FrigateClient('https://user:pass@fixture.invalid/prefix/').get_tracked_event('e1') == {'id': 'e1'}
    assert sent[0].url.endswith('/prefix/api/events/e1')
    assert sent[0].headers['Authorization'].startswith('Basic ')
    assert body.was_closed


def test_missing_event_preserves_404_semantics(wire):
    mocked, body, sent = wire(status=404)
    with mocked, pytest.raises(FrigateReviewError) as caught:
        FrigateClient('https://fixture.invalid').get_tracked_event('e1')
    assert caught.value.code == 'event_missing'
    assert len(sent) == 1 and body.reads == 0 and body.was_closed


def test_redirect_is_rejected_before_body_read(wire):
    mocked, body, sent = wire(status=302, content=b'x' * 1024 * 1024,
                              headers={'Location': 'http://127.0.0.1/'})
    with mocked, pytest.raises(FrigateError) as caught:
        FrigateClient('https://fixture.invalid').get_event_snapshot('e1')
    assert caught.value.status_code == 302
    assert len(sent) == 1 and body.reads == 0 and body.was_closed


@pytest.mark.parametrize('operation,body', [('event', b'x' * (1024 * 1024 + 1)),
                                           ('snapshot', b'x' * (4 * 1024 * 1024 + 1))])
def test_response_limits(wire, operation, body):
    mocked, response_body, _ = wire(content=body)
    client = FrigateClient('https://fixture.invalid')
    with mocked, pytest.raises((FrigateError, FrigateReviewError)):
        if operation == 'event':
            client.get_tracked_event('e1')
        else:
            client.get_event_snapshot('e1')
    assert response_body.was_closed


def test_sublabel_success_never_reads_response(wire):
    mocked, body, sent = wire(content=b'unexpected remote body')
    with mocked:
        FrigateClient('https://fixture.invalid').set_event_sub_label('e1', 'Robin')
    assert sent[0].method == 'POST'
    assert json.loads(sent[0].body) == {'subLabel': 'Robin'}
    assert body.reads == 0 and body.was_closed


def test_media_lifetime_streaming_and_early_exit(wire):
    mocked, body, sent = wire(content=b'x' * 200000)
    client = FrigateClient('https://fixture.invalid/prefix')
    with mocked:
        with client.stream_event_media('e1', 'clip.mp4') as response:
            assert body.reads == 0
            chunks = response.iter_content(chunk_size=8192)
            assert next(chunks) == b'x' * 8192
            assert body.tell() < 200000
            assert not body.was_closed and not wire.sessions[-1].closed
        assert body.was_closed and wire.sessions[-1].closed
        with pytest.raises(FrigateError, match='closed'):
            next(chunks)
    assert len(sent) == 1


@pytest.mark.parametrize('extra', [0, 1])
def test_media_snapshot_limit_before_yield(wire, extra):
    limit = 4 * 1024 * 1024
    mocked, body, _ = wire(content=b'x' * (limit + extra))
    size = 0
    with mocked:
        if extra:
            with (pytest.raises(FrigateError) as caught,
                  FrigateClient('https://fixture.invalid').stream_event_media('e1', 'snapshot.jpg') as response):
                for chunk in response.iter_content(8192):
                    size += len(chunk)
            assert caught.value.status_code == 413
        else:
            with FrigateClient('https://fixture.invalid').stream_event_media('e1', 'snapshot.jpg') as response:
                size = sum(len(chunk) for chunk in response.iter_content(8192))
    assert size == limit
    assert body.was_closed and wire.sessions[-1].closed


@pytest.mark.parametrize('status', [302, 404])
def test_media_http_status_entry_rejection_closes(wire, status):
    mocked, body, sent = wire(status=status, content=b'PRIVATE',
                              headers={'Location': 'http://127.0.0.1/'})
    with (mocked, pytest.raises(FrigateError) as caught,
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4')):
        pytest.fail('HTTP failure must reject context entry')
    assert caught.value.status_code == status
    assert body.reads == 0 and body.was_closed
    assert len(sent) == 1 and wire.sessions[-1].closed


def test_media_oversize_content_length_at_entry(wire):
    mocked, body, _ = wire(headers={'Content-Length': str(64 * 1024 * 1024 + 1)})
    with (mocked, pytest.raises(FrigateError) as caught,
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4')):
        pytest.fail('oversized length must reject context entry')
    assert caught.value.status_code == 413
    assert body.reads == 0 and body.was_closed and wire.sessions[-1].closed


def test_media_midstream_connection_failure_is_safe_and_closes(wire):
    mocked, body, _ = wire(content=b'first')
    original_read = body.read

    def read(*args):
        if body.reads:
            raise OSError('PRIVATE credential-bearing error')
        return original_read(*args)

    body.read = read
    with (mocked, pytest.raises(FrigateError) as caught,
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4') as response):
        chunks = response.iter_content(5)
        assert next(chunks) == b'first'
        next(chunks)
    assert caught.value.status_code is None
    assert 'PRIVATE' not in str(caught.value)
    assert body.was_closed and wire.sessions[-1].closed


def test_media_connection_failure_at_entry_closes_session(wire):
    mocked, body, sent = wire()
    with (mocked as send, pytest.raises(FrigateError) as caught):
        send.side_effect = aiohttp.ClientConnectionError('PRIVATE connection error')
        with FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4'):
            pytest.fail('connection failure must reject context entry')
    assert caught.value.status_code is None and 'PRIVATE' not in str(caught.value)
    send.assert_called_once()
    assert len(sent) == 0 and wire.sessions[-1].closed
    body.close()  # The synthetic response was never returned to aiohttp.


def test_media_writer_failure_closes_response_and_session(wire):
    mocked, body, _ = wire(content=b'media')
    with (mocked, pytest.raises(OSError, match='synthetic disk failure'),
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4') as response):
        assert next(response.iter_content(5)) == b'media'
        raise OSError('synthetic disk failure')
    assert body.was_closed and wire.sessions[-1].closed


@pytest.mark.parametrize('operation,limit', [('review', 1024 * 1024), ('version', 1024)])
@pytest.mark.parametrize('failure', ['length', 'invalid_length', 'body', 'encoding', 'read'])
def test_local_review_and_version_failures_have_no_http_status(wire, operation, limit, failure):
    headers = {}
    if failure == 'length':
        headers = {'Content-Length': str(limit + 1)}
    elif failure == 'invalid_length':
        headers = {'Content-Length': 'invalid'}
    elif failure == 'encoding':
        headers = {'Content-Encoding': 'gzip'}
    mocked, body, sent = wire(content=b'x' * (limit + 1) if failure == 'body' else b'partial',
                              headers=headers)
    if failure == 'read':
        def read(*args):
            raise OSError('PRIVATE connection error')
        body.read = read
    client = FrigateClient('https://fixture.invalid')
    with mocked, pytest.raises(FrigateError) as caught:
        client.get_review('r1') if operation == 'review' else client.get_version()
    assert caught.value.status_code is None
    assert 'PRIVATE' not in str(caught.value)
    if operation == 'review':
        assert isinstance(caught.value, FrigateReviewError)
        assert caught.value.code == ('connection_error' if failure == 'read' else 'unexpected_response')
    assert len(sent) == 1  # Local errors must never trigger the older-review fallback.
    assert body.was_closed and wire.sessions[-1].closed


@pytest.mark.parametrize('operation', ['review', 'version'])
@pytest.mark.parametrize('status', [401, 403, 500])
def test_http_review_and_version_failures_keep_status(wire, operation, status):
    mocked, body, _ = wire(status=status, content=b'PRIVATE')
    client = FrigateClient('https://fixture.invalid')
    with mocked, pytest.raises(FrigateError) as caught:
        client.get_review('r1') if operation == 'review' else client.get_version()
    assert caught.value.status_code == status
    if operation == 'review':
        assert caught.value.code == 'http_error'
    assert body.reads == 0 and body.was_closed and wire.sessions[-1].closed


def test_terminal_snapshot_byte_limit_maps_to_413(wire):
    mocked, body, _ = wire(content=b'overflow')
    with mocked, pytest.raises(FrigateError) as caught:
        FrigateClient('https://fixture.invalid').get_event_snapshot('e1', max_bytes=2)
    assert caught.value.status_code == 413
    assert body.was_closed and wire.sessions[-1].closed


@pytest.mark.parametrize('code', ['timeout', 'cancelled'])
@pytest.mark.parametrize('operation', ['review', 'snapshot', 'stream', 'post'])
def test_interruption_classification_and_no_fallback_or_post_retry(code, operation):
    from app.frigate_transport import FrigateTransportError
    from tests.frigate_http_mock import mock_request

    with (mock_request(side_effect=FrigateTransportError(code)) as call,
          pytest.raises(FrigateError) as caught):
        client = FrigateClient('http://PRIVATE:PRIVATE@fixture.invalid')
        if operation == 'review':
            client.get_review('r1')
        elif operation == 'snapshot':
            client.get_event_snapshot('e1', max_bytes=4 * 1024 * 1024)
        elif operation == 'post':
            client.set_event_sub_label('e1', 'Robin')
        else:
            with client.stream_event_media('e1', 'clip.mp4'):
                pytest.fail('interrupted context cannot be entered')
    assert caught.value.code == code
    assert caught.value.status_code is None
    assert 'PRIVATE' not in str(caught.value)
    call.assert_called_once()
