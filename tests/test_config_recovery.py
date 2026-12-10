"""Migration-only recovery using exact synthetic bytes and isolated storage."""
import json
import os
import stat
from pathlib import Path

import pytest

from app import bootstrap, config_editor
from app import config_persistence as persistence
from app import config_recovery as recovery

CONFIG = b'# original\r\nconfig_version: 2\r\nadmin:\r\n  auth_enabled: false\r\n  session_secret: synthetic-session\r\nunknown: retained\r\n'
SECRETS = b'# original secrets\r\nsecrets_version: 1\r\nmqtt:\r\n  password: synthetic-mqtt\r\n'


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / 'config.yml'
    path.write_bytes(CONFIG)
    path.chmod(0o644)
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    monkeypatch.delenv('WAMF_SECRET_KEY', raising=False)
    return path


def points(path):
    return sorted((path.parent / 'recovery').glob('migration-*'))


def test_fresh_and_unchanged_and_ordinary_save_have_no_recovery(tmp_path, monkeypatch):
    root = tmp_path / 'fresh'
    (root / 'config').mkdir(parents=True)
    (root / 'config/config.yml.example').write_text('config_version: 2\nadmin:\n  auth_enabled: false\n')
    monkeypatch.delenv('WHOSATMYFEEDER_CONFIG', raising=False)
    monkeypatch.setattr(bootstrap, 'REPO_ROOT', root)
    monkeypatch.setattr(bootstrap, 'get_config_path', lambda: str(root / 'config/config.yml'))
    path = root / 'config/config.yml'
    bootstrap.bootstrap_config()
    bootstrap.bootstrap_config()
    monkeypatch.setenv('WHOSATMYFEEDER_CONFIG', str(path))
    config_editor.write_config_preserving_admin(path.read_text())
    assert not (path.parent / 'recovery').exists()


@pytest.mark.parametrize('with_secrets', [False, True])
@pytest.mark.parametrize('umask', [0, 0o022, 0o077])
def test_exact_bytes_permissions_and_recovery_rehearsal(source, with_secrets, umask):
    secret = source.with_name('secrets.yml')
    if with_secrets:
        secret.write_bytes(SECRETS)
        secret.chmod(0o644)
    old = os.umask(umask)
    try:
        runtime = bootstrap.bootstrap_config()
    finally:
        os.umask(old)
    assert runtime['unknown'] == 'retained'
    point, = points(source)
    assert (point / 'config.yml').read_bytes() == CONFIG
    manifest = json.loads((point / 'manifest.json').read_text())
    assert manifest['secrets_present'] is with_secrets
    assert manifest['context']['source_version'] == 2
    assert manifest['context']['target_version'] == 2
    assert (point / 'secrets.yml').exists() is with_secrets
    if with_secrets:
        assert (point / 'secrets.yml').read_bytes() == SECRETS
    for directory in [point.parent, point]:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in point.iterdir())
    # Operator-style reconstruction in a separate synthetic directory, without
    # introducing a runtime restore command or touching the active source.
    restored = source.parent / 'rehearsal'
    restored.mkdir(mode=0o700)
    (restored / 'config.yml').write_bytes((point / 'config.yml').read_bytes())
    if manifest['secrets_present']:
        (restored / 'secrets.yml').write_bytes((point / 'secrets.yml').read_bytes())
    assert (restored / 'config.yml').read_bytes() == CONFIG
    assert (restored / 'secrets.yml').exists() is with_secrets
    if with_secrets:
        assert (restored / 'secrets.yml').read_bytes() == SECRETS
    bootstrap.bootstrap_config()
    assert len(points(source)) == 1


def test_publication_precedes_permissions_and_active_writes(source, monkeypatch):
    real_private = bootstrap.ensure_private_file
    observed = []
    def private(path, **kwargs):
        if Path(path) == source:
            point, = points(source)
            assert (point / 'config.yml').read_bytes() == CONFIG
            assert source.stat().st_mode & 0o777 == 0o644
            observed.append('published')
        return real_private(path, **kwargs)
    monkeypatch.setattr(bootstrap, 'ensure_private_file', private)
    bootstrap.bootstrap_config()
    assert observed == ['published']


@pytest.mark.parametrize('phase', ['config.yml', 'secrets.yml', 'manifest.json', 'publication'])
def test_staging_failure_no_active_mutation_and_retry(source, monkeypatch, phase):
    source.with_name('secrets.yml').write_bytes(SECRETS)
    real_write = recovery._write
    def write(parent, name, data):
        if name == phase:
            raise OSError('SYNTHETIC-SENSITIVE')
        return real_write(parent, name, data)
    def rename(*args, **kwargs):
        raise OSError('SYNTHETIC-SENSITIVE')
    with monkeypatch.context() as patch:
        patch.setattr(recovery, '_write', write)
        if phase == 'publication':
            patch.setattr(recovery.os, 'rename', rename)
        with pytest.raises(recovery.ConfigRecoveryError) as error:
            bootstrap.bootstrap_config()
    assert 'SYNTHETIC-SENSITIVE' not in str(error.value)
    assert source.read_bytes() == CONFIG
    assert source.stat().st_mode & 0o777 == 0o644
    assert source.with_name('secrets.yml').read_bytes() == SECRETS
    assert not points(source)
    bootstrap.bootstrap_config()
    point, = points(source)
    assert (point / 'config.yml').read_bytes() == CONFIG
    assert not list(point.parent.glob('.staging-*'))


@pytest.mark.parametrize('phase', ['file', 'staging', 'recovery', 'parent'])
def test_required_sync_failure_aborts_then_retries(source, monkeypatch, phase):
    real_sync = os.fsync
    def sync(fd):
        name = Path(os.readlink(f'/proc/self/fd/{fd}'))
        is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        fail = (phase == 'file' and not is_dir or
                phase == 'staging' and name.name.startswith('.staging-') or
                phase == 'recovery' and name.name == 'recovery' or
                phase == 'parent' and name == source.parent)
        if fail:
            raise OSError('synthetic-sync')
        return real_sync(fd)
    with monkeypatch.context() as patch:
        patch.setattr(recovery.os, 'fsync', sync)
        with pytest.raises(recovery.ConfigRecoveryError):
            bootstrap.bootstrap_config()
    assert source.read_bytes() == CONFIG
    assert source.stat().st_mode & 0o777 == 0o644
    assert not source.with_name('secrets.yml').exists()
    bootstrap.bootstrap_config()
    assert len(points(source)) == 1


@pytest.mark.parametrize('with_secrets', [False, True])
def test_retry_after_secrets_commit_keeps_original_checkpoint(source, monkeypatch, with_secrets):
    if with_secrets:
        source.with_name('secrets.yml').write_bytes(SECRETS)
    real_write = persistence.ConfigPersistenceTransaction.write
    def write(self, *args, **kwargs):
        if self.config_path == source:
            raise persistence.ConfigWriteError('synthetic config failure')
        return real_write(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(persistence.ConfigPersistenceTransaction, 'write', write)
        with pytest.raises(persistence.ConfigWriteError):
            bootstrap.bootstrap_config()
    point, = points(source)
    before = {p.name: p.read_bytes() for p in point.iterdir()}
    assert source.read_bytes() == CONFIG
    assert source.with_name('secrets.yml').exists()
    bootstrap.bootstrap_config()
    assert points(source) == [point]
    assert before == {p.name: p.read_bytes() for p in point.iterdir()}


def test_distinct_migration_source_has_separate_point(source):
    bootstrap.bootstrap_config()
    first, = points(source)
    # An administrator introduces a genuinely new legacy source after success.
    source.write_bytes(b'# next source\n' + CONFIG)
    bootstrap.bootstrap_config()
    assert len(points(source)) == 2
    assert first.exists()


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'fifo', 'directory'])
@pytest.mark.parametrize('name', ['config.yml', 'secrets.yml'])
def test_unsafe_sources_rejected_by_capture_before_mutation(source, monkeypatch, kind, name):
    # Direct capture exercises source filesystem safety independently of the
    # older active YAML readers (whose broader hardening remains S3A.4b).
    target = source.parent / 'synthetic-target'
    target.write_bytes(CONFIG if name == 'config.yml' else SECRETS)
    target.chmod(0o664)
    with (persistence.ConfigPersistenceTransaction(source) as config,
          persistence.ConfigPersistenceTransaction(source.with_name('secrets.yml')) as secrets):
        candidate = source.parent / name
        if candidate.exists():
            candidate.unlink()
        if kind == 'symlink':
            candidate.symlink_to(target)
        elif kind == 'hardlink':
            os.link(target, candidate)
        elif kind == 'directory':
            candidate.mkdir()
        else:
            os.mkfifo(candidate)
        with pytest.raises(recovery.ConfigRecoveryError):
            recovery.capture_migration_recovery(config, secrets, config_text=CONFIG.decode(),
                                               secrets_text=None, source_version=2, target_version=2)
    assert target.stat().st_mode & 0o777 == 0o664
    assert target.read_bytes() == (CONFIG if name == 'config.yml' else SECRETS)


@pytest.mark.parametrize('kind', ['symlink', 'file', 'permissive'])
def test_unsafe_recovery_root_rejected(source, kind):
    root = source.parent / 'recovery'
    if kind == 'symlink':
        target = source.parent / 'outside'
        target.mkdir()
        root.symlink_to(target, target_is_directory=True)
    elif kind == 'file':
        root.write_text('unrelated')
    else:
        root.mkdir(mode=0o755)
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert source.read_bytes() == CONFIG
    assert source.stat().st_mode & 0o777 == 0o644


def test_corrupt_existing_checkpoint_is_not_overwritten(source, monkeypatch):
    real = persistence.ConfigPersistenceTransaction.write
    def fail(self, *args, **kwargs):
        if self.config_path == source:
            raise persistence.ConfigWriteError('synthetic')
        return real(self, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(persistence.ConfigPersistenceTransaction, 'write', fail)
        with pytest.raises(persistence.ConfigWriteError):
            bootstrap.bootstrap_config()
    point, = points(source)
    manifest = point / 'manifest.json'
    manifest.write_text('{}')
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert manifest.read_text() == '{}'
    assert (point / 'config.yml').read_bytes() == CONFIG


def test_failure_before_creation_preserves_source(source, monkeypatch):
    real = os.mkdir
    def mkdir(name, *args, **kwargs):
        if name == 'recovery':
            raise PermissionError('SYNTHETIC-SENSITIVE')
        return real(name, *args, **kwargs)
    monkeypatch.setattr(recovery.os, 'mkdir', mkdir)
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert source.read_bytes() == CONFIG
    assert source.stat().st_mode & 0o777 == 0o644
    assert not source.with_name('secrets.yml').exists()


def test_retry_after_publication_before_active_work(source, monkeypatch):
    real = bootstrap.ensure_private_file
    def private(path, **kwargs):
        if Path(path) == source:
            raise OSError('synthetic interruption after publication')
        return real(path, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, 'ensure_private_file', private)
        with pytest.raises(OSError):
            bootstrap.bootstrap_config()
    point, = points(source)
    original = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in point.iterdir()}
    bootstrap.bootstrap_config()
    assert points(source) == [point]
    assert original == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in point.iterdir()}


def test_retry_after_active_config_commit_does_not_add_point(source, monkeypatch):
    real = persistence.ConfigPersistenceTransaction.write
    def write(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        if self.config_path == source:
            raise persistence.ConfigWriteError('synthetic post-commit interruption')
        return result
    with monkeypatch.context() as patch:
        patch.setattr(persistence.ConfigPersistenceTransaction, 'write', write)
        with pytest.raises(persistence.ConfigWriteError):
            bootstrap.bootstrap_config()
    point, = points(source)
    bootstrap.bootstrap_config()
    assert points(source) == [point]
    assert (point / 'config.yml').read_bytes() == CONFIG


def test_separate_later_schema_migration_gets_recovery_point(source, monkeypatch):
    from app import config_migration
    bootstrap.bootstrap_config()
    before = source.read_bytes()
    monkeypatch.setattr(config_migration, 'CURRENT_CONFIG_VERSION', 3)
    monkeypatch.setitem(config_migration.MIGRATIONS, 2, lambda value: {**value, 'config_version': 3})
    bootstrap.bootstrap_config()
    assert len(points(source)) == 2
    newest = [p for p in points(source) if (p / 'config.yml').read_bytes() == before]
    assert len(newest) == 1
    manifest = json.loads((newest[0] / 'manifest.json').read_text())
    assert manifest['context']['source_version'] == 2
    assert manifest['context']['target_version'] == 3


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'fifo', 'directory', 'permissive', 'missing'])
def test_completed_point_unsafe_file_is_rejected_without_overwrite(source, monkeypatch, kind):
    real = bootstrap.ensure_private_file
    def fail(path, **kwargs):
        raise OSError('synthetic pre-mutation stop')
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, 'ensure_private_file', fail)
        with pytest.raises(OSError):
            bootstrap.bootstrap_config()
    point, = points(source)
    candidate = point / 'config.yml'
    target = source.parent / 'outside-target'
    target.write_bytes(CONFIG)
    target.chmod(0o664)
    candidate.unlink()
    if kind == 'symlink':
        candidate.symlink_to(target)
    elif kind == 'hardlink':
        os.link(target, candidate)
    elif kind == 'fifo':
        os.mkfifo(candidate)
    elif kind == 'directory':
        candidate.mkdir()
    elif kind == 'permissive':
        candidate.write_bytes(CONFIG)
        candidate.chmod(0o644)
    assert bootstrap.ensure_private_file is real
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert target.read_bytes() == CONFIG
    assert target.stat().st_mode & 0o777 == 0o664
    assert source.read_bytes() == CONFIG


def test_checkpoint_directory_existence_is_not_completeness(source, monkeypatch):
    real = recovery.os.rename
    def rename(old, new, **kwargs):
        os.mkdir(new, 0o700, dir_fd=kwargs['dst_dir_fd'])
        (source.parent / 'recovery' / new / 'unrelated').write_text('synthetic')
        return real(old, new, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(recovery.os, 'rename', rename)
        with pytest.raises(recovery.ConfigRecoveryError):
            bootstrap.bootstrap_config()
    point, = points(source)
    assert (point / 'unrelated').read_text() == 'synthetic'
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert source.read_bytes() == CONFIG


def test_source_replacement_during_staging_aborts(source, monkeypatch):
    real = recovery._write
    def write(parent, name, data):
        real(parent, name, data)
        if name == 'manifest.json':
            replacement = source.with_name('replacement')
            replacement.write_bytes(CONFIG)
            replacement.chmod(0o644)
            os.replace(replacement, source)
    monkeypatch.setattr(recovery, '_write', write)
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert not points(source)
    assert source.read_bytes() == CONFIG
    assert not source.with_name('secrets.yml').exists()


def test_lock_identity_loss_before_publication_aborts(source, monkeypatch):
    real = recovery._write
    def write(parent, name, data):
        real(parent, name, data)
        if name == 'manifest.json':
            source.with_name('secrets.yml.lock').unlink()
    monkeypatch.setattr(recovery, '_write', write)
    with pytest.raises(persistence.ConfigLockError):
        bootstrap.bootstrap_config()
    assert not points(source)
    assert source.read_bytes() == CONFIG
    assert not source.with_name('secrets.yml').exists()


def test_foreign_recovery_owner_rejected(source, monkeypatch):
    real = recovery.os.fstat
    def fstat(fd):
        info = real(fd)
        if Path(os.readlink(f'/proc/self/fd/{fd}')).name == 'recovery':
            fields = list(info)
            fields[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(fields)
        return info
    monkeypatch.setattr(recovery.os, 'fstat', fstat)
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert source.read_bytes() == CONFIG


def test_interrupted_staging_reused_without_duplicate_completed_points(source, monkeypatch):
    real = recovery._write
    def interrupt(parent, name, data):
        real(parent, name, data)
        if name == 'config.yml':
            raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(recovery, '_write', interrupt)
        with pytest.raises(KeyboardInterrupt):
            bootstrap.bootstrap_config()
    root = source.parent / 'recovery'
    assert len(list(root.glob('.staging-*'))) == 1
    assert not points(source)
    bootstrap.bootstrap_config()
    assert len(points(source)) == 1
    assert not list(root.glob('.staging-*'))


def _exit_at_migration_boundary(path, phase):
    """Child-only abrupt exit; OS must release locks and all descriptors."""
    os.environ['WHOSATMYFEEDER_CONFIG'] = path
    os.environ.pop('WAMF_SECRET_KEY', None)
    real_file_write = recovery._write
    real_active_write = persistence.ConfigPersistenceTransaction.write
    real_private = bootstrap.ensure_private_file
    def file_write(parent, name, data):
        real_file_write(parent, name, data)
        if phase == 'staging' and name == 'config.yml':
            os._exit(0)
    def private(target, **kwargs):
        if phase == 'published':
            os._exit(0)
        return real_private(target, **kwargs)
    def active_write(self, *args, **kwargs):
        result = real_active_write(self, *args, **kwargs)
        if ((phase == 'secrets' and self.config_path.name == 'secrets.yml')
                or (phase == 'config' and self.config_path.name == 'config.yml')):
            os._exit(0)
        return result
    recovery._write = file_write
    bootstrap.ensure_private_file = private
    persistence.ConfigPersistenceTransaction.write = active_write
    bootstrap.bootstrap_config()
    raise AssertionError('Expected abrupt boundary exit')


@pytest.mark.parametrize('phase', ['staging', 'published', 'secrets', 'config'])
def test_abrupt_process_exit_and_bootstrap_retry(source, phase):
    from tests.worker_subprocess import run_worker_scenario
    run_worker_scenario(_exit_at_migration_boundary, source, phase)
    prior = points(source)
    if prior:
        original = {p.name: p.read_bytes() for p in prior[0].iterdir()}
    bootstrap.bootstrap_config()
    point, = points(source)
    assert (point / 'config.yml').read_bytes() == CONFIG
    if prior:
        assert {p.name: p.read_bytes() for p in point.iterdir()} == original
    assert not list(point.parent.glob('.staging-*'))


@pytest.mark.parametrize('contents', ['[]', 'null', '"synthetic"'])
def test_non_mapping_manifest_rejected_safely(source, monkeypatch, contents):
    def interrupt(*args, **kwargs):
        raise OSError('synthetic')
    with monkeypatch.context() as patch:
        patch.setattr(bootstrap, 'ensure_private_file', interrupt)
        with pytest.raises(OSError):
            bootstrap.bootstrap_config()
    point, = points(source)
    (point / 'manifest.json').write_text(contents)
    with pytest.raises(recovery.ConfigRecoveryError):
        bootstrap.bootstrap_config()
    assert (point / 'manifest.json').read_text() == contents
    assert source.read_bytes() == CONFIG


def test_legacy_schema_checkpoint_retains_original_upgrade_bytes(source):
    original = (b'# v0.4 source\r\nadmin:\r\n  auth_enabled: false\r\n'
                b'frigate:\r\n  mqtt_server: synthetic-broker\r\n'
                b'  mqtt_auth: true\r\n  mqtt_username: synthetic-user\r\n'
                b'  mqtt_password: synthetic-password\r\nunknown: retained\r\n')
    source.write_bytes(original)
    runtime = bootstrap.bootstrap_config()
    point, = points(source)
    assert (point / 'config.yml').read_bytes() == original
    manifest = json.loads((point / 'manifest.json').read_text())
    assert manifest['context']['source_version'] == 1
    assert manifest['context']['target_version'] == 2
    assert runtime['mqtt']['authentication']['password'] == 'synthetic-password'
    assert runtime['unknown'] == 'retained'


def test_umask_removing_owner_access_fails_closed(source):
    old = os.umask(0o700)
    try:
        with pytest.raises(recovery.ConfigRecoveryError):
            bootstrap.bootstrap_config()
    finally:
        os.umask(old)
    assert source.read_bytes() == CONFIG
    assert source.stat().st_mode & 0o777 == 0o644
    assert not source.with_name('secrets.yml').exists()
    # Explicit synthetic operator repair; no unsafe path chmod fallback exists
    # in production. Successful publication always requires exact0700 dirs.
    root = source.parent / 'recovery'
    root.chmod(0o700)
    bootstrap.bootstrap_config()
    assert len(points(source)) == 1
