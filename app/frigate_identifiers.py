"""Validation for Frigate identifiers used in paths and archive names."""

import re


def valid_identifier(value, *, allow_dot_segments=False):
    """Check the existing ASCII identifier grammar without normalizing input."""
    return (isinstance(value, str)
            and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value) is not None
            and (allow_dot_segments or value not in ('.', '..')))
