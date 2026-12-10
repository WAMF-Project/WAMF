"""Historical recovery material is protected without reading its credentials."""
import os

import pytest
import yaml

from app import bootstrap
from app import config_persistence as persistence

SUFFIXES = ['backup', 'bak', '20260531-123456.bak', '20260927-123456-123456.bak']


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_hardening_preserves_recovery_material(tmp_path, suffix):
    path = tmp_path / f'config.yml.{suffix}'
    path.write_bytes(b'admin:\n  session_secret: synthetic-recovery\n')
    path.chmod(0o664)
    os.utime(path, ns=(1234567890000000000, 1234567890000000000))
    before = path.stat()
    persistence.harden_config_backups(tmp_path / 'config.yml')
    after = path.stat()
    assert after.st_mode & 0o7777 == 0o600
    assert (after.st_uid, after.st_gid, after.st_ino, after.st_mtime_ns) == (
        before.st_uid, before.st_gid, before.st_ino, before.st_mtime_ns,
    )
    assert path.read_bytes() == b'admin:\n  session_secret: synthetic-recovery\n'


def test_multiple_backups_and_idempotency(tmp_path, monkeypatch):
    for suffix in SUFFIXES:
        path = tmp_path / f'config.yml.{suffix}'
        path.write_text('synthetic')
        path.chmod(0o664)
    unrelated = [tmp_path / name for name in [
        'other.yml.backup', 'config.yml.random.bak', 'config.yml.bak.extra',
        'config.yml.20260101-123456-123.bak', '.config.yml.tmp',
    ]]
    for path in unrelated:
        path.write_text('unrelated')
        path.chmod(0o664)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    snapshots = {p: p.stat().st_ctime_ns for p in tmp_path.iterdir()}
    def unexpected_chmod(*args):
        pytest.fail('Already private files must not be chmoded')
    monkeypatch.setattr(persistence.os, 'fchmod', unexpected_chmod)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert {p: p.stat().st_ctime_ns for p in tmp_path.iterdir()} == snapshots
    assert all(p.stat().st_mode & 0o777 == 0o664 for p in unrelated)
    assert all(p.read_text() == 'unrelated' for p in unrelated)


@pytest.mark.parametrize('inside', [False, True])
def test_symlinks_warn_without_changing_target(tmp_path, inside, caplog):
    directory = tmp_path / 'config'
    directory.mkdir()
    target = (directory if inside else tmp_path) / 'target'
    target.write_text('synthetic')
    target.chmod(0o664)
    (directory / 'config.yml.backup').symlink_to(target)
    persistence.harden_config_backups(directory / 'config.yml')
    assert 'Could not safely protect historical backup' in caplog.text
    assert target.stat().st_mode & 0o777 == 0o664


@pytest.mark.parametrize('kind', ['hardlink', 'directory', 'fifo'])
def test_unsafe_entries_warn_and_remain_untouched(tmp_path, kind, caplog):
    path = tmp_path / 'config.yml.backup'
    if kind == 'hardlink':
        target = tmp_path / 'target'
        target.write_text('synthetic')
        target.chmod(0o664)
        os.link(target, path)
    elif kind == 'directory':
        path.mkdir()
    else:
        os.mkfifo(path)
    before = path.stat()
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'Could not safely protect historical backup' in caplog.text
    assert path.stat().st_mode == before.st_mode


def test_unexpected_owner_warned(tmp_path, monkeypatch, caplog):
    (tmp_path / 'config.yml.backup').write_text('synthetic')
    monkeypatch.setattr(persistence.os, 'geteuid', lambda: -1)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'unexpected ownership' in caplog.text


@pytest.mark.parametrize('change', ['replace', 'disappear'])
def test_change_between_inspection_and_open_warns(tmp_path, monkeypatch, change, caplog):
    path = tmp_path / 'config.yml.backup'
    path.write_text('old synthetic')
    path.chmod(0o664)
    real_open = os.open
    def racing_open(name, flags, *args, **kwargs):
        if name == path.name:
            path.rename(tmp_path / 'original')
            if change == 'replace':
                path.write_text('replacement synthetic')
                path.chmod(0o664)
        return real_open(name, flags, *args, **kwargs)
    monkeypatch.setattr(persistence.os, 'open', racing_open)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'Could not safely protect historical backup' in caplog.text
    assert (tmp_path / 'original').stat().st_mode & 0o777 == 0o664
    if path.exists():
        assert path.stat().st_mode & 0o777 == 0o664


def test_replacement_after_verification_cannot_redirect_chmod(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml.backup'
    path.write_text('old synthetic')
    path.chmod(0o664)
    real_chmod = os.fchmod
    def racing_chmod(fd, mode):
        path.rename(tmp_path / 'original')
        path.write_text('replacement synthetic')
        path.chmod(0o664)
        real_chmod(fd, mode)
    monkeypatch.setattr(persistence.os, 'fchmod', racing_chmod)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'Could not safely protect historical backup' in caplog.text
    assert path.stat().st_mode & 0o777 == 0o664
    assert (tmp_path / 'original').stat().st_mode & 0o777 == 0o600


def test_permission_failure_is_warned_and_sanitised(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml.backup'
    path.write_text('SYNTHETIC-SECRET')
    path.chmod(0o664)
    def fail(*args):
        raise PermissionError('SYNTHETIC-SECRET')
    monkeypatch.setattr(persistence.os, 'fchmod', fail)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'SYNTHETIC-SECRET' not in caplog.text
    assert 'permission change or inspection was denied' in caplog.text
    assert path.stat().st_mode & 0o777 == 0o664


def test_unavailable_directory_and_symlink_directory_rejected(tmp_path):
    with pytest.raises(persistence.ConfigBackupError):
        persistence.harden_config_backups(tmp_path / 'missing' / 'config.yml')
    (tmp_path / 'alias').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(persistence.ConfigBackupError):
        persistence.harden_config_backups(tmp_path / 'alias' / 'config.yml')


@pytest.mark.parametrize('legacy', [False, True])
def test_bootstrap_protects_existing_backups_even_after_migration(tmp_path, monkeypatch, legacy):
    path = tmp_path / 'config.yml'
    config = {'config_version': 2, 'admin': {'auth_enabled': False}}
    if legacy:
        config['admin']['session_secret'] = 'synthetic-session'
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    for suffix in SUFFIXES:
        backup = tmp_path / f'config.yml.{suffix}'
        backup.write_text('synthetic-recovery')
        backup.chmod(0o664)
    bootstrap.bootstrap_config()
    for suffix in SUFFIXES:
        backup = tmp_path / f'config.yml.{suffix}'
        assert backup.read_text() == 'synthetic-recovery'
        assert backup.stat().st_mode & 0o777 == 0o600
    assert 'session_secret' not in yaml.safe_load(path.read_text())['admin']
    bootstrap.bootstrap_config()


def test_empty_directory_and_custom_config_name(tmp_path):
    persistence.harden_config_backups(tmp_path / 'custom.yaml')
    path = tmp_path / 'custom.yaml.backup'
    path.write_text('synthetic')
    path.chmod(0o664)
    persistence.harden_config_backups(tmp_path / 'custom.yaml')
    assert path.stat().st_mode & 0o777 == 0o600


def test_historical_hardening_failure_warns_and_bootstrap_continues(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml'
    original = 'config_version: 2\nadmin:\n  auth_enabled: false\n'
    path.write_text(original)
    (tmp_path / 'config.yml.backup').mkdir()
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    bootstrap.bootstrap_config()
    assert 'not a regular file' in caplog.text
    assert yaml.safe_load(path.read_text())['config_version'] == 2


def test_failed_permission_change_is_detected_even_without_os_error(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml.backup'
    path.write_text('synthetic')
    path.chmod(0o664)
    monkeypatch.setattr(persistence.os, 'fchmod', lambda *args: None)
    persistence.harden_config_backups(tmp_path / 'config.yml')
    assert 'permissions remain broader than 0600' in caplog.text


def test_directory_replacement_does_not_redirect_permission_change(tmp_path, monkeypatch):
    directory = tmp_path / 'config'
    directory.mkdir()
    original = directory / 'config.yml.backup'
    original.write_text('synthetic-old')
    original.chmod(0o664)
    real_listdir = os.listdir
    def replace_directory(fd):
        names = real_listdir(fd)
        directory.rename(tmp_path / 'old-directory')
        directory.mkdir()
        replacement = directory / original.name
        replacement.write_text('synthetic-new')
        replacement.chmod(0o664)
        return names
    monkeypatch.setattr(persistence.os, 'listdir', replace_directory)
    with pytest.raises(persistence.ConfigBackupError, match='directory changed'):
        persistence.harden_config_backups(directory / 'config.yml')
    assert (directory / original.name).stat().st_mode & 0o777 == 0o664
    assert (tmp_path / 'old-directory' / original.name).stat().st_mode & 0o777 == 0o600


def test_ordinary_writes_preserve_hardened_unmanaged_legacy_backups(tmp_path):
    config = tmp_path / 'config.yml'
    for suffix in ['backup', 'bak']:
        (tmp_path / f'config.yml.{suffix}').write_text('synthetic-recovery')
    persistence.harden_config_backups(config)
    for value in range(4):
        persistence.persist_config({'value': value}, config)
    assert not list(tmp_path.glob('config.yml.*.bak'))
    for suffix in ['backup', 'bak']:
        path = tmp_path / f'config.yml.{suffix}'
        assert path.read_text() == 'synthetic-recovery'
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_historical_secrets_backup_names_are_hardened(tmp_path, suffix):
    path = tmp_path / f'secrets.yml.{suffix}'
    path.write_bytes(b'token_hash: synthetic\n')
    path.chmod(0o664)
    before = path.stat()
    persistence.harden_config_backups(tmp_path / 'custom-config.yaml', tmp_path / 'secrets.yml')
    after = path.stat()
    assert after.st_mode & 0o777 == 0o600
    assert (after.st_uid, after.st_gid, after.st_mtime_ns) == (
        before.st_uid, before.st_gid, before.st_mtime_ns,
    )
    assert path.read_bytes() == b'token_hash: synthetic\n'


def test_historical_config_and_secrets_entries_continue_independently(tmp_path, caplog):
    good = tmp_path / 'secrets.yml.backup'
    good.write_text('synthetic')
    good.chmod(0o664)
    target = tmp_path / 'outside'
    target.write_text('synthetic-target')
    target.chmod(0o664)
    (tmp_path / 'custom.yaml.bak').symlink_to(target)
    persistence.harden_config_backups(tmp_path / 'custom.yaml', tmp_path / 'secrets.yml')
    assert good.stat().st_mode & 0o777 == 0o600
    assert target.stat().st_mode & 0o777 == 0o664
    assert 'custom.yaml.bak' in caplog.text


def test_custom_active_names_and_unrelated_entries(tmp_path):
    candidate = tmp_path / 'site-settings.yml.20260531-123456.bak'
    candidate.write_text('synthetic')
    candidate.chmod(0o664)
    unrelated = tmp_path / 'not-site-settings.yml.backup'
    unrelated.write_text('unrelated')
    unrelated.chmod(0o664)
    recovery = tmp_path / 'recovery'
    recovery.mkdir()
    (recovery / 'migration-abc').mkdir()
    persistence.harden_config_backups(
        tmp_path / 'site-settings.yml', tmp_path / 'auth.yml',
    )
    assert candidate.stat().st_mode & 0o777 == 0o600
    assert unrelated.stat().st_mode & 0o777 == 0o664
    assert (recovery / 'migration-abc').is_dir()


def test_enumeration_failure_warns_and_does_not_block_bootstrap(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'config.yml'
    path.write_text('config_version: 2\nadmin:\n  auth_enabled: false\n')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    real_listdir = os.listdir

    def fail_for_directory(descriptor):
        if isinstance(descriptor, int):
            raise PermissionError('synthetic failure')
        return real_listdir(descriptor)

    monkeypatch.setattr(persistence.os, 'listdir', fail_for_directory)
    bootstrap.bootstrap_config()
    assert 'directory entries could not be listed' in caplog.text
    assert path.exists()


def test_bootstrap_hardens_secrets_history_and_warns_without_blocking(tmp_path, monkeypatch, caplog):
    config_path = tmp_path / 'custom-config.yaml'
    config_path.write_text('config_version: 2\nadmin:\n  auth_enabled: false\n')
    secret_backup = tmp_path / 'secrets.yml.20260927-123456-123456.bak'
    secret_backup.write_text('synthetic-secret-history')
    secret_backup.chmod(0o664)
    bad_config_backup = tmp_path / 'custom-config.yaml.bak'
    bad_config_backup.symlink_to(tmp_path / 'missing-target')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
    bootstrap.bootstrap_config()
    assert secret_backup.stat().st_mode & 0o777 == 0o600
    assert secret_backup.read_text() == 'synthetic-secret-history'
    assert 'custom-config.yaml.bak' in caplog.text
    assert config_path.exists()


def test_active_lock_failure_still_aborts_with_unsafe_history(tmp_path, monkeypatch):
    config_path = tmp_path / 'config.yml'
    config_path.write_text('config_version: 2\nadmin:\n  auth_enabled: false\n')
    (tmp_path / 'config.yml.backup').mkdir()
    (tmp_path / 'config.yml.lock').symlink_to(tmp_path / 'outside-lock')
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(config_path))
    with pytest.raises(persistence.ConfigLockError):
        bootstrap.bootstrap_config()
    assert config_path.read_text() == 'config_version: 2\nadmin:\n  auth_enabled: false\n'
