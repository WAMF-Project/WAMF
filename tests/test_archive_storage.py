"""Atomic archive visibility, ownership and containment with private local files."""

import os
import signal
import stat
import subprocess
import sys
import threading

import pytest

from app import archive_storage as storage
from app.frigate_client import FrigateError


@pytest.mark.parametrize('previous', [False, True])
def test_publication_is_atomic_and_acquisition_is_private(tmp_path, monkeypatch, previous):
    final = tmp_path / 'e1.jpg'
    if previous:
        final.write_bytes(b'previous')
    monkeypatch.setattr(storage, '_creation_mode', lambda: 0o644)

    def chunks():
        for chunk in (b'first', b'second'):
            assert final.read_bytes() == b'previous' if previous else not final.exists()
            staging, = tmp_path.glob('.wamf-archive-*')
            assert stat.S_IMODE(staging.stat().st_mode) == 0o600
            yield chunk

    with storage.ArchiveDirectory(tmp_path) as directory:
        assert directory.publish(final.name, chunks(), limit=100) == str(final)
    assert final.read_bytes() == b'firstsecond'
    assert stat.S_IMODE(final.stat().st_mode) == 0o644
    assert list(tmp_path.glob('.wamf-archive-*')) == []


@pytest.mark.parametrize('failure', ['timeout', 'cancel', 'write', 'flush', 'fsync', 'replace', 'late_stop'])
@pytest.mark.parametrize('previous', [False, True])
def test_prepublication_failure_preserves_previous(tmp_path, monkeypatch, failure, previous):
    final = tmp_path / 'e1.mp4'
    if previous:
        final.write_bytes(b'previous')
    stop = threading.Event()
    real_fdopen, real_fsync = os.fdopen, os.fsync

    class File:
        def __init__(self, *args, **kwargs):
            self.stream = real_fdopen(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, data):
            self.stream.write(data)
            if failure == 'write':
                raise OSError('synthetic write failure')

        def flush(self):
            self.stream.flush()
            if failure == 'flush':
                raise OSError('synthetic flush failure')

    monkeypatch.setattr(storage.os, 'fdopen', File)

    def fsync(fd):
        if failure == 'fsync':
            raise OSError('synthetic fsync failure')
        real_fsync(fd)
        if failure == 'late_stop':
            stop.set()

    monkeypatch.setattr(storage.os, 'fsync', fsync)
    if failure == 'replace':
        def replace(*args, **kwargs):
            raise OSError('synthetic replacement failure')
        monkeypatch.setattr(storage.os, 'replace', replace)

    def chunks():
        yield b'partial'
        if failure == 'timeout':
            raise FrigateError('Synthetic timeout', code='timeout')
        if failure == 'cancel':
            stop.set()
        yield b'remainder'

    with (storage.ArchiveDirectory(tmp_path) as directory,
          pytest.raises((OSError, FrigateError))):
        directory.publish(final.name, chunks(), limit=100, stop=stop)
    assert final.read_bytes() == b'previous' if previous else not final.exists()
    assert list(tmp_path.glob('.wamf-archive-*')) == []


def test_postpublication_fsync_failure_reports_uncertain_durability(tmp_path, monkeypatch, caplog):
    final = tmp_path / 'e1.jpg'
    final.write_bytes(b'previous')
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic directory sync failure')
        real_fsync(fd)

    monkeypatch.setattr(storage.os, 'fsync', fsync)
    with storage.ArchiveDirectory(tmp_path) as directory:
        assert directory.publish(final.name, [b'complete'], limit=100) == str(final)
    assert final.read_bytes() == b'complete'
    assert 'published' in caplog.text and 'durability uncertain' in caplog.text
    assert not list(tmp_path.glob('.wamf-archive-*'))


@pytest.mark.parametrize('mode,expected', [(0o664, 0o644), (0o660, 0o640), (0o640, 0o640), (0o600, 0o600)])
def test_replacement_preserves_read_access_without_shared_write(tmp_path, mode, expected):
    final = tmp_path / 'e1.jpg'
    final.write_bytes(b'previous')
    final.chmod(mode)
    with storage.ArchiveDirectory(tmp_path) as directory:
        directory.publish(final.name, [b'complete'], limit=100)
    assert stat.S_IMODE(final.stat().st_mode) == expected


def test_new_permissions_honour_restrictive_process_umask(tmp_path):
    program = """
import os,sys
from app.archive_storage import ArchiveDirectory
os.umask(0o077)
with ArchiveDirectory(sys.argv[1]) as directory:
    directory.publish('e1.jpg', [b'complete'], limit=100)
"""
    result = subprocess.run([sys.executable, '-B', '-c', program, str(tmp_path)],
                            check=False, timeout=5, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE((tmp_path / 'e1.jpg').stat().st_mode) == 0o600


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'directory', 'fifo'])
def test_unsafe_final_entry_is_never_followed(tmp_path, kind):
    root = tmp_path / 'archive'
    root.mkdir()
    victim = tmp_path / 'victim'
    victim.write_bytes(b'untouched')
    final = root / 'e1.jpg'
    if kind == 'symlink':
        final.symlink_to(victim)
    elif kind == 'hardlink':
        os.link(victim, final)
    elif kind == 'directory':
        final.mkdir()
    else:
        os.mkfifo(final)
    with storage.ArchiveDirectory(root) as directory, pytest.raises(OSError):
        directory.publish(final.name, [b'new'], limit=100)
    assert victim.read_bytes() == b'untouched'
    assert not list(root.glob('.wamf-archive-*'))


def test_staging_collision_cannot_overwrite_symlink_target(tmp_path, monkeypatch):
    victim = tmp_path / 'victim'
    victim.write_bytes(b'untouched')
    name = '.wamf-archive-' + 'a' * 32 + '.jpg.part'
    collision = tmp_path / name
    collision.symlink_to(victim)
    monkeypatch.setattr(storage.secrets, 'token_hex', lambda size: 'a' * 32)
    with storage.ArchiveDirectory(tmp_path) as directory, pytest.raises(FileExistsError):
        directory.publish('e1.jpg', [b'new'], limit=100)
    assert collision.is_symlink() and victim.read_bytes() == b'untouched'


def test_cleanup_does_not_remove_replaced_staging_entry(tmp_path):
    def chunks():
        staging, = tmp_path.glob('.wamf-archive-*')
        staging.unlink()
        staging.write_bytes(b'foreign entry')
        yield b'new'

    with storage.ArchiveDirectory(tmp_path) as directory, pytest.raises(OSError, match='staging entry changed'):
        directory.publish('e1.jpg', chunks(), limit=100)
    staging, = tmp_path.glob('.wamf-archive-*')
    assert staging.read_bytes() == b'foreign entry'
    assert not (tmp_path / 'e1.jpg').exists()


def test_pending_entries_are_not_owned_by_the_writer(tmp_path):
    pending = tmp_path / 'e1.jpg.pending'
    pending.write_bytes(b'untouched')
    with storage.ArchiveDirectory(tmp_path) as directory:
        directory.publish('e1.jpg', [b'complete'], limit=100)
    assert pending.read_bytes() == b'untouched'


def test_directory_replacement_aborts_without_touching_outside(tmp_path):
    root, outside, moved = tmp_path / 'archive', tmp_path / 'outside', tmp_path / 'moved'
    root.mkdir()
    outside.mkdir()
    (root / 'e1.jpg').write_bytes(b'previous')
    (outside / 'e1.jpg').write_bytes(b'untouched')

    def chunks():
        root.rename(moved)
        root.symlink_to(outside, target_is_directory=True)
        yield b'new'

    with storage.ArchiveDirectory(root) as directory, pytest.raises(OSError, match='directory changed'):
        directory.publish('e1.jpg', chunks(), limit=100)
    assert (outside / 'e1.jpg').read_bytes() == b'untouched'
    assert (moved / 'e1.jpg').read_bytes() == b'previous'
    assert not list(moved.glob('.wamf-archive-*'))


def test_configured_root_alias_is_supported(tmp_path):
    root, alias = tmp_path / 'mounted', tmp_path / 'alias'
    root.mkdir()
    alias.symlink_to(root, target_is_directory=True)
    with storage.ArchiveDirectory(alias) as directory:
        directory.publish('e1.jpg', [b'complete'], limit=100)
        assert directory.valid(root / 'e1.jpg', 100)
    assert (root / 'e1.jpg').read_bytes() == b'complete'


def test_cleanup_cannot_follow_descendant_or_leaf_symlinks(tmp_path):
    root, outside = tmp_path / 'archive', tmp_path / 'outside'
    root.mkdir()
    outside.mkdir()
    victim = outside / 'e1.jpg'
    victim.write_bytes(b'untouched')
    (root / 'sub').symlink_to(outside, target_is_directory=True)
    (root / 'e1.jpg').symlink_to(victim)
    with storage.ArchiveDirectory(root) as directory:
        for path in (root / 'sub/e1.jpg', root / 'e1.jpg'):
            with pytest.raises(OSError):
                directory.unlink(path)
    assert victim.read_bytes() == b'untouched'


def test_process_kill_before_publication_preserves_final(tmp_path):
    final = tmp_path / 'e1.mp4'
    final.write_bytes(b'previous')
    program = """
import os,signal,sys
from app.archive_storage import ArchiveDirectory
def chunks():
    yield b'x' * 65536
    os.kill(os.getpid(), signal.SIGKILL)
with ArchiveDirectory(sys.argv[1]) as directory:
    directory.publish('e1.mp4', chunks(), limit=100000)
"""
    result = subprocess.run([sys.executable, '-B', '-c', program, str(tmp_path)],
                            check=False, timeout=5, capture_output=True, text=True)
    assert result.returncode == -signal.SIGKILL, result.stderr
    assert final.read_bytes() == b'previous'
    staging, = tmp_path.glob('.wamf-archive-*')
    assert stat.S_IMODE(staging.stat().st_mode) == 0o600


def test_cleanup_aborts_after_directory_replacement(tmp_path):
    root, outside, moved = tmp_path / 'archive', tmp_path / 'outside', tmp_path / 'moved'
    root.mkdir()
    outside.mkdir()
    (root / 'e1.jpg').write_bytes(b'owned')
    (outside / 'e1.jpg').write_bytes(b'untouched')
    with storage.ArchiveDirectory(root) as directory:
        root.rename(moved)
        root.symlink_to(outside, target_is_directory=True)
        with pytest.raises(OSError, match='directory changed'):
            directory.unlink(root / 'e1.jpg')
    assert (moved / 'e1.jpg').read_bytes() == b'owned'
    assert (outside / 'e1.jpg').read_bytes() == b'untouched'


def test_repeated_publications_and_failures_release_descriptors(tmp_path):
    baseline = len(os.listdir('/proc/self/fd'))
    for _ in range(10):
        with storage.ArchiveDirectory(tmp_path) as directory:
            directory.publish('e1.jpg', [b'complete'], limit=100)
            with pytest.raises(OSError, match='Empty'):
                directory.publish('e1.jpg', [], limit=100)
    assert len(os.listdir('/proc/self/fd')) == baseline
    assert not list(tmp_path.glob('.wamf-archive-*'))


def test_missing_archive_roots_do_not_break_cleanup(tmp_path):
    from wamf_paths import delete_wamf_media_files

    config = {'media': {'snapshots_path': str(tmp_path/'missing-snapshots'),
                        'clips_path': str(tmp_path/'missing-clips')}}
    assert delete_wamf_media_files('e1.jpg', 'e1.mp4', config=config) == []
    assert not (tmp_path/'missing-snapshots').exists()
    assert not (tmp_path/'missing-clips').exists()
