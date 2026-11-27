#!/bin/sh
# One-line installer for ChromeRemoteWayland (Arch Linux + KDE Plasma Wayland).
# Inspect this script before running:
#   curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh
#
# Environment variables (optional):
#   CRD_SOURCE=github|gitlab   Download source (default: github)
#   CRD_VERSION=v1.1.0         Pin a specific release tag (default: latest release)
#   CRD_DRY_RUN=1              Download, verify checksum, extract, and exit without installing
set -eu

GH_REPO="Kxinha/ChromeRemoteWayland"
GL_REPO="kxinha/ChromeRemoteWayland"
SOURCE="${CRD_SOURCE:-github}"
VERSION="${CRD_VERSION:-}"

die() {
    printf 'Error: %s\n' "$1" >&2
    exit 1
}

if [ "$(id -u)" -eq 0 ]; then
    die "Run as your normal desktop user, not root."
fi

for cmd in curl tar python3; do
    command -v "$cmd" >/dev/null 2>&1 || die "Missing required command: $cmd"
done

resolve_latest_tag() {
    case "$1" in
        github)
            url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/${GH_REPO}/releases/latest")
            ;;
        gitlab)
            url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://gitlab.com/${GL_REPO}/-/releases/permalink/latest")
            ;;
        *)
            die "Unsupported CRD_SOURCE '$1' (expected 'github' or 'gitlab')."
            ;;
    esac
    printf '%s\n' "${url##*/}"
}

if [ -z "$VERSION" ]; then
    VERSION=$(resolve_latest_tag "$SOURCE")
fi

case "$VERSION" in
    v[0-9]*) ;;
    *) die "Could not resolve a valid release tag (got: '$VERSION'). Try setting CRD_VERSION=v1.1.0." ;;
esac

VER_NUM="${VERSION#v}"
ARCHIVE="ChromeRemoteWayland-${VER_NUM}.tar.gz"
CHECKSUM="${ARCHIVE}.sha256"

case "$SOURCE" in
    github)
        BASE_URL="https://github.com/${GH_REPO}/releases/download/${VERSION}"
        ;;
    gitlab)
        BASE_URL="https://gitlab.com/${GL_REPO}/-/releases/${VERSION}/downloads"
        ;;
    *)
        die "Unsupported CRD_SOURCE '$SOURCE' (expected 'github' or 'gitlab')."
        ;;
esac

TMPDIR=$(mktemp -d "${TMPDIR:-/tmp}/crd-wayland-bootstrap.XXXXXX")
trap 'rm -rf "$TMPDIR"' EXIT INT TERM

printf 'Downloading ChromeRemoteWayland %s from %s...\n' "$VERSION" "$SOURCE"
curl -fsSL "${BASE_URL}/${ARCHIVE}" -o "${TMPDIR}/${ARCHIVE}"
curl -fsSL "${BASE_URL}/${CHECKSUM}" -o "${TMPDIR}/${CHECKSUM}"

if command -v sha256sum >/dev/null 2>&1; then
    printf 'Verifying SHA-256 checksum...\n'
    (cd "$TMPDIR" && sha256sum -c "$CHECKSUM")
fi

tar -xzf "${TMPDIR}/${ARCHIVE}" -C "$TMPDIR"
SRC_DIR="${TMPDIR}/ChromeRemoteWayland-${VER_NUM}"
[ -f "${SRC_DIR}/install.py" ] || die "Extracted archive did not contain install.py."

# For first-time users who have not registered with Google yet, automatically
# open the guided tray wizard unless another mode flag was explicitly passed.
AUTO_UNREGISTERED=1
for arg in "$@"; do
    case "$arg" in
        --allow-unregistered|--uninstall|--status|--host-config|--host-config=*|-h|--help)
            AUTO_UNREGISTERED=0
            ;;
    esac
done

if [ "$AUTO_UNREGISTERED" -eq 1 ]; then
    HAS_HOST=0
    for f in "${HOME}/.config/chrome-remote-desktop"/host#*.json; do
        if [ -f "$f" ]; then
            HAS_HOST=1
            break
        fi
    done
    if [ "$HAS_HOST" -eq 0 ]; then
        set -- --allow-unregistered "$@"
    fi
fi

if [ "${CRD_DRY_RUN:-0}" = "1" ]; then
    printf 'Dry run OK: verified %s (%s) -> would run: python3 %s/install.py' "$VERSION" "$SOURCE" "$SRC_DIR"
    for arg in "$@"; do
        printf ' %s' "$arg"
    done
    printf '\n'
    exit 0
fi

exec python3 "${SRC_DIR}/install.py" "$@"
