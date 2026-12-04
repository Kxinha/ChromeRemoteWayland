#!/usr/bin/python3
"""Self-healing watchdog for Chrome Remote Desktop on KDE Plasma & GNOME Wayland."""
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time

UNIT = 'app-local.crd.WaylandMonitor.service'
DEST = Path.home() / '.local/lib/crd-wayland-monitor'
STATE = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'crd-wayland-monitor'
STATE_FILE = STATE / 'watchdog-state.json'
PAUSED_FILE = STATE / 'paused-by-user'
RUNTIME = Path('/run/user') / str(os.getuid())
ENV = os.environ.copy()
ENV.update(
    XDG_RUNTIME_DIR=str(RUNTIME),
    DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(RUNTIME / 'bus'),
)

STARTUP_GRACE_S = 45.0
NOT_READY_LIMIT_S = 120.0
HEARTBEAT_STALE_S = 900.0  # 15 min (normal Google interval is 4-6 min)
COOLDOWN_S = 120.0
STORM_WINDOW_S = 1800.0
STORM_MAX_RESTARTS = 6

FATAL_LOG_PATTERNS = (
    'PipeWire stream state error:',
    'PipeWire remote error:',
    'Portal session closed unexpectedly',
    'Portal remote desktop session initialization failed:',
    'Failed to initialize capture stream manager',
    'Failed to reconnect to EI session',
    'RemoteDesktop.ConnectToEIS failed',
    'ScreenCast.OpenPipeWireRemote failed',
)

STREAM_ADDED_RE = re.compile(r'\bStream (\d+) added\.')
HEARTBEAT_RE = re.compile(r'\bSending (?:full )?heartbeat\.')


def socket_available(path):
    try:
        if not stat.S_ISSOCK(path.stat().st_mode):
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(path))
        return True
    except OSError:
        return False


def wayland_active():
    return any(socket_available(p) for p in sorted(RUNTIME.glob('wayland-*')))


def internet_reachable():
    try:
        with socket.create_connection(('remotedesktop-pa.googleapis.com', 443), timeout=3):
            return True
    except OSError:
        return False


def get_service_info():
    result = subprocess.run(
        [
            'systemctl', '--user', 'show', UNIT,
            '-p', 'ActiveState', '-p', 'SubState', '-p', 'InvocationID',
            '-p', 'ActiveEnterTimestampMonotonic', '-p', 'MainPID',
        ],
        env=ENV, capture_output=True, text=True, timeout=10,
    )
    props = {}
    for line in result.stdout.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            props[k] = v.strip()
    enter_us = int(props.get('ActiveEnterTimestampMonotonic') or '0')
    now_mono = time.clock_gettime(time.CLOCK_MONOTONIC)
    uptime_s = max(0.0, now_mono - (enter_us / 1_000_000.0)) if enter_us > 0 else 0.0
    return {
        'active_state': props.get('ActiveState', 'unknown'),
        'sub_state': props.get('SubState', 'unknown'),
        'invocation_id': props.get('InvocationID', ''),
        'uptime_s': uptime_s,
        'main_pid': int(props.get('MainPID') or '0'),
    }


def get_invocation_logs(invocation_id):
    if not invocation_id:
        return []
    result = subprocess.run(
        [
            'journalctl', '--user', f'_SYSTEMD_INVOCATION_ID={invocation_id}',
            '--output=json', '--no-pager',
        ],
        env=ENV, capture_output=True, text=True, timeout=15,
    )
    entries = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            ts_us = int(obj.get('__REALTIME_TIMESTAMP', '0'))
            msg = obj.get('MESSAGE', '')
            if isinstance(msg, list):
                msg = bytes(msg).decode('utf-8', errors='replace')
            entries.append((ts_us / 1_000_000.0, str(msg)))
        except (ValueError, TypeError):
            continue
    return entries


def get_pipewire_nodes():
    try:
        result = subprocess.run(
            ['pw-dump'], env=ENV, capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    nodes = {}
    for obj in data:
        if obj.get('type') == 'PipeWire:Interface:Node' and 'id' in obj:
            state = obj.get('info', {}).get('state', '')
            nodes[int(obj['id'])] = str(state)
    return nodes


def evaluate_health(
    service_info,
    log_entries,
    pipewire_nodes,
    now_ts,
    check_internet=internet_reachable,
    paused_by_user=False,
    configured=True,
):
    if not configured:
        return ('ok', 'not registered')

    active_state = service_info.get('active_state', 'unknown')
    sub_state = service_info.get('sub_state', 'unknown')
    uptime_s = float(service_info.get('uptime_s', 0.0))

    if paused_by_user and active_state in ('inactive', 'deactivating'):
        return ('ok', 'paused by user')
    if active_state in ('activating', 'reloading'):
        return ('ok', f'service transitioning ({active_state}/{sub_state})')
    if active_state != 'active':
        return ('restart', f'service not active ({active_state}/{sub_state})')
    if uptime_s < STARTUP_GRACE_S:
        return ('ok', f'startup grace ({int(uptime_s)}s)')

    portal_started = False
    portal_init_ok = False
    waiting_initial_prompt = False
    host_ready = False
    stream_ids = []
    last_heartbeat_ts = None

    for ts, msg in log_entries:
        for pattern in FATAL_LOG_PATTERNS:
            if pattern in msg:
                return ('restart', f'fatal log detected: {pattern}')
        if 'crd-monitor: requesting initial persistent portal permission' in msg:
            waiting_initial_prompt = True
        if 'RemoteDesktop.Start succeeded.' in msg:
            portal_started = True
            stream_ids = []
        if 'Portal remote desktop session initialization succeeded.' in msg:
            portal_init_ok = True
        if 'Host ready to receive connections.' in msg:
            host_ready = True
        m_stream = STREAM_ADDED_RE.search(msg)
        if m_stream:
            stream_ids.append(int(m_stream.group(1)))
        if HEARTBEAT_RE.search(msg):
            last_heartbeat_ts = ts

    if waiting_initial_prompt and not portal_started:
        return ('ok', 'waiting for initial user portal approval')

    if not portal_init_ok:
        return ('restart', f'portal initialization did not complete after {int(uptime_s)}s')

    for stream_id in stream_ids if pipewire_nodes is not None else ():
        if stream_id not in pipewire_nodes:
            return ('restart', f'PipeWire stream node {stream_id} disappeared')
        if pipewire_nodes[stream_id] == 'error':
            return ('restart', f'PipeWire stream node {stream_id} entered error state')

    if uptime_s >= NOT_READY_LIMIT_S and not host_ready:
        if check_internet():
            return ('restart', f'host not ready after {int(uptime_s)}s with internet reachable')
        return ('ok', 'waiting for internet connectivity')

    if uptime_s >= HEARTBEAT_STALE_S:
        gap = (now_ts - last_heartbeat_ts) if last_heartbeat_ts is not None else uptime_s
        if gap > HEARTBEAT_STALE_S:
            if check_internet():
                return ('restart', f'no heartbeat for {int(gap)}s')
            return ('ok', f'no heartbeat for {int(gap)}s while offline')

    return ('ok', 'healthy')


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write((json.dumps(state, indent=2) + '\n').encode())
        handle.flush()
        os.fsync(handle.fileno())
    tmp.chmod(0o600)
    tmp.replace(STATE_FILE)


def host_is_configured():
    for settings_path in (STATE / 'settings.json', Path(__file__).resolve().parent / 'settings.json', DEST / 'settings.json'):
        if not settings_path.exists():
            continue
        try:
            data = json.loads(settings_path.read_text())
            if data.get('host_config') and Path(data['host_config']).exists():
                return True
        except (OSError, ValueError):
            continue
    return False


def main():
    if not wayland_active():
        return 0

    now_ts = time.time()
    state = load_state()
    configured = host_is_configured()
    paused = PAUSED_FILE.exists()
    service_info = get_service_info()
    logs = get_invocation_logs(service_info['invocation_id']) if service_info['active_state'] == 'active' else []
    pw_nodes = get_pipewire_nodes() if service_info['active_state'] == 'active' else None

    action, reason = evaluate_health(
        service_info, logs, pw_nodes, now_ts,
        paused_by_user=paused, configured=configured,
    )
    state['last_check_ts'] = int(now_ts)
    state['last_status'] = action
    state['last_reason'] = reason

    if action == 'restart':
        last_restart = float(state.get('last_restart_ts', 0))
        recent = [float(t) for t in state.get('recent_restarts', []) if now_ts - float(t) < STORM_WINDOW_S]
        if now_ts - last_restart < COOLDOWN_S:
            print(f'crd-watchdog: restart suppressed by cooldown ({reason})', flush=True)
            state['last_status'] = 'cooldown'
            save_state(state)
            return 0
        if len(recent) >= STORM_MAX_RESTARTS:
            print(f'crd-watchdog: restart storm guard active ({len(recent)} restarts in 30m); reason={reason}', flush=True)
            state['last_status'] = 'storm-guard'
            save_state(state)
            return 0

        print(f'crd-watchdog: recovering {UNIT} — {reason}', flush=True)
        subprocess.run(['systemctl', '--user', 'restart', UNIT], env=ENV, check=False, timeout=45)
        recent.append(now_ts)
        state['last_restart_ts'] = int(now_ts)
        state['recent_restarts'] = [int(t) for t in recent]
        state['last_recovery_ts'] = int(now_ts)
        state['last_recovery_reason'] = reason
        state['total_recoveries'] = int(state.get('total_recoveries', 0)) + 1

    save_state(state)
    return 0


if __name__ == '__main__':
    sys.exit(main())
