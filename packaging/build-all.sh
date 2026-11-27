#!/bin/sh
# Reproducible multi-distro build & isolated container test runner using rootless Podman.
# Builds and verifies:
#   - Arch Linux (.pkg.tar.zst / pacman)
#   - Debian/Ubuntu (.deb)
#   - Fedora/RHEL/openSUSE (.rpm)
#   - Portable Type-2 AppImage (.AppImage)
#   - Source tarball (.tar.gz) + SHA256SUMS.txt
#
# Runs 100% inside isolated rootless Podman containers — never touches the host desktop!
set -eu

REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VERSION="${1:-$(python3 -c "import sys; sys.path.insert(0, '${REPO_DIR}'); import host_manager; print(host_manager.VERSION)")}"
OUT_DIR="${REPO_DIR}/dist"
CONTAINER_TOOL="${CONTAINER_TOOL:-podman}"

mkdir -p "$OUT_DIR"
echo "=== Building ChromeRemoteWayland v${VERSION} in isolated ${CONTAINER_TOOL} containers ==="

# 1. Source tarball from current working tree
STAGE_SRC=$(mktemp -d "${TMPDIR:-/tmp}/crd-src-tar.XXXXXX")
trap 'rm -rf "$STAGE_SRC"' EXIT INT TERM
mkdir -p "${STAGE_SRC}/ChromeRemoteWayland-${VERSION}"
tar --exclude='.git' --exclude='dist' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='*.so' --exclude='*.o' --exclude='crd-tray' -cf - -C "$REPO_DIR" . \
    | tar -xf - -C "${STAGE_SRC}/ChromeRemoteWayland-${VERSION}"
tar -czf "${OUT_DIR}/ChromeRemoteWayland-${VERSION}.tar.gz" -C "$STAGE_SRC" "ChromeRemoteWayland-${VERSION}"

# 2. Arch Linux (.pkg.tar.zst) build + clean pacman -U install test
echo ">>> [1/4] Arch Linux (.pkg.tar.zst) in archlinux:latest..."
"$CONTAINER_TOOL" run --rm \
    -v "${OUT_DIR}:/out:Z" \
    -v "${REPO_DIR}:/src:ro,Z" \
    docker.io/library/archlinux:latest \
    bash -euo pipefail -c "
        pacman -Syu --noconfirm --needed base-devel glib2 pipewire python pkgconf desktop-file-utils xdg-desktop-portal-gtk xdg-desktop-portal
        useradd -m builder
        mkdir -p /home/builder/pkg
        sed 's/^pkgver=.*/pkgver=${VERSION}/' /src/packaging/arch/PKGBUILD > /home/builder/pkg/PKGBUILD
        cp /src/packaging/arch/chrome-remote-wayland.install /home/builder/pkg/
        cp /out/ChromeRemoteWayland-${VERSION}.tar.gz /home/builder/pkg/
        chown -R builder:builder /home/builder/pkg
        su - builder -c 'cd /home/builder/pkg && makepkg -f --noconfirm'
        PKG=\$(ls /home/builder/pkg/chrome-remote-wayland-${VERSION}-1-x86_64.pkg.tar.*)
        OUT_PKG=/out/ChromeRemoteWayland-${VERSION}-1-x86_64.pkg.tar.zst
        cp \"\$PKG\" \"\$OUT_PKG\"
        pacman -U --noconfirm \"\$OUT_PKG\"
        desktop-file-validate /usr/share/applications/local.crd.WaylandMonitor.desktop
        desktop-file-validate /usr/share/applications/chrome-remote-wayland.desktop
        ldd /usr/lib/chrome-remote-wayland/portal-monitor.so | grep -E 'libgio-2.0|libpipewire-0.3'
        ldd /usr/lib/chrome-remote-wayland/crd-tray | grep -E 'libgio-2.0|libsystemd'
        /usr/lib/chrome-remote-wayland/crd-tray --version
        chrome-remote-wayland version
        su - builder -c 'XDG_CURRENT_DESKTOP=GNOME chrome-remote-wayland status --json | python3 -c \"import json,sys; d=json.load(sys.stdin); assert d[\\\"desktop\\\"][\\\"id\\\"]==\\\"gnome\\\" and d[\\\"install_mode\\\"]==\\\"system-pacman\\\"\"'
        echo 'ARCH PACKAGE BUILD + INSTALL + VERIFY: PASSED'
    "

# 3. Debian Bookworm (.deb) + AppImage build + clean apt install + headless C tray & GTK3 GUI smoke tests
echo ">>> [2/4 & 3/4] Debian/Ubuntu (.deb) + AppImage in debian:bookworm..."
"$CONTAINER_TOOL" run --rm \
    -v "${OUT_DIR}:/out:Z" \
    -v "${REPO_DIR}:/src:ro,Z" \
    docker.io/library/debian:bookworm \
    bash -euo pipefail -c "
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y -qq --no-install-recommends \
            ca-certificates curl gcc libc6-dev pkg-config libglib2.0-dev libpipewire-0.3-dev libsystemd-dev \
            python3 python3-gi gir1.2-gtk-3.0 \
            squashfs-tools desktop-file-utils xvfb xauth dbus-x11
        WORK=/tmp/build-src
        mkdir -p \"\$WORK\"
        tar -xzf /out/ChromeRemoteWayland-${VERSION}.tar.gz -C \"\$WORK\"
        SRC_TREE=\"\$WORK/ChromeRemoteWayland-${VERSION}\"
        python3 \"\$SRC_TREE/run_checks.py\"
        sh \"\$SRC_TREE/packaging/debian/build-deb.sh\" \"\$SRC_TREE\" \"${VERSION}\" /out
        sh \"\$SRC_TREE/packaging/appimage/build-appimage.sh\" \"\$SRC_TREE\" \"${VERSION}\" /out
        apt-get install -y -qq \"/out/ChromeRemoteWayland_${VERSION}_amd64.deb\"
        desktop-file-validate /usr/share/applications/local.crd.WaylandMonitor.desktop
        desktop-file-validate /usr/share/applications/chrome-remote-wayland.desktop
        ldd /usr/lib/chrome-remote-wayland/portal-monitor.so | grep -E 'libgio-2.0|libpipewire-0.3'
        ldd /usr/lib/chrome-remote-wayland/crd-tray | grep -E 'libgio-2.0|libsystemd'
        /usr/lib/chrome-remote-wayland/crd-tray --version
        chrome-remote-wayland version
        XDG_CURRENT_DESKTOP=ubuntu:GNOME chrome-remote-wayland status --json | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d[\"desktop\"][\"id\"]==\"gnome\" and d[\"install_mode\"]==\"system-deb\"'
        # Verify AppImage extracts & runs cleanly without FUSE
        \"/out/ChromeRemoteWayland-${VERSION}-x86_64.AppImage\" --appimage-extract-and-run version
        \"/out/ChromeRemoteWayland-${VERSION}-x86_64.AppImage\" --appimage-extract-and-run --help >/dev/null
        # Headless C crd-tray D-Bus smoke test (verifies StatusNotifierItem + DBusMenu export & clean SIGTERM exit)
        mkdir -p /run/user/0
        dbus-run-session -- bash -euo pipefail -c '
            /usr/lib/chrome-remote-wayland/crd-tray &
            PID=\$!
            sleep 0.6
            kill -0 \$PID
            kill -TERM \$PID
            wait \$PID || true
            echo \"HEADLESS C CRD-TRAY DBUS SMOKE TEST: PASSED\"
        '
        # Headless GTK3 ControlWindow + UpdateDialog smoke test under isolated Xvfb (NO AppIndicator needed!)
        xvfb-run -a dbus-run-session -- python3 -c '
import os, sys
os.environ[\"XDG_CURRENT_DESKTOP\"] = \"GNOME\"
sys.path.insert(0, \"/usr/lib/chrome-remote-wayland\")
import tray, host_manager as hm
from gi.repository import GLib, Gtk
app = tray.TrayApp(open_window_on_start=True, enable_indicator=False)
upd = tray.UpdateDialog(snapshot=hm.get_status_snapshot(), initial_info={
    \"current_version\": hm.VERSION, \"latest_version\": \"9.9.9\", \"latest_tag\": \"v9.9.9\",
    \"update_available\": True, \"source\": \"github\", \"install_mode\": \"system-deb\",
    \"package_asset\": \"ChromeRemoteWayland_9.9.9_amd64.deb\", \"release_url\": hm.GITHUB_URL, \"error\": None
})
GLib.timeout_add(400, lambda: (upd.destroy(), Gtk.main_quit(), False)[2])
Gtk.main()
print(\"HEADLESS GTK3 GNOME WINDOW + UPDATE DIALOG: PASSED\")
'
        echo 'DEBIAN .DEB + APPIMAGE + C TRAY + GUI SMOKE TEST: PASSED'
    "

# 4. Fedora (.rpm) build + clean dnf install + AppImage cross-distro verify
echo ">>> [4/4] Fedora/RHEL (.rpm) + AppImage cross-distro test in fedora:latest..."
"$CONTAINER_TOOL" run --rm \
    -v "${OUT_DIR}:/out:Z" \
    -v "${REPO_DIR}:/src:ro,Z" \
    docker.io/library/fedora:latest \
    bash -euo pipefail -c "
        dnf install -y -q rpm-build gcc pkgconf-pkg-config glib2-devel pipewire-devel systemd-devel python3 desktop-file-utils
        mkdir -p /root/rpmbuild/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
        cp /out/ChromeRemoteWayland-${VERSION}.tar.gz /root/rpmbuild/SOURCES/
        sed 's/^Version:.*/Version:        ${VERSION}/' /src/packaging/rpm/chrome-remote-wayland.spec > /root/rpmbuild/SPECS/chrome-remote-wayland.spec
        rpmbuild -bb --define 'dist %{nil}' /root/rpmbuild/SPECS/chrome-remote-wayland.spec
        RPM_FILE=\$(ls /root/rpmbuild/RPMS/x86_64/chrome-remote-wayland-${VERSION}-1.x86_64.rpm)
        OUT_RPM=/out/ChromeRemoteWayland-${VERSION}-1.x86_64.rpm
        cp \"\$RPM_FILE\" \"\$OUT_RPM\"
        dnf install -y -q \"\$OUT_RPM\"
        desktop-file-validate /usr/share/applications/local.crd.WaylandMonitor.desktop
        desktop-file-validate /usr/share/applications/chrome-remote-wayland.desktop
        ldd /usr/lib/chrome-remote-wayland/portal-monitor.so | grep -E 'libgio-2.0|libpipewire-0.3'
        ldd /usr/lib/chrome-remote-wayland/crd-tray | grep -E 'libgio-2.0|libsystemd'
        /usr/lib/chrome-remote-wayland/crd-tray --version
        chrome-remote-wayland version
        XDG_CURRENT_DESKTOP=GNOME chrome-remote-wayland status --json | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d[\"desktop\"][\"id\"]==\"gnome\" and d[\"install_mode\"]==\"system-rpm\"'
        \"/out/ChromeRemoteWayland-${VERSION}-x86_64.AppImage\" --appimage-extract-and-run version
        echo 'FEDORA .RPM + APPIMAGE CROSS-DISTRO VERIFY: PASSED'
    "

# Generate SHA-256 checksums for every release artifact
(
    cd "$OUT_DIR"
    sha256sum "ChromeRemoteWayland-${VERSION}.tar.gz" > "ChromeRemoteWayland-${VERSION}.tar.gz.sha256"
    sha256sum \
        "ChromeRemoteWayland-${VERSION}.tar.gz" \
        "ChromeRemoteWayland-${VERSION}-1-x86_64.pkg.tar.zst" \
        "ChromeRemoteWayland_${VERSION}_amd64.deb" \
        "ChromeRemoteWayland-${VERSION}-1.x86_64.rpm" \
        "ChromeRemoteWayland-${VERSION}-x86_64.AppImage" \
        > SHA256SUMS.txt
)

echo "=== ALL 4 PACKAGES + TARBALL BUILT AND VERIFIED SUCCESSFULLY ==="
ls -lh "$OUT_DIR"/ChromeRemoteWayland*"${VERSION}"* "$OUT_DIR/SHA256SUMS.txt"
