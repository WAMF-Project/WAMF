#!/bin/bash
# Shared, redacted repository scans; deliberately excludes ignored host configuration.
set -euo pipefail
if [[ $# != 1 || ( $1 != tracked && $1 != history ) ]]; then
    printf 'Usage: GITLEAKS=/path/to/gitleaks bash scripts/scan-secrets.sh tracked|history\n' >&2
    exit 2
fi
mode=$1
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=gitleaks-release.env
source "$script_dir/gitleaks-release.env"
repo_root=$(git rev-parse --show-toplevel)
cd -- "$repo_root"
scanner=$(command -v "${GITLEAKS:-gitleaks}") || {
    printf 'Gitleaks is unavailable. See docs/secret-scanning.md and set GITLEAKS=/path/to/gitleaks.\n' >&2
    exit 2
}
actual_version=$("$scanner" version)
if [[ $actual_version != "$GITLEAKS_VERSION" ]]; then
    printf 'Gitleaks version mismatch: expected %s, found %s. Use scripts/install-gitleaks.sh.\n' "$GITLEAKS_VERSION" "$actual_version" >&2
    exit 2
fi
common=(--config "$repo_root/.gitleaks.toml" --gitleaks-ignore-path "$repo_root/.gitleaksignore"
    --redact=100 --no-banner --no-color --ignore-gitleaks-allow --timeout 300 --exit-code 10
    --report-format template --report-template "$script_dir/gitleaks-metadata.tmpl" --report-path -)
temporary=
trap 'if [[ -n $temporary ]]; then rm -rf -- "$temporary"; fi' EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
if [[ $mode == tracked ]]; then
    temporary=$(mktemp -d)
    mkdir -- "$temporary/tree"
    git ls-files -z --cached > "$temporary/files"
    while IFS= read -r -d '' file; do
        # Reject symlinks in any component, so a snapshot cannot follow host storage.
        component=$file
        while [[ $component != . ]]; do
            if [[ -L $component ]]; then
                printf 'Tracked symlink requires explicit review: %s\n' "$file" >&2
                exit 2
            fi
            component=$(dirname -- "$component")
        done
        if [[ ! -e $file ]]; then continue; fi # Deleted working-tree file.
        if [[ ! -f $file ]]; then
            printf 'Tracked non-regular file requires explicit review: %s\n' "$file" >&2
            exit 2
        fi
        mkdir -p -- "$temporary/tree/$(dirname -- "$file")"
        cp -- "$file" "$temporary/tree/$file"
    done < "$temporary/files"
    arguments=(dir "${common[@]}" "$temporary/tree")
else
    if [[ $(git rev-parse --is-shallow-repository) != false ]]; then
        printf 'History scanning requires a full checkout (fetch-depth: 0).\n' >&2
        exit 2
    fi
    arguments=(git "${common[@]}" '--log-opts=--all --full-history -m' "$repo_root")
fi
printf 'Scanning %s with Gitleaks %s (%s)\n' "$mode" "$actual_version" "$scanner"
if "$scanner" "${arguments[@]}"; then
    exit 0
else
    status=$?
    printf 'Gitleaks %s scan failed (status %s). Review the redacted diagnostics; findings and execution errors must be resolved.\n' "$mode" "$status" >&2
    exit "$status"
fi
