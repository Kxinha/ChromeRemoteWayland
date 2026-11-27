%global debug_package %{nil}

Name:           chrome-remote-wayland
Version:        2.0.0
Release:        1%{?dist}
Summary:        Chrome Remote Desktop on existing KDE Plasma & GNOME Wayland desktops
License:        MIT
URL:            https://github.com/Kxinha/ChromeRemoteWayland
Source0:        ChromeRemoteWayland-%{version}.tar.gz

BuildRequires:  gcc
BuildRequires:  pkgconf-pkg-config
BuildRequires:  glib2-devel
BuildRequires:  pipewire-devel
BuildRequires:  python3

Requires:       glib2
Requires:       pipewire-libs
Requires:       python3
Requires:       systemd
Requires:       xdg-desktop-portal
Recommends:     python3-gobject
Recommends:     gtk3
Recommends:     libayatana-appindicator-gtk3
Recommends:     libnotify

%description
Share your existing KDE Plasma Wayland or GNOME Wayland physical desktop
through Google Chrome Remote Desktop without open ports or separate X11
sessions. Includes multi-monitor PipeWire deadlock protection, client
resize-to-fit format relaxation, a 60s self-healing watchdog, live remote
client presence, built-in update checking, and a native GTK3 tray & Control
Center.

Built upon Nyvrane/crd-wayland-monitor (MIT License).

%prep
%autosetup -n ChromeRemoteWayland-%{version}

%build
cc -Wall -Wextra -Werror -O2 -fPIC -shared \
    portal-monitor.c -o portal-monitor.so \
    -Wl,--no-as-needed $(pkg-config --cflags --libs gio-unix-2.0 libpipewire-0.3) -ldl

%check
python3 run_checks.py

%install
sh packaging/stage-system-tree.sh "$PWD" "%{buildroot}" 1
install -Dm755 portal-monitor.so "%{buildroot}/usr/lib/chrome-remote-wayland/portal-monitor.so"

%post
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
echo "ChromeRemoteWayland installed! As your KDE/GNOME user (NOT root), run:"
echo "  chrome-remote-wayland enable"
echo "  chrome-remote-wayland window"

%postun
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi

%files
%license /usr/share/licenses/chrome-remote-wayland/LICENSE
%doc /usr/share/doc/chrome-remote-wayland/README.md
%doc /usr/share/doc/chrome-remote-wayland/CHANGELOG.md
%doc /usr/share/doc/chrome-remote-wayland/CREDITS.md
/usr/bin/chrome-remote-wayland
/usr/lib/chrome-remote-wayland/
/usr/lib/systemd/user/app-local.crd.WaylandMonitor.service
/usr/lib/systemd/user/crd-wayland-watchdog.service
/usr/lib/systemd/user/crd-wayland-watchdog.timer
/usr/lib/systemd/user/crd-wayland-tray.service
/usr/share/applications/local.crd.WaylandMonitor.desktop
/usr/share/applications/chrome-remote-wayland.desktop
/usr/share/icons/hicolor/scalable/apps/crd-wayland-*.svg

%changelog
* Fri Nov 27 2026 Kxinha <110578985+Kxinha@users.noreply.github.com> - 2.0.0-1
- Add GNOME Wayland support alongside KDE Plasma Wayland
- Add GTK3 Control Center window, in-app update checker, and multi-distro packaging
