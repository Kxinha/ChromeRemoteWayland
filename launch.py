#!/usr/bin/python3
"""Start the registered Google Chrome Remote Desktop host on the existing Wayland desktop.

Supports both KDE Plasma Wayland and GNOME Wayland, whether installed per-user
(~/.local/lib/crd-wayland-monitor) or system-wide (/usr/lib/chrome-remote-wayland).

Originally based on Nyvrane/crd-wayland-monitor (MIT License).
"""
import host_manager as hm
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
USER_DEST = HOME / '.local/lib/crd-wayland-monitor'
STATE = Path(os.environ.get('XDG_STATE_HOME', str(HOME / '.local/state'))) / 'crd-wayland-monitor'
RUNTIME = Path('/run/user') / str(os.getuid())
PAUSED_FILE = STATE / 'paused-by-user'
HOST_BINARY = '/opt/google/chrome-remote-desktop/chrome-remote-desktop-host'


def available(path):
    try:
        if not stat.S_ISSOCK(path.stat().st_mode):
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(path))
        return True
    except OSError:
        return False


def find_settings_path():
    for candidate in (STATE / 'settings.json', ROOT / 'settings.json', USER_DEST / 'settings.json'):
        if candidate.exists():
            return candidate
    return None


def detect_current_desktop(systemd_env):
    for raw in (systemd_env.get('XDG_CURRENT_DESKTOP'), os.environ.get('XDG_CURRENT_DESKTOP')):
        if raw:
            cleaned = raw.strip("'\" ")
            if cleaned:
                return cleaned
    if systemd_env.get('GNOME_DESKTOP_SESSION_ID') or os.environ.get('GNOME_DESKTOP_SESSION_ID'):
        return 'GNOME'
    if systemd_env.get('KDE_FULL_SESSION') or os.environ.get('KDE_FULL_SESSION'):
        return 'KDE'
    return 'KDE'


def portal_has_remote_desktop(environment):
    result = subprocess.run(
        ['busctl', '--user', 'get-property', 'org.freedesktop.portal.Desktop',
         '/org/freedesktop/portal/desktop', 'org.freedesktop.portal.RemoteDesktop', 'version'],
        env=environment, capture_output=True, text=True, timeout=30,
    )
    return result.returncode == 0


def ensure_portal_backend(environment):
    """Restart xdg-desktop-portal when it came up without the desktop backend.

    If something activates the portal frontend at login before the session
    exports XDG_CURRENT_DESKTOP, it falls back to the gtk portal and never
    exposes RemoteDesktop/ScreenCast, so the host can only fail. Nobody can be
    using screen sharing in that state, so a restart is harmless.
    """
    try:
        if portal_has_remote_desktop(environment):
            return
        print('xdg-desktop-portal has no RemoteDesktop interface, restarting it', flush=True)
        subprocess.run(
            ['systemctl', '--user', 'restart', 'xdg-desktop-portal.service'],
            env=environment, capture_output=True, timeout=60,
        )
        for _ in range(15):
            if portal_has_remote_desktop(environment):
                print('xdg-desktop-portal now exposes RemoteDesktop', flush=True)
                return
            time.sleep(1)
        print('xdg-desktop-portal still has no RemoteDesktop interface', flush=True)
    except (OSError, subprocess.SubprocessError) as error:
        print(f'Could not check xdg-desktop-portal: {error}', flush=True)


def main():
    settings_path = find_settings_path()
    if not settings_path:
        sys.exit(
            'No host settings found. Register this machine via ChromeRemoteWayland '
            'or run install.sh.'
        )
    settings = json.loads(settings_path.read_text())
    config = Path(settings['host_config'])
    if not config.exists():
        sys.exit('Registered host config was removed. Re-register this machine via ChromeRemoteWayland.')
    data = json.loads(config.read_text())
    if data.get('host_id') != settings['host_id']:
        sys.exit('Host registration changed. Re-run setup via ChromeRemoteWayland.')

    environment = os.environ.copy()
    environment.update(
        XDG_RUNTIME_DIR=str(RUNTIME),
        DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(RUNTIME / 'bus'),
    )
    display = None
    systemd_values = {}
    for _ in range(30):
        result = subprocess.run(
            ['systemctl', '--user', 'show-environment'],
            env=environment, capture_output=True, text=True,
        )
        systemd_values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        candidates = []
        if systemd_values.get('WAYLAND_DISPLAY'):
            candidates.append(RUNTIME / systemd_values['WAYLAND_DISPLAY'].strip("'\""))
        candidates.extend(sorted(RUNTIME.glob('wayland-*')))
        display = next((p for p in candidates if available(p)), None)
        if display:
            break
        time.sleep(1)
    if not display:
        sys.exit('No existing Wayland desktop. A separate desktop will not be started.')

    pipewire = RUNTIME / 'pipewire-0'
    for _ in range(30):
        if available(pipewire):
            break
        time.sleep(1)

    ensure_portal_backend(environment)

    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PAUSED_FILE.unlink(missing_ok=True)

    number = hm.monitor_number()
    environment.pop("CRD_MONITOR_NUMBER", None)
    if number is not None:
        environment["CRD_MONITOR_NUMBER"] = str(number)
    hm.LEGACY_MULTI_TOKEN_FILE.unlink(missing_ok=True)
    desktop = detect_current_desktop(systemd_values)
    environment.update(
        WAYLAND_DISPLAY=display.name,
        XDG_SESSION_TYPE='wayland',
        XDG_CURRENT_DESKTOP=desktop,
        LD_PRELOAD=str(ROOT / 'portal-monitor.so'),
        CRD_MONITOR_TOKEN_FILE=str(hm.TOKEN_FILE),
        CRD_MONITOR_STREAMS_FILE=str(hm.STREAMS_FILE),
    )
    for name in (
        'DISPLAY', 'CHROME_REMOTE_DESKTOP_SESSION', 'PIPEWIRE_REMOTE',
        'CHROME_REMOTE_DESKTOP_USE_WAYLAND', 'CHROME_REMOTE_DESKTOP_HOST_EXTRA_PARAMS',
    ):
        environment.pop(name, None)

    print(
        f'Starting registered host on existing {desktop} Wayland desktop ({display.name})',
        flush=True,
    )
    os.execve(HOST_BINARY, [HOST_BINARY, '--host-config=' + str(config), '--enable-wayland'], environment)


if __name__ == '__main__':
    main()
