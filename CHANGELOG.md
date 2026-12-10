# Changelog

All notable changes to **ChromeRemoteWayland** are documented here.

## [2.3.3] - 2026-12-10

- **Install Update** now works for copies installed from a package too. It downloads the pacman, deb or rpm package, checks its SHA-256 and installs it with your package manager, asking for the password once. Before, it only showed a command to type. `chrome-remote-wayland update` does the same.
- The AppImage now replaces its own file as well.

## [2.3.2] - 2026-12-08

- Fixed the host stuck on "Recovering" after login. When some program wakes `xdg-desktop-portal` before Plasma exports `XDG_CURRENT_DESKTOP`, the portal starts with only the GTK fallback and has no RemoteDesktop or ScreenCast interface, so every host start failed with `No such interface "org.freedesktop.portal.RemoteDesktop"`. The launcher now checks for that interface and restarts `xdg-desktop-portal` once when it is missing.

## [2.3.1] - 2026-12-04

- Fixed 2.3.0 on KDE with two or more monitors. The helper asked the portal for `multiple=false`, and `xdg-desktop-portal-kde` then sends one merged "workspace" stream (for example 3840x1665) without screen position or `mapping_id`. The client saw several screens glued together at the wrong resolution and the mouse did not move.
- All physical screens are now shared, one 1920x1080 stream each, and you pick the screen in the Chrome Remote Desktop side panel under Displays.
- Fixed the real cause of the old multi-monitor freeze: Chrome Remote Desktop gave every monitor stream a copy of the same PipeWire socket. Each stream now gets its own portal PipeWire connection.
- Choose Shared Display now lists the screens by name (for example `2: HDMI-A-2 (1920x1080)`) and offers All screens. `chrome-remote-wayland monitor` lists them too and accepts `all`.
- One portal permission covers both modes again. The extra `portal-token-multiple` file from 2.3.0 is removed. A missing screen number now falls back to all screens instead of failing.
- Status, tray and watchdog now handle every shared screen instead of only the first.

## [2.3.0] - 2026-12-04

- Added numbered display selection in the Qt Control Center and with `chrome-remote-wayland monitor N` for portals that support authorizing multiple physical screens. A running host restarts on selection. Reconnect to view the chosen screen.
- Kept the original single-display permission separate. Use `monitor default` to return to it. Both modes deliver one stream to Chrome Remote Desktop. An unavailable numbered display rejects capture.
- In-place updates now reuse the explicitly active registration when several account files exist.
- Fixed single-display requests allowing multiple sources when restoring an existing permission, and corrected the description of portal stream ordering.

## [2.2.0] - 2026-11-30

### Changed
- **Native Qt 6 UI (`tray.py`, `install.py`, `host_manager.py`, `packaging/`)**:
  - Ported the entire on-demand GUI (Control Center, Google Account Registration/Switch
    Wizard, Software Updates, Live Log Viewer, Remove Registration, About, confirmation
    dialogs, and fallback `QSystemTrayIcon`) from GTK3 to **Qt 6** (`PySide6` with
    automatic `PyQt6` fallback).
  - Blends natively with **KDE Plasma 6 Breeze Dark & Light** themes, system icons, and
    native Wayland rendering while continuing to work cleanly on GNOME Wayland.
  - Added a one-click **Start Tray Icon** banner inside the Control Center whenever the
    system tray daemon is not running.
  - Added automated headless Qt 6 UI tests (`test_tray_qt.py`) to `run_checks.py`.

### Fixed
- **Systemd `graphical-session.target` Ordering Cycles (`app-local.crd.WaylandMonitor.service`,
  `crd-wayland-watchdog.timer`, `host_manager.py`)**:
  - Added explicit `After=graphical-session.target` to the Wayland host service and
    watchdog timer so systemd never triggers an ordering cycle with
    `xdg-desktop-portal.service` or `plasma-workspace.target` on login.
  - Switched autostart enable actions in `host_manager.py` to `systemctl --user reenable`
    so stale symlinks from older `plasma-workspace.target.wants/` installations are
    cleaned up automatically.

## [2.1.1] - 2026-11-27

### Added
- **Explicit Shutdown Controls (`tray-daemon.c`, `tray.py`, `host_manager.py`, `cli.py`)**:
  - Replaced the ambiguous `Quit Tray Icon` action with two clear options at the bottom
    of the tray menu:
    - **Quit Tray Icon (Keep Running in Background)** — closes only the tray icon while
      keeping remote access running.
    - **Stop All Services & Quit** — stops the remote host (`WaylandMonitor`), stops the
      watchdog timer/service, restores local audio output if routed, and exits the tray
      daemon so **zero** background processes remain (guarded with a confirmation prompt
      whenever a remote client is actively connected).
  - Added **Stop All & Quit** button to the GTK3 Control Center window and
    `chrome-remote-wayland stop-all` to the CLI.
  - Starting or restarting the host automatically resumes the watchdog timer if enabled.

## [2.1.0] - 2026-11-27

### Added
- **Ultra-Light Native C System Tray Daemon (`tray-daemon.c` → `crd-tray`)**:
  - Replaces the resident Python/GTK3/AppIndicator tray process (~47 MiB RAM, ~1% CPU polling)
    with a pure C + GLib/GIO + `libsystemd` event-driven daemon (**~3–5 MiB RAM**, **~0.00% idle CPU**).
  - Speaks `org.kde.StatusNotifierItem`, `com.canonical.dbusmenu`, `org.freedesktop.systemd1`,
    and `org.freedesktop.Notifications` directly over D-Bus — eliminating `libayatana-appindicator`
    and `notify-send` runtime dependencies as well as periodic subprocess polling.
  - Tracks live host/watchdog state via systemd D-Bus `PropertiesChanged`, state files via kernel
    `inotify` (`GFileMonitor`), and active remote client sessions via `sd_journal` on the active
    user journal file only (avoiding mmapping rotated historical journals).
  - Launches GTK3 dialogs and the Control Center strictly on-demand (`tray.py --window/--setup/...`),
    freeing 100% of Python/GTK3 memory as soon as the window closes.
  - Added C self-test (`-DSELF_TEST`) to `run_checks.py`.
- **Automatic PipeWire Remote Audio Routing (`host_manager.py`, `tray-daemon.c`, `tray.py`, `cli.py`)**:
  - Toggleable **Auto-Route Audio to Remote Session** option (enabled by default).
  - Automatically switches the default PipeWire/PulseAudio output (and moves active audio streams)
    to Google CRD's native `crd_audio_sink` when a remote client connects, and automatically
    restores your previous headset/speakers when the last client disconnects.
  - Added `chrome-remote-wayland audio [status|connect|disconnect]` CLI subcommand.

### Fixed
- **GitHub Latest Release Cache Header (`host_manager.py`)**: Send `Accept: */*` when resolving
  `/releases/latest` redirects so update checks never receive stale edge-cached redirects.

## [2.0.0] - 2026-11-27

### Added
- **GNOME Wayland Support**:
  - Full support for **GNOME Wayland** (`xdg-desktop-portal-gnome` + Mutter) alongside
    **KDE Plasma Wayland** (`xdg-desktop-portal-kde` + KWin).
  - `launch.py` now dynamically preserves `XDG_CURRENT_DESKTOP` instead of hardcoding `KDE`.
  - `portal-monitor.c` strips stray `persist_mode`/`restore_token` from `ScreenCast.SelectSources`
    to strictly comply with `xdg-desktop-portal-gnome` combined-session rules.
  - PipeWire active display detection in `host_manager.py` recognizes both KWin
    (`kwin-screencast-*`) and GNOME Mutter (`meta-screen-cast-src`) streams.
  - Systemd user units now target `graphical-session.target` with both KDE and GNOME ordering.
- **Native GTK3 Control Center Window (`tray.py --window`)**:
  - Works seamlessly on stock GNOME Wayland even without the AppIndicator Shell extension,
    as well as on KDE Plasma.
  - Graceful fallback when `AyatanaAppIndicator3` is absent, plus a helpful GNOME extension tip.
- **Built-In Software Update Checker & Safe In-App Updater (`host_manager.py`, `tray.py`, `cli.py`)**:
  - Automatic (6h cached, toggleable) and on-demand release checks via GitHub with GitLab fallback.
  - One-click SHA-256-verified in-place updates for user/`curl`/AppImage installs — defaulting to
    keeping the active remote host running whenever a remote client is connected so your session
    is never dropped.
  - Package-manager-aware instructions & download links for `.pkg.tar.zst`, `.deb`, and `.rpm` installs.
- **Native Multi-Distro Packaging & Reproducible Container Builds (`packaging/`)**:
  - **Arch Linux** (`.pkg.tar.zst` / `PKGBUILD`)
  - **Debian / Ubuntu** (`.deb`)
  - **Fedora / RHEL / openSUSE** (`.rpm` / `.spec`)
  - **Universal Linux Portable AppImage** (`.AppImage`)
  - **One-line `curl` installer (`bootstrap.sh`)** with automatic SHA-256 verification and GitHub/GitLab support.
  - **`chrome-remote-wayland` CLI (`cli.py`)** for status, service control, logs, GUI launch, and updates.
  - Isolated rootless Podman multi-distro build & verification script (`packaging/build-all.sh`).

## [1.1.0] - 2026-11-27

### Added
- **Live Remote Client Presence (`host_manager.py`, `tray.py`)**:
  - Tracks authenticated Chrome Remote Desktop client sessions from the active
    host invocation journal, including client email, connection type
    (`direct` / `stun` / `relay`), and session duration.
  - New **Blue "In Use" tray icon (`icons/crd-wayland-connected.svg`)** and live
    KDE Plasma tray tooltip/title showing active client sessions at a glance.
  - Dedicated `Client:` status row in the tray menu showing the connected user,
    route, and duration (or `No active remote session` when idle).
- **Desktop Connection Notifications (`tray.py`, `host_manager.py`)**:
  - Sends native desktop notifications via `notify-send` when a remote client
    connects, disconnects, or fails authentication (`Access denied` / invalid PIN).
  - Toggleable via the **Notify on Client Connect / Disconnect** menu checkbox,
    persisted in `~/.local/state/crd-wayland-monitor/tray-prefs.json` (`0600`).
- **Accidental Disconnect Guard (`tray.py`)**:
  - Displays a confirmation warning before stopping, restarting, resetting
    monitor permission, or removing registration while a remote client is active.
- **Unit Tests (`test_host_manager.py`)**:
  - Added tests covering authenticated client lifecycle parsing, multi-client
    handling, `Access denied` detection, and tray preference persistence.

## [1.0.0] - 2026-11-27

Initial release of **ChromeRemoteWayland**, building on
[Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor) (MIT).

### Added
- **Native System Tray Controller (`tray.py`)**: GTK3 + AyatanaAppIndicator3 tray
  applet with dynamic status SVG icons (online, warning/pending, offline, unregistered).
- **Guided Google Account & Machine Wizard (`tray.py`, `host_manager.py`)**:
  - Register a new machine or switch to another Google account directly from the tray.
  - Parses Google's `remotedesktop.google.com/headless` command automatically (including
    working around Arch Linux lacking the `hostname` command).
  - Remove local machine registration cleanly with confirmation.
  - Reset KDE screen-sharing permission to pick a different physical monitor.
- **Full Service & Autostart Controls**: Toggle Remote Access on/off, Restart,
  Start Remote Access on Login, Start Tray Icon on Login, and Self-Healing Watchdog
  directly from the tray menu.
- **Live Log Viewer**: Inspect and copy `WaylandMonitor` and `watchdog` logs in-app.
- **Self-Healing 60s Watchdog (`watchdog.py`, `crd-wayland-watchdog.timer`)**:
  Automatically detects and recovers from hung portal init, fatal PipeWire/Portal/EIS
  errors, vanished/errored PipeWire monitor nodes, and stale heartbeats (>15 min),
  while honoring manual pauses and anti-storm cooldowns.
- **First-Time Friendly Installer (`install.py`)**: Installs and launches the guided
  tray wizard even when no Google host registration exists yet, while seamlessly
  upgrading existing installations in-place without losing saved portal tokens.

### Fixed
- **Multi-Monitor PipeWire Deadlock (`portal-monitor.c`)**: Prevents CRD 159+ from
  opening multiple PipeWire consumers on the same shared `OpenPipeWireRemote` FD,
  which previously deadlocked `ChromotingNetwork` and left hosts offline.
- **Client "Resize to Fit" Grey Screen (`portal-monitor.c`)**: Hooks
  `pw_stream_connect` and `pw_stream_update_params` via `dlopen("libpipewire-0.3.so.0")`
  to relax fixed `SPA_FORMAT_VIDEO_size` requests back to open ranges, preventing
  KWin's `no more input formats` stream failure.
- **Boot Ordering & Startup Resilience**: Hardened systemd user service with
  `StartLimitIntervalSec=0`, `Restart=always`, KWin/PipeWire/Portal ordering, and
  PipeWire socket readiness check in `launch.py`.
