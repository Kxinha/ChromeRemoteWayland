#!/bin/sh
# Build a real Debian/Ubuntu .deb package from a ChromeRemoteWayland source directory.
# Usage: build-deb.sh <SRC_DIR> <VERSION> <OUT_DIR>
set -eu

SRC_DIR="$1"
VERSION="$2"
OUT_DIR="$3"
ARCH="amd64"
PKG_NAME="chrome-remote-wayland"
OUT_DEB="${OUT_DIR}/ChromeRemoteWayland_${VERSION}_${ARCH}.deb"

STAGE=$(mktemp -d "${TMPDIR:-/tmp}/crd-deb-stage.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT INT TERM

sh "${SRC_DIR}/packaging/stage-system-tree.sh" "$SRC_DIR" "$STAGE" 0

mkdir -p "${STAGE}/DEBIAN"
INSTALLED_KB=$(du -sk "${STAGE}/usr" | awk '{print $1}')

cat > "${STAGE}/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}-1
Section: net
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_KB}
Maintainer: Kxinha <110578985+Kxinha@users.noreply.github.com>
Homepage: https://github.com/Kxinha/ChromeRemoteWayland
Depends: libc6, libglib2.0-0 | libglib2.0-0t64, libpipewire-0.3-0 | libpipewire-0.3-0t64, libsystemd0, python3, systemd, xdg-desktop-portal
Recommends: python3-pyqt6 | python3-pyside6.qtwidgets, pulseaudio-utils
Suggests: chrome-remote-desktop, xdg-desktop-portal-kde, xdg-desktop-portal-gnome
Description: Chrome Remote Desktop on KDE Plasma & GNOME Wayland
 Share your existing KDE Plasma Wayland or GNOME Wayland physical desktop
 through Google Chrome Remote Desktop with multi-monitor PipeWire deadlock
 protection, resize-to-fit protection, a 60s self-healing watchdog, live
 remote client presence, built-in update checks, and an ultra-light C tray
 daemon with an on-demand Qt 6 Control Center.
 .
 Built upon Nyvrane/crd-wayland-monitor (MIT License).
EOF

cat > "${STAGE}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if [ "$1" = "configure" ]; then
    echo "ChromeRemoteWayland installed!"
    echo "Run as your KDE/GNOME desktop user (NOT root):"
    echo "  chrome-remote-wayland enable"
    echo "  chrome-remote-wayland window"
fi
EOF
chmod 0755 "${STAGE}/DEBIAN/postinst"

cat > "${STAGE}/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
EOF
chmod 0755 "${STAGE}/DEBIAN/postrm"

mkdir -p "$OUT_DIR"
dpkg-deb --build --root-owner-group "$STAGE" "$OUT_DEB"
echo "Built: $OUT_DEB"
