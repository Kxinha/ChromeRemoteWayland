#!/usr/bin/python3
"""Shared management backend for ChromeRemoteWayland services and Google host registration."""
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import time

HOME = Path.home()
DEST = HOME / '.local/lib/crd-wayland-monitor'
STATE = Path(os.environ.get('XDG_STATE_HOME', str(HOME / '.local/state'))) / 'crd-wayland-monitor'
CRD_CONFIG_DIR = HOME / '.config/chrome-remote-desktop'
SETTINGS_FILE = DEST / 'settings.json'
TOKEN_FILE = STATE / 'portal-token'
WATCHDOG_STATE_FILE = STATE / 'watchdog-state.json'
PAUSED_FILE = STATE / 'paused-by-user'
PREVIOUS_SYS_FILE = STATE / 'previous-system-service.json'

HOST_UNIT = 'app-local.crd.WaylandMonitor.service'
WATCHDOG_UNIT = 'crd-wayland-watchdog.service'
WATCHDOG_TIMER = 'crd-wayland-watchdog.timer'
TRAY_UNIT = 'crd-wayland-tray.service'

HOST_BINARY = Path('/opt/google/chrome-remote-desktop/chrome-remote-desktop-host')
START_HOST_BINARY = Path('/opt/google/chrome-remote-desktop/start-host')

HEADLESS_URL = 'https://remotedesktop.google.com/headless'
ACCESS_URL = 'https://remotedesktop.google.com/access'
DEFAULT_REDIRECT_URL = 'https://remotedesktop.google.com/_/oauthredirect'
GITHUB_URL = 'https://github.com/Kxinha/ChromeRemoteWayland'
GITLAB_URL = 'https://gitlab.com/kxinha/ChromeRemoteWayland'
UPSTREAM_URL = 'https://github.com/Nyvrane/crd-wayland-monitor'
VERSION = '1.0.0'


def user_env():
    env = os.environ.copy()
    uid = str(os.getuid())
    env.setdefault('XDG_RUNTIME_DIR', '/run/user/' + uid)
    env.setdefault('DBUS_SESSION_BUS_ADDRESS', 'unix:path=/run/user/' + uid + '/bus')
    return env


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(content.encode() if isinstance(content, str) else content)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.chmod(mode)
    tmp.replace(path)


def default_device_name():
    try:
        name = Path('/etc/hostname').read_text().strip()
        if name:
            return name
    except OSError:
        pass
    return socket.gethostname() or 'linux-desktop'


def crd_package_installed():
    return HOST_BINARY.exists() and START_HOST_BINARY.exists()


def find_host_configs():
    """Return list of valid (Path, metadata_dict) without exposing private keys."""
    if not CRD_CONFIG_DIR.exists():
        return []
    found = []
    for path in sorted(CRD_CONFIG_DIR.glob('host#*.json')):
        try:
            data = json.loads(path.read_text())
            if data.get('host_id') and data.get('host_name') and data.get('private_key'):
                found.append((
                    path.resolve(),
                    {
                        'host_id': str(data.get('host_id', '')),
                        'host_name': str(data.get('host_name', '')),
                        'host_owner': str(data.get('host_owner', data.get('host_owner_email', ''))),
                    },
                ))
        except (OSError, ValueError):
            continue
    return found


def active_host_info():
    """Return dict describing the currently linked host registration, or None."""
    configs = find_host_configs()
    if SETTINGS_FILE.exists():
        try:
            settings = json.loads(SETTINGS_FILE.read_text())
            cfg_path = Path(settings.get('host_config', '')).resolve()
            for path, meta in configs:
                if path == cfg_path and meta['host_id'] == settings.get('host_id'):
                    return {'path': str(path), **meta}
        except (OSError, ValueError):
            pass
    if len(configs) == 1:
        path, meta = configs[0]
        return {'path': str(path), **meta}
    return None


def parse_headless_command(raw_text):
    """Parse Google's remotedesktop.google.com/headless command into (code, redirect_url).

    Handles multi-line shell continuations, quotes, leading env vars (DISPLAY=),
    and ignores Arch-broken --name=$(hostname) arguments.
    """
    text = (raw_text or '').strip()
    if not text:
        raise ValueError('Paste the Debian Linux command from https://remotedesktop.google.com/headless.')
    # Join shell line continuations before lexing
    text = re.sub(r'\\\r?\n', ' ', text)
    try:
        tokens = shlex.split(text)
    except ValueError as err:
        raise ValueError(f'Could not parse command (unclosed quote?): {err}') from err

    code = None
    redirect_url = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith('--code='):
            code = tok.split('=', 1)[1].strip()
        elif tok == '--code' and i + 1 < len(tokens):
            code = tokens[i + 1].strip()
            i += 1
        elif tok.startswith('--redirect-url='):
            redirect_url = tok.split('=', 1)[1].strip()
        elif tok == '--redirect-url' and i + 1 < len(tokens):
            redirect_url = tokens[i + 1].strip()
            i += 1
        i += 1

    if not code:
        # Also allow pasting a bare Google OAuth authorization code (starts with 4/)
        if len(tokens) == 1 and tokens[0].startswith('4/') and len(tokens[0]) > 20:
            code = tokens[0]
        else:
            raise ValueError('No --code="..." parameter found in the pasted command.')

    if not redirect_url:
        redirect_url = DEFAULT_REDIRECT_URL
    if not redirect_url.startswith('https://'):
        raise ValueError('Invalid --redirect-url (must start with https://).')

    return code, redirect_url


def validate_registration_inputs(device_name, pin, pin_confirm):
    name = (device_name or '').strip()
    if not name or any(ord(c) < 32 for c in name):
        raise ValueError('Enter a valid device name (e.g. archlinux).')
    if len(name) > 64:
        raise ValueError('Device name must be 64 characters or fewer.')
    if not pin or not pin.isdigit() or len(pin) < 6:
        raise ValueError('PIN must contain at least 6 digits (numbers only).')
    if pin != pin_confirm:
        raise ValueError('PIN and confirmation PIN do not match.')
    return name


def _userctl(*args, timeout=20):
    return subprocess.run(
        ['systemctl', '--user', *args],
        env=user_env(), capture_output=True, text=True, timeout=timeout,
    )


def unit_state(unit):
    active = _userctl('is-active', unit).stdout.strip() or 'unknown'
    enabled = _userctl('is-enabled', unit).stdout.strip() or 'unknown'
    return active, enabled


def active_screencast_monitor():
    """Return active PipeWire monitor name (e.g. 'DP-4') if streaming, else None."""
    try:
        res = subprocess.run(['pw-dump'], env=user_env(), capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return None
        for obj in json.loads(res.stdout):
            props = obj.get('info', {}).get('props', {})
            media = str(props.get('media.name', ''))
            state = str(obj.get('info', {}).get('state', ''))
            if media.startswith('kwin-screencast-') and state in ('running', 'idle'):
                return media.removeprefix('kwin-screencast-')
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def read_watchdog_state():
    try:
        return json.loads(WATCHDOG_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def get_status_snapshot():
    """Collect a complete, thread-safe status snapshot for the tray icon and CLI."""
    pkg_ok = crd_package_installed()
    host = active_host_info()
    host_active, host_enabled = unit_state(HOST_UNIT)
    wd_active, wd_enabled = unit_state(WATCHDOG_TIMER)
    tray_active, tray_enabled = unit_state(TRAY_UNIT)
    wd_state = read_watchdog_state()
    paused = PAUSED_FILE.exists()
    monitor = active_screencast_monitor() if host_active == 'active' else None
    has_token = TOKEN_FILE.exists()

    if not pkg_ok:
        level = 'unregistered'
        headline = 'Chrome Remote Desktop package missing'
    elif not host:
        level = 'unregistered'
        headline = 'Not registered to a Google account'
    elif host_active == 'active':
        wd_reason = wd_state.get('last_reason', '')
        if 'waiting for initial user portal approval' in wd_reason or not has_token:
            level = 'warn'
            headline = f'Waiting for KDE screen-share approval — {host["host_name"]}'
        elif wd_state.get('last_status') in ('cooldown', 'storm-guard'):
            level = 'warn'
            headline = f'Recovering — {host["host_name"]}'
        else:
            level = 'online'
            mon_part = f' ({monitor})' if monitor else ''
            headline = f'Online — {host["host_name"]}{mon_part}'
    elif host_active in ('activating', 'reloading'):
        level = 'warn'
        headline = f'Starting — {host["host_name"]}'
    else:
        level = 'offline'
        suffix = ' (Paused)' if paused else ''
        headline = f'Stopped{suffix} — {host["host_name"]}'

    return {
        'level': level,
        'headline': headline,
        'pkg_installed': pkg_ok,
        'host': host,
        'host_active': host_active,
        'host_enabled': host_enabled == 'enabled',
        'watchdog_active': wd_active == 'active',
        'watchdog_enabled': wd_enabled == 'enabled',
        'tray_enabled': tray_enabled == 'enabled',
        'paused_by_user': paused,
        'monitor': monitor,
        'has_portal_token': has_token,
        'watchdog_state': wd_state,
    }


def start_host():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PAUSED_FILE.unlink(missing_ok=True)
    res = _userctl('start', HOST_UNIT, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to start service.')


def stop_host():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(PAUSED_FILE, f'{int(time.time())}\n', mode=0o600)
    res = _userctl('stop', HOST_UNIT, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to stop service.')


def restart_host():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PAUSED_FILE.unlink(missing_ok=True)
    res = _userctl('restart', HOST_UNIT, timeout=45)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to restart service.')


def set_host_autostart(enabled):
    action = 'enable' if enabled else 'disable'
    res = _userctl(action, HOST_UNIT)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f'Failed to {action} autostart.')


def set_watchdog_enabled(enabled):
    args = ('enable', '--now', WATCHDOG_TIMER) if enabled else ('disable', '--now', WATCHDOG_TIMER)
    res = _userctl(*args)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'Failed to update watchdog timer.')


def set_tray_autostart(enabled):
    action = 'enable' if enabled else 'disable'
    res = _userctl(action, TRAY_UNIT)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f'Failed to {action} tray autostart.')


def run_watchdog_now():
    res = _userctl('start', WATCHDOG_UNIT, timeout=50)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'Watchdog check failed.')


def reset_portal_permission():
    TOKEN_FILE.unlink(missing_ok=True)
    if active_host_info():
        restart_host()


def disable_legacy_system_service():
    """Stop and disable the legacy X11 chrome-remote-desktop@$USER.service if active/enabled."""
    name = f'chrome-remote-desktop@{getpass.getuser()}.service'
    env = user_env()
    previous = {}
    for op in ('is-enabled', 'is-active'):
        r = subprocess.run(['systemctl', op, name], env=env, capture_output=True, text=True)
        previous[op] = r.stdout.strip()
    if not PREVIOUS_SYS_FILE.exists():
        atomic_write(PREVIOUS_SYS_FILE, json.dumps({'unit': name, **previous}) + '\n', mode=0o600)
    if previous['is-active'] == 'active' or previous['is-enabled'] == 'enabled':
        cmd = ['pkexec', 'systemctl', 'disable', '--now', name] if shutil.which('pkexec') else ['systemctl', 'disable', '--now', name]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(
                f'Could not disable legacy system service {name}: {res.stderr.strip() or res.stdout.strip()}'
            )


def register_host(headless_command, device_name, pin, pin_confirm, replace_existing=True):
    """Register (or switch Google account for) this machine and activate Wayland CRD."""
    if not crd_package_installed():
        raise RuntimeError(
            'The chrome-remote-desktop host package is not installed yet.\n'
            'Install it on Arch Linux first (e.g. from AUR: chrome-remote-desktop).'
        )

    code, redirect_url = parse_headless_command(headless_command)
    clean_name = validate_registration_inputs(device_name, pin, pin_confirm)

    # Pause Wayland service while replacing registration so watchdog won't interfere
    stop_host()

    CRD_CONFIG_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    backup_files = []
    if replace_existing:
        for old_path in sorted(CRD_CONFIG_DIR.glob('host#*.json')):
            bak = old_path.with_suffix('.json.bak')
            old_path.replace(bak)
            backup_files.append((old_path, bak))

    env = user_env()
    # Keep DISPLAY if available so Google's start-host uses pkexec instead of headless sudo
    if not env.get('DISPLAY') and Path('/tmp/.X11-unix/X0').exists():
        env['DISPLAY'] = ':0'

    cmd = [
        str(START_HOST_BINARY),
        f'--code={code}',
        f'--redirect-url={redirect_url}',
        f'--name={clean_name}',
        f'--pin={pin}',
    ]
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired as err:
        for orig, bak in backup_files:
            if bak.exists() and not orig.exists():
                bak.replace(orig)
        raise RuntimeError('Registration timed out while waiting for Google / Polkit.') from err

    configs = find_host_configs()
    if len(configs) != 1:
        # Restore previous config on failure so user isn't left broken
        for orig, bak in backup_files:
            if bak.exists() and not orig.exists():
                bak.replace(orig)
        detail = (proc.stderr or proc.stdout or '').strip()
        tail = '\n'.join(detail.splitlines()[-6:]) if detail else f'start-host exited with code {proc.returncode}'
        raise RuntimeError(f'Google host registration failed.\n\n{tail}')

    # Registration succeeded — discard old backups
    for _, bak in backup_files:
        bak.unlink(missing_ok=True)

    new_path, new_meta = configs[0]

    # Stop/disable legacy X11 service that start-host may have started
    disable_legacy_system_service()

    # Point ChromeRemoteWayland at the new host config
    atomic_write(
        SETTINGS_FILE,
        json.dumps({'host_config': str(new_path), 'host_id': new_meta['host_id']}) + '\n',
        mode=0o600,
    )

    # Enable & start Wayland service and watchdog
    _userctl('enable', HOST_UNIT)
    restart_host()
    if unit_state(WATCHDOG_TIMER)[1] == 'enabled':
        _userctl('start', WATCHDOG_TIMER)
    return new_meta


def remove_registration(clear_portal_token=False):
    """Unregister this machine locally so it can be cleanly removed or linked to another account."""
    stop_host()
    removed = 0
    if CRD_CONFIG_DIR.exists():
        for pattern in ('host#*.json', 'host#*.settings.json', 'host#*.json.bak'):
            for path in CRD_CONFIG_DIR.glob(pattern):
                path.unlink(missing_ok=True)
                removed += 1
    SETTINGS_FILE.unlink(missing_ok=True)
    if clear_portal_token:
        TOKEN_FILE.unlink(missing_ok=True)
    return removed


def fetch_logs(unit=HOST_UNIT, lines=120):
    res = subprocess.run(
        ['journalctl', '--user', '-u', unit, '-n', str(lines), '--no-pager'],
        env=user_env(), capture_output=True, text=True, timeout=10,
    )
    return (res.stdout or res.stderr or '(No logs available)').strip()
