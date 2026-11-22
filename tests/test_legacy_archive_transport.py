"""Legacy archive integration with synthetic Requests/urllib3 responses."""

import pytest

from app import archive_media
from tests import test_archive_media as archive_fixtures
from tests import test_frigate_client_transport as transport_fixtures

archive_paths = archive_fixtures.archive_paths
wire = transport_fixtures.wire


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
def test_success_replaces_existing_media_and_closes(archive_paths, wire, kind):
    snapshots, clips, _, _ = archive_paths
    destination = (snapshots if kind == 'snapshot' else clips) / (
        'e1.jpg' if kind == 'snapshot' else 'e1.mp4')
    destination.write_bytes(b'old media')
    mocked, body, sent = wire(content=b'new media')
    with mocked:
        result = getattr(archive_media, f'archive_{kind}')('https://fixture.invalid/prefix', 'e1')
    assert result == str(destination)
    assert destination.read_bytes() == b'new media'
    assert body.was_closed and wire.sessions[-1].was_closed
    assert sent[0].url.endswith(f'/prefix/api/events/e1/{kind}.{"jpg" if kind == "snapshot" else "mp4"}')


@pytest.mark.parametrize('kind,limit', [('snapshot', 4 * 1024 * 1024), ('clip', 64 * 1024 * 1024)])
def test_actual_byte_limit_failure_closes_and_never_writes_overflow(archive_paths, wire, kind, limit):
    snapshots, clips, _, _ = archive_paths
    # A missing Content-Length forces independent counting in the transport.
    mocked, body, _ = wire(content=b'x' * (limit + 1))
    destination = (snapshots if kind == 'snapshot' else clips) / (
        'e1.jpg' if kind == 'snapshot' else 'e1.mp4')
    with mocked:
        assert getattr(archive_media, f'archive_{kind}')('https://fixture.invalid', 'e1') is None
    if kind == 'snapshot':
        assert not destination.exists()
    else:
        assert destination.stat().st_size == limit
    assert body.was_closed and wire.sessions[-1].was_closed
    assert len(wire.sessions) == 1


def test_snapshot_uses_original_timeout(archive_paths):
    from tests.frigate_http_mock import (
        assert_transport_call,
        fake_response,
        mock_request,
    )

    with mock_request(return_value=fake_response(body=b'snapshot')) as request:
        assert archive_media.archive_snapshot('http://fixture', 'e1') is not None
    assert_transport_call(request, 'http://fixture/api/events/e1/snapshot.jpg', timeout=10)
