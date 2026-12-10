"""Synthetic active-file boundaries and supported path policies."""
import os
import stat
from pathlib import Path

import pytest

from app import (
    bootstrap,
    config_editor,
    config_loader,
    config_persistence,
    config_secrets,
)
from app import config_files as files


@pytest.mark.parametrize('name', ['config.yml', 'secrets.yml'])
@pytest.mark.parametrize('kind', ['symlink', 'dangling', 'hardlink', 'fifo', 'directory'])
def test_unsafe_entries_never_read_chmod_or_replace(tmp_path, name, kind):
    target = tmp_path / 'target'
    target.write_text('synthetic: true\n')
    target.chmod(0o664)
    candidate = tmp_path / name
    if kind == 'symlink':
        candidate.symlink_to(target)
    elif kind == 'dangling':
        candidate.symlink_to(tmp_path / 'missing')
    elif kind == 'hardlink':
        os.link(target, candidate)
    elif kind == 'fifo':
        os.mkfifo(candidate)
    else:
        candidate.mkdir()
    before = target.stat()
    for operation in (files.read_active_text, files.protect_active,
                      lambda p: config_persistence.persist_config({'new': True}, p)):
        with pytest.raises(files.ActiveFileError):
            operation(candidate)
    assert target.read_text() == 'synthetic: true\n'
    assert target.stat().st_mode == before.st_mode
    assert not list(tmp_path.glob('*.lock'))


@pytest.mark.parametrize('entry', ['config.yml', 'secrets.yml'])
def test_bootstrap_rejects_link_before_associated_creation(tmp_path, monkeypatch, entry):
    directory = tmp_path / 'selected'
    directory.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'regular.yml'
    target.write_text('config_version: 2\nadmin:\n  auth_enabled: false\n')
    config = directory / 'config.yml'
    if entry == 'secrets.yml':
        config.write_text(target.read_text())
    (directory / entry).symlink_to(target)
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config))
    with pytest.raises(files.ActiveFileError, match='symbolic link'):
        bootstrap.bootstrap_config()
    assert sorted(p.name for p in outside.iterdir()) == ['regular.yml']
    assert not list(directory.glob('*.lock'))
    assert not (directory / 'recovery').exists()


@pytest.mark.parametrize('form', ['absolute', 'relative', 'tilde', 'parent_alias'])
def test_supported_paths_keep_associated_locations(tmp_path, monkeypatch, form):
    root = tmp_path / 'actual'
    root.mkdir()
    config = root / 'custom.yml'
    config.write_text('config_version: 2\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('HOME', str(tmp_path))
    value = str(config)
    if form == 'relative':
        value = 'actual/custom.yml'
    elif form == 'tilde':
        value = '~/actual/custom.yml'
    elif form == 'parent_alias':
        (tmp_path / 'alias').symlink_to(root, target_is_directory=True)
        value = str(tmp_path / 'alias/custom.yml')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', value)
    resolved = Path(config_editor.get_config_path())
    assert resolved == config
    assert config_secrets.get_secrets_path(resolved) == root / 'secrets.yml'
    with config_persistence.ConfigPersistenceTransaction(resolved) as transaction:
        assert transaction.lock_path == root / 'custom.yml.lock'
        assert transaction.read_text() == 'config_version: 2\n'


def test_read_only_entry_points_reject_symlinks(tmp_path, monkeypatch):
    target = tmp_path / 'target'
    target.write_text('synthetic: true\n')
    path = tmp_path / 'config.yml'
    path.symlink_to(target)
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    for call in (config_editor.get_config_path, config_editor.load_config_file_content,
                 lambda: config_loader.load_persisted_config(path),
                 lambda: config_loader.load_runtime_config(path),
                 lambda: config_secrets.load_secrets(path)):
        with pytest.raises(files.ActiveFileError):
            call()


def test_read_identity_change_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_text('synthetic: true\n')
    real_open = files.os.open

    def replace_before_open(name, flags, *args, **kwargs):
        if name == path.name:
            path.rename(tmp_path / 'old')
            path.write_text('replacement: true\n')
        return real_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(files.os, 'open', replace_before_open)
    with pytest.raises(files.ActiveFileError, match='identity changed'):
        files.read_active_text(path)


@pytest.mark.parametrize('umask', [0, 0o22, 0o77])
def test_secure_writes_and_permissions(tmp_path, umask):
    path = tmp_path / 'secrets.yml'
    old = os.umask(umask)
    try:
        config_persistence.persist_config({'synthetic': True}, path)
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
    files.protect_active(path)
    assert not list(tmp_path.glob('*.bak'))


def test_unexpected_owner_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / 'secrets.yml'
    path.write_text('synthetic: true\n')
    path.chmod(0o664)
    monkeypatch.setattr(files.os, 'geteuid', lambda: -1)
    with pytest.raises(files.ActiveFileError):
        files.protect_active(path)
    assert path.stat().st_mode & 0o777 == 0o664


def test_replacement_after_transaction_read_aborts(tmp_path):
    path = tmp_path / 'config.yml'
    path.write_text('original: true\n')
    with config_persistence.ConfigPersistenceTransaction(path) as transaction:
        transaction.read_text()
        path.rename(tmp_path / 'old')
        path.write_text('replacement: true\n')
        with pytest.raises(files.ActiveFileError, match='changed after transaction read'):
            transaction.write({'new': True})
    assert path.read_text() == 'replacement: true\n'


def test_permission_failure_is_sanitised(tmp_path, monkeypatch):
    path = tmp_path / 'secrets.yml'
    path.write_text('synthetic: true\n')
    path.chmod(0o664)

    def fail(*args):
        raise PermissionError('SYNTHETIC-CONTENT-MUST-NOT-APPEAR')

    monkeypatch.setattr(files.os, 'fchmod', fail)
    with pytest.raises(files.ActiveFileError) as error:
        files.protect_active(path)
    assert 'SYNTHETIC-CONTENT' not in str(error.value)
    assert path.stat().st_mode & 0o777 == 0o664


def test_directory_replacement_detected_during_read(tmp_path, monkeypatch):
    directory = tmp_path / 'config'
    directory.mkdir()
    path = directory / 'config.yml'
    path.write_text('synthetic: true\n')
    real_open = files.os.open

    def replace_directory(name, flags, *args, **kwargs):
        fd = real_open(name, flags, *args, **kwargs)
        if name == path.name:
            directory.rename(tmp_path / 'original-directory')
            directory.mkdir()
        return fd

    monkeypatch.setattr(files.os, 'open', replace_directory)
    with pytest.raises(files.ActiveFileError, match='directory identity changed'):
        files.read_active_text(path)


def test_private_active_file_needs_no_chmod(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_text('synthetic: true\n')
    path.chmod(0o600)
    monkeypatch.setattr(files.os, 'fchmod', lambda *args: pytest.fail('unnecessary chmod'))
    files.protect_active(path)


def test_directory_sync_failure_warns_after_successful_replacement(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml'
    path.write_text('original: true\n')
    real_fsync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic sync failure')
        return real_fsync(fd)

    monkeypatch.setattr(config_persistence.os, 'fsync', fail_directory)
    config_persistence.persist_config({'new': True}, path)
    assert path.read_text() == 'new: true\n'
    assert 'Unable to fsync configuration directory' in caplog.text


def test_invalid_encoding_does_not_expose_bytes(tmp_path):
    path = tmp_path / 'secrets.yml'
    path.write_bytes(b'PRIVATE-SYNTHETIC\xff')
    with pytest.raises(files.ActiveFileError, match='valid UTF-8') as error:
        files.read_active_text(path)
    assert 'PRIVATE-SYNTHETIC' not in str(error.value)


def test_unsafe_replaced_temp_is_not_published_or_deleted(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_text('original: true\n')
    target = tmp_path / 'unrelated'
    target.write_text('unrelated: true\n')
    target.chmod(0o664)
    real_temp = config_persistence._write_temporary_file
    observed = []

    def replace_temp(*args):
        temporary, identity = real_temp(*args)
        temporary.rename(tmp_path / 'original-temp')
        temporary.symlink_to(target)
        observed.append(temporary)
        return temporary, identity

    monkeypatch.setattr(config_persistence, '_write_temporary_file', replace_temp)
    with pytest.raises(config_persistence.ConfigWriteError):
        config_persistence.persist_config({'new': True}, path)
    assert path.read_text() == 'original: true\n'
    assert target.read_text() == 'unrelated: true\n'
    assert target.stat().st_mode & 0o777 == 0o664
    assert observed[0].is_symlink()
