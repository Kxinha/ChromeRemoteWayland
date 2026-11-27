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


if __name__ == '__main__':
    unittest.main()
