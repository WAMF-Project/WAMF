#!/bin/sh
# Install the checksum-verified external scanner into an explicitly chosen directory.
set -eu
if [ "$#" -ne 1 ]; then
    printf 'Usage: sh scripts/install-gitleaks.sh /user-owned/tool-directory\n' >&2
    exit 2
fi
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$script_dir/gitleaks-release.env"
case "$(uname -s):$(uname -m)" in
    Linux:x86_64) ;;
    *) printf 'No verified Gitleaks distribution is declared for this platform.\n' >&2; exit 2 ;;
esac
destination=$1
case "$destination" in
    /*) ;;
    *) printf 'Choose an absolute, user-owned tool directory.\n' >&2; exit 2 ;;
esac
case "$destination" in
    /|/usr|/usr/*|/bin|/bin/*|/sbin|/sbin/*|/lib|/lib/*|/etc|/etc/*)
        printf 'Refusing a system-managed installation location.\n' >&2; exit 2 ;;
esac
if [ -e "$destination/gitleaks" ] || [ -L "$destination/gitleaks" ]; then
    printf 'Gitleaks destination already exists; choose a new tool directory.\n' >&2
    exit 2
fi
temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT
trap 'exit 1' HUP INT TERM
archive="gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 15 --max-time 120 --retry 2 \
    "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/${archive}" \
    -o "$temporary/$archive"
printf '%s  %s\n' "$GITLEAKS_LINUX_X64_SHA256" "$temporary/$archive" | sha256sum --check -
tar -xzf "$temporary/$archive" -C "$temporary" gitleaks
if [ "$("$temporary/gitleaks" version)" != "$GITLEAKS_VERSION" ]; then
    printf 'Verified archive returned an unexpected Gitleaks version.\n' >&2
    exit 2
fi
mkdir -p -- "$destination"
install -m 0755 "$temporary/gitleaks" "$destination/gitleaks"
printf 'Installed verified Gitleaks %s at %s/gitleaks\n' "$GITLEAKS_VERSION" "$destination"
