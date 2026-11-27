# ChromeRemoteWayland

Share your **existing KDE Plasma Wayland desktop** through **Google Chrome Remote Desktop** on Arch Linux — without RDP, without open ports, without separate virtual X11 sessions, and with full **multi-monitor deadlock protection**, **PipeWire resize protection**, a **self-healing watchdog**, and a **native system tray controller**.

> **Attribution:** This project builds upon the MIT-licensed
> [Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor)
> (v0.1.1). See [CREDITS.md](CREDITS.md) for a full breakdown of upstream code
> versus the fixes and features added in **ChromeRemoteWayland**.

---

## Quick Install (`curl`)

Run as your **normal desktop user** inside KDE Plasma Wayland (**never with `sudo`**):

### 1. Install build & tray dependencies (Arch Linux)

```sh
sudo pacman -S --needed base-devel glib2 pipewire python pkgconf python-gobject gtk3 libayatana-appindicator libnotify
```

*(You also need the `chrome-remote-desktop` host package from the AUR, e.g. `yay -S chrome-remote-desktop`. Google binaries are not bundled.)*

### 2. Install ChromeRemoteWayland with one command

**From GitHub:**

```sh
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh
```

**From GitLab (mirror):**

```sh
curl -fsSL https://gitlab.com/kxinha/ChromeRemoteWayland/-/raw/main/bootstrap.sh | CRD_SOURCE=gitlab sh
```

`bootstrap.sh` downloads the latest release tarball, verifies its **SHA-256 checksum**, compiles `portal-monitor.so`, and sets up the Wayland host, self-healing watchdog, and system tray icon.
- **Already registered with Google?** Upgrades in-place while preserving your registration and saved KDE screen-sharing permission.
- **First-time setup (not registered yet)?** Automatically opens the guided **Register / Switch Google Account** wizard from the tray icon.

<details>
<summary>Optional <code>curl</code> flags &amp; inspecting the script first</summary>

```sh
# Inspect the bootstrap script before running
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | less

# Install without the system tray icon
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh -s -- --no-tray

# Pin a specific release version
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | CRD_VERSION=v1.1.0 sh

# Uninstall user services (and optionally restore the legacy X11 service)
curl -fsSL https://raw.githubusercontent.com/Kxinha/ChromeRemoteWayland/main/bootstrap.sh | sh -s -- --uninstall --restore-previous
```

</details>

---

## Why ChromeRemoteWayland?

Stock Google Chrome Remote Desktop on Linux either spawns a separate virtual X11 desktop or assumes a virtual Wayland monitor. Even with a basic portal helper, real-world daily use on KDE Plasma Wayland (tested on **Arch Linux + KDE Plasma 6.8 + Chrome Remote Desktop 159.0.8154.7**) hits several show-stopping bugs:

| Problem | Root Cause | How ChromeRemoteWayland Fixes It |
|---|---|---|
| **Host goes offline after ~10 min on dual-monitor setups** | Chromium's `PortalCaptureStreamManager` calls `OpenPipeWireRemote` once and reuses the same PipeWire FD for every monitor, deadlocking `ChromotingNetwork` (stopping heartbeats and EIS input). | `portal-monitor.c` sets `multiple=false` on fresh requests and trims multi-stream `RemoteDesktop.Start` responses to the primary physical monitor. |
| **Grey screen ("Taking longer than expected...") after connecting from a browser window** | Clients with *"Resize to fit"* ask PipeWire for a fixed resolution (e.g. `1920x945`). KWin rejects non-native resolutions on physical displays with `no more input formats` and poisons the cached stream resolution for all future connections. | `portal-monitor.c` intercepts `dlopen("libpipewire-0.3.so.0")` and wraps `pw_stream_connect` / `pw_stream_update_params` to relax fixed `SPA_FORMAT_VIDEO_size` rectangles back to open ranges (`1x1..MAX`). |
| **Silent zombie host when PipeWire/Portal/EIS or heartbeats break** | `systemd` sees the process still alive and never restarts it. | `crd-wayland-watchdog.timer` runs a lightweight (~40 ms, 0 MiB resident) check every 60s and auto-recovers on fatal logs, vanished/errored PipeWire nodes, hung portal init, or stale heartbeats (>15 min). |
| **Manual CLI setup & switching Google accounts** | Registering, fixing Arch's missing `hostname` command, stopping the legacy X11 service, or switching accounts had to be done manually in a terminal. | Native **GTK3 / StatusNotifierItem tray icon** (`tray.py`) with Start/Stop/Restart, Autostart toggles, Watchdog toggle, Monitor Permission Reset, Live Log Viewer, Machine Unregistration, and a guided **Register / Switch Google Account Wizard**. |

---

## Features

- **Native System Tray Icon (`crd-wayland-tray.service`)**
  - Dynamic status icon & hover tooltip: **Blue** (Remote client connected / In Use), **Green** (Online & ready), **Amber** (Starting / awaiting KDE screen-share approval / recovering), **Red** (Stopped / error), **Grey** (Not registered).
  - **Live Remote Session Presence**: Shows who is currently connected (Google account email), connection route (`direct` / `stun` / `relay`), and session duration right inside the tray menu and tooltip.
  - **Optional Desktop Notifications**: Toggleable desktop alerts (`notify-send`) whenever a remote client connects, disconnects, or fails PIN authentication (`Access denied`).
  - **Accidental Disconnect Protection**: Warns for confirmation before stopping, restarting, removing registration, or resetting monitor permissions while a remote client is connected.
  - **Start / Stop / Restart Remote Access** (manual stop sets a pause flag so the watchdog never fights you).
  - **Autostart Toggles**: Independently enable/disable **Start Remote Access on Login**, **Self-Healing Watchdog (60s)**, **Start Tray Icon on Login**, and **Notify on Client Connect / Disconnect**.
  - **Guided Google Account & Machine Wizard**:
    - Register a new machine or switch to a different Google account directly from the tray.
    - Parses Google's `remotedesktop.google.com/headless` command automatically (no Arch `$(hostname)` failure).
    - Remove local machine registration cleanly with one confirmation.
    - Reset KDE screen-sharing permission to pick a different physical display.
  - **Live Log Viewer** for both Host Service and Watchdog logs with one-click copy.
- **Self-Healing Watchdog (`crd-wayland-watchdog.timer`)**
  - ~40 ms runtime once per minute, **0 MiB resident RAM**, ~0.004% average CPU on a 16-thread desktop.
  - Detects crashed service, hung portal startup (>45s), fatal PipeWire/Portal/EIS log errors, vanished or errored PipeWire video nodes, and stale heartbeats (>15 min while online).
  - Built-in cooldown (2 min), anti-storm guard (max 6 restarts / 30 min), manual pause awareness, and initial KDE popup protection.
- **Hardened Boot & Crash Resilience**
  - `StartLimitIntervalSec=0`, `Restart=always`, explicit KWin / PipeWire / Portal startup ordering, and PipeWire socket readiness polling in `launch.py`.
- **Security & Transparency**
  - Uses Google's unmodified `chrome-remote-desktop-host` binary; authentication (Google account + SPAKE2 Curve25519 PIN) and WebRTC DTLS/SRTP encryption remain 100% untouched.
  - `LD_PRELOAD` applies **only** to that single host process, never system-wide.
  - No open ports, no RDP server, no root daemon, and KDE's sharing indicator stays intact.

---

## Requirements

- **Arch Linux** (or an Arch-based distro) running **KDE Plasma on Wayland**.
- `xdg-desktop-portal` + `xdg-desktop-portal-kde` with `RemoteDesktop` interface version **2+**, **PipeWire**, and **libei** (EIS).
- The Google **`chrome-remote-desktop`** host package installed separately (e.g. from the AUR: `chrome-remote-desktop`). Google binaries are **not** bundled.
- Build & tray dependencies:

```sh
sudo pacman -S --needed base-devel glib2 pipewire python pkgconf python-gobject gtk3 libayatana-appindicator libnotify
```

*(If you don't want the system tray icon, `python-gobject`, `gtk3`, `libayatana-appindicator`, and `libnotify` are optional — install with `--no-tray`.)*

---

## Installation

### Option 1 — Already registered with Chrome Remote Desktop

Clone the repository (or extract a release tarball) and run as your **normal desktop user (never with `sudo`)**:

```sh
git clone https://github.com/Kxinha/ChromeRemoteWayland.git
cd ChromeRemoteWayland
sh install.sh
```

The installer compiles `portal-monitor.so`, installs the helper, watchdog, and tray icon, disables the legacy X11 system service (`chrome-remote-desktop@$USER.service`) if active, and starts everything immediately.

### Option 2 — First-time setup (not yet registered with Google)

Install first and let the **guided Tray Wizard** walk you through linking your Google account:

```sh
sh install.sh --allow-unregistered
```

*(Or double-click **`Install.desktop`** from the extracted folder in Dolphin.)*

Then in the **Register / Switch Google Account** window:
1. Click **Open Google Setup Page** (`remotedesktop.google.com/headless`) → **Begin** → **Next** → **Authorize**.
2. Skip downloading the `.deb` file — copy only the **Debian Linux** command.
3. Paste the command into the wizard, pick a **Device Name** and a **6+ digit PIN**, and click **Register & Activate**.
4. Approve KDE's screen-sharing popup **once**, selecting the physical monitor you want to share.

Connect anytime from any browser or phone at [remotedesktop.google.com/access](https://remotedesktop.google.com/access).

### Upgrading from `Nyvrane/crd-wayland-monitor`

ChromeRemoteWayland uses the same KDE Portal application identity (`app-local.crd.WaylandMonitor.service` / `local.crd.WaylandMonitor.desktop`) and state directory (`~/.local/state/crd-wayland-monitor`). Running `sh install.sh` upgrades cleanly in-place while preserving your Google host registration and saved KDE `portal-token` with **no new screen-sharing popup**.

---

## CLI Options & Recovery

```sh
# Install with explicit host config (if you have multiple host#*.json files)
sh install.sh --host-config /absolute/path/to/host#....json

# Install without the system tray icon
sh install.sh --no-tray

# Check status of host service, watchdog timer, and tray service
sh install.sh --status

# View recent host logs
journalctl --user -u app-local.crd.WaylandMonitor.service -n 60 --no-pager

# View watchdog check/recovery logs
journalctl --user -u crd-wayland-watchdog.service -n 40 --no-pager

# Uninstall user services and desktop entries (optionally restore previous X11 service)
sh install.sh --uninstall --restore-previous
```

---

## Notes & Limitations

- **Active Plasma session required:** This helper shares your logged-in KDE Plasma Wayland desktop. It does not render the display manager login screen before a local Plasma session exists. If you want unattended access after a reboot, configure autologin in KDE System Settings → Login Screen (`plasmalogin` / `sddm`) — keeping physical security in mind.
- **Physical monitor required:** Avoid powering off all connected physical monitors if you need remote access, as Wayland has no active display output to capture when every monitor is physically disconnected.
- **Keep private files private:** Never share or commit `~/.config/chrome-remote-desktop/`, `~/.local/lib/crd-wayland-monitor/settings.json`, or `~/.local/state/crd-wayland-monitor/portal-token`.
- **CRD updates:** Because `portal-monitor.so` intercepts Google's GLib D-Bus and PipeWire calls, check logs after upgrading the `chrome-remote-desktop` package.

---

## Development & Tests

Run the full test suite (compiles and executes the C self-test for D-Bus rewriting, multi-stream trimming, and SPA PipeWire format relaxation, plus Python unit tests for the installer, watchdog, and host manager — without touching live services):

```sh
python3 run_checks.py
```

---

## Repositories & License

- **GitHub:** [github.com/Kxinha/ChromeRemoteWayland](https://github.com/Kxinha/ChromeRemoteWayland)
- **GitLab:** [gitlab.com/kxinha/ChromeRemoteWayland](https://gitlab.com/kxinha/ChromeRemoteWayland)
- **Upstream Foundation:** [github.com/Nyvrane/crd-wayland-monitor](https://github.com/Nyvrane/crd-wayland-monitor)
- **License:** [MIT](LICENSE). Google Chrome Remote Desktop remains separately licensed by Google and is not redistributed.
