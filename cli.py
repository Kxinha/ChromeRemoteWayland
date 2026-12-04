#!/usr/bin/python3
"""Command-line interface for ChromeRemoteWayland (KDE Plasma & GNOME Wayland)."""
import argparse
import json
import os
from pathlib import Path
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
        f'tray={"on" if snap["tray_enabled"] else "off"}, '
        f'auto-audio={"on" if snap["auto_route_audio"] else "off"}'
    )
    return 0


def cmd_check_update(args):
    info = hm.check_for_updates(force=not args.quiet, preferred_source=args.source)
    if args.quiet:
        return 0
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


def cmd_audio(args):
    if args.action == 'connect':
        res = hm.route_audio_to_remote()
        if args.json:
            print(json.dumps(res))
        elif res.get('routed'):
            print(f'Audio routed to {res["sink"]} (moved {res.get("moved_streams", 0)} active stream(s)).')
        else:
            print(f'Audio not routed: {res.get("reason")}')
        return 0
    if args.action == 'disconnect':
        res = hm.restore_audio_from_remote()
        if args.json:
            print(json.dumps(res))
        elif res.get('restored'):
            print(f'Restored audio output to {res["sink"]} (moved {res.get("moved_streams", 0)} active stream(s)).')
        else:
            print(f'Audio restore skipped: {res.get("reason")}')
        return 0
    sink = hm.get_default_audio_sink()
    sinks = hm.list_audio_sinks()
    data = {
        'default_sink': sink,
        'crd_sink_available': hm.CRD_AUDIO_SINK in sinks,
        'routed_to_remote': sink == hm.CRD_AUDIO_SINK,
    }
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print(f'Default sink: {sink or "unknown"}')
        print(f'CRD audio sink available: {"yes" if data["crd_sink_available"] else "no"}')
        print(f'Currently routed to remote: {"yes" if data["routed_to_remote"] else "no"}')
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


def launch_tray_daemon():
    native_bin = ROOT / 'crd-tray'
    if native_bin.is_file() and os.access(native_bin, os.X_OK):
        os.execv(str(native_bin), [str(native_bin)])
    os.execv(sys.executable, [sys.executable, str(ROOT / 'tray.py'), '--tray'])


def launch_gui(flag):
    os.execv(sys.executable, [sys.executable, str(ROOT / 'tray.py'), flag])


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='chrome-remote-wayland',
        description='ChromeRemoteWayland — Chrome Remote Desktop on KDE Plasma & GNOME Wayland.',
    )
    sub = parser.add_subparsers(dest='command')

    sub.add_parser('window', help='Open the Qt 6 Control Center window (KDE Plasma & GNOME Wayland).')
    sub.add_parser('tray', help='Run the ultra-light native system tray daemon.')
    sub.add_parser('setup', help='Open the guided Google account registration wizard.')

    displays = sub.add_parser('monitor', help='Show or change the shared display. Changes restart a running host.')
    displays.add_argument('selection', nargs='?',
                          help='all (default: every screen, pick one in the Chrome Remote Desktop side panel) '
                               'or a screen number from the list to share only that screen.')

    p_status = sub.add_parser('status', help='Show current host, client, and watchdog status.')
    p_status.add_argument('--json', action='store_true', help='Output JSON.')

    sub.add_parser('start', help='Start remote access host.')
    sub.add_parser('stop', help='Stop remote access host (pauses watchdog).')
    sub.add_parser('stop-all', help='Stop remote host, watchdog, and tray icon (0 background processes).')
    sub.add_parser('restart', help='Restart remote access host.')
    sub.add_parser('enable', help='Enable autostart for host, watchdog, and tray.')
    sub.add_parser('disable', help='Disable autostart for host, watchdog, and tray.')

    p_audio = sub.add_parser('audio', help='Route or restore PipeWire/PulseAudio output for remote sessions.')
    p_audio.add_argument('action', nargs='?', choices=('connect', 'disconnect', 'status'), default='status')
    p_audio.add_argument('--json', action='store_true')

    p_chk = sub.add_parser('check-update', help='Check GitHub/GitLab for a newer release.')
    p_chk.add_argument('--source', choices=('github', 'gitlab'), default='github')
    p_chk.add_argument('--json', action='store_true')
    p_chk.add_argument('--quiet', action='store_true', help='Update local cache silently.')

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
    if cmd == 'monitor':
        if args.selection is not None:
            if args.selection in ('all', 'default'):
                value = None
            elif args.selection.isascii() and args.selection.isdigit() and len(args.selection) <= 2:
                value = int(args.selection)
            else:
                parser.error('Use all or a screen number from 1 to 64.')
            try:
                hm.set_monitor_number(value)
            except ValueError as exc:
                parser.error(str(exc))
            except RuntimeError as exc:
                parser.exit(1, str(exc) + '\n')
        number = hm.monitor_number()
        print('Shared: ' + (f'only screen {number}' if number else 'all screens (pick one in the Chrome Remote Desktop side panel)'))
        known = hm.known_displays()
        if known:
            print('Screens seen on the last host start:')
            for display in known:
                print('  ' + hm.describe_display(display))
        return 0
    if cmd == 'status':
        return cmd_status(args)
    if cmd == 'audio':
        return cmd_audio(args)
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
    if cmd == 'stop-all':
        hm.stop_all_services()
        print('Stopped remote host, watchdog, and tray icon.')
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
        launch_tray_daemon()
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
