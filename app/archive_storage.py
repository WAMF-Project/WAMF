"""Small descriptor-relative primitives for WAMF-owned archive directories.

Configured roots (including mount/symlink aliases) are trusted. Descendants are
not followed. The existing media guard coordinates WAMF writers; permissions on
archive directories remain the boundary against uncooperative local writers.
"""

import logging
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
STAGING_PREFIX = '.wamf-archive-'
STAGING_PATTERN = re.compile(r'\.wamf-archive-[0-9a-f]{32}\.(?:jpg|mp4)\.part\Z')
STAGING_MAX_AGE_SECONDS = 24 * 60 * 60


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _creation_mode():
    # Linux is already required by WAMF's flock/no-follow lifecycle. Reading the
    # process umask avoids changing the process-global mask in a threaded app.
    try:
        with open('/proc/self/status', encoding='ascii') as status:
            for line in status:
                if line.startswith('Umask:'):
                    return 0o644 & ~int(line.split()[1], 8)
    except (OSError, ValueError):
        pass
    return 0o600


class ArchiveDirectory:
    def __init__(self, root):
        self.root = Path(root).absolute()
        self.fd = None

    def __enter__(self):
        self.resolved = self.root.resolve(strict=True)
        self.fd = os.open(self.resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.check()
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise
        return self

    def __exit__(self, *args):
        os.close(self.fd)
        self.fd = None

    def check(self):
        if self.root.resolve(strict=True) != self.resolved:
            raise OSError('Archive directory changed')
        current, opened = self.resolved.stat(), os.fstat(self.fd)
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError('Archive directory changed')

    @contextmanager
    def parent(self, path):
        path = Path(path).absolute()
        try:
            relative = path.relative_to(self.root)
        except ValueError:
            relative = path.relative_to(self.resolved)
        if not relative.parts or any(part in ('.', '..') for part in relative.parts):
            raise OSError('Unsafe archive path')
        with ExitStack() as stack:
            descriptor = self.fd
            for part in relative.parts[:-1]:
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                     dir_fd=descriptor)
                stack.callback(os.close, descriptor)
            yield descriptor, relative.name

    @staticmethod
    def entry(descriptor, name):
        try:
            return os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def valid(self, path, limit):
        try:
            with self.parent(path) as (parent, name):
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                try:
                    info = os.fstat(fd)
                    self.check()
                    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit
                finally:
                    os.close(fd)
        except (OSError, ValueError, RuntimeError):
            return False

    def unlink(self, path, *, expected=None):
        with self.parent(path) as (parent, name):
            info = self.entry(parent, name)
            if info is None:
                return False
            if not stat.S_ISREG(info.st_mode):
                raise OSError('Unsafe archive entry')
            if expected is not None and _identity(info) != _identity(expected):
                raise OSError('Archive entry changed')
            self.check()
            os.unlink(name, dir_fd=parent)
            return True

    def publish(self, filename, chunks, *, limit, stop=None):
        """Return only after replacement. A later directory-fsync error is a warning."""
        if Path(filename).name != filename or Path(filename).suffix not in ('.jpg', '.mp4'):
            raise ValueError('Invalid archive filename')
        self.check()
        previous = self.entry(self.fd, filename)
        if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
            raise OSError('Unsafe archive destination')
        staging = f'{STAGING_PREFIX}{secrets.token_hex(16)}{Path(filename).suffix}.part'
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=self.fd)
        owned = os.fstat(descriptor)
        try:
            os.fchmod(descriptor, 0o600)
            # Keep the owned inode pinned until name cleanup finishes, including
            # after the buffered stream closes and across atomic replacement.
            with os.fdopen(descriptor, 'wb', closefd=False) as stream:
                size = 0
                for chunk in chunks:
                    if stop is not None and stop.is_set():
                        raise OSError('Archive cancelled')
                    size += len(chunk)
                    if size > limit:
                        raise OSError('Archive exceeds limits')
                    stream.write(chunk)
                if not size or (stop is not None and stop.is_set()):
                    raise OSError('Empty or cancelled archive')
                stream.flush()
                mode = (0o600 | (previous.st_mode & 0o044)) if previous else _creation_mode()
                if previous is not None and previous.st_gid != os.fstat(stream.fileno()).st_gid:
                    os.fchown(stream.fileno(), -1, previous.st_gid)
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
                completed = os.fstat(stream.fileno())
            if stop is not None and stop.is_set():
                raise OSError('Archive cancelled')
            self.check()
            current = self.entry(self.fd, filename)
            if ((previous is None) != (current is None)
                    or (previous is not None and _identity(previous) != _identity(current))):
                raise OSError('Archive destination changed')
            staged = self.entry(self.fd, staging)
            if staged is None or _identity(staged) != _identity(completed) or staged.st_nlink != 1:
                raise OSError('Archive staging entry changed')
            os.replace(staging, filename, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            # Publication is committed. Never delete or report it as unpublished
            # because a filesystem cannot durably sync its directory afterwards.
            try:
                os.fsync(self.fd)
            except OSError:
                logger.warning('Archive published; directory synchronization failed; durability uncertain')
            return str(self.root / filename)
        finally:
            try:
                info = self.entry(self.fd, staging)
                if info is not None and (info.st_dev, info.st_ino) == (owned.st_dev, owned.st_ino):
                    os.unlink(staging, dir_fd=self.fd)
            except OSError:
                logger.warning('Owned archive staging file cleanup deferred to retention')
            finally:
                os.close(descriptor)


def stale_staging(info, now):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022
            and now - max(info.st_mtime, info.st_ctime) >= STAGING_MAX_AGE_SECONDS)
