"""Shared lock identity and resource ownership, using synthetic private storage."""
import multiprocessing
import os
import stat
import traceback
from pathlib import Path

import pytest

from app import config_persistence as persistence


def _assert_closed(transaction, descriptors):
    assert transaction._lock_descriptor is None
    assert transaction._directory_descriptor is None
    assert not transaction._lock_acquired
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)


@pytest.mark.parametrize('umask', [0, 0o022, 0o077, 0o777])
def test_fresh_lock_modes_and_stable_inode(tmp_path, umask):
    path = tmp_path / 'config.yml'
    old = os.umask(umask)
    try:
        with persistence.ConfigPersistenceTransaction(path) as transaction:
            lock = Path(str(path) + '.lock')
            before = lock.stat()
            assert stat.S_IMODE(before.st_mode) == 0o600
            transaction.verify_lock()
        with persistence.ConfigPersistenceTransaction(path):
            assert lock.stat().st_ino == before.st_ino
        assert lock.stat().st_ino == before.st_ino
    finally:
        os.umask(old)


@pytest.mark.parametrize('mode', [0o600, 0o664])
def test_existing_lock_preserves_bytes_and_skips_unneeded_chmod(tmp_path, monkeypatch, mode):
    lock = tmp_path / 'config.yml.lock'
    lock.write_bytes(b'synthetic-lock-marker')
    lock.chmod(mode)
    before = lock.stat()
    real = os.fchmod
    calls = []
    def chmod(fd, requested):
        calls.append(requested)
        return real(fd, requested)
    monkeypatch.setattr(persistence.os, 'fchmod', chmod)
    with persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml'):
        assert lock.stat().st_mode & 0o777 == 0o600
    assert calls == ([] if mode == 0o600 else [0o600])
    assert lock.read_bytes() == b'synthetic-lock-marker'
    assert lock.stat().st_mtime_ns == before.st_mtime_ns
    if mode == 0o600:
        assert lock.stat().st_ctime_ns == before.st_ctime_ns


@pytest.mark.parametrize('kind', ['inside-link', 'outside-link', 'dangling', 'hardlink', 'directory', 'fifo'])
def test_unsafe_lock_does_not_change_target(tmp_path, kind):
    directory = tmp_path / 'config'
    directory.mkdir()
    lock = directory / 'config.yml.lock'
    target = (directory if kind == 'inside-link' else tmp_path) / 'target'
    target.write_bytes(b'synthetic-unrelated')
    target.chmod(0o664)
    before = target.stat()
    if kind in ['inside-link', 'outside-link']:
        lock.symlink_to(target)
    elif kind == 'dangling':
        lock.symlink_to(tmp_path / 'missing')
    elif kind == 'hardlink':
        os.link(target, lock)
    elif kind == 'directory':
        lock.mkdir()
    else:
        os.mkfifo(lock)
    transaction = persistence.ConfigPersistenceTransaction(directory / 'config.yml', lock_timeout=0)
    with pytest.raises(persistence.ConfigLockError):
        transaction.__enter__()
    _assert_closed(transaction, [])
    after = target.stat()
    assert (after.st_mode, after.st_mtime_ns, after.st_ino) == (
        before.st_mode, before.st_mtime_ns, before.st_ino,
    )
    assert target.read_bytes() == b'synthetic-unrelated'


def test_unexpected_owner_rejected(tmp_path, monkeypatch):
    lock = tmp_path / 'config.yml.lock'
    lock.write_text('synthetic')
    lock.chmod(0o664)
    monkeypatch.setattr(persistence.os, 'geteuid', lambda: -1)
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml'):
        pytest.fail('Foreign lock accepted')
    assert lock.stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize('moment', ['open', 'acquire'])
def test_identity_change_during_acquisition(tmp_path, monkeypatch, moment):
    lock = tmp_path / 'config.yml.lock'
    lock.write_text('synthetic-original')
    lock.chmod(0o664)
    real_open, real_flock = os.open, persistence.fcntl.flock
    descriptors = []
    def replace():
        lock.rename(tmp_path / 'original.lock')
        lock.write_text('synthetic-replacement')
        lock.chmod(0o664)
    def opening(name, *args, **kwargs):
        if moment == 'open' and name == lock.name:
            replace()
        fd = real_open(name, *args, **kwargs)
        descriptors.append(fd)
        return fd
    def flock(fd, flags):
        if moment == 'acquire' and flags & persistence.fcntl.LOCK_EX:
            replace()
        return real_flock(fd, flags)
    monkeypatch.setattr(persistence.os, 'open', opening)
    monkeypatch.setattr(persistence.fcntl, 'flock', flock)
    transaction = persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml')
    with pytest.raises(persistence.ConfigLockError):
        transaction.__enter__()
    _assert_closed(transaction, descriptors)
    assert lock.stat().st_mode & 0o777 == 0o664
    assert (tmp_path / 'original.lock').stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize('change', ['replace', 'remove'])
@pytest.mark.parametrize('operation', ['verify', 'read', 'write'])
def test_held_identity_loss_blocks_operations(tmp_path, change, operation):
    path = tmp_path / 'config.yml'
    path.write_text('value: synthetic-old\n')
    transaction = persistence.ConfigPersistenceTransaction(path)
    with pytest.raises(persistence.ConfigLockError), transaction:
        descriptors = [transaction._lock_descriptor, transaction._directory_descriptor]
        transaction.lock_path.rename(tmp_path / 'original.lock')
        if change == 'replace':
            transaction.lock_path.write_text('synthetic-replacement')
            transaction.lock_path.chmod(0o664)
        if operation == 'verify':
            transaction.verify_lock()
        elif operation == 'read':
            transaction.read_text()
        else:
            transaction.write({'value': 'synthetic-new'})
    _assert_closed(transaction, descriptors)
    assert path.read_text() == 'value: synthetic-old\n'
    assert not list(tmp_path.glob('config.yml.*.bak'))
    if change == 'replace':
        assert transaction.lock_path.stat().st_mode & 0o777 == 0o664


def test_normal_exit_detects_stale_lock(tmp_path):
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml') as transaction:
        transaction.lock_path.unlink()


@pytest.mark.parametrize('failure', ['open', 'chmod', 'timeout', 'validate', 'interrupt'])
def test_failure_closes_all_descriptors_and_sanitizes_os_errors(tmp_path, monkeypatch, failure):
    real_open = os.open
    descriptors = []
    def opening(name, *args, **kwargs):
        if failure == 'open' and name == 'config.yml.lock':
            raise PermissionError('SYNTHETIC-SENSITIVE')
        fd = real_open(name, *args, **kwargs)
        descriptors.append(fd)
        return fd
    def fail_chmod(*args):
        raise PermissionError('SYNTHETIC-SENSITIVE')
    def flock(fd, flags):
        if flags & persistence.fcntl.LOCK_EX:
            if failure == 'interrupt':
                raise KeyboardInterrupt
            raise BlockingIOError('SYNTHETIC-SENSITIVE')
    if failure == 'chmod':
        (tmp_path / 'config.yml.lock').write_text('synthetic')
        (tmp_path / 'config.yml.lock').chmod(0o664)
        monkeypatch.setattr(persistence.os, 'fchmod', fail_chmod)
    if failure in ['timeout', 'interrupt']:
        monkeypatch.setattr(persistence.fcntl, 'flock', flock)
    if failure == 'validate':
        monkeypatch.setattr(persistence.os, 'geteuid', lambda: -1)
    monkeypatch.setattr(persistence.os, 'open', opening)
    transaction = persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml', lock_timeout=0)
    expected = KeyboardInterrupt if failure == 'interrupt' else persistence.ConfigLockError
    with pytest.raises(expected) as error:
        transaction.__enter__()
    _assert_closed(transaction, descriptors)
    assert 'SYNTHETIC-SENSITIVE' not in ''.join(traceback.format_exception(error.value))
    with pytest.raises(persistence.ConfigLockError):
        transaction.write({'value': 'unusable'})


def _contending_writer(path, ready, release, result):
    with persistence.ConfigPersistenceTransaction(path, lock_timeout=2):
        ready.set()
        if not release.wait(5):
            raise RuntimeError('test deadline')
    result.put('released')


def test_real_process_exclusion_and_timeout(tmp_path):
    path = tmp_path / 'config.yml'
    context = multiprocessing.get_context('spawn')
    ready, release = context.Event(), context.Event()
    result = context.Queue()
    child = context.Process(target=_contending_writer, args=(path, ready, release, result))
    child.start()
    try:
        assert ready.wait(3)
        transaction = persistence.ConfigPersistenceTransaction(path, lock_timeout=0.05)
        with pytest.raises(persistence.ConfigLockTimeoutError):
            transaction.__enter__()
        _assert_closed(transaction, [])
        release.set()
        child.join(5)
        assert not child.is_alive()
        assert child.exitcode == 0
        assert result.get(timeout=1) == 'released'
        with persistence.ConfigPersistenceTransaction(path):
            pass
    finally:
        release.set()
        if child.is_alive():
            child.terminate()
        child.join(5)
        result.close()
        result.join_thread()


def test_nested_config_and_secrets_locks(tmp_path):
    with persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml') as config:
        with persistence.ConfigPersistenceTransaction(tmp_path / 'secrets.yml') as secrets:
            config.verify_lock()
            secrets.verify_lock()
            secrets.write({'secrets_version': 1})
        config.write({'config_version': 2})


def test_relative_path_is_bound_before_cwd_changes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    transaction = persistence.ConfigPersistenceTransaction('config.yml')
    other = tmp_path / 'other'
    other.mkdir()
    with transaction:
        monkeypatch.chdir(other)
        transaction.write({'value': 'synthetic'})
    assert (tmp_path / 'config.yml').exists()
    assert not (other / 'config.yml').exists()


def test_competing_first_creation_uses_verified_existing_inode(tmp_path, monkeypatch):
    real_open = os.open
    lock = tmp_path / 'config.yml.lock'
    raced = False
    def opening(name, flags, *args, **kwargs):
        nonlocal raced
        if name == lock.name and flags & os.O_EXCL and not raced:
            raced = True
            lock.write_text('synthetic-peer-created')
            lock.chmod(0o600)
        return real_open(name, flags, *args, **kwargs)
    monkeypatch.setattr(persistence.os, 'open', opening)
    with persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml') as transaction:
        assert os.fstat(transaction._lock_descriptor).st_ino == lock.stat().st_ino
    assert raced
    assert lock.read_text() == 'synthetic-peer-created'


def test_identity_loss_while_waiting_is_not_retried_as_new_lock(tmp_path, monkeypatch):
    lock = tmp_path / 'config.yml.lock'
    lock.write_text('synthetic')
    lock.chmod(0o600)
    calls = []
    def contention(fd, flags):
        calls.append(flags)
        lock.rename(tmp_path / 'old.lock')
        lock.write_text('replacement')
        lock.chmod(0o664)
        raise BlockingIOError
    monkeypatch.setattr(persistence.fcntl, 'flock', contention)
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml', lock_timeout=1):
        pytest.fail('Identity loss accepted')
    assert len(calls) == 1
    assert lock.stat().st_mode & 0o777 == 0o664


def test_replacement_inode_can_lock_but_stale_writer_is_detected(tmp_path):
    path = tmp_path / 'config.yml'
    path.write_text('value: original\n')
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(path) as first:
        first.lock_path.rename(tmp_path / 'old.lock')
        with persistence.ConfigPersistenceTransaction(path) as second:
            assert os.fstat(first._lock_descriptor).st_ino != os.fstat(second._lock_descriptor).st_ino
            second.verify_lock()
        first.write({'value': 'must-not-commit'})
    assert path.read_text() == 'value: original\n'


def test_identity_loss_after_temp_creation_cleans_temp_before_replace(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_text('value: original\n')
    real_temporary = persistence._write_temporary_file
    def temporary(*args):
        result = real_temporary(*args)
        Path(str(path) + '.lock').rename(tmp_path / 'old.lock')
        return result
    monkeypatch.setattr(persistence, '_write_temporary_file', temporary)
    with pytest.raises(persistence.ConfigLockError):
        persistence.persist_config({'value': 'new'}, path)
    assert path.read_text() == 'value: original\n'
    assert not list(tmp_path.glob('.config.yml.*.tmp'))


def test_parent_directory_replacement_detected(tmp_path):
    directory = tmp_path / 'config'
    directory.mkdir()
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(directory / 'config.yml') as transaction:
        directory.rename(tmp_path / 'old-config')
        directory.mkdir()
        transaction.verify_lock()


def test_direct_symlink_directory_rejected(tmp_path):
    (tmp_path / 'alias').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(tmp_path / 'alias/config.yml'):
        pytest.fail('Unresolved directory symlink accepted')
    assert not (tmp_path / 'config.yml.lock').exists()


def test_ignored_chmod_failure_detected(tmp_path, monkeypatch):
    lock = tmp_path / 'config.yml.lock'
    lock.write_text('synthetic')
    lock.chmod(0o664)
    monkeypatch.setattr(persistence.os, 'fchmod', lambda *args: None)
    with pytest.raises(persistence.ConfigLockError), persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml'):
        pytest.fail('Insecure permissions accepted')


def test_unlock_failure_still_closes_descriptors(tmp_path, monkeypatch):
    transaction = persistence.ConfigPersistenceTransaction(tmp_path / 'config.yml')
    transaction.__enter__()
    descriptors = [transaction._lock_descriptor, transaction._directory_descriptor]
    real = persistence.fcntl.flock
    def unlock(fd, flags):
        if flags == persistence.fcntl.LOCK_UN:
            raise OSError('SYNTHETIC-SENSITIVE')
        return real(fd, flags)
    monkeypatch.setattr(persistence.fcntl, 'flock', unlock)
    with pytest.raises(persistence.ConfigLockError) as error:
        transaction.__exit__(None, None, None)
    _assert_closed(transaction, descriptors)
    assert 'SYNTHETIC-SENSITIVE' not in ''.join(traceback.format_exception(error.value))
