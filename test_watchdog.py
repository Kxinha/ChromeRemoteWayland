import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location('crd_watchdog', Path(__file__).resolve().parent / 'watchdog.py')
watchdog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog)


def healthy_logs(now=10000.0):
    return [
        (now - 300, 'crd-monitor: restoring saved portal permission'),
        (now - 300, 'RemoteDesktop.Start succeeded.'),
        (now - 300, 'Stream 439 added.'),
        (now - 300, 'Portal remote desktop session initialization succeeded.'),
        (now - 299, 'Sending full heartbeat.'),
        (now - 299, 'Host ready to receive connections.'),
        (now - 120, 'Sending heartbeat.'),
    ]


class WatchdogTests(unittest.TestCase):
    def test_healthy_session(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 300.0}
        action, reason = watchdog.evaluate_health(info, healthy_logs(now), {439: 'running'}, now, lambda: True)
        self.assertEqual(action, 'ok', reason)

    def test_unconfigured_does_not_restart(self):
        info = {'active_state': 'inactive', 'sub_state': 'dead', 'uptime_s': 0.0}
        action, reason = watchdog.evaluate_health(info, [], None, 10000.0, lambda: True, configured=False)
        self.assertEqual(action, 'ok')
        self.assertIn('not registered', reason)

    def test_paused_by_user_does_not_restart(self):
        info = {'active_state': 'inactive', 'sub_state': 'dead', 'uptime_s': 0.0}
        action, reason = watchdog.evaluate_health(info, [], None, 10000.0, lambda: True, paused_by_user=True)
        self.assertEqual(action, 'ok')
        self.assertIn('paused by user', reason)

    def test_startup_grace(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 12.0}
        action, _ = watchdog.evaluate_health(info, [], {}, now, lambda: True)
        self.assertEqual(action, 'ok')

    def test_inactive_service_triggers_restart(self):
        info = {'active_state': 'failed', 'sub_state': 'failed', 'uptime_s': 0.0}
        action, reason = watchdog.evaluate_health(info, [], None, 10000.0, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('not active', reason)

    def test_initial_portal_prompt_does_not_restart_loop(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 90.0}
        logs = [(now - 90, 'crd-monitor: requesting initial persistent portal permission')]
        action, reason = watchdog.evaluate_health(info, logs, {}, now, lambda: True)
        self.assertEqual(action, 'ok')
        self.assertIn('initial user portal approval', reason)

    def test_pipewire_no_more_input_formats_triggers_restart(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 600.0}
        logs = healthy_logs(now) + [
            (now - 10, '[ERROR] PipeWire stream state error: no more input formats'),
        ]
        action, reason = watchdog.evaluate_health(info, logs, {439: 'idle'}, now, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('PipeWire stream state error', reason)

    def test_hung_portal_init_triggers_restart(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 60.0}
        logs = [
            (now - 60, 'crd-monitor: restoring saved portal permission'),
            (now - 60, 'RemoteDesktop.Start succeeded.'),
            (now - 60, 'Stream 117 added.'),
        ]
        action, reason = watchdog.evaluate_health(info, logs, {117: 'suspended'}, now, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('portal initialization', reason)

    def test_missing_pipewire_node_triggers_restart(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 300.0}
        action, reason = watchdog.evaluate_health(info, healthy_logs(now), {86: 'suspended'}, now, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('439 disappeared', reason)

    def test_error_pipewire_node_triggers_restart(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 300.0}
        action, reason = watchdog.evaluate_health(info, healthy_logs(now), {439: 'error'}, now, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('error state', reason)

    def test_every_shared_display_node_is_checked(self):
        now = 10000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 300.0}
        logs = healthy_logs(now) + [(now - 10, 'Stream 441 added.')]
        self.assertEqual(watchdog.evaluate_health(info, logs, {439: 'running', 441: 'running'}, now, lambda: True)[0], 'ok')
        action, reason = watchdog.evaluate_health(info, logs, {439: 'running'}, now, lambda: True)
        self.assertEqual(action, 'restart')
        self.assertIn('441 disappeared', reason)

    def test_stale_heartbeat_restarts_only_when_online(self):
        now = 20000.0
        info = {'active_state': 'active', 'sub_state': 'running', 'uptime_s': 2000.0}
        logs = [
            (now - 2000, 'RemoteDesktop.Start succeeded.'),
            (now - 2000, 'Stream 439 added.'),
            (now - 2000, 'Portal remote desktop session initialization succeeded.'),
            (now - 1999, 'Host ready to receive connections.'),
            (now - 1200, 'Sending heartbeat.'),
        ]
        action_online, reason = watchdog.evaluate_health(info, logs, {439: 'running'}, now, lambda: True)
        self.assertEqual(action_online, 'restart')
        self.assertIn('no heartbeat', reason)

        action_offline, _ = watchdog.evaluate_health(info, logs, {439: 'running'}, now, lambda: False)
        self.assertEqual(action_offline, 'ok')


if __name__ == '__main__':
    unittest.main()
