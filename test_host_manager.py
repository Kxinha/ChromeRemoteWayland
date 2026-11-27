import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('crd_host_manager', Path(__file__).resolve().parent / 'host_manager.py')
hm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hm)


class HostManagerTests(unittest.TestCase):
    def test_parse_standard_google_headless_command(self):
        cmd = (
            'DISPLAY= /opt/google/chrome-remote-desktop/start-host '
            '--code="4/0AExampleAuthCode1234567890" '
            '--redirect-url="https://remotedesktop.google.com/_/oauthredirect" '
            '--name=$(hostname)'
        )
        code, redirect = hm.parse_headless_command(cmd)
        self.assertEqual(code, '4/0AExampleAuthCode1234567890')
        self.assertEqual(redirect, 'https://remotedesktop.google.com/_/oauthredirect')

    def test_parse_multiline_and_space_separated_flags(self):
        cmd = (
            '/opt/google/chrome-remote-desktop/start-host \\\n'
            '  --code 4/0AMultiLineCode987654321 \\\n'
            '  --redirect-url https://remotedesktop.google.com/_/oauthredirect'
        )
        code, redirect = hm.parse_headless_command(cmd)
        self.assertEqual(code, '4/0AMultiLineCode987654321')
        self.assertEqual(redirect, 'https://remotedesktop.google.com/_/oauthredirect')

    def test_parse_bare_code_uses_default_redirect(self):
        code, redirect = hm.parse_headless_command('4/0ABareOAuthCodeValue1234567890')
        self.assertEqual(code, '4/0ABareOAuthCodeValue1234567890')
        self.assertEqual(redirect, hm.DEFAULT_REDIRECT_URL)

    def test_parse_rejects_invalid_commands(self):
        with self.assertRaises(ValueError):
            hm.parse_headless_command('')
        with self.assertRaises(ValueError):
            hm.parse_headless_command('echo hello world')
        with self.assertRaises(ValueError):
            hm.parse_headless_command('--code="4/0ACode1234567890" --redirect-url="http://insecure.example"')

    def test_validate_registration_inputs(self):
        self.assertEqual(hm.validate_registration_inputs('  my-arch  ', '123456', '123456'), 'my-arch')
        with self.assertRaises(ValueError):
            hm.validate_registration_inputs('', '123456', '123456')
        with self.assertRaises(ValueError):
            hm.validate_registration_inputs('arch', '12345', '12345')
        with self.assertRaises(ValueError):
            hm.validate_registration_inputs('arch', '12345a', '12345a')
        with self.assertRaises(ValueError):
            hm.validate_registration_inputs('arch', '123456', '654321')

    def test_remove_registration_cleans_local_files_without_touching_others(self):
        with tempfile.TemporaryDirectory(prefix='crd-hm-test-') as tmp:
            root = Path(tmp)
            crd_dir = root / '.config/chrome-remote-desktop'
            crd_dir.mkdir(parents=True)
            state_dir = root / '.local/state/crd-wayland-monitor'
            state_dir.mkdir(parents=True)
            lib_dir = root / '.local/lib/crd-wayland-monitor'
            lib_dir.mkdir(parents=True)

            host_json = crd_dir / 'host#abc.json'
            host_json.write_text(json.dumps({
                'host_id': 'id-1',
                'host_name': 'test-pc',
                'private_key': 'FAKE-KEY',
            }))
            settings = lib_dir / 'settings.json'
            settings.write_text(json.dumps({'host_config': str(host_json), 'host_id': 'id-1'}))
            token = state_dir / 'portal-token'
            token.write_text('fake-portal-token')

            with patch.object(hm, 'CRD_CONFIG_DIR', crd_dir), \
                 patch.object(hm, 'SETTINGS_FILE', settings), \
                 patch.object(hm, 'TOKEN_FILE', token), \
                 patch.object(hm, 'stop_host') as stop_mock:
                removed = hm.remove_registration(clear_portal_token=False)
                stop_mock.assert_called_once()
                self.assertEqual(removed, 1)
                self.assertFalse(host_json.exists())
                self.assertFalse(settings.exists())
                self.assertTrue(token.exists())

    def test_parse_connected_clients_lifecycle(self):
        entries = [
            (1000.0, 'Client connected: alice@example.com/chromoting_ftl_aaa'),
            (1001.0, 'Client authenticated: alice@example.com/chromoting_ftl_aaa'),
            (
                1002.0,
                "Channel IP for client: alice@example.com/chromoting_ftl_aaa "
                "ip='198.51.100.10:20387' host_ip='192.0.2.5:22989' channel='' connection='relay'",
            ),
            (1010.0, 'Client connected: bob@example.com/chromoting_ftl_bbb'),
        ]
        clients, denied = hm.parse_connected_clients(entries)
        self.assertIsNone(denied)
        # Pre-auth-only client (bob) must not appear as connected yet
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0]['email'], 'alice@example.com')
        self.assertEqual(clients[0]['jid'], 'alice@example.com/chromoting_ftl_aaa')
        self.assertEqual(clients[0]['remote_ip'], '198.51.100.10:20387')
        self.assertEqual(clients[0]['connection'], 'relay')
        self.assertEqual(clients[0]['connected_at'], 1001.0)

        # Disconnect removes alice cleanly (including repeated disconnect lines)
        entries.extend([
            (1020.0, 'Client disconnected: alice@example.com/chromoting_ftl_aaa; error = OK'),
            (1020.1, 'Client disconnected: alice@example.com/chromoting_ftl_aaa'),
        ])
        clients, denied = hm.parse_connected_clients(entries)
        self.assertEqual(clients, [])
        self.assertIsNone(denied)

    def test_parse_connected_clients_multi_and_denied(self):
        entries = [
            (2000.0, 'Access denied for client: intruder@example.com/chromoting_ftl_bad'),
            (2005.0, 'Client authenticated: first@example.com/chromoting_ftl_111'),
            (2006.0, "Channel IP for client: first@example.com/chromoting_ftl_111 ip='203.0.113.1:5000' connection='direct'"),
            (2010.0, 'Client authenticated: second@example.com/chromoting_ftl_222'),
            (2015.0, 'Client disconnected: first@example.com/chromoting_ftl_111; error = PEER_IS_OFFLINE'),
        ]
        clients, denied = hm.parse_connected_clients(entries)
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0]['email'], 'second@example.com')
        self.assertIsNotNone(denied)
        self.assertEqual(denied['email'], 'intruder@example.com')
        self.assertEqual(denied['timestamp'], 2000.0)

    def test_tray_prefs_defaults_and_persistence(self):
        with tempfile.TemporaryDirectory(prefix='crd-prefs-test-') as tmp:
            state_dir = Path(tmp) / 'state'
            prefs_file = state_dir / 'tray-prefs.json'
            with patch.object(hm, 'STATE', state_dir), patch.object(hm, 'TRAY_PREFS_FILE', prefs_file):
                self.assertEqual(hm.read_tray_prefs(), {'notify_connections': True})
                hm.write_tray_prefs({'notify_connections': False})
                self.assertTrue(prefs_file.exists())
                self.assertEqual(prefs_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(hm.read_tray_prefs(), {'notify_connections': False})
                prefs_file.write_text('{corrupt-json')
                self.assertEqual(hm.read_tray_prefs(), {'notify_connections': True})


if __name__ == '__main__':
    unittest.main()
