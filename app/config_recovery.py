"""Protected raw-byte recovery points for bootstrap migrations only.

The configuration directory/ancestors and same-UID writers are trusted as for
ConfigPersistenceTransaction. Completed points are never pruned or restored.
"""
import io
import json
import os
import stat
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime

from app.config_persistence import ConfigPersistenceError


class ConfigRecoveryError(ConfigPersistenceError):
    """Required pre-migration recovery material could not be established."""


def _identity(info):
    return info.st_dev, info.st_ino


def _validate(info, *, directory=False, private=False):
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not valid_type or info.st_uid != os.geteuid()
            or (not directory and info.st_nlink != 1)
            or (private and stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600))):
        raise ConfigRecoveryError('Migration recovery storage is unsafe.')


def _open_directory(stack, name, *, parent=None, create=False, owned=True):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if owned:
        _validate(info, directory=True)
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _identity(info) != _identity(entry):
        raise ConfigRecoveryError('Migration recovery directory changed.')
    return fd


def _read(parent, name, *, absent=False, private=False):
    try:
        inspected = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        if absent:
            return None, None
        raise
    _validate(inspected, private=private)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        _validate(opened, private=private)
        if _identity(opened) != _identity(inspected):
            raise ConfigRecoveryError('Migration recovery source changed.')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read()
        after = os.fstat(fd)
        entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
        _validate(after, private=private)
        if (_identity(after) != _identity(entry)
                or (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ConfigRecoveryError('Migration recovery source changed.')
        return data, after
    finally:
        os.close(fd)


def _write(parent, name, data):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=parent)
    try:
        _validate(os.fstat(fd))
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    finally:
        os.close(fd)


def _verify_directory(parent, name, descriptor):
    opened = os.fstat(descriptor)
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _validate(opened, directory=True, private=True)
    if _identity(opened) != _identity(entry):
        raise ConfigRecoveryError('Migration recovery directory changed.')


def _prepare_staging(stack, parent, name):
    """Reuse only our private incomplete staging slot, never a published point."""
    descriptor = _open_directory(stack, name, parent=parent, create=True)
    _verify_directory(parent, name, descriptor)
    names = set(os.listdir(descriptor))
    if not names <= {'config.yml', 'secrets.yml', 'manifest.json'}:
        raise ConfigRecoveryError('Migration recovery staging has unexpected entries.')
    for entry in names:
        _read(descriptor, entry, private=True)
    for entry in names:
        os.unlink(entry, dir_fd=descriptor)
    return descriptor


def _manifest(directory):
    raw, _ = _read(directory, 'manifest.json', private=True)
    stored = json.loads(raw)
    if not isinstance(stored, dict):
        raise ConfigRecoveryError('Migration recovery manifest is invalid.')
    return stored


def _verify_point(directory, manifest, config_bytes, *, secrets_bytes=None, check_secrets=False):
    _validate(os.fstat(directory), directory=True, private=True)
    stored = _manifest(directory)
    # Timestamp is observational; all other metadata must match the boundary.
    expected = {k: v for k, v in manifest.items() if k != 'created_utc'}
    actual = {k: v for k, v in stored.items() if k != 'created_utc'}
    if actual != expected or not isinstance(stored.get('created_utc'), str):
        raise ConfigRecoveryError('Migration recovery point does not match this migration.')
    datetime.fromisoformat(stored['created_utc'])
    names = {'config.yml', 'manifest.json'}
    original, _ = _read(directory, 'config.yml', private=True)
    if original != config_bytes:
        raise ConfigRecoveryError('Migration recovery configuration does not match.')
    if stored['secrets_present']:
        names.add('secrets.yml')
        original_secrets, _ = _read(directory, 'secrets.yml', private=True)
        if len(original_secrets) != stored['secrets_size']:
            raise ConfigRecoveryError('Migration recovery secrets are incomplete.')
        if check_secrets and original_secrets != secrets_bytes:
            raise ConfigRecoveryError('Migration recovery secrets do not match.')
    if set(os.listdir(directory)) != names:
        raise ConfigRecoveryError('Migration recovery point has unexpected entries.')


def capture_migration_recovery(config_transaction, secrets_transaction, *,
                               config_text, secrets_text, source_version, target_version):
    """Publish/reuse an original recovery point while both shared locks are held.

    Retry association uses original config inode, mtime, size and version
    context. Permission hardening does not change those fields. A changed
    source is a new capture boundary; an existing completed point is never
    overwritten. No credential-derived digest is used in names or metadata.
    """
    def verify_locks():
        config_transaction.verify_lock()
        secrets_transaction.verify_lock()

    try:
        verify_locks()
        path = config_transaction.config_path
        if secrets_transaction.config_path != path.with_name('secrets.yml'):
            raise ConfigRecoveryError('Migration recovery requires adjacent configuration and secrets.')
        with ExitStack() as stack:
            parent = _open_directory(stack, path.parent, owned=False)
            config_bytes, source = _read(parent, path.name)
            secrets_bytes, secrets_info = _read(parent, 'secrets.yml', absent=True)
            # Match exactly the text that bootstrap validated, accounting for
            # Python text-mode universal newline conversion. Raw bytes retained.
            if (io.StringIO(config_bytes.decode('utf-8'), newline=None).read() != config_text
                    or (secrets_bytes is None) != (secrets_text is None)
                    or (secrets_bytes is not None and
                        io.StringIO(secrets_bytes.decode('utf-8'), newline=None).read() != secrets_text)):
                raise ConfigRecoveryError('Configuration changed before recovery capture.')
            context = {'config_name': path.name, 'source_version': source_version,
                       'target_version': target_version, 'source_device': source.st_dev,
                       'source_inode': source.st_ino, 'source_mtime_ns': source.st_mtime_ns,
                       'source_size': source.st_size}
            identifier = uuid.uuid5(uuid.NAMESPACE_OID, json.dumps(context, sort_keys=True)).hex
            name = 'migration-' + identifier
            # The immutable original secrets presence/size must be read from an
            # existing point on retry: current secrets may already be migrated.
            recovery = _open_directory(stack, 'recovery', parent=parent, create=True)
            _validate(os.fstat(recovery), directory=True, private=True)
            try:
                point = _open_directory(stack, name, parent=recovery)
            except FileNotFoundError:
                point = None
            if point is not None:
                prior = _manifest(point)
                manifest = {'format': 1, 'identifier': identifier, 'context': context,
                            'secrets_present': prior.get('secrets_present'),
                            'secrets_size': prior.get('secrets_size')}
                if type(manifest['secrets_present']) is not bool or (
                        manifest['secrets_present'] and type(manifest['secrets_size']) is not int) or (
                        not manifest['secrets_present'] and manifest['secrets_size'] is not None):
                    raise ConfigRecoveryError('Migration recovery manifest is invalid.')
                _verify_point(point, manifest, config_bytes)
                verify_locks()
                _verify_directory(parent, 'recovery', recovery)
                _verify_directory(recovery, name, point)
                os.fsync(point)
                os.fsync(recovery)
                os.fsync(parent)
                return path.parent / 'recovery' / name
            manifest = {'format': 1, 'identifier': identifier, 'context': context,
                        'created_utc': datetime.now(UTC).isoformat(),
                        'secrets_present': secrets_bytes is not None,
                        'secrets_size': len(secrets_bytes) if secrets_bytes is not None else None}
            staging_name = '.staging-' + identifier
            staging = _prepare_staging(stack, recovery, staging_name)
            _write(staging, 'config.yml', config_bytes)
            if secrets_bytes is not None:
                _write(staging, 'secrets.yml', secrets_bytes)
            _write(staging, 'manifest.json', json.dumps(manifest, sort_keys=True).encode('utf-8'))
            _verify_point(staging, manifest, config_bytes,
                          secrets_bytes=secrets_bytes, check_secrets=True)
            os.fsync(staging)
            verify_locks()
            _verify_directory(parent, 'recovery', recovery)
            _verify_directory(recovery, staging_name, staging)
            current_config, current_info = _read(parent, path.name)
            current_secrets, current_secrets_info = _read(parent, 'secrets.yml', absent=True)
            if (current_config != config_bytes or current_secrets != secrets_bytes
                    or _identity(current_info) != _identity(source)
                    or current_info.st_mtime_ns != source.st_mtime_ns
                    or (secrets_info is not None and
                        _identity(current_secrets_info) != _identity(secrets_info))):
                raise ConfigRecoveryError('Configuration changed during recovery capture.')
            # Shared config lock serializes all cooperating publishers. Refuse
            # any pre-existing destination rather than replacing recovery data.
            try:
                os.stat(name, dir_fd=recovery, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ConfigRecoveryError('Migration recovery destination already exists.')
            os.rename(staging_name, name, src_dir_fd=recovery, dst_dir_fd=recovery)
            os.fsync(recovery)
            os.fsync(parent)
            verify_locks()
            _verify_directory(parent, 'recovery', recovery)
            _verify_directory(recovery, name, staging)
            return path.parent / 'recovery' / name
    except (OSError, ValueError, TypeError, KeyError):
        raise ConfigRecoveryError('Required migration recovery point could not be established.') from None
