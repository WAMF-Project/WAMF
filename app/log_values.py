"""Formatting for untrusted text included in diagnostic log messages."""


def log_value(value):
    """Keep printable text readable and render non-printing characters as escapes."""
    return ''.join(char if char.isprintable() else ascii(char)[1:-1] for char in str(value))
