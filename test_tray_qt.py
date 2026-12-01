import importlib.util
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

# Force headless offscreen platform before Qt initializes so tests never pop windows
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

QT_AVAILABLE = False
for _mod in ('PySide6.QtWidgets', 'PyQt6.QtWidgets'):
    try:
        __import__(_mod)
        QT_AVAILABLE = True
        break
    except ImportError:
        continue

ROOT = Path(__file__).resolve().parent

if QT_AVAILABLE:
    _SPEC = importlib.util.spec_from_file_location('crd_tray_qt', ROOT / 'tray.py')
    tray = importlib.util.module_from_spec(_SPEC)
    _SPEC.loader.exec_module(tray)
    hm = tray.hm


def _sample_snapshot(**overrides):
    snap = {
        'version': hm.VERSION,
        'level': 'online',
        'headline': 'Online — my-kde-pc (DP-4)',
        'desktop': {'id': 'kde', 'raw': 'KDE', 'label': 'KDE Plasma Wayland', 'portal_name': 'KDE'},
        'distro': {'family': 'arch', 'pretty_name': 'Arch Linux', 'crd_hint': 'yay -S chrome-remote-desktop'},
        'install_mode': 'user',
        'pkg_installed': True,
        'host': {'host_id': 'host-1', 'host_name': 'my-kde-pc', 'host_owner': 'user@example.com'},
        'host_active': 'active',
        'host_enabled': True,
        'watchdog_active': True,
        'watchdog_enabled': True,
        'tray_active': True,
        'tray_enabled': True,
        'paused_by_user': False,
        'monitor': 'DP-4',
        'connected_clients': [],
        'last_denied': None,
        'notify_connections': True,
        'check_updates': True,
        'auto_route_audio': True,
        'audio_routed': False,
        'update_info': None,
        'has_portal_token': True,
        'watchdog_state': {'last_reason': 'healthy', 'last_status': 'ok', 'last_check_ts': time.time()},
    }
    snap.update(overrides)
    return snap


@unittest.skipUnless(QT_AVAILABLE, 'PySide6/PyQt6 not installed in this environment')
class TrayQtUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = tray.ensure_qapplication()

    def test_control_window_renders_online_connected_and_tray_stopped(self):
        with patch.object(hm, 'get_status_snapshot', return_value=_sample_snapshot()), \
             patch.object(hm, 'read_cached_update_info', return_value=None), \
             patch.object(hm, 'gnome_appindicator_enabled', return_value=None):
            ctrl = tray.TrayApp(open_window_on_start=False, enable_indicator=False)
            ctrl._refresh_timer.stop()
            win = tray.ControlWindow(ctrl, quit_on_close=True)
            self.addCleanup(win.close)

            # Online state with tray active
            win.apply_snapshot(_sample_snapshot(tray_active=True))
            self.assertIn('Online — my-kde-pc', win.headline_lbl.text())
            self.assertEqual(win.toggle_btn.text(), 'Stop Remote Access')
            self.assertTrue(win.tray_stopped_frame.isHidden())
            self.assertTrue(win.sw_host_auto.isChecked())
            self.assertTrue(win.sw_audio.isChecked())

            # Connected state with tray stopped + update available
            snap_conn = _sample_snapshot(
                level='connected',
                headline='In Use (1 client) — my-kde-pc (DP-4)',
                tray_active=False,
                connected_clients=[{
                    'jid': 'alice@example.com/ftl_1',
                    'email': 'alice@example.com',
                    'connection': 'direct',
                    'connected_at': time.time() - 120,
                }],
            )
            upd = {'update_available': True, 'latest_version': '9.9.9'}
            win.apply_snapshot(snap_conn, update_info=upd)
            self.assertIn('alice@example.com', win.client_lbl.text())
            self.assertFalse(win.tray_stopped_frame.isHidden())
            self.assertFalse(win.update_frame.isHidden())
            self.assertIn('9.9.9', win.update_lbl.text())

    def test_registration_dialog_validation_and_pkg_banner(self):
        with patch.object(hm, 'active_host_info', return_value=None), \
             patch.object(hm, 'crd_package_installed', return_value=True), \
             patch.object(hm, 'detect_desktop', return_value={'label': 'KDE Plasma Wayland', 'portal_name': 'KDE'}), \
             patch.object(hm, 'detect_distro', return_value={'crd_hint': 'Install CRD'}):
            dlg = tray.RegistrationDialog(on_success=None)
            self.addCleanup(dlg.close)
            self.assertTrue(dlg.pkg_frame.isHidden())
            self.assertTrue(dlg.submit_btn.isEnabled())

            # Submitting empty command shows validation error without spawning worker
            dlg.cmd_edit.setPlainText('')
            dlg._on_submit()
            self.assertIn('headless', dlg.status_lbl.text().lower())

    def test_update_dialog_renders_system_and_user_modes(self):
        snap = _sample_snapshot(connected_clients=[{
            'jid': 'bob@example.com/ftl_2',
            'email': 'bob@example.com',
            'connection': 'relay',
            'connected_at': time.time(),
        }])
        user_info = {
            'current_version': hm.VERSION,
            'latest_version': '9.9.9',
            'latest_tag': 'v9.9.9',
            'update_available': True,
            'source': 'github',
            'install_mode': 'user',
            'package_asset': 'ChromeRemoteWayland-9.9.9.tar.gz',
            'release_url': hm.GITHUB_URL,
            'error': None,
        }
        dlg = tray.UpdateDialog(snapshot=snap, initial_info=user_info)
        self.addCleanup(dlg.close)
        # Connected client forces restart_host_chk unchecked & shows warning
        self.assertFalse(dlg.restart_host_chk.isHidden())
        self.assertFalse(dlg.restart_host_chk.isChecked())
        self.assertFalse(dlg.remote_warn_lbl.isHidden())
        self.assertFalse(dlg.install_btn.isHidden())

        # System package mode hides direct install button and shows pacman command
        sys_info = dict(user_info, install_mode='system-pacman', package_asset='ChromeRemoteWayland-9.9.9-1-x86_64.pkg.tar.zst')
        dlg._render_info(sys_info)
        self.assertTrue(dlg.install_btn.isHidden())
        self.assertIn('pacman -U', dlg.detail_lbl.text())

    def test_log_viewer_remove_reg_and_about_dialogs(self):
        with patch.object(hm, 'fetch_logs', return_value='line1\nline2'):
            log_dlg = tray.LogViewerDialog()
            self.addCleanup(log_dlg.close)
            self.assertEqual(log_dlg.current_unit, hm.HOST_UNIT)

        rm_dlg = tray.RemoveRegistrationDialog(
            {'host_name': 'my-kde-pc'},
            clients=[{'email': 'alice@example.com'}],
            portal_name='KDE',
        )
        self.addCleanup(rm_dlg.close)
        self.assertFalse(rm_dlg.clear_portal_token)
        rm_dlg.clear_tok_chk.setChecked(True)
        self.assertTrue(rm_dlg.clear_portal_token)

        about_dlg = tray.AboutDialog()
        self.addCleanup(about_dlg.close)
        self.assertIn('ChromeRemoteWayland', about_dlg.windowTitle())


if __name__ == '__main__':
    unittest.main()
