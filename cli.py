#!/usr/bin/python3
"""Command-line interface for ChromeRemoteWayland (KDE Plasma & GNOME Wayland)."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import host_manager as hm  # noqa: E402


def cmd_status(args):
    snap = hm.get_status_snapshot()
    if args.json:
        print(json.dumps(snap, indent=2))
        return 0
    print(f'ChromeRemoteWayland v{snap["version"]} ({snap["install_mode"]})')
    print(f'Desktop:  {snap["desktop"]["label"]} | Distro: {snap["distro"]["pretty_name"]}')
    print(f'Status:   {snap["headline"]}')
    clients = snap.get('connected_clients', [])
    if clients:
        for c in clients:
            route = f" ({c['connection']})" if c.get('connection') else ''
            print(f'Client:   {c["email"]}{route}')
    else:
        print('Client:   No active remote session')
    print(
        f'Services: host={snap["host_active"]} (autostart={"on" if snap["host_enabled"] else "off"}), '
        f'watchdog={"on" if snap["watchdog_enabled"] or snap["watchdog_active"] else "off"}, '
        f'tray={"on" if snap["tray_enabled"] else "off"}'
    )
    return 0


def cmd_check_update(args):
    info = hm.check_for_updates(force=True, preferred_source=args.source)
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    if info.get('error'):
        print(f'Update check failed: {info["error"]}', file=sys.stderr)
        return 1
    if info['update_available']:
        print(f'Update available: v{info["current_version"]} -> v{info["latest_version"]} ({info["source"]})')
        print(f'Release page: {info["release_url"]}')
        if info.get('package_url'):
            print(f'Recommended package: {info["package_url"]}')
    else:
        print(f'ChromeRemoteWayland v{info["current_version"]} is up to date (latest: {info["latest_tag"]}).')
    return 0


def cmd_update(args):
    info = hm.check_for_updates(force=True, preferred_source=args.source)
    if info.get('error'):
        print(f'Could not check for updates: {info["error"]}', file=sys.stderr)
        return 1
    if not info['update_available'] and not args.force:
        print(f'Already on the latest version (v{info["current_version"]}).')
        return 0
    res = hm.apply_user_update(info['latest_tag'], source=info['source'], restart_host=args.restart_host)
    print(f'Updated ChromeRemoteWayland to v{res["updated_to"]} (host restarted: {res["restarted_host"]}).')
    return 0


def cmd_enable(_args):
    hm.set_host_autostart(True)
    hm.set_watchdog_enabled(True)
    hm.set_tray_autostart(True)
    print('Enabled host autostart, 60s watchdog timer, and tray autostart.')
    return 0


def cmd_disable(_args):
    hm.set_host_autostart(False)
    hm.set_watchdog_enabled(False)
    hm.set_tray_autostart(False)
    print('Disabled host autostart, watchdog timer, and tray autostart.')
    return 0


def launch_gui(flag):
    cmd = [sys.executable, str(ROOT / 'tray.py')]
    if flag:
        cmd.append(flag)
    os.execv(sys.executable, cmd)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='chrome-remote-wayland',
        description='ChromeRemoteWayland — Chrome Remote Desktop on KDE Plasma & GNOME Wayland.',
    )
    sub = parser.add_subparsers(dest='command')

    sub.add_parser('window', help='Open the GTK3 Control Center window (recommended on GNOME).')
    sub.add_parser('tray', help='Run the system tray icon.')
    sub.add_parser('setup', help='Open the guided Google account registration wizard.')

    p_status = sub.add_parser('status', help='Show current host, client, and watchdog status.')
    p_status.add_argument('--json', action='store_true', help='Output JSON.')

    sub.add_parser('start', help='Start remote access host.')
    sub.add_parser('stop', help='Stop remote access host (pauses watchdog).')
    sub.add_parser('restart', help='Restart remote access host.')
    sub.add_parser('enable', help='Enable autostart for host, watchdog, and tray.')
    sub.add_parser('disable', help='Disable autostart for host, watchdog, and tray.')

    p_chk = sub.add_parser('check-update', help='Check GitHub/GitLab for a newer release.')
    p_chk.add_argument('--source', choices=('github', 'gitlab'), default='github')
    p_chk.add_argument('--json', action='store_true')

    p_upd = sub.add_parser('update', help='Download, verify SHA-256, and install the latest user update.')
    p_upd.add_argument('--source', choices=('github', 'gitlab'), default='github')
    p_upd.add_argument('--restart-host', action='store_true', help='Also restart the running remote host service.')
    p_upd.add_argument('--force', action='store_true', help='Reinstall even if already on the latest version.')

    p_logs = sub.add_parser('logs', help='Show recent service logs.')
    p_logs.add_argument('--watchdog', action='store_true', help='Show watchdog logs instead of host logs.')
    p_logs.add_argument('-n', '--lines', type=int, default=80)

    sub.add_parser('version', help='Print installed version.')

    args = parser.parse_args(argv)
    cmd = args.command or 'window'

    if cmd == 'version':
        print(f'ChromeRemoteWayland {hm.VERSION}')
        return 0
    if cmd == 'status':
        return cmd_status(args)
    if cmd == 'check-update':
        return cmd_check_update(args)
    if cmd == 'update':
        return cmd_update(args)
    if cmd == 'start':
        hm.start_host()
        print('Started remote access.')
        return 0
    if cmd == 'stop':
        hm.stop_host()
        print('Stopped remote access.')
        return 0
    if cmd == 'restart':
        hm.restart_host()
        print('Restarted remote access.')
        return 0
    if cmd == 'enable':
        return cmd_enable(args)
    if cmd == 'disable':
        return cmd_disable(args)
    if cmd == 'logs':
        unit = hm.WATCHDOG_UNIT if args.watchdog else hm.HOST_UNIT
        print(hm.fetch_logs(unit, lines=args.lines))
        return 0
    if cmd == 'tray':
        launch_gui(None)
    if cmd == 'setup':
        launch_gui('--setup')
    if cmd == 'window':
        launch_gui('--window')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f'Error: {exc}', file=sys.stderr)
        sys.exit(1)
