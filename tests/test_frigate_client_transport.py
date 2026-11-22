"""Production FrigateClient requests through the real Requests session machinery."""

import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
import urllib3
from requests.adapters import HTTPAdapter

from app.frigate_client import FrigateClient, FrigateError, FrigateReviewError


class Body(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.reads = 0
        self.was_closed = False

    def read(self, *args):
        self.reads += 1
        return super().read(*args)

    def close(self):
        self.was_closed = True
        super().close()


@pytest.fixture
def wire(monkeypatch):
    pool = urllib3.HTTPConnectionPool('fixture.invalid')
    sent = []
    original = requests.Session
    sessions = []

    class Session(original):
        was_closed = False

        def close(self):
            self.was_closed = True
            super().close()

    class Adapter(HTTPAdapter):
        def get_connection_with_tls_context(self, *args, **kwargs):
            return pool

        def cert_verify(self, *args, **kwargs):
            pass

        def send(self, prepared, **kwargs):
            sent.append(prepared)
            return super().send(prepared, **kwargs)

    def factory():
        session = Session()
        sessions.append(session)
        session.trust_env = False
        session.mount('https://', Adapter())
        return session

    monkeypatch.setattr('app.frigate_transport.requests.Session', factory)

    def setup(status=200, content=b'', headers=None):
        body = Body(content)
        response = urllib3.HTTPResponse(body=body, status=status,
                                        headers=headers or {}, preload_content=False)
        return patch.object(pool, '_make_request', return_value=response), body, sent

    setup.sessions = sessions
    yield setup
    pool.close()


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
            assert not body.was_closed and not wire.sessions[-1].was_closed
        assert body.was_closed and wire.sessions[-1].was_closed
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
    assert body.was_closed and wire.sessions[-1].was_closed


@pytest.mark.parametrize('status', [302, 404])
def test_media_http_status_entry_rejection_closes(wire, status):
    mocked, body, sent = wire(status=status, content=b'PRIVATE',
                              headers={'Location': 'http://127.0.0.1/'})
    with (mocked, pytest.raises(FrigateError) as caught,
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4')):
        pytest.fail('HTTP failure must reject context entry')
    assert caught.value.status_code == status
    assert body.reads == 0 and body.was_closed
    assert len(sent) == 1 and wire.sessions[-1].was_closed


def test_media_oversize_content_length_at_entry(wire):
    mocked, body, _ = wire(headers={'Content-Length': str(64 * 1024 * 1024 + 1)})
    with (mocked, pytest.raises(FrigateError) as caught,
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4')):
        pytest.fail('oversized length must reject context entry')
    assert caught.value.status_code == 413
    assert body.reads == 0 and body.was_closed and wire.sessions[-1].was_closed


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
    assert body.was_closed and wire.sessions[-1].was_closed


def test_media_connection_failure_at_entry_closes_session(wire):
    mocked, body, sent = wire()
    with (mocked as send, pytest.raises(FrigateError) as caught):
        send.side_effect = requests.ConnectionError('PRIVATE connection error')
        with FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4'):
            pytest.fail('connection failure must reject context entry')
    assert caught.value.status_code is None and 'PRIVATE' not in str(caught.value)
    assert len(sent) == 1 and wire.sessions[-1].was_closed
    body.close()  # The synthetic response was never returned to Requests.


def test_media_writer_failure_closes_response_and_session(wire):
    mocked, body, _ = wire(content=b'media')
    with (mocked, pytest.raises(OSError, match='synthetic disk failure'),
          FrigateClient('https://fixture.invalid').stream_event_media('e1', 'clip.mp4') as response):
        assert next(response.iter_content(5)) == b'media'
        raise OSError('synthetic disk failure')
    assert body.was_closed and wire.sessions[-1].was_closed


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
    assert body.was_closed and wire.sessions[-1].was_closed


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
    assert body.reads == 0 and body.was_closed and wire.sessions[-1].was_closed


@pytest.mark.parametrize('expires', [False, True])
def test_terminal_snapshot_timing_checked_during_consumption(wire, monkeypatch, expires):
    mocked, body, _ = wire(content=b'x' * 20000)
    now = [0]
    monkeypatch.setattr('app.frigate_client.time', SimpleNamespace(monotonic=lambda: now[0]))
    original_read = body.read

    def read(*args):
        data = original_read(*args)
        now[0] += 3 if expires else 1
        return data

    body.read = read
    client = FrigateClient('https://fixture.invalid')
    with mocked:
        if expires:
            with pytest.raises(FrigateError) as caught:
                client.get_event_snapshot('e1', max_bytes=4 * 1024 * 1024)
            assert caught.value.status_code == 413  # Preserve the historical elapsed-limit contract.
            assert body.reads == 2  # Abort after the second 8192-byte chunk, before reading the rest.
        else:
            assert client.get_event_snapshot('e1', max_bytes=4 * 1024 * 1024) == b'x' * 20000
    assert body.was_closed and wire.sessions[-1].was_closed


def test_terminal_snapshot_byte_limit_precedes_timing_check(wire, monkeypatch):
    mocked, body, _ = wire(content=b'overflow')
    monkeypatch.setattr('app.frigate_client.time', SimpleNamespace(monotonic=lambda: 0))
    with mocked, pytest.raises(FrigateError) as caught:
        FrigateClient('https://fixture.invalid').get_event_snapshot('e1', max_bytes=2)
    assert caught.value.status_code == 413
    assert body.was_closed and wire.sessions[-1].was_closed


def test_uncropped_snapshot_does_not_use_terminal_clock(wire, monkeypatch):
    mocked, body, _ = wire(content=b'snapshot')

    def unexpected_clock():
        pytest.fail('ordinary uncropped snapshots must keep their previous timing behaviour')

    monkeypatch.setattr('app.frigate_client.time', SimpleNamespace(monotonic=unexpected_clock))
    with mocked:
        assert FrigateClient('https://fixture.invalid').get_event_snapshot('e1') == b'snapshot'
    assert body.was_closed and wire.sessions[-1].was_closed
