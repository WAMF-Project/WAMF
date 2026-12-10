#!/bin/sh
# Upgrade only the selected interpreter's installer before WAMF dependencies.
set -eu

if [ "$#" -ne 1 ]; then
    printf 'Usage: sh scripts/bootstrap-pip.sh /path/to/venv/bin/python\n' >&2
    exit 2
fi

bootstrap_python=$1
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
constraints="$script_dir/../constraints-tooling.txt"

# Disable inherited pip configuration and index overrides for this tooling step.
# --isolated ignores PIP_* options; PIP_CONFIG_FILE disables config-file loading.
if ! PIP_CONFIG_FILE=/dev/null "$bootstrap_python" -m pip \
    --isolated --disable-pip-version-check install \
    --index-url https://pypi.org/simple \
    --only-binary=:all: --no-deps --no-cache-dir --upgrade \
    --constraint "$constraints" pip; then
    printf 'pip bootstrap failed; WAMF dependencies must not be installed.\n' >&2
    exit 1
fi

if ! "$bootstrap_python" - "$constraints" <<'PY'
import importlib.metadata
from pathlib import Path
import sys

pins = [line.strip().split("==", 1)[1]
        for line in Path(sys.argv[1]).read_text().splitlines()
        if line.strip().startswith("pip==")]
actual = importlib.metadata.version("pip")
if len(pins) != 1 or actual != pins[0]:
    raise SystemExit(f"pip version verification failed: expected {pins}, found {actual}")
print(f"Verified pip {actual} for {sys.executable}")
PY
then
    printf 'pip bootstrap verification failed; WAMF dependencies must not be installed.\n' >&2
    exit 1
fi
