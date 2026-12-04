#!/usr/bin/python3
"""Per-user installation for ChromeRemoteWayland on KDE Plasma & GNOME Wayland.

Supports Arch Linux, Debian/Ubuntu, Fedora/RHEL, openSUSE, and generic Linux.
No Google credentials or binaries are distributed or modified.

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
BIN_DIR = HOME / '.local/bin'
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


def distro_deps_hint():
    info = {}
    try:
        for line in Path('/etc/os-release').read_text(errors='replace').splitlines():
            if '=' in line and not line.startswith('#'):
                k, v = line.split('=', 1)
                info[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    tokens = {info.get('ID', '').lower(), *info.get('ID_LIKE', '').lower().split()}
    if 'arch' in tokens:
        return 'sudo pacman -S --needed base-devel glib2 pipewire python pkgconf pyside6'
    if 'debian' in tokens or 'ubuntu' in tokens:
        return 'sudo apt install -y build-essential pkg-config libglib2.0-dev libpipewire-0.3-dev libsystemd-dev python3 python3-pyqt6 pulseaudio-utils'
    if 'fedora' in tokens or 'rhel' in tokens:
        return 'sudo dnf install -y gcc pkgconf-pkg-config glib2-devel pipewire-devel systemd-devel python3 python3-pyqt6 pulseaudio-utils'
    if 'suse' in tokens:
        return 'sudo zypper install -y gcc pkg-config glib2-devel pipewire-devel systemd-devel python3 python3-qt6 pulseaudio-utils'
    return 'Install gcc, pkg-config, glib2-devel, pipewire-devel, systemd-devel, python3, and PySide6 or PyQt6'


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
            'https://remotedesktop.google.com/headless first (or use --allow-unregistered '
            'to open the guided tray wizard); for multiple registrations use --host-config PATH.'
        )
    return valid[0]


def can_compile():
    if not (shutil.which('cc') and shutil.which('pkg-config')):
        return False
    check = subprocess.run(
        ['pkg-config', '--exists', 'gio-unix-2.0', 'libpipewire-0.3'],
        env=ENV, capture_output=True,
    )
    return check.returncode == 0


def can_compile_tray():
    if not (shutil.which('cc') and shutil.which('pkg-config') and (SOURCE / 'tray-daemon.c').exists()):
        return False
    check = subprocess.run(
        ['pkg-config', '--exists', 'gio-unix-2.0', 'libsystemd'],
        env=ENV, capture_output=True,
    )
    return check.returncode == 0


def build(output):
    flags = shlex.split(
        run(['pkg-config', '--cflags', '--libs', 'gio-unix-2.0', 'libpipewire-0.3'], capture_output=True, text=True).stdout
    )
    run([
        'cc', '-Wall', '-Wextra', '-Werror', '-O2', '-fPIC', '-shared',
        str(SOURCE / 'portal-monitor.c'), '-o', str(output),
        '-Wl,--no-as-needed', *flags, '-ldl',
    ])


def build_tray(output):
    flags = shlex.split(
        run(['pkg-config', '--cflags', '--libs', 'gio-unix-2.0', 'libsystemd'], capture_output=True, text=True).stdout
    )
    run([
        'cc', '-Wall', '-Wextra', '-Werror', '-O2',
        str(SOURCE / 'tray-daemon.c'), '-o', str(output),
        *flags,
    ])


def verify_requirements(require_crd_binary=True, force_desktop=False, prebuilt_so=None):
    if os.geteuid() == 0:
        sys.exit('Run as the desktop user, not root.')

    if not force_desktop:
        desktop = ENV.get('XDG_CURRENT_DESKTOP', '').upper()
        session = ENV.get('XDG_SESSION_TYPE', '').lower()
        is_supported_de = ('KDE' in desktop or 'PLASMA' in desktop or 'GNOME' in desktop)
        if not is_supported_de or session != 'wayland':
            sys.exit(
                'Run from an active KDE Plasma Wayland or GNOME Wayland desktop session '
                '(or pass --force-desktop to override).'
            )

    need_tools = ['systemctl']
    if not force_desktop:
        need_tools.append('busctl')
    if not (prebuilt_so and Path(prebuilt_so).is_file()):
        need_tools.extend(['cc', 'pkg-config'])
    missing = [name for name in need_tools if not shutil.which(name)]
    if missing:
        sys.exit('Missing: ' + ', '.join(missing) + '. Install dependencies first:\n  ' + distro_deps_hint())

    if require_crd_binary and not Path('/opt/google/chrome-remote-desktop/chrome-remote-desktop-host').exists():
        sys.exit(
            'Install the chrome-remote-desktop host package first '
            '(AUR chrome-remote-desktop on Arch, or Google .deb on Debian/Ubuntu). '
            'Google binaries are not bundled.'
        )

    if not force_desktop:
        result = run([
            'busctl', '--user', 'get-property', 'org.freedesktop.portal.Desktop',
            '/org/freedesktop/portal/desktop', 'org.freedesktop.portal.RemoteDesktop', 'version',
        ], capture_output=True, text=True)
        if int(result.stdout.split()[-1]) < 2:
            sys.exit('RemoteDesktop portal version 2 or newer is required (xdg-desktop-portal-kde or xdg-desktop-portal-gnome).')


def tray_dependencies_available():
    check = subprocess.run(
        [
            sys.executable, '-c',
            'try:\n    import PySide6.QtWidgets\nexcept ImportError:\n    import PyQt6.QtWidgets',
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
    hicolor = DATA / 'icons/hicolor/scalable/apps'
    hicolor.mkdir(parents=True, mode=0o755, exist_ok=True)
    for icon in sorted(src_icons.glob('*.svg')):
        data = icon.read_bytes()
        atomic_write(dst_icons / icon.name, data, 0o644)
        atomic_write(hicolor / icon.name, data, 0o644)


def install_cli_shim():
    if not (SOURCE / 'cli.py').exists():
        return
    shim = (
        '#!/bin/sh\n'
        'exec /usr/bin/python3 "$HOME/.local/lib/crd-wayland-monitor/cli.py" "$@"\n'
    )
    try:
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(BIN_DIR / 'chrome-remote-wayland', shim, 0o755)
    except OSError:
        pass


def install(args):
    no_tray = getattr(args, 'no_tray', False)
    allow_unregistered = getattr(args, 'allow_unregistered', False)
    force_desktop = getattr(args, 'force_desktop', False)
    skip_host_restart = getattr(args, 'skip_host_restart', False)
    prebuilt_arg = getattr(args, 'prebuilt_so', None)
    prebuilt_tray_arg = getattr(args, 'prebuilt_tray', None)

    prebuilt_so = Path(prebuilt_arg) if prebuilt_arg else (SOURCE / 'portal-monitor.so' if (SOURCE / 'portal-monitor.so').is_file() else None)
    prebuilt_tray = Path(prebuilt_tray_arg) if prebuilt_tray_arg else (SOURCE / 'crd-tray' if (SOURCE / 'crd-tray').is_file() else None)

    configs = find_host_configs(args.host_config)
    if not args.host_config and len(configs) > 1:
        for saved in (STATE / 'settings.json', DEST / 'settings.json'):
            if not saved.exists():
                continue
            try:
                active = json.loads(saved.read_text())
                configs_active = [(p, d) for p, d in configs if
                                  isinstance(active, dict) and str(p) == active.get('host_config')
                                  and d['host_id'] == active.get('host_id')]
                if len(configs_active) == 1:
                    configs = configs_active
            except (OSError, ValueError):
                pass
            break
    if args.host_config or len(configs) > 1:
        verify_requirements(require_crd_binary=True, force_desktop=force_desktop, prebuilt_so=prebuilt_so)
        config, data = host_config(args.host_config)
    elif len(configs) == 1:
        verify_requirements(require_crd_binary=True, force_desktop=force_desktop, prebuilt_so=prebuilt_so)
        config, data = configs[0]
    elif allow_unregistered:
        verify_requirements(require_crd_binary=False, force_desktop=force_desktop, prebuilt_so=prebuilt_so)
        config, data = None, None
    else:
        verify_requirements(require_crd_binary=True, force_desktop=force_desktop, prebuilt_so=prebuilt_so)
        host_config(args.host_config)
        return

    has_native_tray = False
    with tempfile.TemporaryDirectory(prefix='crd-wayland-build-') as temp:
        library = Path(temp) / 'portal-monitor.so'
        if prebuilt_so and prebuilt_so.is_file() and not can_compile():
            shutil.copy2(prebuilt_so, library)
        else:
            build(library)

        tray_bin = Path(temp) / 'crd-tray'
        if can_compile_tray():
            build_tray(tray_bin)
            has_native_tray = True
        elif prebuilt_tray and prebuilt_tray.is_file():
            shutil.copy2(prebuilt_tray, tray_bin)
            has_native_tray = True

        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        DEST.mkdir(parents=True, mode=0o700, exist_ok=True)
        for name in ('launch.py', 'watchdog.py', 'host_manager.py', 'tray.py', 'cli.py', 'portal-monitor.c', 'tray-daemon.c'):
            src = SOURCE / name
            if src.exists():
                atomic_write(DEST / name, src.read_bytes(), 0o700 if name.endswith('.py') else 0o600)
        atomic_write(DEST / 'portal-monitor.so', library.read_bytes(), 0o700)
        if has_native_tray:
            atomic_write(DEST / 'crd-tray', tray_bin.read_bytes(), 0o700)
        install_icons()
        install_cli_shim()

    if config and data:
        payload = json.dumps({'host_config': str(config), 'host_id': data['host_id']}) + '\n'
        atomic_write(STATE / 'settings.json', payload, 0o600)
        atomic_write(DEST / 'settings.json', payload, 0o600)

    for unit_name in (UNIT, WATCHDOG_UNIT, WATCHDOG_TIMER, TRAY_UNIT):
        src = SOURCE / unit_name
        if src.exists():
            content = src.read_text()
            if unit_name == TRAY_UNIT and not has_native_tray:
                content = content.replace(
                    'ExecStart=%h/.local/lib/crd-wayland-monitor/crd-tray',
                    'ExecStart=/usr/bin/python3 %h/.local/lib/crd-wayland-monitor/tray.py --tray',
                )
            atomic_write(CONFIG / 'systemd/user' / unit_name, content, 0o644)

    for app_name in (APP, TRAY_APP):
        src = SOURCE / app_name
        if src.exists():
            atomic_write(DATA / 'applications' / app_name, src.read_bytes(), 0o644)

    userctl('daemon-reload')
    if shutil.which('update-desktop-database'):
        subprocess.run(['update-desktop-database', str(DATA / 'applications')], env=ENV, check=False)

    if config and data:
        stop_previous_system_host()
        try:
            userctl('reenable', UNIT)
            if not skip_host_restart:
                userctl('restart', UNIT)
            userctl('reenable', WATCHDOG_TIMER)
            userctl('start', WATCHDOG_TIMER)
            if not skip_host_restart:
                time.sleep(2)
                userctl('is-active', '--quiet', UNIT)
        except subprocess.CalledProcessError:
            print('Installation did not finish. Use ./install.sh --uninstall --restore-previous to restore the earlier system service.', file=sys.stderr)
            raise

    tray_started = False
    if not no_tray and (SOURCE / TRAY_UNIT).exists():
        if has_native_tray or tray_dependencies_available():
            try:
                userctl('reenable', TRAY_UNIT)
                userctl('restart', TRAY_UNIT)
                tray_started = True
            except subprocess.CalledProcessError:
                print('Note: tray service could not be started automatically.', file=sys.stderr)
        else:
            print(
                'Note: optional Qt 6 GUI dependencies (PySide6 or PyQt6) missing. Install them to enable the GUI/tray:\n  '
                + distro_deps_hint(),
                file=sys.stderr,
            )

    if config and data:
        if skip_host_restart:
            print('Updated ChromeRemoteWayland files and tray without restarting the active remote host service.')
        else:
            print('Installed. Approve the first physical-screen sharing prompt if shown. Future starts reuse that permission. Google account authentication is unchanged.')
    else:
        print('Installed core helper, watchdog, and tray icon. Open ChromeRemoteWayland -> "Register / Switch Google Account..." to link your Google account.')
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
        BIN_DIR / 'chrome-remote-wayland',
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
    parser.add_argument('--force-desktop', action='store_true', help='Skip desktop environment / portal runtime check.')
    parser.add_argument('--skip-host-restart', action='store_true', help='Update files without restarting the running remote host service.')
    parser.add_argument('--prebuilt-so', help='Path to a precompiled portal-monitor.so (used if gcc/headers are unavailable).')
    parser.add_argument('--prebuilt-tray', help='Path to a precompiled crd-tray binary (used if gcc/libsystemd headers are unavailable).')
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
