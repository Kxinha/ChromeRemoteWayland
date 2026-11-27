#!/usr/bin/python3
"""Per-user installation for ChromeRemoteWayland; no credentials are distributed or modified.

Originally based on Nyvrane/crd-wayland-monitor (MIT License).
"""
import argparse
import getpass
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path(__file__).resolve().parent
HOME = Path.home()
DEST = HOME / '.local/lib/crd-wayland-monitor'
STATE = Path(os.environ.get('XDG_STATE_HOME', str(HOME / '.local/state'))) / 'crd-wayland-monitor'
CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', str(HOME / '.config')))
DATA = Path(os.environ.get('XDG_DATA_HOME', str(HOME / '.local/share')))
UNIT = 'app-local.crd.WaylandMonitor.service'
WATCHDOG_UNIT = 'crd-wayland-watchdog.service'
WATCHDOG_TIMER = 'crd-wayland-watchdog.timer'
TRAY_UNIT = 'crd-wayland-tray.service'
APP = 'local.crd.WaylandMonitor.desktop'
TRAY_APP = 'chrome-remote-wayland-tray.desktop'
ENV = os.environ.copy()
ENV.update(
    XDG_RUNTIME_DIR='/run/user/' + str(os.getuid()),
    DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/' + str(os.getuid()) + '/bus',
)


def run(args, **kwargs):
    return subprocess.run(args, env=ENV, check=True, **kwargs)


def userctl(*args, **kwargs):
    return run(['systemctl', '--user', *args], **kwargs)


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(content.encode() if isinstance(content, str) else content)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.chmod(mode)
    tmp.replace(path)


def find_host_configs(argument=None):
    paths = [Path(argument).expanduser()] if argument else sorted((HOME / '.config/chrome-remote-desktop').glob('host#*.json'))
    valid = []
    for path in paths:
        try:
            data = json.loads(path.read_text())
            if data.get('host_id') and data.get('host_name') and data.get('private_key'):
                valid.append((path.resolve(), data))
        except (OSError, ValueError):
            continue
    return valid


def host_config(argument):
    valid = find_host_configs(argument)
    if len(valid) != 1:
        sys.exit(
            'One existing CRD registration is required. Register through '
            'https://remotedesktop.google.com/headless first (or use the tray wizard); '
            'for multiple registrations use --host-config PATH.'
        )
    return valid[0]


def build(output):
    flags = shlex.split(
        run(['pkg-config', '--cflags', '--libs', 'gio-unix-2.0', 'libpipewire-0.3'], capture_output=True, text=True).stdout
    )
    run([
        'cc', '-Wall', '-Wextra', '-Werror', '-O2', '-fPIC', '-shared',
        str(SOURCE / 'portal-monitor.c'), '-o', str(output),
        '-Wl,--no-as-needed', *flags, '-ldl',
    ])


def verify_requirements(require_crd_binary=True):
    if os.geteuid() == 0:
        sys.exit('Run as the desktop user, not root.')
    if not Path('/etc/arch-release').exists():
        sys.exit('This installer currently targets Arch Linux and Arch derivatives.')
    if 'KDE' not in ENV.get('XDG_CURRENT_DESKTOP', '').upper() or ENV.get('XDG_SESSION_TYPE') != 'wayland':
        sys.exit('Run from the existing KDE Plasma Wayland desktop session.')
    missing = [name for name in ('cc', 'pkg-config', 'systemctl', 'busctl') if not shutil.which(name)]
    if missing:
        sys.exit('Missing: ' + ', '.join(missing) + '. Install dependencies first: sudo pacman -S --needed base-devel glib2 pipewire python pkgconf')
    if require_crd_binary and not Path('/opt/google/chrome-remote-desktop/chrome-remote-desktop-host').exists():
        sys.exit('Install the chrome-remote-desktop host package first (AUR: chrome-remote-desktop). Google binaries are not bundled.')
    result = run([
        'busctl', '--user', 'get-property', 'org.freedesktop.portal.Desktop',
        '/org/freedesktop/portal/desktop', 'org.freedesktop.portal.RemoteDesktop', 'version',
    ], capture_output=True, text=True)
    if int(result.stdout.split()[-1]) < 2:
        sys.exit('RemoteDesktop portal version 2 or newer is required.')


def tray_dependencies_available():
    check = subprocess.run(
        [
            sys.executable, '-c',
            'import gi; gi.require_version("Gtk", "3.0"); '
            'from gi.repository import Gtk; '
            'exec("try:\\n gi.require_version(\'AyatanaAppIndicator3\', \'0.1\')\\nexcept Exception:\\n gi.require_version(\'AppIndicator3\', \'0.1\')")',
        ],
        capture_output=True, text=True,
    )
    return check.returncode == 0


def stop_previous_system_host():
    name = 'chrome-remote-desktop@' + getpass.getuser() + '.service'
    previous = {}
    for operation in ('is-enabled', 'is-active'):
        result = subprocess.run(['systemctl', operation, name], env=ENV, capture_output=True, text=True)
        previous[operation] = result.stdout.strip()
    statefile = STATE / 'previous-system-service.json'
    if not statefile.exists():
        atomic_write(statefile, json.dumps({'unit': name, **previous}) + '\n')
    if previous['is-active'] == 'active' or previous['is-enabled'] == 'enabled':
        print('Stopping the separate legacy CRD system service. Authentication may be requested.', flush=True)
        cmd = ['pkexec', 'systemctl', 'disable', '--now', name] if shutil.which('pkexec') else ['systemctl', 'disable', '--now', name]
        run(cmd)


def install_icons():
    src_icons = SOURCE / 'icons'
    if not src_icons.is_dir():
        return
    dst_icons = DEST / 'icons'
    dst_icons.mkdir(parents=True, mode=0o755, exist_ok=True)
    for icon in sorted(src_icons.glob('*.svg')):
        atomic_write(dst_icons / icon.name, icon.read_bytes(), 0o644)


def install(args):
    no_tray = getattr(args, 'no_tray', False)
    allow_unregistered = getattr(args, 'allow_unregistered', False)

    configs = find_host_configs(args.host_config)
    if args.host_config or len(configs) > 1:
        verify_requirements(require_crd_binary=True)
        config, data = host_config(args.host_config)
    elif len(configs) == 1:
        verify_requirements(require_crd_binary=True)
        config, data = configs[0]
    elif allow_unregistered:
        verify_requirements(require_crd_binary=False)
        config, data = None, None
    else:
        verify_requirements(require_crd_binary=True)
        host_config(args.host_config)  # exits with guidance
        return

    with tempfile.TemporaryDirectory(prefix='crd-wayland-build-') as temp:
        library = Path(temp) / 'portal-monitor.so'
        build(library)
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        DEST.mkdir(parents=True, mode=0o700, exist_ok=True)
        for name in ('launch.py', 'watchdog.py', 'host_manager.py', 'tray.py', 'portal-monitor.c'):
            src = SOURCE / name
            if src.exists():
                atomic_write(DEST / name, src.read_bytes(), 0o700 if name.endswith('.py') else 0o600)
        atomic_write(DEST / 'portal-monitor.so', library.read_bytes(), 0o700)
        install_icons()

    if config and data:
        atomic_write(DEST / 'settings.json', json.dumps({'host_config': str(config), 'host_id': data['host_id']}) + '\n')

    for unit_name in (UNIT, WATCHDOG_UNIT, WATCHDOG_TIMER, TRAY_UNIT):
        src = SOURCE / unit_name
        if src.exists():
            atomic_write(CONFIG / 'systemd/user' / unit_name, src.read_bytes(), 0o644)

    for app_name in (APP, TRAY_APP):
        src = SOURCE / app_name
        if src.exists():
            atomic_write(DATA / 'applications' / app_name, src.read_bytes(), 0o644)

    userctl('daemon-reload')
    if shutil.which('update-desktop-database'):
        run(['update-desktop-database', str(DATA / 'applications')])

    if config and data:
        stop_previous_system_host()
        try:
            userctl('enable', UNIT)
            userctl('restart', UNIT)
            userctl('enable', '--now', WATCHDOG_TIMER)
            time.sleep(2)
            userctl('is-active', '--quiet', UNIT)
        except subprocess.CalledProcessError:
            print('Installation did not finish. Use ./install.sh --uninstall --restore-previous to restore the earlier system service.', file=sys.stderr)
            raise

    tray_started = False
    if not no_tray and (SOURCE / TRAY_UNIT).exists():
        if tray_dependencies_available():
            try:
                userctl('enable', TRAY_UNIT)
                userctl('restart', TRAY_UNIT)
                tray_started = True
            except subprocess.CalledProcessError:
                print('Note: tray service could not be started automatically.', file=sys.stderr)
        else:
            print(
                'Note: optional tray dependencies missing. Install python-gobject gtk3 libayatana-appindicator '
                'to enable the system tray icon.',
                file=sys.stderr,
            )

    if config and data:
        print('Installed. Approve the first physical-screen sharing prompt if shown. Future starts reuse that permission. Google account authentication is unchanged.')
    else:
        print('Installed core helper, watchdog, and tray icon. Open the tray icon -> "Register / Switch Google Account..." to link your Google account.')
        if tray_started:
            subprocess.Popen([sys.executable, str(DEST / 'tray.py'), '--setup'], env=ENV)


def uninstall(args):
    for unit_name in (TRAY_UNIT, WATCHDOG_TIMER, UNIT):
        try:
            userctl('disable', '--now', unit_name)
        except subprocess.CalledProcessError:
            pass
    for path in (
        CONFIG / 'systemd/user' / UNIT,
        CONFIG / 'systemd/user' / WATCHDOG_UNIT,
        CONFIG / 'systemd/user' / WATCHDOG_TIMER,
        CONFIG / 'systemd/user' / TRAY_UNIT,
        DATA / 'applications' / APP,
        DATA / 'applications' / TRAY_APP,
    ):
        path.unlink(missing_ok=True)
    userctl('daemon-reload')
    if args.restore_previous and (STATE / 'previous-system-service.json').exists():
        data = json.loads((STATE / 'previous-system-service.json').read_text())
        if data['is-enabled'] == 'enabled':
            cmd = ['pkexec', 'systemctl', 'enable', data['unit']] if shutil.which('pkexec') else ['systemctl', 'enable', data['unit']]
            run(cmd)
        if data['is-active'] == 'active':
            cmd = ['pkexec', 'systemctl', 'start', data['unit']] if shutil.which('pkexec') else ['systemctl', 'start', data['unit']]
            run(cmd)
    print('Disabled and uninstalled the user services and application entries. Local library and private state are retained for recovery.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host-config', help='Explicit path to a Chrome Remote Desktop host#*.json file.')
    parser.add_argument('--allow-unregistered', action='store_true', help='Install helper and tray wizard before registering with Google.')
    parser.add_argument('--no-tray', action='store_true', help='Skip enabling/starting the system tray icon.')
    parser.add_argument('--uninstall', action='store_true', help='Disable and remove installed user services and desktop entries.')
    parser.add_argument('--restore-previous', action='store_true', help='Restore previous system CRD service state on uninstall.')
    parser.add_argument('--status', action='store_true', help='Show status of host service, watchdog timer, and tray icon.')
    args = parser.parse_args()
    if args.status:
        subprocess.run(['systemctl', '--user', 'status', UNIT, WATCHDOG_TIMER, TRAY_UNIT, '--no-pager'], env=ENV)
    elif args.uninstall:
        uninstall(args)
    else:
        install(args)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit('A setup command failed (exit %d). See the message above.' % error.returncode)
