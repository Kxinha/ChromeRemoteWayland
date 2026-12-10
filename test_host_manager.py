import hashlib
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
    def test_display_choice_keeps_one_permission(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(hm, 'STATE', Path(tmp)), \
             patch.object(hm, 'TOKEN_FILE', Path(tmp) / 'portal-token'), \
             patch.object(hm, 'LEGACY_MULTI_TOKEN_FILE', Path(tmp) / 'portal-token-multiple'), \
             patch.object(hm, 'MONITOR_FILE', Path(tmp) / 'monitor-number'), \
             patch.object(hm, '_userctl') as ctl:
            ctl.return_value.returncode = 0
            hm.TOKEN_FILE.write_text('existing permission')
            hm.LEGACY_MULTI_TOKEN_FILE.write_text('stale')
            self.assertIsNone(hm.monitor_number())
            hm.set_monitor_number(2)
            self.assertEqual(hm.monitor_number(), 2)
            self.assertFalse(hm.LEGACY_MULTI_TOKEN_FILE.exists())
            ctl.assert_called_with('try-restart', hm.HOST_UNIT, timeout=45)
            hm.set_monitor_number(None)
            self.assertIsNone(hm.monitor_number())
            self.assertEqual(hm.TOKEN_FILE.read_text(), 'existing permission')
            hm.MONITOR_FILE.write_text('garbage')
            self.assertIsNone(hm.monitor_number())
            with self.assertRaises(ValueError):
                hm.set_monitor_number(65)

    def test_known_displays_reads_portal_order(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(hm, 'STREAMS_FILE', Path(tmp) / 'portal-streams'):
            self.assertEqual(hm.known_displays(), [])
            hm.STREAMS_FILE.write_text('1\tDP-4\t1920x1080\t0,585\n2\tHDMI-A-2\n')
            shown = [hm.describe_display(d) for d in hm.known_displays()]
            self.assertEqual(shown, ['1: DP-4 (1920x1080)', '2: HDMI-A-2'])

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

    def test_detect_desktop_kde_and_gnome(self):
        self.assertEqual(hm.detect_desktop({'XDG_CURRENT_DESKTOP': 'KDE', 'XDG_SESSION_TYPE': 'wayland'})['id'], 'kde')
        gnome = hm.detect_desktop({'XDG_CURRENT_DESKTOP': 'ubuntu:GNOME', 'XDG_SESSION_TYPE': 'wayland'})
        self.assertEqual(gnome['id'], 'gnome')
        self.assertEqual(gnome['portal_name'], 'GNOME')
        self.assertEqual(hm.detect_desktop({'XDG_CURRENT_DESKTOP': 'GNOME'})['label'], 'GNOME Wayland')

    def test_detect_distro_families(self):
        with tempfile.TemporaryDirectory(prefix='crd-distro-test-') as tmp:
            p = Path(tmp) / 'os-release'
            p.write_text('ID=arch\nPRETTY_NAME="Arch Linux"\n')
            self.assertEqual(hm.detect_distro(p)['family'], 'arch')
            p.write_text('ID=ubuntu\nID_LIKE=debian\nPRETTY_NAME="Ubuntu 24.04"\n')
            self.assertEqual(hm.detect_distro(p)['family'], 'debian')
            p.write_text('ID=fedora\nPRETTY_NAME="Fedora Linux 42"\n')
            self.assertEqual(hm.detect_distro(p)['family'], 'fedora')
            p.write_text('ID=opensuse-tumbleweed\nID_LIKE="opensuse suse"\nPRETTY_NAME="openSUSE"\n')
            self.assertEqual(hm.detect_distro(p)['family'], 'suse')

    def test_parse_screencast_monitor_kde_and_gnome(self):
        kde_nodes = [
            {'info': {'state': 'running', 'props': {'media.name': 'kwin-screencast-DP-4'}}},
        ]
        self.assertEqual(hm.parse_screencast_monitor_from_pw_dump(kde_nodes), 'DP-4')
        kde_nodes.append({'info': {'state': 'running', 'props': {'media.name': 'kwin-screencast-HDMI-A-2'}}})
        kde_nodes.append({'info': {'state': 'suspended', 'props': {'media.name': 'kwin-screencast-HDMI-A-1'}}})
        self.assertEqual(hm.parse_screencast_monitor_from_pw_dump(kde_nodes), 'DP-4, HDMI-A-2')

        gnome_nodes = [
            {
                'info': {
                    'state': 'running',
                    'props': {
                        'node.name': 'gnome-shell',
                        'media.name': 'meta-screen-cast-src',
                        'media.class': 'Stream/Output/Video',
                    },
                }
            },
        ]
        self.assertEqual(hm.parse_screencast_monitor_from_pw_dump(gnome_nodes), 'GNOME Display')

    def test_version_comparison_and_sha256_verification(self):
        self.assertEqual(hm.parse_version('v2.1.3'), (2, 1, 3))
        self.assertTrue(hm.is_newer_version('v2.0.1', '2.0.0'))
        self.assertFalse(hm.is_newer_version('v2.0.0', '2.0.0'))
        self.assertFalse(hm.is_newer_version('v1.9.9', '2.0.0'))

        with tempfile.TemporaryDirectory(prefix='crd-sha-test-') as tmp:
            archive = Path(tmp) / 'ChromeRemoteWayland-2.0.0.tar.gz'
            archive.write_bytes(b'test-archive-bytes')
            good = hashlib.sha256(b'test-archive-bytes').hexdigest()
            hm.verify_sha256_file(archive, f'{good}  ChromeRemoteWayland-2.0.0.tar.gz\n')
            with self.assertRaises(RuntimeError):
                hm.verify_sha256_file(archive, f'{"0" * 64}  ChromeRemoteWayland-2.0.0.tar.gz\n')

    def test_package_download_info_all_modes(self):
        self.assertTrue(hm.build_package_download_info('v2.0.0', 'github', 'system-pacman')['asset'].endswith('.pkg.tar.zst'))
        self.assertTrue(hm.build_package_download_info('v2.0.0', 'github', 'system-deb')['asset'].endswith('.deb'))
        self.assertTrue(hm.build_package_download_info('v2.0.0', 'gitlab', 'system-rpm')['asset'].endswith('.rpm'))
        self.assertTrue(hm.build_package_download_info('v2.0.0', 'github', 'appimage')['asset'].endswith('.AppImage'))
        self.assertTrue(hm.build_package_download_info('v2.0.0', 'github', 'user')['asset'].endswith('.tar.gz'))

    def _fake_download(self, files):
        def fake(url, dest, timeout=60):
            Path(dest).write_bytes(files[url.rsplit('/', 1)[1]])
        return fake

    def test_system_package_update_installs_with_pkexec(self):
        for mode, asset, cmd in (
            ('system-pacman', 'ChromeRemoteWayland-9.9.9-1-x86_64.pkg.tar.zst', ['pacman', '-U', '--noconfirm']),
            ('system-deb', 'ChromeRemoteWayland_9.9.9_amd64.deb', ['apt-get', 'install', '-y']),
        ):
            files = {asset: b'pkg', 'SHA256SUMS.txt': f'{hashlib.sha256(b"pkg").hexdigest()}  {asset}\n'.encode()}
            run = unittest.mock.Mock(return_value=unittest.mock.Mock(returncode=0, stdout=''))
            with patch.object(hm, '_download_file', self._fake_download(files)), \
                 patch.object(hm, 'detect_install_mode', return_value=mode), \
                 patch.object(hm.shutil, 'which', return_value='/usr/bin/x'), \
                 patch.object(hm, '_userctl') as ctl, patch.object(hm.subprocess, 'run', run):
                res = hm.apply_user_update('v9.9.9', restart_host=False)
                self.assertEqual(res['updated_to'], '9.9.9')
                argv = run.call_args[0][0]
                self.assertEqual(argv[:4], ['pkexec', *cmd])
                self.assertTrue(argv[-1].endswith('/' + asset))
                self.assertNotIn(hm.HOST_UNIT, str(ctl.call_args_list))

                # cancelled password dialog, then a package manager error
                run.return_value.returncode = 126
                with self.assertRaisesRegex(RuntimeError, 'password'):
                    hm.apply_user_update('v9.9.9')
                run.return_value.returncode, run.return_value.stdout = 1, 'conflict'
                with self.assertRaisesRegex(RuntimeError, 'conflict'):
                    hm.apply_user_update('v9.9.9')

                # wrong checksum: the package manager is never called
                files[asset] = b'other'
                run.reset_mock()
                with self.assertRaisesRegex(RuntimeError, 'mismatch'):
                    hm.apply_user_update('v9.9.9')
                run.assert_not_called()

    def test_appimage_file_is_replaced(self):
        asset = 'ChromeRemoteWayland-9.9.9-x86_64.AppImage'
        files = {asset: b'new', 'SHA256SUMS.txt': f'{hashlib.sha256(b"new").hexdigest()}  {asset}\n'.encode()}
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / 'crd.AppImage'
            img.write_bytes(b'old')
            with patch.dict(hm.os.environ, {'APPIMAGE': str(img), 'APPDIR': str(Path(tmp) / 'mnt')}):
                self.assertIsNone(hm.running_appimage())   # some other app's AppImage
                with patch.object(hm, 'MODULE_DIR', Path(tmp) / 'mnt/usr/lib'):
                    self.assertEqual(hm.running_appimage(), str(img.resolve()))
            with patch.object(hm, '_download_file', self._fake_download(files)):
                hm.replace_appimage('v9.9.9', 'github', str(img))
            self.assertEqual(img.read_bytes(), b'new')
            self.assertTrue(img.stat().st_mode & 0o111)

    def test_check_for_updates_caches_result(self):
        with tempfile.TemporaryDirectory(prefix='crd-upd-test-') as tmp:
            state_dir = Path(tmp) / 'state'
            cache_file = state_dir / 'update-cache.json'
            with patch.object(hm, 'STATE', state_dir), \
                 patch.object(hm, 'UPDATE_CACHE_FILE', cache_file), \
                 patch.object(hm, 'detect_install_mode', return_value='user'), \
                 patch.object(hm, 'resolve_latest_release', return_value=('v9.9.9', 'github', 'https://example/v9.9.9')) as res_mock:
                info1 = hm.check_for_updates(force=False)
                self.assertTrue(info1['update_available'])
                self.assertEqual(info1['latest_version'], '9.9.9')
                # Second call within TTL uses cache without calling network again
                info2 = hm.check_for_updates(force=False)
                self.assertEqual(info2['latest_tag'], 'v9.9.9')
                self.assertEqual(res_mock.call_count, 1)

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
            settings = state_dir / 'settings.json'
            legacy_settings = lib_dir / 'settings.json'
            settings.write_text(json.dumps({'host_config': str(host_json), 'host_id': 'id-1'}))
            legacy_settings.write_text(json.dumps({'host_config': str(host_json), 'host_id': 'id-1'}))
            token = state_dir / 'portal-token'
            token.write_text('fake-portal-token')

            with patch.object(hm, 'CRD_CONFIG_DIR', crd_dir), \
                 patch.object(hm, 'DEST', lib_dir), \
                 patch.object(hm, 'SETTINGS_FILE', settings), \
                 patch.object(hm, 'LEGACY_SETTINGS_FILE', legacy_settings), \
                 patch.object(hm, 'TOKEN_FILE', token), \
                 patch.object(hm, 'stop_host') as stop_mock:
                removed = hm.remove_registration(clear_portal_token=False)
                stop_mock.assert_called_once()
                self.assertEqual(removed, 1)
                self.assertFalse(host_json.exists())
                self.assertFalse(settings.exists())
                self.assertFalse(legacy_settings.exists())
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
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0]['email'], 'alice@example.com')
        self.assertEqual(clients[0]['jid'], 'alice@example.com/chromoting_ftl_aaa')
        self.assertEqual(clients[0]['remote_ip'], '198.51.100.10:20387')
        self.assertEqual(clients[0]['connection'], 'relay')
        self.assertEqual(clients[0]['connected_at'], 1001.0)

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
                self.assertEqual(
                    hm.read_tray_prefs(),
                    {
                        'notify_connections': True,
                        'check_updates': True,
                        'auto_route_audio': True,
                        'notified_update_version': '',
                    },
                )
                hm.write_tray_prefs({
                    'notify_connections': False,
                    'check_updates': False,
                    'auto_route_audio': False,
                    'notified_update_version': '2.1.0',
                })
                self.assertTrue(prefs_file.exists())
                self.assertEqual(prefs_file.stat().st_mode & 0o777, 0o600)
                self.assertFalse(hm.read_tray_prefs()['notify_connections'])
                self.assertFalse(hm.read_tray_prefs()['check_updates'])
                self.assertFalse(hm.read_tray_prefs()['auto_route_audio'])
                prefs_file.write_text('{corrupt-json')
                self.assertTrue(hm.read_tray_prefs()['notify_connections'])

    def test_audio_routing_connect_and_restore(self):
        with tempfile.TemporaryDirectory(prefix='crd-audio-test-') as tmp:
            state_dir = Path(tmp) / 'state'
            audio_state = state_dir / 'audio-route-state.json'
            calls = []

            class FakeProc:
                def __init__(self, stdout='', rc=0):
                    self.stdout = stdout
                    self.returncode = rc

            def fake_pactl(*args, timeout=5):
                calls.append(args)
                if args == ('list', 'short', 'sinks'):
                    return FakeProc('1\talsa_output.headset\tPipeWire\n2\tcrd_audio_sink\tPipeWire\n')
                if args == ('get-default-sink',):
                    return FakeProc('alsa_output.headset\n')
                if args == ('list', 'short', 'sink-inputs'):
                    return FakeProc('42\t1\t9\tPipeWire\n')
                return FakeProc('', 0)

            with patch.object(hm, 'STATE', state_dir), \
                 patch.object(hm, 'AUDIO_STATE_FILE', audio_state), \
                 patch.object(hm.shutil, 'which', return_value='/usr/bin/pactl'), \
                 patch.object(hm, '_pactl', side_effect=fake_pactl):
                res_conn = hm.route_audio_to_remote(wait_s=0.1)
                self.assertTrue(res_conn['routed'])
                self.assertEqual(res_conn['moved_streams'], 1)
                self.assertTrue(audio_state.exists())
                self.assertIn(('set-default-sink', 'crd_audio_sink'), calls)
                self.assertIn(('move-sink-input', '42', 'crd_audio_sink'), calls)

                res_disc = hm.restore_audio_from_remote()
                self.assertTrue(res_disc['restored'])
                self.assertEqual(res_disc['sink'], 'alsa_output.headset')
                self.assertFalse(audio_state.exists())
                self.assertIn(('set-default-sink', 'alsa_output.headset'), calls)
                self.assertIn(('move-sink-input', '42', 'alsa_output.headset'), calls)

    def test_stop_all_services_stops_host_watchdog_tray_and_restores_audio(self):
        with tempfile.TemporaryDirectory(prefix='crd-stopall-test-') as tmp:
            state_dir = Path(tmp) / 'state'
            paused_file = state_dir / 'paused-by-user'
            ctl_calls = []

            class FakeProc:
                returncode = 0
                stdout = ''
                stderr = ''

            def fake_ctl(*args, timeout=20):
                ctl_calls.append(args)
                return FakeProc()

            with patch.object(hm, 'STATE', state_dir), \
                 patch.object(hm, 'PAUSED_FILE', paused_file), \
                 patch.object(hm, 'restore_audio_from_remote') as restore_mock, \
                 patch.object(hm, '_userctl', side_effect=fake_ctl):
                hm.stop_all_services()
                self.assertTrue(paused_file.exists())
                restore_mock.assert_called_once()
                self.assertIn(('stop', hm.HOST_UNIT), ctl_calls)
                self.assertIn(('stop', hm.WATCHDOG_TIMER, hm.WATCHDOG_UNIT), ctl_calls)
                self.assertIn(('stop', hm.TRAY_UNIT), ctl_calls)


if __name__ == '__main__':
    unittest.main()
