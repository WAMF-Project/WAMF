"""Timeout policy for the existing optional Bridge notification integration."""

import math
from collections.abc import Mapping

BRIDGE_TIMEOUT_MESSAGE = 'must be a finite number greater than 0 and at most 10 seconds'


class BridgeSettingsError(ValueError):
    """An unusable existing Bridge configuration value."""


def bridge_timeout_seconds(settings):
    """Keep omission distinct from an explicitly invalid value, including null."""
    if not isinstance(settings, Mapping):
        raise BridgeSettingsError('bridge must be a YAML mapping')
    value = settings.get('timeout_seconds', 1)
    if (type(value) not in (int, float) or not 0 < value <= 10
            or not math.isfinite(value)):
        raise BridgeSettingsError(f'bridge.timeout_seconds: {BRIDGE_TIMEOUT_MESSAGE}')
    return value
