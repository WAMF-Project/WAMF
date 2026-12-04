"""Historical references require reacquisition, preserving bytes on failure."""

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import archive_media
from app.archive_storage import ArchiveDirectory
from app.frigate_client import FrigateError
from app.review_aggregation import ReviewAggregator
from tests import test_archive_media as archive_fixtures
from tests import test_review_aggregation as review_fixtures

archive_paths = archive_fixtures.archive_paths
database = review_fixtures.database


def client(*, fail=False):
    result = Mock()
    result._clip_download_limit_bytes = 64 * 1024 * 1024

    @contextmanager
    def response(*args, **kwargs):
        if fail:
            raise FrigateError('Synthetic timeout', code='timeout')
        stream = Mock()
        stream.iter_content.return_value = [b'complete reacquisition']
        yield stream
        stream.close()

    result.stream_event_media.side_effect = response
    return result


@pytest.mark.parametrize('kind', ['empty', 'oversize', 'symlink', 'hardlink', 'fifo', 'missing'])
def test_invalid_committed_file_is_not_reused(archive_paths, kind):
    snapshots, clips, *_ = archive_paths
    snapshot, clip = snapshots / 'e1.jpg', clips / 'e1.mp4'
    clip.write_bytes(b'valid existing clip')
    victim = snapshots.parent / 'victim'
    victim.write_bytes(b'untouched')
    if kind == 'empty':
        snapshot.touch()
    elif kind == 'oversize':
        snapshot.write_bytes(b'x' * (4 * 1024 * 1024 + 1))
    elif kind == 'symlink':
        snapshot.symlink_to(victim)
    elif kind == 'hardlink':
        os.link(victim, snapshot)
    elif kind == 'fifo':
        os.mkfifo(snapshot)
    c = client()
    paths = archive_media.archive_representative(c, 'e1', threading.Event(), existing=(str(snapshot), str(clip)))
    assert c.stream_event_media.call_count == 2
    if kind in ('symlink', 'hardlink', 'fifo'):
        assert paths == (None, str(clip))
        assert victim.read_bytes() == b'untouched'
    else:
        assert paths == (str(snapshot), str(clip))
        assert snapshot.read_bytes() == b'complete reacquisition'


def test_unreferenced_file_has_no_completion_evidence(archive_paths):
    snapshots, clips, *_ = archive_paths
    snapshot, clip = snapshots / 'e1.jpg', clips / 'e1.mp4'
    snapshot.write_bytes(b'possibly partial historical data')
    clip.write_bytes(b'possibly partial historical data')
    c = client(fail=True)
    assert archive_media.archive_representative(c, 'e1', threading.Event()) == (None, None)
    assert c.stream_event_media.call_count == 2
    assert snapshot.read_bytes() == clip.read_bytes() == b'possibly partial historical data'


def test_database_references_require_reacquisition(archive_paths, database):
    snapshots, clips, *_ = archive_paths
    snapshot, clip = snapshots / 'e1.jpg', clips / 'e1.mp4'
    snapshot.write_bytes(b'committed snapshot')
    clip.write_bytes(b'committed clip')
    review_fixtures.evidence(database)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO detections(detection_time,display_name,frigate_event,wamf_snapshot_path,wamf_clip_path) VALUES('2000-01-01','Parus major','e1',?,?)", (str(snapshot), str(clip)))
    c = client()
    stop = threading.Event()
    acquire = lambda identity, *, existing=None: archive_media.archive_representative(c, identity, stop, existing=existing)
    ReviewAggregator(archive=acquire).run_batch(database, ['feeder'], stop, lambda: 200)
    assert c.stream_event_media.call_count == 2
    assert snapshot.read_bytes() == clip.read_bytes() == b'complete reacquisition'
    with sqlite3.connect(database) as conn:
        row = conn.execute('SELECT wamf_snapshot_path,wamf_clip_path,frigate_review_id FROM detections').fetchone()
    assert row == (str(snapshot), str(clip), 'r1')


@pytest.mark.parametrize('fail', [False, True])
@pytest.mark.parametrize('kind', ['empty', 'missing', 'oversize', 'symlink', 'outside'])
def test_database_reuse_reacquires_or_preserves_old_references(archive_paths, database, fail, kind):
    snapshots, clips, *_ = archive_paths
    old, clip = snapshots / 'historical.jpg', clips / 'e1.mp4'
    victim = snapshots.parent / 'outside-media'
    victim.write_bytes(b'untouched outside bytes')
    if kind == 'outside':
        old = victim
    elif kind == 'symlink':
        old.symlink_to(victim)
    elif kind == 'empty':
        old.touch()
    elif kind == 'oversize':
        old.write_bytes(b'x' * (4 * 1024 * 1024 + 1))
    clip.write_bytes(b'committed clip')
    review_fixtures.evidence(database)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO detections(detection_time,display_name,frigate_event,wamf_snapshot_path,wamf_clip_path) VALUES('2000-01-01','Parus major','e1',?,?)", (str(old), str(clip)))
    # Even a plausible regular outside file is never completion evidence.
    if kind == 'outside':
        assert archive_media.validated_archive_paths((str(old), str(clip)))[0] is None
    before = old.read_bytes() if old.exists() else None
    c, stop = client(fail=fail), threading.Event()
    acquire = lambda identity, *, existing=None: archive_media.archive_representative(c, identity, stop, existing=existing)
    ReviewAggregator(archive=acquire).run_batch(database, ['feeder'], stop, lambda: 200)
    with sqlite3.connect(database) as conn:
        row = conn.execute('SELECT wamf_snapshot_path,wamf_clip_path,frigate_review_id FROM detections').fetchone()
        review = conn.execute("SELECT state,last_error FROM frigate_reviews WHERE review_id='r1'").fetchone()
    if fail:
        assert row == (str(old), str(clip), None)
        assert review == ('closing', 'aggregation_failed')
        assert old.read_bytes() == before if before is not None else not old.exists()
    else:
        assert row == (str(snapshots / 'e1.jpg'), str(clip), 'r1')
        assert (snapshots / 'e1.jpg').read_bytes() == b'complete reacquisition'
    assert clip.read_bytes() == (b'committed clip' if fail else b'complete reacquisition')
    assert victim.read_bytes() == b'untouched outside bytes'


def test_commit_failure_cleans_new_media_and_preserves_committed_references(archive_paths, database, monkeypatch):
    snapshots, clips, *_ = archive_paths
    monkeypatch.setattr('wamf_paths.get_snapshots_path', lambda config=None: snapshots)
    monkeypatch.setattr('wamf_paths.get_clips_path', lambda config=None: clips)
    old, clip = snapshots / 'historical.jpg', clips / 'e1.mp4'
    old.touch()
    clip.write_bytes(b'committed clip')
    review_fixtures.evidence(database)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO detections(detection_time,display_name,frigate_event,wamf_snapshot_path,wamf_clip_path) VALUES('2000-01-01','Parus major','e1',?,?)", (str(old), str(clip)))
    c, stop = client(), threading.Event()

    def acquire(identity, *, existing=None):
        return archive_media.archive_representative(c, identity, stop, existing=existing)

    def fail(*args, **kwargs):
        assert (snapshots / 'e1.jpg').read_bytes() == b'complete reacquisition'
        raise sqlite3.OperationalError('synthetic commit-boundary failure')

    monkeypatch.setattr('app.review_aggregation.finalize_review', fail)
    ReviewAggregator(archive=acquire, cleanup=archive_media.cleanup_unreferenced_archive).run_batch(
        database, ['feeder'], stop, lambda: 200)
    assert old.exists() and clip.read_bytes() == b'complete reacquisition'
    assert not (snapshots / 'e1.jpg').exists()
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT wamf_snapshot_path,wamf_clip_path FROM detections').fetchone() == (str(old), str(clip))


@pytest.mark.parametrize('kind', ['snapshot', 'clip'])
@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancel'])
def test_referenced_historical_partial_requires_atomic_reacquisition(archive_paths, database, kind, outcome):
    snapshots, clips, *_ = archive_paths
    paths = (snapshots / 'e1.jpg', clips / 'e1.mp4')
    index = 0 if kind == 'snapshot' else 1
    for path in paths:
        path.write_bytes(b'previous complete media')
    review_fixtures.evidence(database)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO detections(detection_time,display_name,frigate_event,wamf_snapshot_path,wamf_clip_path) VALUES('2000-01-01','Parus major','e1',?,?)", tuple(map(str, paths)))
    # Reproduce the previous writer: truncate a referenced final file, write a
    # prefix, then fail. The committed reference survives the interrupted write.
    with pytest.raises(FrigateError), paths[index].open('wb') as stream:
        stream.write(b'historical partial')
        raise FrigateError('previous transfer interrupted', code='timeout')
    c, stop = client(), threading.Event()

    @contextmanager
    def response(identity, media_name, **kwargs):
        is_target = media_name == ('snapshot.jpg' if index == 0 else 'clip.mp4')

        def chunks(**kwargs):
            if is_target:
                assert paths[index].read_bytes() == b'historical partial'
            yield b'complete reacquisition'
            if is_target:
                assert paths[index].read_bytes() == b'historical partial'
                if outcome == 'failure':
                    raise FrigateError('reacquisition interrupted', code='timeout')
                if outcome == 'cancel':
                    stop.set()
        stream = Mock()
        stream.iter_content.side_effect = chunks
        yield stream

    c.stream_event_media.side_effect = response
    prepared = []

    def acquire(identity, *, existing=None):
        result = archive_media.archive_representative(c, identity, stop, existing=existing)
        prepared.append(result)
        return result

    ReviewAggregator(archive=acquire, cleanup=archive_media.cleanup_unreferenced_archive).run_batch(
        database, ['feeder'], stop, lambda: 200)
    assert prepared[0][index] == (str(paths[index]) if outcome == 'success' else None)
    names = [call.args[1] for call in c.stream_event_media.call_args_list]
    assert names.count('snapshot.jpg' if index == 0 else 'clip.mp4') == 1
    assert all(names.count(name) <= 1 for name in names)
    with sqlite3.connect(database) as conn:
        row = conn.execute('SELECT wamf_snapshot_path,wamf_clip_path,frigate_review_id FROM detections').fetchone()
    assert row[:2] == tuple(map(str, paths))
    assert row[2] == ('r1' if outcome == 'success' else None)
    assert paths[index].read_bytes() == (b'complete reacquisition' if outcome == 'success' else b'historical partial')
    assert not list(snapshots.glob('.wamf-archive-*'))
    assert not list(clips.glob('.wamf-archive-*'))


def test_current_operation_publications_are_completion_evidence(archive_paths):
    snapshots, clips, *_ = archive_paths
    with ArchiveDirectory(snapshots) as directory:
        snapshot = directory.publish('e1.jpg', [b'completed snapshot'], limit=100)
    with ArchiveDirectory(clips) as directory:
        clip = directory.publish('e1.mp4', [b'completed clip'], limit=100)
    published = (snapshot, clip)
    assert archive_media.validated_archive_paths(published) == (None, None)
    assert archive_media.validated_archive_paths(published, completed=published) == published
    Path(snapshot).write_bytes(b'')
    assert archive_media.validated_archive_paths(published, completed=published) == (None, clip)


def test_no_acquisition_callback_preserves_historical_references(archive_paths, database):
    snapshots, clips, *_ = archive_paths
    paths = (snapshots / 'e1.jpg', clips / 'e1.mp4')
    for path in paths:
        path.write_bytes(b'completion unknown')
    review_fixtures.evidence(database)
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO detections(detection_time,display_name,frigate_event,wamf_snapshot_path,wamf_clip_path) VALUES('2000-01-01','Parus major','e1',?,?)", tuple(map(str, paths)))
    ReviewAggregator().run_batch(database, ['feeder'], threading.Event(), lambda: 200)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT wamf_snapshot_path,wamf_clip_path,frigate_review_id FROM detections').fetchone() == (*map(str, paths), None)
    assert all(path.read_bytes() == b'completion unknown' for path in paths)
