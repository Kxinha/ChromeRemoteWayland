import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('crd_installer', Path(__file__).resolve().parent / 'install.py')
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='crd-installer-test-')
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name) / 'home with spaces'
        home.mkdir()
        for name, value in {
            'HOME': home,
            'DEST': home / '.local/lib/crd-wayland-monitor',
            'BIN_DIR': home / '.local/bin',
            'STATE': home / '.local/state/crd-wayland-monitor',
            'CONFIG': home / '.config',
            'DATA': home / '.local/share',
        }.items():
            replacement = patch.object(installer, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.host = home / '.config/chrome-remote-desktop/host#test.json'
        self.host.parent.mkdir(parents=True)
        self.args = types.SimpleNamespace(
            host_config=None,
            restore_previous=False,
            no_tray=True,
            allow_unregistered=False,
            force_desktop=False,
            skip_host_restart=False,
            prebuilt_so=None,
            prebuilt_tray=None,
        )

    def registration(self, suffix=''):
        path = self.host.with_name('host#test' + suffix + '.json')
        path.write_text(json.dumps({
            'host_id': 'fake-host',
            'host_name': 'Test computer',
            'private_key': 'TEST-PRIVATE-KEY-DO-NOT-COPY',
            'oauth_refresh_token': 'TEST-TOKEN-DO-NOT-COPY',
        }))
        return path

    def test_missing_or_ambiguous_registration_does_not_touch_services(self):
        with patch.object(installer, 'verify_requirements'), patch.object(installer, 'userctl') as ctl:
            with self.assertRaises(SystemExit):
                installer.install(self.args)
            ctl.assert_not_called()
            self.registration()
            self.registration('second')
            with self.assertRaises(SystemExit):
                installer.install(self.args)
            ctl.assert_not_called()

    def test_allow_unregistered_installs_helper_and_tray_without_host_start(self):
        self.args.allow_unregistered = True
        self.args.no_tray = False

        def fake_build(output):
            output.write_bytes(b'test-library')

        def fake_build_tray(output):
            output.write_bytes(b'test-tray-bin')

        with patch.object(installer, 'verify_requirements'), \
             patch.object(installer, 'build', side_effect=fake_build), \
             patch.object(installer, 'can_compile_tray', return_value=True), \
             patch.object(installer, 'build_tray', side_effect=fake_build_tray), \
             patch.object(installer, 'tray_dependencies_available', return_value=True), \
             patch.object(installer, 'userctl') as ctl, \
             patch.object(installer, 'run'), \
             patch.object(installer.subprocess, 'run'), \
             patch.object(installer.subprocess, 'Popen') as popen:
            installer.install(self.args)

        self.assertFalse((installer.STATE / 'settings.json').exists())
        self.assertTrue((installer.DEST / 'crd-tray').is_file())
        self.assertTrue((installer.DEST / 'tray.py').is_file())
        self.assertTrue((installer.DEST / 'host_manager.py').is_file())
        self.assertTrue((installer.DEST / 'cli.py').is_file())
        self.assertTrue((installer.BIN_DIR / 'chrome-remote-wayland').is_file())
        self.assertTrue((installer.CONFIG / 'systemd/user' / installer.TRAY_UNIT).is_file())
        self.assertIn('crd-tray', (installer.CONFIG / 'systemd/user' / installer.TRAY_UNIT).read_text())
        self.assertIn(unittest.mock.call('reenable', installer.TRAY_UNIT), ctl.call_args_list)
        self.assertNotIn(unittest.mock.call('restart', installer.UNIT), ctl.call_args_list)
        popen.assert_called_once()

    def test_skip_host_restart_updates_files_and_tray_without_restarting_host(self):
        self.registration()
        self.args.skip_host_restart = True
        self.args.no_tray = False

        def fake_build(output):
            output.write_bytes(b'test-library-v2')

        with patch.object(installer, 'verify_requirements'), \
             patch.object(installer, 'build', side_effect=fake_build), \
             patch.object(installer, 'can_compile_tray', return_value=False), \
             patch.object(installer, 'tray_dependencies_available', return_value=True), \
             patch.object(installer, 'stop_previous_system_host'), \
             patch.object(installer, 'userctl') as ctl, \
             patch.object(installer.subprocess, 'run'):
            installer.install(self.args)

        self.assertNotIn(unittest.mock.call('restart', installer.UNIT), ctl.call_args_list)
        self.assertIn(unittest.mock.call('restart', installer.TRAY_UNIT), ctl.call_args_list)
        self.assertTrue((installer.STATE / 'settings.json').is_file())

    def test_explicit_registration_and_no_credentials_copied(self):
        path = self.registration()
        self.registration('second')
        self.args.host_config = str(path)

        def fake_build(output):
            output.write_bytes(b'test-library')

        with patch.object(installer, 'verify_requirements'), \
             patch.object(installer, 'build', side_effect=fake_build), \
             patch.object(installer, 'can_compile_tray', return_value=False), \
             patch.object(installer, 'userctl') as ctl, \
             patch.object(installer, 'stop_previous_system_host'), \
             patch.object(installer, 'run'), \
             patch.object(installer.subprocess, 'run'), \
             patch.object(installer.time, 'sleep'):
            installer.install(self.args)
            self.args.host_config = None
            installer.install(self.args)
            self.assertEqual(json.loads((installer.STATE / "settings.json").read_text())["host_config"], str(path))

        settings = (installer.STATE / 'settings.json').read_text()
        self.assertNotIn('PRIVATE', settings)
        self.assertNotIn('TOKEN', settings)
        self.assertEqual(json.loads(settings)['host_id'], 'fake-host')
        self.assertEqual((installer.STATE / 'settings.json').stat().st_mode & 0o777, 0o600)
        self.assertTrue((installer.DATA / 'applications' / installer.APP).is_file())
        self.assertTrue((installer.CONFIG / 'systemd/user' / installer.UNIT).is_file())
        self.assertTrue((installer.CONFIG / 'systemd/user' / installer.WATCHDOG_TIMER).is_file())
        self.assertIn(unittest.mock.call('restart', installer.UNIT), ctl.call_args_list)
        self.assertIn(unittest.mock.call('start', installer.WATCHDOG_TIMER), ctl.call_args_list)

    def test_build_failure_leaves_old_services_untouched(self):
        self.registration()
        with patch.object(installer, 'verify_requirements'), \
             patch.object(installer, 'build', side_effect=subprocess.CalledProcessError(1, 'test-compiler')), \
             patch.object(installer, 'stop_previous_system_host') as stop, \
             patch.object(installer, 'userctl') as ctl:
            with self.assertRaises(subprocess.CalledProcessError):
                installer.install(self.args)
            stop.assert_not_called()
            ctl.assert_not_called()

    def test_uninstall_preserves_registration_and_private_state(self):
        self.registration()
        installer.STATE.mkdir(parents=True)
        token = installer.STATE / 'portal-token'
        token.write_text('test-private-token')
        with patch.object(installer, 'userctl'):
            installer.uninstall(self.args)
        self.assertTrue(self.host.exists())
        self.assertEqual(token.read_text(), 'test-private-token')

    def test_systemd_units_avoid_graphical_session_ordering_cycles(self):
        root = Path(__file__).resolve().parent
        for unit_name in (installer.UNIT, installer.WATCHDOG_TIMER, installer.TRAY_UNIT):
            text = (root / unit_name).read_text()
            self.assertIn('WantedBy=graphical-session.target', text, unit_name)
            self.assertIn('After=graphical-session.target', text, unit_name)
            self.assertNotIn('WantedBy=plasma-workspace.target', text, unit_name)


if __name__ == '__main__':
    unittest.main()
