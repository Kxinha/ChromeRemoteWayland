#!/usr/bin/python3
"""Shared management backend for ChromeRemoteWayland services, updates, and host registration.

Supports KDE Plasma Wayland and GNOME Wayland across Arch, Debian/Ubuntu,
Fedora/RHEL/openSUSE, and portable user/AppImage installations.
"""
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

HOME = Path.home()
MODULE_DIR = Path(__file__).resolve().parent
DEST = HOME / '.local/lib/crd-wayland-monitor'
SYSTEM_DEST = Path('/usr/lib/chrome-remote-wayland')
STATE = Path(os.environ.get('XDG_STATE_HOME', str(HOME / '.local/state'))) / 'crd-wayland-monitor'
CRD_CONFIG_DIR = HOME / '.config/chrome-remote-desktop'
SETTINGS_FILE = STATE / 'settings.json'
LEGACY_SETTINGS_FILE = DEST / 'settings.json'
TOKEN_FILE = STATE / 'portal-token'
# 2.3.0 kept a second token for numbered mode; one permission now covers both modes.
LEGACY_MULTI_TOKEN_FILE = STATE / 'portal-token-multiple'
STREAMS_FILE = STATE / 'portal-streams'
MONITOR_FILE = STATE / 'monitor-number'
WATCHDOG_STATE_FILE = STATE / 'watchdog-state.json'
PAUSED_FILE = STATE / 'paused-by-user'
PREVIOUS_SYS_FILE = STATE / 'previous-system-service.json'
TRAY_PREFS_FILE = STATE / 'tray-prefs.json'
UPDATE_CACHE_FILE = STATE / 'update-cache.json'
AUDIO_STATE_FILE = STATE / 'audio-route-state.json'
CRD_AUDIO_SINK = 'crd_audio_sink'

HOST_UNIT = 'app-local.crd.WaylandMonitor.service'
WATCHDOG_UNIT = 'crd-wayland-watchdog.service'
WATCHDOG_TIMER = 'crd-wayland-watchdog.timer'
TRAY_UNIT = 'crd-wayland-tray.service'

HOST_BINARY = Path('/opt/google/chrome-remote-desktop/chrome-remote-desktop-host')
START_HOST_BINARY = Path('/opt/google/chrome-remote-desktop/start-host')

HEADLESS_URL = 'https://remotedesktop.google.com/headless'
ACCESS_URL = 'https://remotedesktop.google.com/access'
DEFAULT_REDIRECT_URL = 'https://remotedesktop.google.com/_/oauthredirect'
GITHUB_REPO = 'Kxinha/ChromeRemoteWayland'
GITLAB_REPO = 'kxinha/ChromeRemoteWayland'
GITHUB_URL = f'https://github.com/{GITHUB_REPO}'
GITLAB_URL = f'https://gitlab.com/{GITLAB_REPO}'
UPSTREAM_URL = 'https://github.com/Nyvrane/crd-wayland-monitor'
VERSION = '2.3.3'

UPDATE_CACHE_TTL_S = 6 * 3600

_CLIENT_AUTH_RE = re.compile(r'Client authenticated:\s+(\S+)')
_CLIENT_DISC_RE = re.compile(r'Client disconnected:\s+([^\s;]+)')
_CLIENT_DENIED_RE = re.compile(r'Access denied for client:\s+(\S+)')
_CLIENT_IP_RE = re.compile(
    r"Channel IP for client:\s+(\S+)\s+ip='([^']*)'(?:\s+host_ip='[^']*')?(?:\s+channel='[^']*')?(?:\s+connection='([^']*)')?"
)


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


def detect_distro(os_release_path=Path('/etc/os-release')):
    """Detect Linux distro family and return install guidance metadata."""
    info = {}
    try:
        for line in os_release_path.read_text(errors='replace').splitlines():
            line = line.strip()
            if '=' in line and not line.startswith('#'):
                k, v = line.split('=', 1)
                info[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass

    distro_id = info.get('ID', '').lower()
    id_like = info.get('ID_LIKE', '').lower().split()
    pretty = info.get('PRETTY_NAME') or info.get('NAME') or 'Linux'
    tokens = {distro_id, *id_like}

    if distro_id in ('arch', 'cachyos', 'endeavouros', 'manjaro', 'garuda') or 'arch' in tokens:
        return {
            'family': 'arch',
            'id': distro_id or 'arch',
            'pretty_name': pretty,
            'pkg_format': 'pacman',
            'deps_cmd': (
                'sudo pacman -S --needed base-devel glib2 pipewire python pkgconf '
                'pyside6 libnotify'
            ),
            'crd_hint': 'Install AUR package chrome-remote-desktop (e.g. yay -S chrome-remote-desktop).',
        }
    if distro_id in ('debian', 'ubuntu', 'linuxmint', 'pop', 'elementary', 'zorin', 'kali') or 'debian' in tokens or 'ubuntu' in tokens:
        return {
            'family': 'debian',
            'id': distro_id or 'debian',
            'pretty_name': pretty,
            'pkg_format': 'deb',
            'deps_cmd': (
                'sudo apt update && sudo apt install -y build-essential pkg-config '
                'libglib2.0-dev libpipewire-0.3-dev libsystemd-dev python3 python3-pyqt6 '
                'libnotify-bin pulseaudio-utils'
            ),
            'crd_hint': (
                'Install Google Chrome Remote Desktop (.deb) from '
                'https://dl.google.com/linux/direct/chrome-remote-desktop_current_amd64.deb'
            ),
        }
    if distro_id in ('fedora', 'rhel', 'centos', 'rocky', 'almalinux', 'nobara', 'bazzite') or 'fedora' in tokens or 'rhel' in tokens:
        return {
            'family': 'fedora',
            'id': distro_id or 'fedora',
            'pretty_name': pretty,
            'pkg_format': 'rpm',
            'deps_cmd': (
                'sudo dnf install -y gcc pkgconf-pkg-config glib2-devel pipewire-devel '
                'systemd-devel python3 python3-pyqt6 libnotify pulseaudio-utils'
            ),
            'crd_hint': 'Install the chrome-remote-desktop host package for your Fedora/RHEL system first.',
        }
    if distro_id in ('opensuse', 'opensuse-tumbleweed', 'opensuse-leap', 'sles') or 'suse' in tokens:
        return {
            'family': 'suse',
            'id': distro_id or 'opensuse',
            'pretty_name': pretty,
            'pkg_format': 'rpm',
            'deps_cmd': (
                'sudo zypper install -y gcc pkg-config glib2-devel pipewire-devel '
                'systemd-devel python3 python3-qt6 libnotify-tools pulseaudio-utils'
            ),
            'crd_hint': 'Install the chrome-remote-desktop host package for your openSUSE system first.',
        }
    return {
        'family': 'linux',
        'id': distro_id or 'linux',
        'pretty_name': pretty,
        'pkg_format': 'tarball',
        'deps_cmd': 'Install gcc, pkg-config, glib2, pipewire, systemd-devel, python3, and PySide6 or PyQt6.',
        'crd_hint': 'Install the Google chrome-remote-desktop host package first.',
    }


def detect_desktop(env=None):
    """Detect whether the current desktop session is KDE Plasma, GNOME, or another Wayland DE."""
    cur_env = env if env is not None else os.environ
    raw = str(cur_env.get('XDG_CURRENT_DESKTOP', '') or '').strip()
    if not raw and env is None:
        try:
            res = _userctl('show-environment', timeout=4)
            for line in res.stdout.splitlines():
                if line.startswith('XDG_CURRENT_DESKTOP='):
                    raw = line.split('=', 1)[1].strip("'\" ")
                    break
        except (OSError, subprocess.SubprocessError):
            pass

    upper = raw.upper()
    session_type = str(cur_env.get('XDG_SESSION_TYPE', '') or '').strip().lower()
    if 'GNOME' in upper or cur_env.get('GNOME_DESKTOP_SESSION_ID'):
        return {
            'id': 'gnome',
            'raw': raw or 'GNOME',
            'label': 'GNOME Wayland',
            'portal_name': 'GNOME',
            'session_type': session_type or 'wayland',
        }
    if 'KDE' in upper or 'PLASMA' in upper or cur_env.get('KDE_FULL_SESSION'):
        return {
            'id': 'kde',
            'raw': raw or 'KDE',
            'label': 'KDE Plasma Wayland',
            'portal_name': 'KDE',
            'session_type': session_type or 'wayland',
        }
    return {
        'id': 'wayland',
        'raw': raw or 'Wayland',
        'label': f'{raw} Wayland' if raw else 'Wayland Desktop',
        'portal_name': raw or 'Wayland',
        'session_type': session_type or 'wayland',
    }


def gnome_appindicator_enabled():
    """Return True/False if on GNOME (whether AppIndicator Shell extension is enabled), else None."""
    if detect_desktop()['id'] != 'gnome':
        return None
    if shutil.which('gnome-extensions'):
        for ext in ('appindicatorsupport@rgcjonas.gmail.com', 'ubuntu-appindicators@ubuntu.com'):
            try:
                res = subprocess.run(
                    ['gnome-extensions', 'info', ext],
                    env=user_env(), capture_output=True, text=True, timeout=3,
                )
                if res.returncode == 0 and ('State: ACTIVE' in res.stdout or 'State: ENABLED' in res.stdout or 'Enabled: Yes' in res.stdout):
                    return True
            except (OSError, subprocess.SubprocessError):
                continue
    if shutil.which('gsettings'):
        try:
            res = subprocess.run(
                ['gsettings', 'get', 'org.gnome.shell', 'enabled-extensions'],
                env=user_env(), capture_output=True, text=True, timeout=3,
            )
            if res.returncode == 0 and ('appindicatorsupport@' in res.stdout or 'ubuntu-appindicators@' in res.stdout):
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def detect_install_mode(module_dir=None):
    """Identify how ChromeRemoteWayland was installed (user, appimage, or system package)."""
    if os.environ.get('APPIMAGE'):
        return 'appimage'
    base = Path(module_dir) if module_dir else MODULE_DIR
    try:
        resolved = str(base.resolve())
    except OSError:
        resolved = str(base)
    if resolved.startswith('/usr/') or resolved.startswith('/opt/'):
        if shutil.which('pacman'):
            r = subprocess.run(['pacman', '-Qo', resolved], capture_output=True, text=True)
            if r.returncode == 0:
                return 'system-pacman'
        if shutil.which('dpkg'):
            r = subprocess.run(['dpkg', '-S', resolved], capture_output=True, text=True)
            if r.returncode == 0:
                return 'system-deb'
        if shutil.which('rpm'):
            r = subprocess.run(['rpm', '-qf', resolved], capture_output=True, text=True)
            if r.returncode == 0:
                return 'system-rpm'
        return 'system'
    return 'user'


def read_settings():
    """Read host settings from state dir, falling back to legacy ~/.local/lib path."""
    for path in (SETTINGS_FILE, LEGACY_SETTINGS_FILE, MODULE_DIR / 'settings.json'):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict) and data.get('host_config') and data.get('host_id'):
                return data
        except (OSError, ValueError):
            continue
    return None


def write_settings(host_config_path, host_id):
    payload = json.dumps({'host_config': str(host_config_path), 'host_id': str(host_id)}) + '\n'
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(SETTINGS_FILE, payload, mode=0o600)
    # Mirror to legacy user lib path when present and writable for seamless upgrades
    if DEST.exists() and os.access(DEST, os.W_OK):
        try:
            atomic_write(LEGACY_SETTINGS_FILE, payload, mode=0o600)
        except OSError:
            pass


def clear_settings():
    SETTINGS_FILE.unlink(missing_ok=True)
    if DEST.exists() and os.access(DEST, os.W_OK):
        LEGACY_SETTINGS_FILE.unlink(missing_ok=True)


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
    settings = read_settings()
    if settings:
        try:
            cfg_path = Path(settings.get('host_config', '')).resolve()
            for path, meta in configs:
                if path == cfg_path and meta['host_id'] == settings.get('host_id'):
                    return {'path': str(path), **meta}
        except OSError:
            pass
    if len(configs) == 1:
        path, meta = configs[0]
        return {'path': str(path), **meta}
    return None


def parse_headless_command(raw_text):
    """Parse Google's remotedesktop.google.com/headless command into (code, redirect_url).

    Handles multi-line shell continuations, quotes, leading env vars (DISPLAY=),
    and ignores broken --name=$(hostname) arguments on distros lacking hostname.
    """
    text = (raw_text or '').strip()
    if not text:
        raise ValueError('Paste the Debian Linux command from https://remotedesktop.google.com/headless.')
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
        raise ValueError('Enter a valid device name (e.g. my-linux-pc).')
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
    try:
        active = _userctl('is-active', unit).stdout.strip() or 'unknown'
        enabled = _userctl('is-enabled', unit).stdout.strip() or 'unknown'
        return active, enabled
    except (OSError, subprocess.SubprocessError):
        return 'unknown', 'unknown'


def parse_screencast_monitor_from_pw_dump(pw_objects):
    """Extract active PipeWire screencast label(s) for KDE KWin or GNOME Mutter."""
    names = []
    for obj in pw_objects or []:
        props = obj.get('info', {}).get('props', {}) or {}
        media = str(props.get('media.name', ''))
        node_name = str(props.get('node.name', ''))
        media_class = str(props.get('media.class', ''))
        state = str(obj.get('info', {}).get('state', ''))
        if state not in ('running', 'idle'):
            continue
        if media.startswith('kwin-screencast-'):
            name = media.removeprefix('kwin-screencast-')
        elif media.startswith('meta-screen-cast') or (node_name == 'gnome-shell' and 'Video' in media_class):
            desc = str(props.get('node.description', '')).strip()
            name = desc if desc and desc.lower() not in ('gnome-shell', 'meta-screen-cast-src') else 'GNOME Display'
        else:
            continue
        if name not in names:
            names.append(name)
    return ', '.join(names) or None


def active_screencast_monitor():
    """Return active PipeWire monitor label (e.g. 'DP-4' or 'GNOME Display') if streaming."""
    try:
        res = subprocess.run(['pw-dump'], env=user_env(), capture_output=True, text=True, timeout=5)
        if res.returncode != 0:
            return None
        label = parse_screencast_monitor_from_pw_dump(json.loads(res.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # The portal still runs every screen in single-screen mode; name only the one CRD gets.
    number = monitor_number()
    chosen = [d['name'] for d in known_displays() if d['number'] == number]
    if label and chosen and chosen[0] in label.split(', '):
        return chosen[0]
    return label


def read_watchdog_state():
    try:
        return json.loads(WATCHDOG_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def read_tray_prefs():
    defaults = {
        'notify_connections': True,
        'check_updates': True,
        'auto_route_audio': True,
        'notified_update_version': '',
    }
    try:
        data = json.loads(TRAY_PREFS_FILE.read_text())
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, ValueError):
        pass
    return defaults


def _pactl(*args, timeout=5):
    if not shutil.which('pactl'):
        return None
    try:
        return subprocess.run(['pactl', *args], env=user_env(), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def list_audio_sinks():
    res = _pactl('list', 'short', 'sinks')
    if not res or res.returncode != 0:
        return []
    sinks = []
    for line in res.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) >= 2:
            sinks.append(parts[1].strip())
    return sinks


def get_default_audio_sink():
    res = _pactl('get-default-sink')
    if not res or res.returncode != 0:
        return None
    val = res.stdout.strip()
    return val or None


def move_active_audio_streams(target_sink):
    res = _pactl('list', 'short', 'sink-inputs')
    if not res or res.returncode != 0:
        return 0
    moved = 0
    for line in res.stdout.splitlines():
        parts = line.split('\t')
        if parts and parts[0].strip().isdigit():
            r = _pactl('move-sink-input', parts[0].strip(), target_sink)
            if r and r.returncode == 0:
                moved += 1
    return moved


def route_audio_to_remote(wait_s=3.0):
    """Switch PipeWire/PulseAudio default output to crd_audio_sink, remembering previous sink."""
    if not shutil.which('pactl'):
        return {'routed': False, 'reason': 'pactl not installed'}

    deadline = time.monotonic() + float(wait_s)
    sinks = list_audio_sinks()
    while CRD_AUDIO_SINK not in sinks and time.monotonic() < deadline:
        time.sleep(0.25)
        sinks = list_audio_sinks()
    if CRD_AUDIO_SINK not in sinks:
        return {'routed': False, 'reason': f'{CRD_AUDIO_SINK} not available'}

    current = get_default_audio_sink()
    if current and current != CRD_AUDIO_SINK and not AUDIO_STATE_FILE.exists():
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write(
            AUDIO_STATE_FILE,
            json.dumps({'previous_sink': current, 'saved_at': int(time.time())}) + '\n',
            mode=0o600,
        )

    res = _pactl('set-default-sink', CRD_AUDIO_SINK)
    if not res or res.returncode != 0:
        return {'routed': False, 'reason': 'set-default-sink failed'}
    moved = move_active_audio_streams(CRD_AUDIO_SINK)
    return {'routed': True, 'sink': CRD_AUDIO_SINK, 'previous_sink': current, 'moved_streams': moved}


def restore_audio_from_remote():
    """Restore previous physical audio sink after the remote session ends."""
    if not AUDIO_STATE_FILE.exists():
        return {'restored': False, 'reason': 'no saved sink'}
    try:
        data = json.loads(AUDIO_STATE_FILE.read_text())
        prev = str(data.get('previous_sink', '')).strip()
    except (OSError, ValueError):
        AUDIO_STATE_FILE.unlink(missing_ok=True)
        return {'restored': False, 'reason': 'invalid state'}

    AUDIO_STATE_FILE.unlink(missing_ok=True)
    if not prev or prev == CRD_AUDIO_SINK:
        return {'restored': False, 'reason': 'empty saved sink'}
    if not shutil.which('pactl'):
        return {'restored': False, 'reason': 'pactl not installed'}
    if prev not in list_audio_sinks():
        return {'restored': False, 'reason': f'saved sink {prev} no longer present'}

    res = _pactl('set-default-sink', prev)
    if not res or res.returncode != 0:
        return {'restored': False, 'reason': 'set-default-sink failed'}
    moved = move_active_audio_streams(prev)
    return {'restored': True, 'sink': prev, 'moved_streams': moved}


def write_tray_prefs(prefs):
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(TRAY_PREFS_FILE, json.dumps(prefs, indent=2) + '\n', mode=0o600)


def parse_version(version_str):
    """Parse semantic version string like 'v2.0.1' into a comparable integer tuple."""
    clean = str(version_str or '').strip().lstrip('vV')
    match = re.match(r'^(\d+)(?:\.(\d+))?(?:\.(\d+))?', clean)
    if not match:
        return (0, 0, 0)
    return tuple(int(part or 0) for part in match.groups())


def is_newer_version(latest, current=VERSION):
    return parse_version(latest) > parse_version(current)


def _fetch_redirect_tag(url, timeout=8):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': f'ChromeRemoteWayland/{VERSION}',
            'Accept': '*/*',
        },
        method='HEAD',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
    tag = final_url.rstrip('/').rsplit('/', 1)[-1]
    if not re.match(r'^v\d+\.\d+\.\d+', tag):
        raise ValueError(f'Unexpected release tag in redirect: {tag}')
    return tag, final_url


def resolve_latest_release(preferred_source='github', timeout=8):
    """Resolve latest release tag via GitHub/GitLab redirect (no API rate limits)."""
    candidates = [
        ('github', f'{GITHUB_URL}/releases/latest'),
        ('gitlab', f'{GITLAB_URL}/-/releases/permalink/latest'),
    ]
    if preferred_source == 'gitlab':
        candidates.reverse()

    last_err = None
    for source, url in candidates:
        try:
            tag, final_url = _fetch_redirect_tag(url, timeout=timeout)
            return tag, source, final_url
        except (OSError, ValueError, urllib.error.URLError) as err:
            last_err = err
    raise RuntimeError(f'Could not check for updates: {last_err}')


def build_package_download_info(tag, source='github', install_mode=None):
    """Return recommended release asset filename & URL for the current installation mode."""
    ver = str(tag).lstrip('vV')
    mode = install_mode or detect_install_mode()
    if mode == 'system-pacman':
        asset = f'ChromeRemoteWayland-{ver}-1-x86_64.pkg.tar.zst'
    elif mode == 'system-deb':
        asset = f'ChromeRemoteWayland_{ver}_amd64.deb'
    elif mode == 'system-rpm':
        asset = f'ChromeRemoteWayland-{ver}-1.x86_64.rpm'
    elif mode == 'appimage':
        asset = f'ChromeRemoteWayland-{ver}-x86_64.AppImage'
    else:
        asset = f'ChromeRemoteWayland-{ver}.tar.gz'

    if source == 'gitlab':
        base = f'{GITLAB_URL}/-/releases/{tag}/downloads'
        rel_url = f'{GITLAB_URL}/-/releases/{tag}'
    else:
        base = f'{GITHUB_URL}/releases/download/{tag}'
        rel_url = f'{GITHUB_URL}/releases/tag/{tag}'
    return {
        'asset': asset,
        'download_url': f'{base}/{asset}',
        'checksum_url': f'{base}/{asset}.sha256' if asset.endswith('.tar.gz') else f'{base}/SHA256SUMS.txt',
        'release_url': rel_url,
    }


def read_cached_update_info():
    try:
        data = json.loads(UPDATE_CACHE_FILE.read_text())
        if isinstance(data, dict) and data.get('latest_tag'):
            data['current_version'] = VERSION
            data['install_mode'] = detect_install_mode()
            data['update_available'] = is_newer_version(data['latest_tag'], VERSION)
            return data
    except (OSError, ValueError):
        pass
    return None


def check_for_updates(force=False, preferred_source='github', max_age_s=UPDATE_CACHE_TTL_S):
    """Check whether a newer GitHub/GitLab release is available (with 6h local cache)."""
    now = int(time.time())
    if not force:
        cached = read_cached_update_info()
        if cached and (now - int(cached.get('checked_at', 0))) < max_age_s:
            return cached

    mode = detect_install_mode()
    try:
        tag, source, release_url = resolve_latest_release(preferred_source=preferred_source)
        ver = tag.lstrip('vV')
        pkg = build_package_download_info(tag, source=source, install_mode=mode)
        result = {
            'current_version': VERSION,
            'latest_version': ver,
            'latest_tag': tag,
            'update_available': is_newer_version(tag, VERSION),
            'release_url': release_url,
            'source': source,
            'install_mode': mode,
            'package_asset': pkg['asset'],
            'package_url': pkg['download_url'],
            'checked_at': now,
            'error': None,
        }
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write(UPDATE_CACHE_FILE, json.dumps(result, indent=2) + '\n', mode=0o600)
        return result
    except Exception as exc:  # noqa: BLE001
        return {
            'current_version': VERSION,
            'latest_version': VERSION,
            'latest_tag': f'v{VERSION}',
            'update_available': False,
            'release_url': f'{GITHUB_URL}/releases',
            'source': preferred_source,
            'install_mode': mode,
            'package_asset': '',
            'package_url': '',
            'checked_at': now,
            'error': str(exc),
        }


def _download_file(url, dest_path, timeout=60):
    req = urllib.request.Request(url, headers={'User-Agent': f'ChromeRemoteWayland/{VERSION}'})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest_path, 'wb') as out:
        shutil.copyfileobj(resp, out)


def verify_sha256_file(archive_path, checksum_text):
    expected = None
    target_name = archive_path.name
    for line in checksum_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and (parts[-1].lstrip('*') == target_name or len(checksum_text.splitlines()) == 1):
            expected = parts[0].lower()
            break
    if not expected or not re.match(r'^[0-9a-f]{64}$', expected):
        raise RuntimeError('Invalid SHA-256 checksum file format.')
    digest = hashlib.sha256()
    with open(archive_path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected:
        raise RuntimeError(f'SHA-256 mismatch for {target_name} (expected {expected[:12]}..., got {actual[:12]}...).')


def _safe_extract_tar(tar_path, dest_dir):
    base = Path(dest_dir).resolve()
    with tarfile.open(tar_path, 'r:gz') as tf:
        for member in tf.getmembers():
            target = (base / member.name).resolve()
            if not str(target).startswith(str(base) + os.sep) and target != base:
                raise RuntimeError(f'Unsafe path in release archive: {member.name}')
        tf.extractall(base)


def package_install_command(mode, path):
    """The package manager call that installs a downloaded package file."""
    path = str(path)
    if mode == 'system-pacman':
        return ['pacman', '-U', '--noconfirm', path]
    if mode == 'system-deb':
        return ['apt-get', 'install', '-y', path]
    if mode == 'system-rpm':
        if shutil.which('dnf'):
            return ['dnf', 'install', '-y', path]
        if shutil.which('zypper'):
            return ['zypper', '--non-interactive', 'install', '--allow-unsigned-rpm', path]
        return ['yum', 'install', '-y', path]
    raise RuntimeError('This copy has no package to update. Download the new one from the release page.')


def _download_verified(tag, source, mode, tmp_path):
    """Download the asset for `mode` and check it against the release's checksums."""
    pkg = build_package_download_info(tag, source=source, install_mode=mode)
    path = Path(tmp_path) / pkg['asset']
    sums = Path(tmp_path) / 'checksums.txt'
    _download_file(pkg['checksum_url'], sums)
    _download_file(pkg['download_url'], path, timeout=120)
    verify_sha256_file(path, sums.read_text())
    return path


def apply_package_update(tag, source='github', restart_host=False, mode=None):
    """Download, verify SHA-256 and install the distro package of a release.

    The package manager runs as root through pkexec (one password dialog).
    """
    mode = mode or detect_install_mode()
    if not shutil.which('pkexec'):
        raise RuntimeError('pkexec (polkit) is not installed, so the update cannot ask for the password.')
    with tempfile.TemporaryDirectory(prefix='crd-wayland-update-') as tmp:
        os.chmod(tmp, 0o755)   # apt reads the package as its own user
        path = _download_verified(tag, source, mode, tmp)
        os.chmod(path, 0o644)
        res = subprocess.run(['pkexec', *package_install_command(mode, path)], env=user_env(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors='replace')
    if res.returncode in (126, 127):
        raise RuntimeError('The password was not given, nothing was changed.')
    if res.returncode != 0:
        detail = '\n'.join((res.stdout or '').strip().splitlines()[-6:])
        raise RuntimeError(f'The package manager gave an error:\n{detail}')

    _userctl('daemon-reload')
    if restart_host:
        _userctl('try-restart', HOST_UNIT, timeout=45)
    # last: an open Control Center may live in the tray's unit
    _userctl('--no-block', 'try-restart', TRAY_UNIT)
    return {'updated_to': str(tag).lstrip('vV'), 'restarted_host': restart_host}


def running_appimage():
    """Path of the .AppImage this process runs from, or None. $APPIMAGE alone is
    not proof: another AppImage that launched this one leaves it behind."""
    path, mount = os.environ.get('APPIMAGE', ''), os.environ.get('APPDIR', '')
    if path and mount and os.path.isfile(path):
        if str(MODULE_DIR.resolve()).startswith(os.path.realpath(mount) + os.sep):
            return os.path.realpath(path)
    return None


def replace_appimage(tag, source, target):
    """Put the new AppImage in the place of the one that is running."""
    with tempfile.TemporaryDirectory(prefix='crd-wayland-update-') as tmp:
        path = _download_verified(tag, source, 'appimage', tmp)
        new = f'{target}.new'
        try:
            shutil.copyfile(path, new)
            os.chmod(new, 0o755)
            os.replace(new, target)
        except OSError as exc:
            Path(new).unlink(missing_ok=True)
            raise RuntimeError(f'Could not replace {target}: {exc}') from exc


def apply_user_update(tag, source='github', restart_host=False):
    """Download, verify SHA-256, and install a release over this copy, whatever its kind.

    When restart_host=False (recommended while connected remotely), updates files
    and restarts only the tray service so an active remote session is NOT dropped.
    """
    mode = detect_install_mode()
    if mode.startswith('system'):
        return apply_package_update(tag, source=source, restart_host=restart_host, mode=mode)

    ver = str(tag).lstrip('vV')
    if not re.match(r'^\d+\.\d+\.\d+', ver):
        raise ValueError(f'Invalid release tag: {tag}')

    tar_name = f'ChromeRemoteWayland-{ver}.tar.gz'
    if source == 'gitlab':
        base_url = f'{GITLAB_URL}/-/releases/{tag}/downloads'
    else:
        base_url = f'{GITHUB_URL}/releases/download/{tag}'

    with tempfile.TemporaryDirectory(prefix='crd-wayland-update-') as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / tar_name
        sha_path = tmp_path / f'{tar_name}.sha256'
        _download_file(f'{base_url}/{tar_name}', tar_path)
        _download_file(f'{base_url}/{tar_name}.sha256', sha_path)
        verify_sha256_file(tar_path, sha_path.read_text())
        _safe_extract_tar(tar_path, tmp_path)

        src_dir = tmp_path / f'ChromeRemoteWayland-{ver}'
        installer = src_dir / 'install.py'
        if not installer.exists():
            raise RuntimeError('Release archive did not contain install.py.')

        cmd = [sys.executable, str(installer), '--allow-unregistered', '--force-desktop']
        if not restart_host:
            cmd.append('--skip-host-restart')
        res = subprocess.run(cmd, env=user_env(), capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or '').strip()
            raise RuntimeError(f'Update installation failed:\n{detail}')

    target = running_appimage()
    if target:
        replace_appimage(tag, source, target)

    return {'updated_to': ver, 'restarted_host': restart_host}


def parse_connected_clients(log_entries):
    """Parse (timestamp_s, message) entries from a single host invocation.

    Returns (connected_clients_list, last_denied_dict_or_none).
    Only clients that completed authentication ('Client authenticated:') are
    reported as connected; disconnects remove them cleanly.
    """
    active = {}
    last_denied = None

    for ts, msg in log_entries:
        m_auth = _CLIENT_AUTH_RE.search(msg)
        if m_auth:
            jid = m_auth.group(1)
            email = jid.split('/', 1)[0]
            active[jid] = {
                'jid': jid,
                'email': email,
                'connected_at': float(ts),
                'remote_ip': '',
                'connection': '',
            }
            continue

        m_ip = _CLIENT_IP_RE.search(msg)
        if m_ip:
            jid = m_ip.group(1)
            if jid in active:
                active[jid]['remote_ip'] = m_ip.group(2)
                active[jid]['connection'] = m_ip.group(3) or ''
            continue

        m_disc = _CLIENT_DISC_RE.search(msg)
        if m_disc:
            jid = m_disc.group(1)
            active.pop(jid, None)
            continue

        m_denied = _CLIENT_DENIED_RE.search(msg)
        if m_denied:
            jid = m_denied.group(1)
            last_denied = {
                'jid': jid,
                'email': jid.split('/', 1)[0],
                'timestamp': float(ts),
            }

    clients = sorted(active.values(), key=lambda c: c['connected_at'])
    return clients, last_denied


def get_connected_clients():
    """Inspect the active host invocation journal to list currently connected clients."""
    try:
        inv = _userctl('show', HOST_UNIT, '-p', 'InvocationID', '--value').stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return [], None
    if not inv:
        return [], None
    try:
        res = subprocess.run(
            [
                'journalctl', '--user', f'_SYSTEMD_INVOCATION_ID={inv}',
                '--output=json', '--no-pager',
            ],
            env=user_env(), capture_output=True, text=True, timeout=8,
        )
        if res.returncode != 0:
            return [], None
    except (OSError, subprocess.SubprocessError):
        return [], None

    entries = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            msg = obj.get('MESSAGE', '')
            if isinstance(msg, list):
                msg = bytes(msg).decode('utf-8', errors='replace')
            msg_s = str(msg)
            if (
                'Client authenticated:' in msg_s
                or 'Client disconnected:' in msg_s
                or 'Channel IP for client:' in msg_s
                or 'Access denied for client:' in msg_s
            ):
                ts_us = int(obj.get('__REALTIME_TIMESTAMP', '0'))
                entries.append((ts_us / 1_000_000.0, msg_s))
        except (ValueError, TypeError):
            continue
    return parse_connected_clients(entries)


def get_status_snapshot():
    """Collect a complete, thread-safe status snapshot for the tray icon, window, and CLI."""
    pkg_ok = crd_package_installed()
    host = active_host_info()
    desktop = detect_desktop()
    distro = detect_distro()
    install_mode = detect_install_mode()
    host_active, host_enabled = unit_state(HOST_UNIT)
    wd_active, wd_enabled = unit_state(WATCHDOG_TIMER)
    tray_active, tray_enabled = unit_state(TRAY_UNIT)
    wd_state = read_watchdog_state()
    prefs = read_tray_prefs()
    update_info = read_cached_update_info()
    paused = PAUSED_FILE.exists()
    monitor = active_screencast_monitor() if host_active == 'active' else None
    clients, last_denied = get_connected_clients() if host_active == 'active' else ([], None)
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
            headline = f'Waiting for {desktop["portal_name"]} screen-share approval — {host["host_name"]}'
        elif wd_state.get('last_status') in ('cooldown', 'storm-guard'):
            level = 'warn'
            headline = f'Recovering — {host["host_name"]}'
        elif clients:
            level = 'connected'
            mon_part = f' ({monitor})' if monitor else ''
            count_lbl = '1 client' if len(clients) == 1 else f'{len(clients)} clients'
            headline = f'In Use ({count_lbl}) — {host["host_name"]}{mon_part}'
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
        'version': VERSION,
        'level': level,
        'headline': headline,
        'desktop': desktop,
        'distro': distro,
        'install_mode': install_mode,
        'pkg_installed': pkg_ok,
        'host': host,
        'host_active': host_active,
        'host_enabled': host_enabled == 'enabled',
        'watchdog_active': wd_active == 'active',
        'watchdog_enabled': wd_enabled == 'enabled',
        'tray_active': tray_active == 'active',
        'tray_enabled': tray_enabled == 'enabled',
        'paused_by_user': paused,
        'monitor': monitor,
        'connected_clients': clients,
        'last_denied': last_denied,
        'notify_connections': bool(prefs.get('notify_connections', True)),
        'check_updates': bool(prefs.get('check_updates', True)),
        'auto_route_audio': bool(prefs.get('auto_route_audio', True)),
        'audio_routed': AUDIO_STATE_FILE.exists(),
        'update_info': update_info,
        'has_portal_token': has_token,
        'watchdog_state': wd_state,
    }


def ensure_settings_for_active_host():
    """Ensure settings.json exists when a single host#*.json is already registered (e.g. system packages)."""
    if read_settings():
        return
    host = active_host_info()
    if host:
        write_settings(host['path'], host['host_id'])


def start_host():
    ensure_settings_for_active_host()
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PAUSED_FILE.unlink(missing_ok=True)
    res = _userctl('start', HOST_UNIT, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to start service.')
    if unit_state(WATCHDOG_TIMER)[1] == 'enabled':
        _userctl('start', WATCHDOG_TIMER)


def stop_host():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(PAUSED_FILE, f'{int(time.time())}\n', mode=0o600)
    res = _userctl('stop', HOST_UNIT, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to stop service.')


def stop_all_services():
    """Stop the remote host, watchdog timer/service, restore audio, and exit the tray daemon.

    Leaves zero ChromeRemoteWayland or Google CRD background processes running while
    preserving the user's Login autostart preferences for future boots.
    """
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_write(PAUSED_FILE, f'{int(time.time())}\n', mode=0o600)
    restore_audio_from_remote()
    res = _userctl('stop', HOST_UNIT, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to stop remote host.')
    _userctl('stop', WATCHDOG_TIMER, WATCHDOG_UNIT, timeout=15)
    _userctl('stop', TRAY_UNIT, timeout=15)


def restart_host():
    ensure_settings_for_active_host()
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    PAUSED_FILE.unlink(missing_ok=True)
    res = _userctl('restart', HOST_UNIT, timeout=45)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or 'Failed to restart service.')
    if unit_state(WATCHDOG_TIMER)[1] == 'enabled':
        _userctl('start', WATCHDOG_TIMER)


def set_host_autostart(enabled):
    action = 'reenable' if enabled else 'disable'
    res = _userctl(action, HOST_UNIT)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f'Failed to {action} autostart.')


def set_watchdog_enabled(enabled):
    if enabled:
        res = _userctl('reenable', WATCHDOG_TIMER)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or 'Failed to enable watchdog timer.')
        res = _userctl('start', WATCHDOG_TIMER)
    else:
        res = _userctl('disable', '--now', WATCHDOG_TIMER)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'Failed to update watchdog timer.')


def set_tray_autostart(enabled):
    action = 'reenable' if enabled else 'disable'
    res = _userctl(action, TRAY_UNIT)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f'Failed to {action} tray autostart.')


def start_tray():
    res = _userctl('start', TRAY_UNIT, timeout=15)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'Failed to start tray icon service.')


def run_watchdog_now():
    res = _userctl('start', WATCHDOG_UNIT, timeout=50)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or 'Watchdog check failed.')


def monitor_number():
    """Shared display number (1-based, portal order) or None for all displays."""
    try:
        value = int(MONITOR_FILE.read_text().strip())
    except (OSError, ValueError):
        return None
    return value if 1 <= value <= 64 else None


def known_displays():
    """Screens the portal offered on the last host start, in portal order."""
    displays = []
    try:
        lines = STREAMS_FILE.read_text().splitlines()
    except OSError:
        return displays
    for line in lines:
        parts = line.split('\t')
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        displays.append({
            'number': int(parts[0]),
            'name': parts[1],
            'size': parts[2] if len(parts) > 2 else '',
            'position': parts[3] if len(parts) > 3 else '',
        })
    return displays


def describe_display(display):
    label = f"{display['number']}: {display['name']}"
    if display.get('size'):
        label += f" ({display['size']})"
    return label


def set_monitor_number(number):
    """None shares every display (pick one in the Chrome client); N shares only display N."""
    if number is not None and not 1 <= number <= 64:
        raise ValueError('Display number must be between 1 and 64.')
    if number is None:
        MONITOR_FILE.unlink(missing_ok=True)
    else:
        atomic_write(MONITOR_FILE, str(number))
    LEGACY_MULTI_TOKEN_FILE.unlink(missing_ok=True)
    # try-restart also leaves a deliberately stopped host stopped.
    result = _userctl('try-restart', HOST_UNIT, timeout=45)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Could not apply display selection.')


def reset_portal_permission():
    TOKEN_FILE.unlink(missing_ok=True)
    LEGACY_MULTI_TOKEN_FILE.unlink(missing_ok=True)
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
        distro = detect_distro()
        raise RuntimeError(
            'The chrome-remote-desktop host package is not installed yet.\n'
            + distro['crd_hint']
        )

    code, redirect_url = parse_headless_command(headless_command)
    clean_name = validate_registration_inputs(device_name, pin, pin_confirm)

    stop_host()

    CRD_CONFIG_DIR.mkdir(parents=True, mode=0o700, exist_ok=True)
    backup_files = []
    if replace_existing:
        for old_path in sorted(CRD_CONFIG_DIR.glob('host#*.json')):
            bak = old_path.with_suffix('.json.bak')
            old_path.replace(bak)
            backup_files.append((old_path, bak))

    env = user_env()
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
        for orig, bak in backup_files:
            if bak.exists() and not orig.exists():
                bak.replace(orig)
        detail = (proc.stderr or proc.stdout or '').strip()
        tail = '\n'.join(detail.splitlines()[-6:]) if detail else f'start-host exited with code {proc.returncode}'
        raise RuntimeError(f'Google host registration failed.\n\n{tail}')

    for _, bak in backup_files:
        bak.unlink(missing_ok=True)

    new_path, new_meta = configs[0]
    disable_legacy_system_service()
    write_settings(new_path, new_meta['host_id'])

    _userctl('reenable', HOST_UNIT)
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
    clear_settings()
    if clear_portal_token:
        TOKEN_FILE.unlink(missing_ok=True)
        LEGACY_MULTI_TOKEN_FILE.unlink(missing_ok=True)
        STREAMS_FILE.unlink(missing_ok=True)
    return removed


def fetch_logs(unit=HOST_UNIT, lines=120):
    res = subprocess.run(
        ['journalctl', '--user', '-u', unit, '-n', str(lines), '--no-pager'],
        env=user_env(), capture_output=True, text=True, timeout=10,
    )
    return (res.stdout or res.stderr or '(No logs available)').strip()
