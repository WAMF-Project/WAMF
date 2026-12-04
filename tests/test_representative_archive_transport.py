"""Representative archive contracts through the real client and offline aiohttp I/O."""

import threading
from pathlib import Path

import pytest

from app import archive_media
from app.frigate_client import FrigateClient, FrigateError
from tests import test_archive_media as archive_fixtures
from tests import test_frigate_client_transport as transport_fixtures

archive_paths = archive_fixtures.archive_paths
wire = transport_fixtures.wire


@pytest.fixture(params=['snapshot', 'clip'])
def target(archive_paths, request, monkeypatch):
    snapshots, clips, _, _ = archive_paths
    paths = (snapshots / 'e1.jpg', clips / 'e1.mp4')
    index = 0 if request.param == 'snapshot' else 1
    paths[1 - index].write_bytes(b'existing')
    original = FrigateClient.stream_event_media

    def target_only(self, event_id, media_name, **kwargs):
        if media_name != ('snapshot.jpg' if index == 0 else 'clip.mp4'):
            raise FrigateError('other endpoint unavailable', status_code=404)
        return original(self, event_id, media_name, **kwargs)

    monkeypatch.setattr(FrigateClient, 'stream_event_media', target_only)
    return paths, index, 4 * 1024 * 1024 if index == 0 else 64 * 1024 * 1024


def acquire(stop=None, *, existing=None):
    return archive_media.archive_representative(
        FrigateClient('https://fixture.invalid/prefix'), 'e1', stop or threading.Event(), existing=existing)


@pytest.mark.parametrize('headers', [{}, {'Content-Length': '5'}, {'Transfer-Encoding': 'chunked'}])
def test_success_and_existing_file_preservation(target, wire, headers):
    paths, index, _ = target
    mocked, body, sent = wire(content=b'media', headers=headers)
    with mocked:
        result = acquire(existing=tuple(str(path) if i != index else None for i, path in enumerate(paths)))
    assert result[index] == str(paths[index]) and result[1 - index] is None
    assert paths[index].read_bytes() == b'media'
    assert paths[1 - index].read_bytes() == b'existing'
    assert not Path(str(paths[index]) + '.pending').exists()
    assert body.was_closed and wire.sessions[-1].closed
    assert len(sent) == 1
    assert sent[0].url.endswith('/prefix/api/events/e1/' + ('snapshot.jpg' if index == 0 else 'clip.mp4'))


@pytest.mark.parametrize('extra', [0, 1])
def test_actual_media_ceiling_and_pending_cleanup(target, wire, extra):
    paths, index, limit = target
    mocked, body, sent = wire(content=b'x' * (limit + extra))
    with mocked:
        result = acquire(existing=tuple(str(path) if i != index else None for i, path in enumerate(paths)))
    assert result[index] == (None if extra else str(paths[index]))
    assert result[1 - index] is None
    assert paths[index].exists() is (not extra)
    if not extra:
        assert paths[index].stat().st_size == limit
    assert not Path(str(paths[index]) + '.pending').exists()
    assert body.was_closed and wire.sessions[-1].closed
    assert len(sent) == 1


@pytest.mark.parametrize('failure', ['404', 'redirect', 'length', 'wrong_length', 'empty',
                                    'connection', 'iteration', 'write', 'stop', 'eof_stop'])
def test_failures_preserve_existing_other_media_and_close(target, wire, monkeypatch, failure):
    import aiohttp

    paths, index, limit = target
    headers = {}
    status = 200
    if failure == '404':
        status = 404
    elif failure == 'redirect':
        status, headers = 302, {'Location': 'http://127.0.0.1/'}
    elif failure == 'length':
        headers = {'Content-Length': str(limit + 1)}
    elif failure == 'wrong_length':
        headers = {'Content-Length': '4'}
    mocked, body, sent = wire(status=status, content=b'' if failure == 'empty' else b'media', headers=headers)
    stop = threading.Event()
    if failure == 'iteration':
        def read(*args):
            raise OSError('synthetic read error')
        body.read = read
    if failure == 'write':
        import os
        real_fdopen = os.fdopen

        class BadWriter:
            def __init__(self, *args, **kwargs):
                self.file = real_fdopen(*args, **kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.file.close()

            def write(self, chunk):
                raise OSError('synthetic write failure')

        monkeypatch.setattr('app.archive_storage.os.fdopen', BadWriter)
    if failure in ('stop', 'eof_stop'):
        original_read = body.read

        def read_and_stop(*args):
            data = original_read(*args)
            if failure == 'stop' or not data:
                stop.set()
            return data

        body.read = read_and_stop
    with mocked as send:
        if failure == 'connection':
            send.side_effect = aiohttp.ClientConnectionError('synthetic connection error')
        result = acquire(stop, existing=tuple(str(path) if i != index else None for i, path in enumerate(paths)))
        send.assert_called_once()
    assert result[index] is None
    assert result[1 - index] is None
    assert paths[1 - index].read_bytes() == b'existing'
    assert not paths[index].exists()
    assert not Path(str(paths[index]) + '.pending').exists()
    assert len(sent) == (0 if failure == 'connection' else 1)
    assert wire.sessions[-1].closed
    if failure == 'connection':
        body.close()  # Synthetic response was never acquired.
    else:
        assert body.was_closed
    if failure in ('404', 'redirect', 'length'):
        assert body.reads == 0


def test_existing_files_do_not_authorize_reuse(archive_paths, monkeypatch):
    snapshots, clips, _, _ = archive_paths
    paths = (snapshots / 'e1.jpg', clips / 'e1.mp4')
    for path in paths:
        path.write_bytes(b'existing')

    attempts = []

    def unavailable(self, event_id, media_name, **kwargs):
        attempts.append(media_name)
        raise FrigateError('reacquisition unavailable', code='timeout')

    monkeypatch.setattr(FrigateClient, 'stream_event_media', unavailable)
    assert acquire(existing=tuple(str(path) for path in paths)) == (None, None)
    assert attempts == ['snapshot.jpg', 'clip.mp4']
    assert all(path.read_bytes() == b'existing' for path in paths)
