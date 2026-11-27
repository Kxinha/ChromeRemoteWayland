# Changelog

All notable changes to **ChromeRemoteWayland** are documented here.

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
