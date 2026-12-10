"""Active YAML entry validation within a trusted configuration directory.

Parent aliases are supported; final entries must be owned, single-link regular
files. Directory writers and ancestors are trusted, as for persistence locks.
"""
import os
import stat
from contextlib import contextmanager
from pathlib import Path


class ActiveFileError(ValueError):
    """An active YAML entry could not be safely accessed."""


def resolve_active_path(path):
    path = Path(path).expanduser()
    return path.parent.resolve() / path.name


def _label(path):
    return 'secrets' if Path(path).name == 'secrets.yml' else 'configuration'


def validate_entry(path, info):
    label = _label(path)
    if stat.S_ISLNK(info.st_mode):
        if label == 'configuration':
            raise ActiveFileError(
                'Active configuration file is a symbolic link. Set WHOSATMYFEEDER_CONFIG '
                'to the fully resolved regular target path and review the adjacent '
                'secrets.yml, locks and recovery directory before restarting.'
            )
        raise ActiveFileError(
            'Active secrets file is a symbolic link. Arrange for a regular, appropriately '
            'owned and protected secrets.yml in the authoritative configuration directory.'
        )
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ActiveFileError(
            f'Active {label} file is unsafe; require a regular, single-link file owned by the WAMF user.'
        )


def inspect_active(path, *, directory=None, absent=False):
    try:
        info = os.stat(Path(path).name if directory is not None else path,
                       dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        if absent:
            return None
        raise ActiveFileError(f'Active {_label(path)} file disappeared or is missing.') from None
    except OSError:
        raise ActiveFileError(f'Active {_label(path)} file could not be inspected.') from None
    validate_entry(path, info)
    return info


def _same(left, right):
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def verify_directory(path, directory):
    try:
        if not _same(os.fstat(directory), os.stat(Path(path).parent, follow_symlinks=False)):
            raise ActiveFileError('Active configuration directory identity changed.')
    except OSError:
        raise ActiveFileError('Active configuration directory could not be verified.') from None


@contextmanager
def active_descriptor(path, *, directory=None, absent=False):
    path = resolve_active_path(path) if directory is None else Path(path)
    owns_directory = directory is None
    descriptor = None
    try:
        if owns_directory:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        verify_directory(path, directory)
        inspected = inspect_active(path, directory=directory, absent=absent)
        if inspected is None:
            yield None
            verify_directory(path, directory)
            if inspect_active(path, directory=directory, absent=True) is not None:
                raise ActiveFileError('Active file appeared during inspection.')
            return
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=directory)
        opened = os.fstat(descriptor)
        validate_entry(path, opened)
        if not _same(inspected, opened):
            raise ActiveFileError('Active file identity changed while opening.')
        yield descriptor
        after = os.fstat(descriptor)
        validate_entry(path, after)
        current = inspect_active(path, directory=directory)
        if not _same(opened, current) or not _same(opened, after):
            raise ActiveFileError('Active file identity changed during access.')
        verify_directory(path, directory)
    except OSError:
        raise ActiveFileError(f'Active {_label(path)} file could not be safely accessed.') from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if owns_directory and directory is not None:
            os.close(directory)


def read_active_text(path, *, directory=None, absent=False, with_identity=False):
    with active_descriptor(path, directory=directory, absent=absent) as descriptor:
        if descriptor is None:
            return None
        before = os.fstat(descriptor)
        try:
            with os.fdopen(descriptor, 'r', encoding='utf-8', closefd=False) as stream:
                text = stream.read()
        except UnicodeError:
            raise ActiveFileError('Active YAML file is not valid UTF-8.') from None
        after = os.fstat(descriptor)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ActiveFileError('Active file changed while reading.')
        return (text, (before.st_dev, before.st_ino)) if with_identity else text


def protect_active(path, *, directory=None):
    with active_descriptor(path, directory=directory) as descriptor:
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
            os.fchmod(descriptor, 0o600)
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o600:
            raise ActiveFileError('Active file could not be protected with mode 0600.')
