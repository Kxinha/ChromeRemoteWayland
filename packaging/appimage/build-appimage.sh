#!/bin/sh
# Build a real Type-2 x86_64 AppImage using squashfs-tools + official AppImage type2-runtime.
# Intended to be run inside a Debian Bookworm container so portal-monitor.so and crd-tray
# link against glibc 2.36 for broad cross-distro compatibility.
# Usage: build-appimage.sh <SRC_DIR> <VERSION> <OUT_DIR> [RUNTIME_PATH]
set -eu

SRC_DIR="$1"
VERSION="$2"
OUT_DIR="$3"
RUNTIME_PATH="${4:-}"
OUT_IMG="${OUT_DIR}/ChromeRemoteWayland-${VERSION}-x86_64.AppImage"

WORK=$(mktemp -d "${TMPDIR:-/tmp}/crd-appimage-build.XXXXXX")
trap 'rm -rf "$WORK"' EXIT INT TERM

APPDIR="${WORK}/ChromeRemoteWayland.AppDir"
LIB="${APPDIR}/usr/lib/chrome-remote-wayland"
mkdir -p "${LIB}/icons"

# Compile portal-monitor.so and ultra-light crd-tray against container glibc/glib2/pipewire/libsystemd
# shellcheck disable=SC2046
cc -Wall -Wextra -Werror -O2 -fPIC -shared \
    "${SRC_DIR}/portal-monitor.c" -o "${LIB}/portal-monitor.so" \
    -Wl,--no-as-needed $(pkg-config --cflags --libs gio-unix-2.0 libpipewire-0.3) -ldl
chmod 0755 "${LIB}/portal-monitor.so"

# shellcheck disable=SC2046
cc -Wall -Wextra -Werror -O2 \
    "${SRC_DIR}/tray-daemon.c" -o "${LIB}/crd-tray" \
    $(pkg-config --cflags --libs gio-unix-2.0 libsystemd)
chmod 0755 "${LIB}/crd-tray"

for f in \
    launch.py watchdog.py host_manager.py tray.py cli.py install.py portal-monitor.c tray-daemon.c \
    app-local.crd.WaylandMonitor.service crd-wayland-watchdog.service \
    crd-wayland-watchdog.timer crd-wayland-tray.service \
    local.crd.WaylandMonitor.desktop chrome-remote-wayland-tray.desktop \
    LICENSE README.md CHANGELOG.md CREDITS.md
do
    if [ -f "${SRC_DIR}/${f}" ]; then
        install -m 0644 "${SRC_DIR}/${f}" "${LIB}/${f}"
    fi
done
chmod 0755 "${LIB}/launch.py" "${LIB}/watchdog.py" "${LIB}/host_manager.py" \
    "${LIB}/tray.py" "${LIB}/cli.py" "${LIB}/install.py"

for icon in "${SRC_DIR}/icons"/*.svg; do
    install -m 0644 "$icon" "${LIB}/icons/$(basename "$icon")"
done

install -m 0755 "${SRC_DIR}/packaging/appimage/AppRun" "${APPDIR}/AppRun"
install -m 0644 "${SRC_DIR}/icons/crd-wayland-online.svg" "${APPDIR}/crd-wayland-online.svg"
ln -sf crd-wayland-online.svg "${APPDIR}/.DirIcon"

cat > "${APPDIR}/chrome-remote-wayland.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=ChromeRemoteWayland
Comment=Manage Chrome Remote Desktop on KDE Plasma and GNOME Wayland
Icon=crd-wayland-online
Exec=AppRun
Terminal=false
Categories=Network;RemoteAccess;
X-AppImage-Version=${VERSION}
EOF

if [ -z "$RUNTIME_PATH" ] || [ ! -f "$RUNTIME_PATH" ]; then
    RUNTIME_PATH="${WORK}/runtime-x86_64"
    echo "Downloading official AppImage Type-2 runtime..."
    curl -fsSL "https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-x86_64" -o "$RUNTIME_PATH"
fi

mksquashfs "$APPDIR" "${WORK}/app.squashfs" -root-owned -noappend -comp gzip -quiet >/dev/null
mkdir -p "$OUT_DIR"
cat "$RUNTIME_PATH" "${WORK}/app.squashfs" > "$OUT_IMG"
chmod 0755 "$OUT_IMG"
echo "Built: $OUT_IMG ($(du -h "$OUT_IMG" | awk '{print $1}'))"
