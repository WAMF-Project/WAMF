"""Process-safe filesystem persistence for WAMF YAML state.

Each target uses a persistent sibling ``<config>.lock`` file. Its descriptor is
held for the complete write/replace transaction and released when the
transaction context exits.
"""

import errno
import fcntl
import logging
import os
import re
import stat
import time
import uuid
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import yaml

from app.config_files import (
    ActiveFileError,
    active_descriptor,
    inspect_active,
    protect_active,
    read_active_text,
    validate_entry,
)

DEFAULT_LOCK_TIMEOUT_SECONDS = 5.0
FILE_MODE = 0o600
logger = logging.getLogger(__name__)


class ConfigPersistenceError(Exception):
    """Base class for controlled configuration persistence failures."""


class ConfigSerializationError(ConfigPersistenceError):
    """Configuration could not be safely serialized."""


class ConfigLockError(ConfigPersistenceError):
    """The process-safe configuration lock could not be used."""


class ConfigLockTimeoutError(ConfigLockError):
    """The configuration lock was not acquired before its deadline."""


class ConfigBackupError(ConfigPersistenceError):
    """Historical configuration recovery material could not be protected."""


class ConfigReadError(ConfigPersistenceError):
    """The active configuration could not be read inside a transaction."""


class ConfigWriteError(ConfigPersistenceError):
    """The candidate configuration could not atomically replace the active file."""


@dataclass(frozen=True)
class ConfigPersistenceResult:
    config_path: Path


def ensure_private_file(path, *, directory=None):
    """Set an existing persistence artifact to 0600 only when necessary."""

    protect_active(path, directory=directory)


def _verify_backup_descriptor(directory, name, descriptor, inspected):
    opened = os.fstat(descriptor)
    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1 or opened.st_uid != os.geteuid()
            or (opened.st_dev, opened.st_ino)
            != (inspected.st_dev, inspected.st_ino)
            or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
        raise ConfigBackupError("Historical configuration backup changed.")
    return opened


def _historical_backup_patterns(config_path, secrets_path=None):
    """Return anchored names supported by the historical persistence format."""
    patterns = []
    for path in (Path(config_path), Path(secrets_path) if secrets_path else None):
        if path is not None:
            if path.parent.absolute() != Path(config_path).parent.absolute():
                raise ConfigBackupError(
                    "Historical backup paths must share the configuration directory."
                )
            patterns.append(re.compile(
                re.escape(path.name) + r"\.(?:backup|bak|\d{8}-\d{6}(?:-\d{6})?\.bak)"
            ))
    return patterns


def _backup_warning(name, reason):
    logger.warning(
        "Could not safely protect historical backup %s: %s; review its permissions and ownership",
        name, reason,
    )


def _verify_historical_directory(directory, directory_path):
    pinned = os.fstat(directory)
    current = os.stat(directory_path, follow_symlinks=False)
    if (pinned.st_dev, pinned.st_ino) != (current.st_dev, current.st_ino):
        raise ConfigBackupError(
            "Configuration storage directory changed during historical backup inspection."
        )


def harden_config_backups(config_path, secrets_path=None, transaction=None):
    """Restrict recognised historical backups without reading or pruning them.

    Candidate-specific failures are logged and do not block startup. The
    bootstrap transaction's pinned directory is reused when supplied; loss of
    that directory identity remains a security-critical error.
    """
    path = Path(config_path).absolute()
    patterns = _historical_backup_patterns(path, secrets_path)
    owns_directory = transaction is None
    directory = None
    try:
        if transaction is not None:
            transaction.verify_lock()
            directory = transaction._directory_descriptor
            if directory is None:
                raise ConfigBackupError("Configuration storage lock is not available.")
        else:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _verify_historical_directory(directory, path.parent)
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            _verify_historical_directory(directory, path.parent)
            if transaction is not None:
                transaction.verify_lock()
            _backup_warning(path.parent.name, "directory entries could not be listed")
            return
        for name in names:
            if not any(pattern.fullmatch(name) for pattern in patterns):
                continue
            descriptor = None
            try:
                inspected = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(inspected.st_mode):
                    raise ValueError("entry is not a regular file")
                if inspected.st_nlink != 1:
                    raise ValueError("entry has unexpected hard links")
                if inspected.st_uid != os.geteuid():
                    raise ValueError("entry has unexpected ownership")
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
                )
                opened = _verify_backup_descriptor(directory, name, descriptor, inspected)
                if stat.S_IMODE(opened.st_mode) != FILE_MODE:
                    os.fchmod(descriptor, FILE_MODE)
                protected = _verify_backup_descriptor(directory, name, descriptor, inspected)
                if stat.S_IMODE(protected.st_mode) != FILE_MODE:
                    raise ValueError("permissions remain broader than 0600")
            except (OSError, ConfigBackupError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else _historical_os_error_reason(exc)
                _backup_warning(name, reason)
            finally:
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        _backup_warning(name, "file descriptor could not be closed cleanly")
        _verify_historical_directory(directory, path.parent)
        if transaction is not None:
            transaction.verify_lock()
    except ConfigBackupError:
        raise
    except OSError:
        # Failure to establish or retain the active configuration directory
        # boundary is distinct from a problem with one historical candidate.
        raise ConfigBackupError("Configuration storage directory could not be verified.") from None
    finally:
        if owns_directory and directory is not None:
            os.close(directory)


def _historical_os_error_reason(exc):
    if isinstance(exc, FileNotFoundError):
        return "entry disappeared during inspection"
    if isinstance(exc, PermissionError):
        return "permission change or inspection was denied"
    if isinstance(exc, OSError) and exc.errno == errno.ELOOP:
        return "entry is a symbolic link or changed during inspection"
    return "entry could not be safely inspected or protected"


def _serialize_config(config, rendered_content=None):
    if not isinstance(config, Mapping):
        raise ConfigSerializationError("Configuration must be a mapping.")
    try:
        snapshot = deepcopy(dict(config))
        if rendered_content is None:
            return yaml.safe_dump(snapshot, sort_keys=False)
        loaded = yaml.safe_load(rendered_content) or {}
        if loaded != snapshot:
            raise ConfigSerializationError(
                "Prepared configuration and rendered YAML do not match."
            )
        return rendered_content
    except ConfigSerializationError:
        raise
    except Exception as exc:
        raise ConfigSerializationError(
            "Configuration could not be safely serialized."
        ) from exc


def _write_temporary_file(config_path, content, directory):
    descriptor = None
    temporary_path = None
    temporary_identity = None
    try:
        name = f".{config_path.name}.{uuid.uuid4().hex}.tmp"
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             FILE_MODE, dir_fd=directory)
        temporary_path = config_path.parent / name
        temporary_identity = os.fstat(descriptor)
        validate_entry(temporary_path, temporary_identity)
        os.fchmod(descriptor, FILE_MODE)
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary_file:
            descriptor = None
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        return temporary_path, temporary_identity
    except (OSError, UnicodeError, ActiveFileError):
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None and temporary_identity is not None:
            try:
                entry = os.stat(temporary_path.name, dir_fd=directory, follow_symlinks=False)
                if (entry.st_dev, entry.st_ino) == (temporary_identity.st_dev, temporary_identity.st_ino):
                    os.unlink(temporary_path.name, dir_fd=directory)
            except OSError:
                pass
        raise ConfigWriteError(
            "The candidate configuration could not be written."
        ) from None


def _fsync_directory(directory):
    try:
        descriptor = os.dup(directory) if isinstance(directory, int) else os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        # The replacement is already atomic and active. Some filesystems do not
        # support directory fsync, so durability of the directory entry is best effort.
        logger.warning("Unable to fsync configuration directory after replacement")


class ConfigPersistenceTransaction:
    """A bounded transaction using a persistent, verified sibling lock.

    The absolute directory path is pinned without following its final symlink.
    Configured aliases are resolved by config_editor before reaching this API.
    Ancestors and directory writers (including same-UID processes) are trusted;
    no directory ownership/mode restrictions are imposed. Docker mounts must
    support flock and retain a lock owned by the effective WAMF UID.
    """

    def __init__(self, config_path, lock_timeout=DEFAULT_LOCK_TIMEOUT_SECONDS):
        self.config_path = Path(config_path).absolute()
        self.lock_path = Path(f"{self.config_path}.lock")
        self.lock_timeout = lock_timeout
        self._lock_descriptor = None
        self._directory_descriptor = None
        self._directory_path = self.config_path.parent.absolute()
        self._lock_acquired = False
        self._active_identity = None

    def _verify_lock_file(self):
        opened = os.fstat(self._lock_descriptor)
        entry = os.stat(self.lock_path.name, dir_fd=self._directory_descriptor,
                        follow_symlinks=False)
        directory = os.fstat(self._directory_descriptor)
        named_directory = os.stat(self._directory_path, follow_symlinks=False)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_uid != os.geteuid()
                or (opened.st_dev, opened.st_ino) != (entry.st_dev, entry.st_ino)
                or (directory.st_dev, directory.st_ino)
                != (named_directory.st_dev, named_directory.st_ino)):
            raise ConfigLockError("Configuration lock identity is unsafe or changed; review lock storage.")
        return opened

    def _release_lock(self):
        descriptor, directory = self._lock_descriptor, self._directory_descriptor
        acquired = self._lock_acquired
        self._lock_descriptor = self._directory_descriptor = None
        self._lock_acquired = False
        try:
            try:
                if descriptor is not None:
                    try:
                        if acquired:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                    finally:
                        os.close(descriptor)
            finally:
                if directory is not None:
                    os.close(directory)
        except OSError:
            raise ConfigLockError("Configuration lock resources could not be released.") from None

    def __enter__(self):
        if self._lock_descriptor is not None or self._directory_descriptor is not None:
            raise ConfigLockError("Configuration transaction is already open.")
        if self.lock_timeout < 0:
            raise ValueError("lock_timeout must not be negative")
        inspect_active(self.config_path, absent=True)
        deadline = time.monotonic() + self.lock_timeout
        try:
            self._directory_descriptor = os.open(
                self._directory_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
            inspect_active(self.config_path, directory=self._directory_descriptor, absent=True)
            try:
                inspected = os.stat(self.lock_path.name, dir_fd=self._directory_descriptor,
                                    follow_symlinks=False)
            except FileNotFoundError:
                inspected = None
            if inspected is not None and (
                    not stat.S_ISREG(inspected.st_mode) or inspected.st_nlink != 1
                    or inspected.st_uid != os.geteuid()):
                raise ConfigLockError("Configuration lock entry is unsafe; review lock storage.")
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if inspected is None:
                flags |= os.O_CREAT | os.O_EXCL
            try:
                self._lock_descriptor = os.open(
                    self.lock_path.name, flags, FILE_MODE, dir_fd=self._directory_descriptor,
                )
            except FileExistsError:
                # Another cooperating first writer created the persistent lock.
                if inspected is not None:
                    raise
                inspected = os.stat(self.lock_path.name, dir_fd=self._directory_descriptor,
                                    follow_symlinks=False)
                self._lock_descriptor = os.open(
                    self.lock_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=self._directory_descriptor,
                )
            opened = self._verify_lock_file()
            if inspected is not None and (inspected.st_dev, inspected.st_ino) != (
                    opened.st_dev, opened.st_ino):
                raise ConfigLockError("Configuration lock changed while opening; retry after reviewing storage.")
            while True:
                self._verify_lock_file()
                try:
                    fcntl.flock(self._lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._lock_acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ConfigLockTimeoutError(
                            "Timed out waiting for the configuration persistence lock."
                        ) from None
                    time.sleep(min(0.05, remaining))
            opened = self._verify_lock_file()
            if stat.S_IMODE(opened.st_mode) != FILE_MODE:
                os.fchmod(self._lock_descriptor, FILE_MODE)
            self.verify_lock()
            return self
        except BaseException as exc:
            # Close both descriptors on validation, timeout and interruption.
            try:
                self._release_lock()
            except ConfigLockError:
                pass  # Preserve the original failure after attempting all closes.
            if isinstance(exc, OSError):
                raise ConfigLockError(
                    "Configuration lock could not be safely acquired; review lock storage."
                ) from None
            raise

    def verify_lock(self):
        """Check held lock identity before a protected operation.

        The configured directory and its ancestors are trusted. These checks
        detect identity loss; they cannot exclude an actor allowed to replace
        directory entries arbitrarily. No directory ownership policy is added.
        """
        if not self._lock_acquired:
            raise ConfigLockError("Configuration transaction lock is not held.")
        try:
            if stat.S_IMODE(self._verify_lock_file().st_mode) != FILE_MODE:
                raise ConfigLockError("Configuration lock permissions changed; review lock storage.")
        except (OSError, ConfigLockError):
            try:
                self._release_lock()
            except ConfigLockError:
                pass
            raise ConfigLockError(
                "Configuration lock identity or permissions changed; review lock storage."
            ) from None

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self.verify_lock()
        finally:
            self._release_lock()

    def read_text(self):
        """Read the active configuration while retaining the transaction lock."""

        self.verify_lock()
        try:
            content, self._active_identity = read_active_text(
                self.config_path, directory=self._directory_descriptor, with_identity=True,
            )
            self.verify_lock()
            return content
        except (OSError, UnicodeError, ActiveFileError) as exc:
            raise ConfigReadError(
                "The active configuration could not be read."
            ) from exc

    def write(
        self,
        config,
        *,
        rendered_content=None,
    ):
        """Serialize and atomically replace the target while holding this lock."""

        self.verify_lock()

        content = _serialize_config(config, rendered_content)
        self.verify_lock()
        directory = os.dup(self._directory_descriptor)
        try:
            before = inspect_active(self.config_path, directory=directory, absent=True)
            if self._active_identity is not None and (
                    before is None or (before.st_dev, before.st_ino) != self._active_identity):
                raise ActiveFileError("Active file changed after transaction read.")
            temporary_path, temporary_identity = _write_temporary_file(self.config_path, content, directory)
            try:
                self.verify_lock()
                current = inspect_active(self.config_path, directory=directory, absent=True)
                if (None if before is None else (before.st_dev, before.st_ino)) != (
                        None if current is None else (current.st_dev, current.st_ino)):
                    raise ActiveFileError("Active file identity changed before replacement.")
                with active_descriptor(temporary_path, directory=directory) as temporary_fd:
                    opened = os.fstat(temporary_fd)
                    if (opened.st_dev, opened.st_ino) != (temporary_identity.st_dev, temporary_identity.st_ino):
                        raise ActiveFileError("Temporary configuration identity changed.")
                    if stat.S_IMODE(opened.st_mode) != FILE_MODE:
                        raise ActiveFileError('Temporary configuration permissions changed.')
                os.replace(temporary_path.name, self.config_path.name,
                           src_dir_fd=directory, dst_dir_fd=directory)
            except (OSError, ConfigLockError, ActiveFileError) as exc:
                try:
                    entry = os.stat(temporary_path.name, dir_fd=directory, follow_symlinks=False)
                    if (entry.st_dev, entry.st_ino) == (temporary_identity.st_dev, temporary_identity.st_ino):
                        os.unlink(temporary_path.name, dir_fd=directory)
                except OSError:
                    pass
                if isinstance(exc, ConfigLockError):
                    raise
                raise ConfigWriteError(
                    "The active configuration could not be atomically replaced."
                ) from exc

            installed = inspect_active(self.config_path, directory=directory)
            if (installed.st_dev, installed.st_ino) != (temporary_identity.st_dev, temporary_identity.st_ino):
                raise ActiveFileError('Active file identity changed after replacement.')
            self._active_identity = (installed.st_dev, installed.st_ino)
            _fsync_directory(directory)
            self.verify_lock()

            return ConfigPersistenceResult(self.config_path)
        finally:
            os.close(directory)


def persist_config(
    config,
    config_path,
    *,
    lock_timeout=DEFAULT_LOCK_TIMEOUT_SECONDS,
    rendered_content=None,
):
    """Persist a prepared mapping through one complete locked transaction."""

    with ConfigPersistenceTransaction(config_path, lock_timeout) as transaction:
        return transaction.write(
            config,
            rendered_content=rendered_content,
        )
