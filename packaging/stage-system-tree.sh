#!/bin/sh
# Shared system-package staging helper for Arch (.pkg.tar.zst), Debian (.deb), and Fedora (.rpm).
# Usage: stage-system-tree.sh <SRC_DIR> <DESTDIR> [SKIP_BUILD=0]
set -eu

SRC_DIR="$1"
DESTDIR="$2"
SKIP_BUILD="${3:-0}"

LIBDIR="${DESTDIR}/usr/lib/chrome-remote-wayland"
BINDIR="${DESTDIR}/usr/bin"
UNITDIR="${DESTDIR}/usr/lib/systemd/user"
APPDIR="${DESTDIR}/usr/share/applications"
ICONDIR="${DESTDIR}/usr/share/icons/hicolor/scalable/apps"
DOCDIR="${DESTDIR}/usr/share/doc/chrome-remote-wayland"
LICDIR="${DESTDIR}/usr/share/licenses/chrome-remote-wayland"

mkdir -p "$LIBDIR/icons" "$BINDIR" "$UNITDIR" "$APPDIR" "$ICONDIR" "$DOCDIR" "$LICDIR"

if [ "$SKIP_BUILD" != "1" ]; then
    # shellcheck disable=SC2046
    cc -Wall -Wextra -Werror -O2 -fPIC -shared \
        "${SRC_DIR}/portal-monitor.c" -o "${LIBDIR}/portal-monitor.so" \
        -Wl,--no-as-needed $(pkg-config --cflags --libs gio-unix-2.0 libpipewire-0.3) -ldl
    chmod 0755 "${LIBDIR}/portal-monitor.so"

    # shellcheck disable=SC2046
    cc -Wall -Wextra -Werror -O2 \
        "${SRC_DIR}/tray-daemon.c" -o "${LIBDIR}/crd-tray" \
        $(pkg-config --cflags --libs gio-unix-2.0 libsystemd)
    chmod 0755 "${LIBDIR}/crd-tray"
fi

for f in launch.py watchdog.py host_manager.py tray.py cli.py install.py; do
    install -m 0755 "${SRC_DIR}/${f}" "${LIBDIR}/${f}"
done
install -m 0644 "${SRC_DIR}/portal-monitor.c" "${LIBDIR}/portal-monitor.c"
install -m 0644 "${SRC_DIR}/tray-daemon.c" "${LIBDIR}/tray-daemon.c"

for icon in "${SRC_DIR}/icons"/*.svg; do
    install -m 0644 "$icon" "${LIBDIR}/icons/$(basename "$icon")"
    install -m 0644 "$icon" "${ICONDIR}/$(basename "$icon")"
done

cat > "${BINDIR}/chrome-remote-wayland" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/chrome-remote-wayland/cli.py "$@"
EOF
chmod 0755 "${BINDIR}/chrome-remote-wayland"

sed 's|%h/.local/lib/crd-wayland-monitor/|/usr/lib/chrome-remote-wayland/|g' \
    "${SRC_DIR}/app-local.crd.WaylandMonitor.service" > "${UNITDIR}/app-local.crd.WaylandMonitor.service"
sed 's|%h/.local/lib/crd-wayland-monitor/|/usr/lib/chrome-remote-wayland/|g' \
    "${SRC_DIR}/crd-wayland-watchdog.service" > "${UNITDIR}/crd-wayland-watchdog.service"
sed 's|%h/.local/lib/crd-wayland-monitor/|/usr/lib/chrome-remote-wayland/|g' \
    "${SRC_DIR}/crd-wayland-tray.service" > "${UNITDIR}/crd-wayland-tray.service"
install -m 0644 "${SRC_DIR}/crd-wayland-watchdog.timer" "${UNITDIR}/crd-wayland-watchdog.timer"
chmod 0644 "${UNITDIR}/app-local.crd.WaylandMonitor.service" \
    "${UNITDIR}/crd-wayland-watchdog.service" \
    "${UNITDIR}/crd-wayland-tray.service"

cat > "${APPDIR}/local.crd.WaylandMonitor.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Chrome Remote Desktop (Wayland)
Comment=Share the existing local Wayland desktop through Chrome Remote Desktop
Icon=crd-wayland-online
Exec=/usr/bin/python3 /usr/lib/chrome-remote-wayland/launch.py
NoDisplay=true
Terminal=false
Categories=Network;RemoteAccess;
EOF
chmod 0644 "${APPDIR}/local.crd.WaylandMonitor.desktop"

cat > "${APPDIR}/chrome-remote-wayland.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=ChromeRemoteWayland
Comment=Manage Chrome Remote Desktop on KDE Plasma and GNOME Wayland
Icon=crd-wayland-online
Exec=/usr/bin/chrome-remote-wayland window
Terminal=false
Categories=Network;RemoteAccess;
EOF
chmod 0644 "${APPDIR}/chrome-remote-wayland.desktop"

install -m 0644 "${SRC_DIR}/LICENSE" "${LICDIR}/LICENSE"
install -m 0644 "${SRC_DIR}/README.md" "${SRC_DIR}/CHANGELOG.md" "${SRC_DIR}/CREDITS.md" "${DOCDIR}/"
