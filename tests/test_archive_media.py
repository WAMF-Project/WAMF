import logging
from contextlib import contextmanager
from unittest.mock import Mock, call

import pytest
import requests

from app import archive_media
from app.frigate_client import FrigateError


@pytest.fixture
def archive_paths(tmp_path, monkeypatch):
    snapshots = tmp_path / "snapshots"
    clips = tmp_path / "clips"
    snapshots.mkdir()
    clips.mkdir()

    ensure_paths = Mock()
    system_event = Mock()
    monkeypatch.setattr(archive_media, "ensure_storage_paths", ensure_paths)
    monkeypatch.setattr(archive_media, "get_snapshots_path", lambda: snapshots)
    monkeypatch.setattr(archive_media, "get_clips_path", lambda: clips)
    monkeypatch.setattr(archive_media, "log_system_event", system_event)

    return snapshots, clips, ensure_paths, system_event


def test_snapshot_uses_client_and_writes_returned_bytes(
    archive_paths,
    monkeypatch,
):
    snapshots, _, ensure_paths, system_event = archive_paths
    client = Mock()
    client.get_event_snapshot.return_value = b"snapshot bytes"
    client_type = Mock(return_value=client)
    monkeypatch.setattr(archive_media, "FrigateClient", client_type)

    result = archive_media.archive_snapshot(
        "http://configured-frigate:5000/",
        "event-123",
    )

    client_type.assert_called_once_with("http://configured-frigate:5000/")
    client.get_event_snapshot.assert_called_once_with("event-123")
    ensure_paths.assert_called_once_with()
    system_event.assert_not_called()
    assert result == str(snapshots / "event-123.jpg")
    assert (snapshots / "event-123.jpg").read_bytes() == b"snapshot bytes"


@pytest.mark.parametrize("status_code", [None, 503])
def test_snapshot_frigate_failure_preserves_failure_result(
    archive_paths,
    monkeypatch,
    caplog,
    status_code,
):
    snapshots, _, _, system_event = archive_paths
    client = Mock()
    client.get_event_snapshot.side_effect = FrigateError(
        "snapshot unavailable",
        status_code=status_code,
    )
    monkeypatch.setattr(
        archive_media,
        "FrigateClient",
        Mock(return_value=client),
    )

    with caplog.at_level(logging.WARNING, logger=archive_media.__name__):
        result = archive_media.archive_snapshot(
            "http://frigate",
            "event-123",
        )

    assert result is None
    assert not (snapshots / "event-123.jpg").exists()
    system_event.assert_not_called()
    if status_code is None:
        assert "Snapshot archive request error: snapshot unavailable" in caplog.text
    else:
        assert "Snapshot download failed: 503" in caplog.text


def test_clip_streams_chunks_closes_response_and_reports_success(
    archive_paths,
    monkeypatch,
):
    _, clips, ensure_paths, system_event = archive_paths
    response = Mock()
    response.iter_content.return_value = [b"first", b"", b"second"]
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(response)
    client_type = Mock(return_value=client)
    monkeypatch.setattr(archive_media, "FrigateClient", client_type)

    result = archive_media.archive_clip(
        "http://configured-frigate:5000",
        "event-456",
    )

    client_type.assert_called_once_with("http://configured-frigate:5000", frigate_config=None)
    client.stream_event_media.assert_called_once_with("event-456", "clip.mp4")
    response.iter_content.assert_called_once_with(chunk_size=8192)
    response.close.assert_called_once_with()
    ensure_paths.assert_called_once_with()
    system_event.assert_called_once_with(
        "INFO",
        "ARCHIVE",
        "Archived clip successfully for event event-456",
    )
    assert result == str(clips / "event-456.mp4")
    assert (clips / "event-456.mp4").read_bytes() == b"firstsecond"


def test_clip_http_status_failure_retries_ten_times(
    archive_paths,
    monkeypatch,
    caplog,
):
    _, clips, _, system_event = archive_paths
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(
        error=FrigateError("not ready", status_code=503),
    )
    monkeypatch.setattr(
        archive_media,
        "FrigateClient",
        Mock(return_value=client),
    )
    sleep = Mock()
    monkeypatch.setattr(archive_media.time, "sleep", sleep)

    with caplog.at_level(logging.INFO, logger=archive_media.__name__):
        result = archive_media.archive_clip("http://frigate", "event-456")

    assert result is None
    assert client.stream_event_media.call_count == 10
    assert client.stream_event_media.call_args_list == [
        call("event-456", "clip.mp4")
    ] * 10
    assert sleep.call_args_list == [call(2)] * 10
    assert system_event.call_args_list == [
        call(
            "WARN",
            "ARCHIVE",
            f"Clip not ready yet (attempt {attempt}) for event event-456",
        )
        for attempt in range(1, 11)
    ] + [
        call("ERROR", "ARCHIVE", "Clip archive failed for event event-456")
    ]
    assert "Clip download failed for event event-456: 503" in caplog.text
    assert not (clips / "event-456.mp4").exists()


def test_clip_transport_failure_is_immediate(
    archive_paths,
    monkeypatch,
    caplog,
):
    _, clips, _, system_event = archive_paths
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(
        error=FrigateError("connection refused"),
    )
    monkeypatch.setattr(
        archive_media,
        "FrigateClient",
        Mock(return_value=client),
    )
    sleep = Mock()
    monkeypatch.setattr(archive_media.time, "sleep", sleep)

    with caplog.at_level(logging.WARNING, logger=archive_media.__name__):
        result = archive_media.archive_clip("http://frigate", "event-456")

    assert result is None
    client.stream_event_media.assert_called_once_with("event-456", "clip.mp4")
    sleep.assert_not_called()
    system_event.assert_not_called()
    assert "Clip archive request error: connection refused" in caplog.text
    assert not (clips / "event-456.mp4").exists()


def test_clip_iteration_failure_closes_without_publishing_partial_file(
    archive_paths,
    monkeypatch,
    caplog,
):
    _, clips, _, system_event = archive_paths
    response = Mock()

    def failing_chunks(*, chunk_size):
        assert chunk_size == 8192
        yield b"partial data"
        raise requests.ConnectionError("stream interrupted")

    response.iter_content.side_effect = failing_chunks
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(response)
    monkeypatch.setattr(
        archive_media,
        "FrigateClient",
        Mock(return_value=client),
    )

    with caplog.at_level(logging.WARNING, logger=archive_media.__name__):
        result = archive_media.archive_clip("http://frigate", "event-456")

    assert result is None
    response.close.assert_called_once_with()
    system_event.assert_not_called()
    assert "Clip archive request error: stream interrupted" in caplog.text
    assert not (clips / "event-456.mp4").exists()


def test_clip_write_failure_closes_without_publishing_partial_file(
    archive_paths,
    monkeypatch,
    caplog,
):
    _, clips, _, system_event = archive_paths
    response = Mock()
    response.iter_content.return_value = [b"partial data"]
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(response)
    monkeypatch.setattr(
        archive_media,
        "FrigateClient",
        Mock(return_value=client),
    )

    import os
    original_fdopen = os.fdopen

    class FailingWriter:
        def __init__(self, fd, *args, **kwargs):
            self.file = original_fdopen(fd, *args, **kwargs)

        def __enter__(self):
            return self

        def write(self, data):
            self.file.write(data)
            self.file.flush()
            raise OSError('disk full')

        def __exit__(self, *args):
            self.file.close()

    monkeypatch.setattr('app.archive_storage.os.fdopen', FailingWriter)

    with caplog.at_level(logging.WARNING, logger=archive_media.__name__):
        result = archive_media.archive_clip("http://frigate", "event-456")

    assert result is None
    response.close.assert_called_once_with()
    system_event.assert_not_called()
    assert "Clip archive file error: disk full" in caplog.text
    assert not (clips / "event-456.mp4").exists()


@contextmanager
def media_context(response=None, *, error=None):
    if error is not None:
        raise error
    try:
        yield response
    finally:
        response.close()


def test_snapshot_connection_failure_preserves_existing_file(archive_paths, monkeypatch):
    snapshots, _, _, _ = archive_paths
    destination = snapshots / 'event-123.jpg'
    destination.write_bytes(b'existing snapshot')
    client = Mock()
    client.get_event_snapshot.side_effect = FrigateError('snapshot unavailable')
    monkeypatch.setattr(archive_media, 'FrigateClient', Mock(return_value=client))
    assert archive_media.archive_snapshot('http://fixture', 'event-123') is None
    assert destination.read_bytes() == b'existing snapshot'


def test_clip_404_then_success_enters_each_context(archive_paths, monkeypatch):
    _, clips, _, events = archive_paths
    destination = clips / 'event-456.mp4'
    destination.write_bytes(b'existing clip')
    response = Mock()
    response.iter_content.return_value = [b'new clip']
    client = Mock()
    client.stream_event_media.side_effect = [
        media_context(error=FrigateError('not ready', status_code=404)),
        media_context(response),
    ]
    monkeypatch.setattr(archive_media, 'FrigateClient', Mock(return_value=client))
    def wait(seconds):
        assert destination.read_bytes() == b'existing clip'

    sleep = Mock(side_effect=wait)
    monkeypatch.setattr(archive_media.time, 'sleep', sleep)
    assert archive_media.archive_clip('http://fixture', 'event-456') == str(destination)
    assert destination.read_bytes() == b'new clip'
    assert client.stream_event_media.call_count == 2
    sleep.assert_called_once_with(2)
    response.close.assert_called_once()
    assert events.call_args_list == [
        call('WARN', 'ARCHIVE', 'Clip not ready yet (attempt 1) for event event-456'),
        call('INFO', 'ARCHIVE', 'Archived clip successfully for event event-456'),
    ]


def test_clip_midstream_http_status_does_not_retry(archive_paths, monkeypatch):
    _, clips, _, _ = archive_paths
    response = Mock()

    def chunks(**kwargs):
        yield b'partial'
        raise FrigateError('stream failed', status_code=413)

    response.iter_content.side_effect = chunks
    client = Mock()
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(response)
    monkeypatch.setattr(archive_media, 'FrigateClient', Mock(return_value=client))
    sleep = Mock()
    monkeypatch.setattr(archive_media.time, 'sleep', sleep)
    assert archive_media.archive_clip('http://fixture', 'event-456') is None
    client.stream_event_media.assert_called_once()
    sleep.assert_not_called()
    response.close.assert_called_once()
    assert not (clips / 'event-456.mp4').exists()


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
def test_empty_download_preserves_previous_complete_file(archive_paths, monkeypatch, kind):
    snapshots, clips, *_ = archive_paths
    path = (snapshots if kind == 'snapshot' else clips) / ('e1.jpg' if kind == 'snapshot' else 'e1.mp4')
    path.write_bytes(b'previous complete media')
    client = Mock()
    client.get_event_snapshot.return_value = b''
    response = Mock()
    response.iter_content.return_value = []
    client.stream_event_media.side_effect = lambda *args, **kwargs: media_context(response)
    monkeypatch.setattr(archive_media, 'FrigateClient', Mock(return_value=client))
    assert getattr(archive_media, 'archive_'+kind)('http://fixture', 'e1') is None
    assert path.read_bytes() == b'previous complete media'
    assert not list(path.parent.glob('.wamf-archive-*'))
