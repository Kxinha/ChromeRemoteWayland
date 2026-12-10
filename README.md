# ChromeRemoteWayland

Share your **existing KDE Plasma Wayland or GNOME Wayland desktop** through **Google Chrome Remote Desktop** — without RDP, without open ports, without separate virtual X11 sessions, and with full **multi-monitor deadlock protection**, **PipeWire resize protection**, **automatic PipeWire remote audio routing**, a **self-healing watchdog**, **live remote client presence**, **built-in software updates**, and an **ultra-light native C tray daemon (`~3–5 MiB RAM`, `0.00% idle CPU`)** with an on-demand **Qt 6 Control Center**.

> **Attribution:** This project builds upon the MIT-licensed
> [Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor)
> (v0.1.1). See [CREDITS.md](CREDITS.md) for a full breakdown of upstream code
> versus the fixes and features added in **ChromeRemoteWayland**.

---

## Quick Install (`curl`)

Run as your **normal desktop user** inside **KDE Plasma Wayland** or **GNOME Wayland** (**never with `sudo`**):

**From GitHub:**

```sh
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh
```

**From GitLab (mirror):**

```sh
curl -fsSL https://gitlab.com/kxinha/ChromeRemoteWayland/-/raw/main/bootstrap.sh | CRD_SOURCE=gitlab sh
```

`bootstrap.sh` downloads the latest release tarball, verifies its **SHA-256 checksum**, compiles `portal-monitor.so`, and sets up the Wayland host, self-healing watchdog, native C system tray, and Qt 6 Control Center.
- **Already registered with Google?** Upgrades in-place while preserving your registration and saved screen-sharing permission.
- **First-time setup (not registered yet)?** Automatically opens the guided **Register / Switch Google Account** wizard.

<details>
<summary>Optional <code>curl</code> flags &amp; inspecting the script first</summary>

```sh
# Inspect the bootstrap script before running
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | less

# Install without the system tray service
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh -s -- --no-tray

# Pin a specific release version
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | CRD_VERSION=v2.3.3 sh

# Uninstall user services (and optionally restore the legacy X11 service)
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh -s -- --uninstall --restore-previous
```

</details>

---

## Native Packages (`.pkg.tar.zst`, `.deb`, `.rpm`, `.AppImage`)

Prebuilt packages for every release are published on both **[GitHub Releases](https://github.com/Kxinha/ChromeRemoteWayland/releases)** and **[GitLab Releases](https://gitlab.com/kxinha/ChromeRemoteWayland/-/releases)** alongside `SHA256SUMS.txt`:

### Arch Linux / CachyOS / EndeavourOS / Manjaro (`.pkg.tar.zst` / pacman)

```sh
curl -fsSLO https://github.com/Kxinha/ChromeRemoteWayland/releases/download/v2.3.3/ChromeRemoteWayland-2.3.3-1-x86_64.pkg.tar.zst
sudo pacman -U ChromeRemoteWayland-2.3.3-1-x86_64.pkg.tar.zst
```

### Debian / Ubuntu / Linux Mint / Pop!_OS (`.deb`)

```sh
curl -fsSLO https://github.com/Kxinha/ChromeRemoteWayland/releases/download/v2.3.3/ChromeRemoteWayland_2.3.3_amd64.deb
sudo apt install ./ChromeRemoteWayland_2.3.3_amd64.deb
```

### Fedora / RHEL / Rocky / AlmaLinux / openSUSE (`.rpm`)

```sh
curl -fsSLO https://github.com/Kxinha/ChromeRemoteWayland/releases/download/v2.3.3/ChromeRemoteWayland-2.3.3-1.x86_64.rpm
sudo dnf install ./ChromeRemoteWayland-2.3.3-1.x86_64.rpm
```

### Portable AppImage (Universal Linux x86_64)

```sh
curl -fsSLO https://github.com/Kxinha/ChromeRemoteWayland/releases/download/v2.3.3/ChromeRemoteWayland-2.3.3-x86_64.AppImage
chmod +x ChromeRemoteWayland-2.3.3-x86_64.AppImage
./ChromeRemoteWayland-2.3.3-x86_64.AppImage
```

After installing a system package (`.pkg.tar.zst` / `.deb` / `.rpm`), run as your normal desktop user (**not** root):

```sh
chrome-remote-wayland enable
chrome-remote-wayland window
```

*(You can also launch **ChromeRemoteWayland** directly from your KDE or GNOME application menu.)*

---

## Desktop Support: KDE Plasma Wayland & GNOME Wayland

| Desktop Environment | Portal Backend | PipeWire Screencast Guard | Tray Icon & Control Center |
|---|---|---|---|
| **KDE Plasma 6 Wayland** | `xdg-desktop-portal-kde` (v2+) | KWin physical display (`kwin-screencast-*`) + resize guard | Native System Tray + Qt 6 (Breeze) Control Center |
| **GNOME Wayland (44+)** | `xdg-desktop-portal-gnome` (v2+) | Mutter physical display (`meta-screen-cast-src`) + resize guard + strict combined-session `SelectSources` compliance | Qt 6 Control Center window (`chrome-remote-wayland window`) + Top-bar tray icon when *AppIndicator and KStatusNotifierItem Support* extension is enabled |

> **GNOME Tip:** Ubuntu, Pop!_OS, and Zorin ship the **AppIndicator** GNOME Shell extension enabled by default. On stock Fedora/Arch/Debian GNOME, you can either manage everything from the built-in **ChromeRemoteWayland Control Center** app window, or install/enable the *AppIndicator and KStatusNotifierItem Support* extension if you also want a top-bar indicator icon.

---

## Why ChromeRemoteWayland?

Stock Google Chrome Remote Desktop on Linux either spawns a separate virtual X11 desktop or assumes a virtual Wayland monitor. Real-world daily use on Wayland hits several show-stopping bugs:

| Problem | Root Cause | How ChromeRemoteWayland Fixes It |
|---|---|---|
| **Host goes offline after ~10 min on dual-monitor setups** | Chromium's `PortalCaptureStreamManager` calls `OpenPipeWireRemote` once and hands a copy of the same PipeWire socket to every monitor stream, so several PipeWire clients share one connection and `ChromotingNetwork` deadlocks (heartbeats and EIS input stop). | `portal-monitor.c` gives every monitor stream its own `OpenPipeWireRemote` connection, so all physical screens reach Chrome Remote Desktop and you pick one in the client's side panel. |
| **Merged desktop, wrong resolution and dead mouse on KDE with 2+ monitors** | With `multiple=false`, `xdg-desktop-portal-kde` returns one "workspace" stream of all screens glued together, without `position` or `mapping_id`, so CRD cannot map the pointer. | `portal-monitor.c` always requests one stream per physical monitor (each 1920x1080 at its real position). |
| **Grey screen ("Taking longer than expected...") after connecting from a browser window** | Clients with *"Resize to fit"* ask PipeWire for a fixed resolution (e.g. `1920x945`). KWin and Mutter reject non-native resolutions on physical displays with `no more input formats` and poison the cached resolution for all future connections. | `portal-monitor.c` intercepts `dlopen("libpipewire-0.3.so.0")` and wraps `pw_stream_connect` / `pw_stream_update_params` to relax fixed `SPA_FORMAT_VIDEO_size` rectangles back to open ranges (`1x1..MAX`). |
| **GNOME combined-session portal rejection** | `xdg-desktop-portal-gnome` strictly enforces that `persist_mode` / `restore_token` only appear on `RemoteDesktop.SelectDevices`, never on `ScreenCast.SelectSources`. | `portal-monitor.c` manages persistence exclusively on `SelectDevices`, strips stray persistence keys from `SelectSources`, and `launch.py` dynamically preserves `XDG_CURRENT_DESKTOP`. |
| **Silent zombie host when PipeWire/Portal/EIS or heartbeats break** | `systemd` sees the process still alive and never restarts it. | `crd-wayland-watchdog.timer` runs a lightweight (~40 ms, 0 MiB resident) check every 60s and auto-recovers on fatal logs, vanished/errored PipeWire nodes, hung portal init, or stale heartbeats (>15 min). |
| **Manual CLI setup, switching Google accounts, and checking updates** | Registering, handling missing `hostname`, stopping the legacy X11 service, switching accounts, or checking releases required manual terminal work. | Native **C System Tray & Qt 6 Control Center** (`tray.py`) + **`chrome-remote-wayland` CLI** with live client presence, guided Google account wizard, and built-in update checker/installer. |

---

## Features

- **Ultra-Light Native C System Tray Daemon (`crd-tray`, `tray-daemon.c`)**
  - Written in pure C + GLib/GIO + `libsystemd` — **zero resident Python, zero resident Qt 6, zero polling loops** (`~3–5 MiB RAM`, **`0.00% idle CPU`**).
  - Speaks `org.kde.StatusNotifierItem`, `com.canonical.dbusmenu`, `org.freedesktop.systemd1`, and `org.freedesktop.Notifications` directly over D-Bus; reacts in real time via systemd D-Bus signals, kernel `inotify`, and active user `sd_journal` watching (without mmapping rotated historical journals).
  - Interactive **Qt 6** windows (Control Center, Google Account Wizard, Software Updates, Log Viewer; supports both `PySide6` and `PyQt6`) launch strictly **on-demand** when clicked and free 100% of their RAM upon closing.
  - Dynamic status icon & rich hover tooltip: **Blue** (Remote client connected / In Use), **Green** (Online & ready), **Amber** (Starting / awaiting screen-share approval / recovering), **Red** (Stopped / error), **Grey** (Not registered).
  - **Live Remote Session Presence**: Shows who is currently connected (Google account email), connection route (`direct` / `stun` / `relay`), and session duration right inside the tray menu, tooltip, and Control Center.
  - **Automatic PipeWire Remote Audio Routing (`Auto-Route Audio to Remote Session`)**: Automatically switches audio output (including active playing streams) to Google CRD's native PipeWire sink (`crd_audio_sink`) when a remote client connects, and automatically restores your previous headset/speakers when the remote session ends.
  - **Optional Desktop Notifications**: Native D-Bus alerts whenever a remote client connects, disconnects, or fails PIN authentication (`Access denied`).
  - **Accidental Disconnect Protection**: Warns for confirmation before stopping, restarting, removing registration, resetting monitor permissions, or stopping all services while a remote client is connected.
  - **Explicit Exit Controls**: Choose clearly between **Quit Tray Icon (Keep Running in Background)** or **Stop All Services & Quit** (stops the remote host, stops the watchdog, restores audio, and exits the tray — leaving 0 background processes, with confirmation if a remote client is connected).
  - **Built-In Software Updates**:
    - Automatically checks GitHub/GitLab for new releases (toggleable) and adds a **Check for Updates...** dialog.
    - **Install Update** downloads, verifies **SHA-256**, and installs: packages through pacman, apt, dnf or zypper (password asked once), user/`curl`/AppImage copies in-place — **defaulting to keeping the active remote host running when a client is connected** so you never drop your remote session!
    - For system packages (`.pkg.tar.zst` / `.deb` / `.rpm`): shows the exact upgrade command and direct release download link.
  - **Guided Google Account & Machine Wizard**:
    - Register a new machine or switch to a different Google account directly from the GUI.
    - Parses Google's `remotedesktop.google.com/headless` command automatically (works even without `hostname`).
    - Remove local machine registration cleanly with confirmation, or reset KDE/GNOME monitor permissions to pick another display.
  - **Live Log Viewer** for both Host Service and Watchdog logs with one-click copy.
- **Self-Healing Watchdog (`crd-wayland-watchdog.timer`)**
  - ~40 ms runtime once per minute, **0 MiB resident RAM**.
  - Detects crashed service, hung portal startup (>45s), fatal PipeWire/Portal/EIS log errors, vanished or errored PipeWire video nodes, and stale heartbeats (>15 min while online).
  - Built-in cooldown (2 min), anti-storm guard (max 6 restarts / 30 min), manual pause awareness, and initial portal popup protection.
- **Security & Transparency**
  - Uses Google's unmodified `chrome-remote-desktop-host` binary; authentication (Google account + SPAKE2 Curve25519 PIN) and WebRTC DTLS/SRTP encryption remain 100% untouched.
  - `LD_PRELOAD` applies **only** to that single host process, never system-wide.
  - No open ports, no RDP server, no root daemon, and your compositor's screen-sharing indicator stays intact.

---

## Requirements

- Linux running **KDE Plasma Wayland** (`xdg-desktop-portal-kde`) or **GNOME Wayland** (`xdg-desktop-portal-gnome`) with `RemoteDesktop` portal v2+, **PipeWire**, and **libei** (EIS).
- Google's **`chrome-remote-desktop`** host package installed separately (Google binaries are **not** bundled):
  - **Arch Linux:** AUR package `chrome-remote-desktop` (e.g. `yay -S chrome-remote-desktop`)
  - **Debian / Ubuntu:** Official Google `.deb` (`https://dl.google.com/linux/direct/chrome-remote-desktop_current_amd64.deb`)
  - **Fedora / openSUSE:** Distribution / Google CRD host package
- Dependencies (only needed when installing from source / `curl` — native packages pull core dependencies automatically):
  - **Arch:** `sudo pacman -S --needed base-devel glib2 pipewire python pkgconf pyside6` *(or `python-pyqt6`)*
  - **Debian / Ubuntu:** `sudo apt install -y build-essential pkg-config libglib2.0-dev libpipewire-0.3-dev libsystemd-dev python3 python3-pyqt6 pulseaudio-utils`
  - **Fedora:** `sudo dnf install -y gcc pkgconf-pkg-config glib2-devel pipewire-devel systemd-devel python3 python3-pyqt6 pulseaudio-utils`
  - **openSUSE:** `sudo zypper install -y gcc pkg-config glib2-devel pipewire-devel systemd-devel python3 python3-qt6 pulseaudio-utils`

---

## CLI Reference & Manual Source Install

```sh
# CLI commands (installed to /usr/bin or ~/.local/bin)
chrome-remote-wayland window         # Open Qt 6 Control Center (KDE Plasma & GNOME Wayland)
chrome-remote-wayland setup          # Open Google Account registration wizard
chrome-remote-wayland status         # Print live host, client, desktop & watchdog status (--json supported)
chrome-remote-wayland audio          # Check/route/restore remote PipeWire audio (audio status|connect|disconnect)
chrome-remote-wayland start|stop|stop-all|restart
chrome-remote-wayland enable|disable # Toggle autostart for host, watchdog & tray
chrome-remote-wayland check-update   # Check GitHub/GitLab for newer releases
chrome-remote-wayland update         # Safe in-place update (pass --restart-host to also restart host)
chrome-remote-wayland logs           # Show host logs (pass --watchdog for watchdog logs)

# Manual install from git clone
git clone https://github.com/Kxinha/ChromeRemoteWayland.git
cd ChromeRemoteWayland
sh install.sh                        # Existing CRD registration
sh install.sh --allow-unregistered   # First-time setup (opens guided wizard)
sh install.sh --uninstall --restore-previous
```

---

## Building All Packages & Running Isolated Tests

Run the C self-test and Python unit test suite locally (never touches live services):

```sh
python3 run_checks.py
```

Build and verify **all 4 packages (`.pkg.tar.zst`, `.deb`, `.rpm`, `.AppImage`)** + headless C tray & Qt 6 GUI tests inside **isolated rootless Podman containers** (Arch, Debian Bookworm, Fedora) without touching your host desktop:

```sh
sh packaging/build-all.sh
```

---

## Notes & Limitations

- **Active graphical session required:** This helper shares your logged-in KDE Plasma or GNOME Wayland desktop. For unattended access after reboot, configure autologin in your display manager settings (`plasmalogin`, `sddm`, or `gdm`) — keeping physical security in mind.
- **Switch displays:** By default every physical screen is shared. In the Chrome Remote Desktop client open the side panel (the arrow on the right edge) and pick a screen under **Displays**. To share only one screen, use **Account & Tools → Choose Shared Display…** in the Qt Control Center, or `chrome-remote-wayland monitor` (lists the screens) and `chrome-remote-wayland monitor 2`. `chrome-remote-wayland monitor all` returns to sharing every screen. A change restarts the running host, so reconnect afterwards. If the chosen screen is unplugged, all screens are shared instead.
- **Physical monitor required:** Avoid powering off all connected physical monitors if you need remote access, as Wayland has no active physical output to capture when every display is disconnected.
- **Keep private files private:** Never share or commit `~/.config/chrome-remote-desktop/`, `~/.local/state/crd-wayland-monitor/settings.json`, or either private `portal-token*` file in that state directory.
- **CRD updates:** Because `portal-monitor.so` intercepts Google's GLib D-Bus and PipeWire calls, check logs after upgrading the `chrome-remote-desktop` package.

---

## Repositories & License

- **GitHub:** [github.com/Kxinha/ChromeRemoteWayland](https://github.com/Kxinha/ChromeRemoteWayland)
- **GitLab:** [gitlab.com/kxinha/ChromeRemoteWayland](https://gitlab.com/kxinha/ChromeRemoteWayland)
- **Upstream Foundation:** [github.com/Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor)
- **License:** [MIT](LICENSE). Google Chrome Remote Desktop remains separately licensed by Google and is not redistributed.
