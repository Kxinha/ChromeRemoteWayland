# Credits & Attribution

## Upstream Foundation

**ChromeRemoteWayland** builds upon the MIT-licensed project
**[Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor)** (v0.1.1).

Original components derived from `Nyvrane/crd-wayland-monitor`:

- The core `LD_PRELOAD` D-Bus portal interception design in `portal-monitor.c`
  (rewriting `ScreenCast.SelectSources` from virtual to physical monitor and
  requesting/persisting/rotating the `RemoteDesktop` `restore_token`).
- The Wayland session launcher concept (`launch.py`) running Google's unmodified
  `chrome-remote-desktop-host` inside the active KDE Plasma Wayland session.
- The per-user systemd unit and KDE Portal desktop identity approach
  (`app-local.crd.WaylandMonitor.service` and `local.crd.WaylandMonitor.desktop`).
- The atomic installation and rollback architecture in `install.py`.

## Additions & Fixes in ChromeRemoteWayland

Built on top of that foundation to solve real-world reliability issues discovered
during daily use on Arch Linux + KDE Plasma 6 Wayland with CRD 159+:

1. **Multi-Monitor PipeWire Deadlock Fix (`portal-monitor.c`)**
   - Upstream Chromium's `PortalCaptureStreamManager` calls `OpenPipeWireRemote`
     once and passes the same PipeWire socket FD into every stream when a user has
     multiple displays (WebRTC only `dup`s it), so several PipeWire clients share
     one connection and the `ChromotingNetwork` thread deadlocks (stopping
     heartbeats and EIS initialization so the host goes offline).
   - `portal-monitor.c` wraps `pw_context_connect_fd` and gives every stream its
     own `OpenPipeWireRemote` socket, so all physical monitors can be shared and
     picked in the Chrome Remote Desktop client. An optional setting shares only
     one of them.
2. **Physical Monitor Resize Guard (`portal-monitor.c`)**
   - When a remote client connects with "Resize to fit" enabled (e.g. a `1920x945`
     browser window), Chromium's `PortalDesktopResizer` renegotiates PipeWire to
     an exact resolution that physical monitors cannot provide, causing KWin to
     terminate the stream with `no more input formats` and leaving all subsequent
     connections stuck on a grey screen.
   - `portal-monitor.c` now intercepts `dlopen("libpipewire-0.3.so.0")` and wraps
     `pw_stream_connect` / `pw_stream_update_params` to relax fixed
     `SPA_FORMAT_VIDEO_size` rectangles back to open ranges (`1x1 .. MAX`).
3. **Self-Healing Watchdog (`watchdog.py`, `crd-wayland-watchdog.timer`)**
   - Periodic 60-second oneshot health check that detects crashed services, hung
     portal initialization, PipeWire/Portal/EIS runtime errors, vanished/errored
     PipeWire video nodes, and stale heartbeats, automatically recovering the host
     while respecting manual user pauses and cooldown/storm limits.
4. **Hardened Boot & Crash Resilience (`app-local.crd.WaylandMonitor.service`, `launch.py`)**
   - Adds `StartLimitIntervalSec=0`, `Restart=always`, explicit KWin/PipeWire/Portal
     ordering, and PipeWire socket readiness polling on login.
5. **Ultra-Light Native C Tray Daemon, On-Demand Qt 6 Control Center, Live Presence, Auto-Audio & Built-In Updater (`tray-daemon.c`, `tray.py`, `host_manager.py`, `cli.py`)**
   - Pure C + GLib/GIO + `libsystemd` event-driven `StatusNotifierItem` + `DBusMenu` daemon
     (`crd-tray`, ~3–5 MiB RAM, ~0.00% idle CPU) with an on-demand Qt 6 (`PySide6` / `PyQt6`) Control Center window
     supporting both **KDE Plasma Wayland** and **GNOME Wayland**.
   - Active remote client presence (dedicated connected icon, client email/route/duration,
     automatic PipeWire `crd_audio_sink` audio routing & restore, native D-Bus connect/disconnect/
     invalid-PIN notifications, and accidental disconnect warnings), Start/Stop/Restart, Autostart
     & Watchdog toggles, Monitor Permission Reset, Guided Google Account Registration / Account
     Switching Wizard, Machine Unregistration, Live Log Viewer, and built-in SHA-256-verified
     release update checks/installation.
6. **Multi-Distro Packaging & One-Line `curl` Bootstrap (`bootstrap.sh`, `packaging/`)**
   - Native `.pkg.tar.zst` (Arch), `.deb` (Debian/Ubuntu), `.rpm` (Fedora/RHEL/openSUSE),
     and portable `.AppImage` builds verified in isolated Podman containers.

## Third-Party Software

Google Chrome Remote Desktop is owned and licensed separately by Google and is
not redistributed in this repository.
