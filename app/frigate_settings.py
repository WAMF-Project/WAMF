"""Validated Frigate download policy shared by configuration and runtime clients."""

from collections.abc import Mapping

DEFAULT_CLIP_DOWNLOAD_LIMIT_MIB = 64
MIN_CLIP_DOWNLOAD_LIMIT_MIB = 1
MAX_CLIP_DOWNLOAD_LIMIT_MIB = 512
CLIP_DOWNLOAD_LIMIT_MESSAGE = (
    f'must be an integer from {MIN_CLIP_DOWNLOAD_LIMIT_MIB} to {MAX_CLIP_DOWNLOAD_LIMIT_MIB} MiB'
)


def clip_download_limit_bytes(frigate=None):
    """Resolve the optional integer MiB setting without coercion or mutation."""
    if frigate is None:
        frigate = {}
    if not isinstance(frigate, Mapping):
        raise TypeError('frigate must be a YAML mapping')
    value = frigate.get('clip_download_limit_mib', DEFAULT_CLIP_DOWNLOAD_LIMIT_MIB)
    if type(value) is not int or not MIN_CLIP_DOWNLOAD_LIMIT_MIB <= value <= MAX_CLIP_DOWNLOAD_LIMIT_MIB:
        raise ValueError(f'frigate.clip_download_limit_mib {CLIP_DOWNLOAD_LIMIT_MESSAGE}')
    return value * 1024 * 1024
