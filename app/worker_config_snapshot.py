"""Private configuration snapshots for the native worker bootstrap."""

import os
import stat
from contextlib import contextmanager

import yaml

_NAME = 'wamf-worker-config'
_TUPLE_TAG = '!wamf-tuple'


class _SnapshotDumper(yaml.SafeDumper):
    pass


class _SnapshotLoader(yaml.SafeLoader):
    pass


def _represent_tuple(dumper, value):
    return dumper.represent_sequence(_TUPLE_TAG, value)


def _construct_tuple(loader, node):
    return tuple(loader.construct_sequence(node))


def _represent_integer(dumper, value):
    # The canonical YAML loader accepts hexadecimal integers of any size.
    return dumper.represent_scalar('tag:yaml.org,2002:int', hex(value))


_SnapshotDumper.add_representer(tuple, _represent_tuple)
_SnapshotDumper.add_representer(int, _represent_integer)
_SnapshotLoader.add_constructor(_TUPLE_TAG, _construct_tuple)


@contextmanager
def open_snapshot(config):
    """Own the Core copy until the intended worker has been created."""
    try:
        encoded = yaml.dump(config, Dumper=_SnapshotDumper, sort_keys=False).encode('utf-8')
    except (TypeError, ValueError, RecursionError, yaml.YAMLError):
        raise RuntimeError('Invalid native worker configuration') from None
    fd = os.memfd_create(_NAME, os.MFD_CLOEXEC)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'wb', closefd=False) as snapshot:
            snapshot.write(encoded)
        yield fd, len(encoded)
    finally:
        os.close(fd)


def read_snapshot(snapshot, expected_size):
    fd = snapshot.fileno()
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 0
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
            or os.readlink(f'/proc/self/fd/{fd}') != f'/memfd:{_NAME} (deleted)'
            or expected_size <= 0 or info.st_size != expected_size):
        raise ValueError('Invalid worker snapshot descriptor')
    snapshot.seek(0)
    encoded = snapshot.read(expected_size + 1)
    if len(encoded) != expected_size:
        raise ValueError('Invalid worker snapshot size')
    try:
        config = yaml.load(encoded.decode('utf-8'), Loader=_SnapshotLoader)
    except (yaml.YAMLError, ValueError, AttributeError, LookupError, TypeError, OverflowError):
        raise ValueError('Invalid worker snapshot YAML') from None
    if type(config) is not dict:
        raise ValueError('Invalid worker snapshot configuration')
    return config
