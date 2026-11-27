#!/usr/bin/python3
"""System tray controller and guided setup wizard for ChromeRemoteWayland.

Uses GTK3 + AyatanaAppIndicator3 (StatusNotifierItem) so it integrates natively
with KDE Plasma Wayland and standard Linux trays with minimal RAM overhead.
"""
import argparse
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

import gi

gi.require_version('Gtk', '3.0')
try:
    gi.require_version('AyatanaAppIndicator3', '0.1')
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ImportError, ValueError):
    gi.require_version('AppIndicator3', '0.1')
    from gi.repository import AppIndicator3
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import host_manager as hm  # noqa: E402

ICON_DIR = ROOT / 'icons'
ICON_MAP = {
    'connected': 'crd-wayland-connected',
    'online': 'crd-wayland-online',
    'warn': 'crd-wayland-warn',
    'offline': 'crd-wayland-offline',
    'unregistered': 'crd-wayland-unregistered',
}
LOCK_PATH = Path('/run/user') / str(os.getuid()) / 'crd-wayland-tray.lock'


def send_notification(summary, body, icon_name='crd-wayland-connected', urgency='normal'):
    if not shutil.which('notify-send'):
        return
    icon_file = ICON_DIR / f'{icon_name}.svg'
    icon_arg = str(icon_file) if icon_file.exists() else 'preferences-desktop-remote-desktop'
    subprocess.Popen(
        ['notify-send', '-a', 'ChromeRemoteWayland', '-u', urgency, '-i', icon_arg, summary, body],
        env=hm.user_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def format_duration(since_ts):
    if not since_ts:
        return 'just now'
    delta = max(0, int(time.time() - float(since_ts)))
    if delta < 60:
        return f'{delta}s'
    if delta < 3600:
        return f'{delta // 60}m'
    hours, rem = divmod(delta, 3600)
    return f'{hours}h {rem // 60}m'


def open_url(url):
    subprocess.Popen(
        ['xdg-open', url],
        env=hm.user_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def format_age(ts):
    if not ts:
        return 'never'
    delta = max(0, int(time.time() - float(ts)))
    if delta < 60:
        return f'{delta}s ago'
    if delta < 3600:
        return f'{delta // 60}m ago'
    return f'{delta // 3600}h ago'


def show_message(parent, title, text, msg_type=Gtk.MessageType.INFO, extra_url=None, extra_label=None):
    dialog = Gtk.MessageDialog(
        transient_for=parent,
        flags=Gtk.DialogFlags.MODAL,
        message_type=msg_type,
        buttons=Gtk.ButtonsType.NONE,
        text=title,
    )
    dialog.format_secondary_text(text)
    if extra_url and extra_label:
        dialog.add_button(extra_label, 100)
    dialog.add_button('Close', Gtk.ResponseType.CLOSE)
    response = dialog.run()
    dialog.destroy()
    if response == 100 and extra_url:
        open_url(extra_url)


class RegistrationDialog(Gtk.Dialog):
    """Guided wizard to register this PC or switch to another Google account."""

    def __init__(self, on_success):
        super().__init__(title='ChromeRemoteWayland — Register / Switch Google Account')
        self.on_success = on_success
        self.set_default_size(580, 480)
        self.set_border_width(12)
        self._busy = False

        box = self.get_content_area()
        box.set_spacing(10)

        current = hm.active_host_info()
        title_lbl = Gtk.Label()
        title_lbl.set_xalign(0)
        if current:
            owner = f" ({current['host_owner']})" if current.get('host_owner') else ''
            title_lbl.set_markup(
                f"<b>Switch Google Account or Re-register Machine</b>\n"
                f"<small>Currently registered as: <b>{GLib.markup_escape_text(current['host_name'])}</b>"
                f"{GLib.markup_escape_text(owner)}. "
                f"Completing this wizard replaces the current local registration.</small>"
            )
        else:
            title_lbl.set_markup(
                '<b>Register This Machine with Chrome Remote Desktop</b>\n'
                '<small>Link this KDE Plasma Wayland desktop to your Google account in 3 quick steps.</small>'
            )
        title_lbl.set_line_wrap(True)
        box.pack_start(title_lbl, False, False, 0)

        # Package check banner
        self.pkg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.pkg_label = Gtk.Label()
        self.pkg_label.set_xalign(0)
        self.pkg_label.set_line_wrap(True)
        self.pkg_recheck_btn = Gtk.Button(label='Re-check')
        self.pkg_recheck_btn.connect('clicked', lambda *_: self._refresh_pkg_banner())
        self.pkg_box.pack_start(self.pkg_label, True, True, 0)
        self.pkg_box.pack_end(self.pkg_recheck_btn, False, False, 0)
        box.pack_start(self.pkg_box, False, False, 0)

        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 2)

        # Step 1
        step1_lbl = Gtk.Label()
        step1_lbl.set_xalign(0)
        step1_lbl.set_line_wrap(True)
        step1_lbl.set_markup(
            '<b>Step 1 — Get a one-time authorization command from Google</b>\n'
            '1. Open the setup page below, then click <b>Begin</b> → <b>Next</b> → <b>Authorize</b>.\n'
            '2. Skip downloading the .deb file (already handled by Arch package).\n'
            '3. Copy the <b>Debian Linux</b> command shown by Google.'
        )
        box.pack_start(step1_lbl, False, False, 0)

        open_btn = Gtk.Button(label='Open Google Setup Page (remotedesktop.google.com/headless)')
        open_btn.connect('clicked', lambda *_: open_url(hm.HEADLESS_URL))
        box.pack_start(open_btn, False, False, 0)

        # Step 2
        step2_lbl = Gtk.Label()
        step2_lbl.set_xalign(0)
        step2_lbl.set_markup('<b>Step 2 — Paste the Debian Linux command here</b>')
        box.pack_start(step2_lbl, False, False, 0)

        cmd_scroll = Gtk.ScrolledWindow()
        cmd_scroll.set_min_content_height(78)
        cmd_scroll.set_shadow_type(Gtk.ShadowType.IN)
        self.cmd_view = Gtk.TextView()
        self.cmd_view.set_wrap_mode(Gtk.WrapMode.CHAR)
        self.cmd_view.set_monospace(True)
        cmd_scroll.add(self.cmd_view)
        box.pack_start(cmd_scroll, True, True, 0)

        # Step 3
        step3_lbl = Gtk.Label()
        step3_lbl.set_xalign(0)
        step3_lbl.set_markup('<b>Step 3 — Choose Device Name &amp; PIN (at least 6 digits)</b>')
        box.pack_start(step3_lbl, False, False, 0)

        grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        name_lbl = Gtk.Label(label='Device Name:', xalign=0)
        self.name_entry = Gtk.Entry()
        self.name_entry.set_text(current['host_name'] if current else hm.default_device_name())
        self.name_entry.set_hexpand(True)

        pin_lbl = Gtk.Label(label='PIN (6+ digits):', xalign=0)
        self.pin_entry = Gtk.Entry()
        self.pin_entry.set_visibility(False)
        self.pin_entry.set_input_purpose(Gtk.InputPurpose.PIN)
        self.pin_entry.set_hexpand(True)

        pin2_lbl = Gtk.Label(label='Confirm PIN:', xalign=0)
        self.pin2_entry = Gtk.Entry()
        self.pin2_entry.set_visibility(False)
        self.pin2_entry.set_input_purpose(Gtk.InputPurpose.PIN)
        self.pin2_entry.set_hexpand(True)

        grid.attach(name_lbl, 0, 0, 1, 1)
        grid.attach(self.name_entry, 1, 0, 1, 1)
        grid.attach(pin_lbl, 0, 1, 1, 1)
        grid.attach(self.pin_entry, 1, 1, 1, 1)
        grid.attach(pin2_lbl, 0, 2, 1, 1)
        grid.attach(self.pin2_entry, 1, 2, 1, 1)
        box.pack_start(grid, False, False, 0)

        # Progress / status row
        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.spinner = Gtk.Spinner()
        self.status_lbl = Gtk.Label(xalign=0)
        self.status_lbl.set_line_wrap(True)
        status_row.pack_start(self.spinner, False, False, 0)
        status_row.pack_start(self.status_lbl, True, True, 0)
        box.pack_start(status_row, False, False, 4)

        self.cancel_btn = self.add_button('Cancel', Gtk.ResponseType.CANCEL)
        self.submit_btn = self.add_button('Register & Activate', Gtk.ResponseType.OK)
        self.submit_btn.get_style_context().add_class('suggested-action')
        self.connect('response', self._on_response)

        self.show_all()
        self._refresh_pkg_banner()

    def _refresh_pkg_banner(self):
        if hm.crd_package_installed():
            self.pkg_box.hide()
            self.submit_btn.set_sensitive(not self._busy)
        else:
            self.pkg_label.set_markup(
                '<span foreground="#f59e0b"><b>Chrome Remote Desktop host package not found.</b></span>\n'
                '<small>Install the AUR package <tt>chrome-remote-desktop</tt> first '
                '(e.g. <tt>yay -S chrome-remote-desktop</tt>), then click Re-check.</small>'
            )
            self.pkg_box.show_all()
            self.submit_btn.set_sensitive(False)

    def _set_busy(self, busy, message=''):
        self._busy = busy
        self.status_lbl.set_text(message)
        self.submit_btn.set_sensitive((not busy) and hm.crd_package_installed())
        self.cancel_btn.set_sensitive(not busy)
        self.cmd_view.set_sensitive(not busy)
        self.name_entry.set_sensitive(not busy)
        self.pin_entry.set_sensitive(not busy)
        self.pin2_entry.set_sensitive(not busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()

    def _on_response(self, _dialog, response_id):
        if response_id != Gtk.ResponseType.OK:
            if not self._busy:
                self.destroy()
            return

        buf = self.cmd_view.get_buffer()
        raw_cmd = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        name = self.name_entry.get_text()
        pin = self.pin_entry.get_text()
        pin2 = self.pin2_entry.get_text()

        try:
            hm.parse_headless_command(raw_cmd)
            hm.validate_registration_inputs(name, pin, pin2)
        except ValueError as err:
            self.status_lbl.set_markup(f'<span foreground="#ef4444">{GLib.markup_escape_text(str(err))}</span>')
            return

        self._set_busy(True, 'Registering with Google (approve system authentication prompt if shown)...')

        def worker():
            try:
                meta = hm.register_host(raw_cmd, name, pin, pin2, replace_existing=True)
                GLib.idle_add(self._on_done, meta, None)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._on_done, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_done(self, meta, error):
        self._set_busy(False, '')
        if error:
            self.status_lbl.set_markup(f'<span foreground="#ef4444">{GLib.markup_escape_text(error)}</span>')
            return
        if self.on_success:
            self.on_success()
        host_name = meta.get('host_name', 'this machine')
        show_message(
            self,
            f'Registered "{host_name}" successfully!',
            'Wayland remote access is starting now.\n\n'
            'If KDE shows a screen-sharing permission popup, select your physical monitor and approve it once. '
            'Future starts will reuse the saved permission automatically.',
            msg_type=Gtk.MessageType.INFO,
            extra_url=hm.ACCESS_URL,
            extra_label='Open Chrome Remote Desktop Web',
        )
        self.destroy()


class LogViewerDialog(Gtk.Dialog):
    """Live journal log viewer for the host service and self-healing watchdog."""

    def __init__(self):
        super().__init__(title='ChromeRemoteWayland — Logs')
        self.set_default_size(760, 480)
        self.set_border_width(10)
        self.current_unit = hm.HOST_UNIT

        box = self.get_content_area()
        box.set_spacing(8)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.host_btn = Gtk.RadioButton.new_with_label_from_widget(None, 'Host Service')
        self.wd_btn = Gtk.RadioButton.new_with_label_from_widget(self.host_btn, 'Watchdog')
        self.host_btn.connect('toggled', lambda b: b.get_active() and self._load(hm.HOST_UNIT))
        self.wd_btn.connect('toggled', lambda b: b.get_active() and self._load(hm.WATCHDOG_UNIT))

        refresh_btn = Gtk.Button(label='Refresh')
        refresh_btn.connect('clicked', lambda *_: self._load(self.current_unit))
        copy_btn = Gtk.Button(label='Copy')
        copy_btn.connect('clicked', self._copy_logs)

        toolbar.pack_start(self.host_btn, False, False, 0)
        toolbar.pack_start(self.wd_btn, False, False, 0)
        toolbar.pack_end(copy_btn, False, False, 0)
        toolbar.pack_end(refresh_btn, False, False, 0)
        box.pack_start(toolbar, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        self.view = Gtk.TextView()
        self.view.set_editable(False)
        self.view.set_monospace(True)
        self.view.set_wrap_mode(Gtk.WrapMode.NONE)
        scroll.add(self.view)
        box.pack_start(scroll, True, True, 0)

        self.add_button('Close', Gtk.ResponseType.CLOSE)
        self.connect('response', lambda *_: self.destroy())
        self.show_all()
        self._load(hm.HOST_UNIT)

    def _load(self, unit):
        self.current_unit = unit
        self.view.get_buffer().set_text('Loading logs...')

        def worker():
            text = hm.fetch_logs(unit, lines=150)
            GLib.idle_add(self._set_text, text)

        threading.Thread(target=worker, daemon=True).start()

    def _set_text(self, text):
        buf = self.view.get_buffer()
        buf.set_text(text)
        end = buf.get_end_iter()
        self.view.scroll_to_iter(end, 0.0, False, 0.0, 1.0)

    def _copy_logs(self, *_):
        buf = self.view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)


class TrayApp:
    """GTK3 + AyatanaAppIndicator3 tray icon controlling ChromeRemoteWayland."""

    def __init__(self, open_setup_on_start=False):
        self._updating_menu = False
        self._polling = False
        self._snapshot = None
        self._known_clients = None  # None until first snapshot completes
        self._known_denied_ts = None
        self._reg_dialog = None
        self._log_dialog = None

        self.indicator = AppIndicator3.Indicator.new(
            'chrome-remote-wayland',
            'crd-wayland-unregistered',
            AppIndicator3.IndicatorCategory.SYSTEM_SERVICES,
        )
        if ICON_DIR.is_dir():
            self.indicator.set_icon_theme_path(str(ICON_DIR))
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title('ChromeRemoteWayland')

        self._build_menu()
        self.indicator.set_menu(self.menu)

        self.refresh_async()
        GLib.timeout_add_seconds(5, self._periodic_refresh)
        if open_setup_on_start:
            GLib.idle_add(self._open_registration_wizard)

    def _build_menu(self):
        self.menu = Gtk.Menu()

        # Live status header
        self.status_item = Gtk.MenuItem(label='Checking status...')
        self.status_item.set_sensitive(False)
        self.client_item = Gtk.MenuItem(label='Session: Checking...')
        self.client_item.set_sensitive(False)
        self.detail_item = Gtk.MenuItem(label='Watchdog: checking...')
        self.detail_item.set_sensitive(False)
        self.menu.append(self.status_item)
        self.menu.append(self.client_item)
        self.menu.append(self.detail_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        # Host runtime controls
        self.toggle_host_item = Gtk.MenuItem(label='Start Remote Access')
        self.toggle_host_item.connect('activate', self._on_toggle_host)
        self.restart_host_item = Gtk.MenuItem(label='Restart Remote Access')
        self.restart_host_item.connect('activate', self._on_restart_host)
        self.check_now_item = Gtk.MenuItem(label='Run Watchdog Health Check Now')
        self.check_now_item.connect('activate', self._on_run_watchdog_now)
        self.menu.append(self.toggle_host_item)
        self.menu.append(self.restart_host_item)
        self.menu.append(self.check_now_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        # Autostart, Watchdog & Notification checkboxes
        self.autostart_host_item = Gtk.CheckMenuItem(label='Start Remote Access on Login')
        self.autostart_host_item.connect('toggled', self._on_toggle_host_autostart)
        self.watchdog_item = Gtk.CheckMenuItem(label='Self-Healing Watchdog (60s)')
        self.watchdog_item.connect('toggled', self._on_toggle_watchdog)
        self.autostart_tray_item = Gtk.CheckMenuItem(label='Start Tray Icon on Login')
        self.autostart_tray_item.connect('toggled', self._on_toggle_tray_autostart)
        self.notify_item = Gtk.CheckMenuItem(label='Notify on Client Connect / Disconnect')
        self.notify_item.connect('toggled', self._on_toggle_notifications)
        self.menu.append(self.autostart_host_item)
        self.menu.append(self.watchdog_item)
        self.menu.append(self.autostart_tray_item)
        self.menu.append(self.notify_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        # Google Account & Machine submenu
        account_root = Gtk.MenuItem(label='Google Account & Machine')
        account_sub = Gtk.Menu()

        self.register_item = Gtk.MenuItem(label='Register / Switch Google Account...')
        self.register_item.connect('activate', lambda *_: self._open_registration_wizard())
        self.remove_reg_item = Gtk.MenuItem(label='Remove Machine Registration...')
        self.remove_reg_item.connect('activate', self._on_remove_registration)
        self.reset_portal_item = Gtk.MenuItem(label='Reset Monitor Permission (Pick Display)...')
        self.reset_portal_item.connect('activate', self._on_reset_portal)

        open_access_item = Gtk.MenuItem(label='Open Chrome Remote Desktop Web')
        open_access_item.connect('activate', lambda *_: open_url(hm.ACCESS_URL))
        open_headless_item = Gtk.MenuItem(label='Open Google Headless Setup Page')
        open_headless_item.connect('activate', lambda *_: open_url(hm.HEADLESS_URL))

        account_sub.append(self.register_item)
        account_sub.append(self.remove_reg_item)
        account_sub.append(self.reset_portal_item)
        account_sub.append(Gtk.SeparatorMenuItem())
        account_sub.append(open_access_item)
        account_sub.append(open_headless_item)
        account_root.set_submenu(account_sub)
        self.menu.append(account_root)

        logs_item = Gtk.MenuItem(label='View Logs...')
        logs_item.connect('activate', self._on_view_logs)
        about_item = Gtk.MenuItem(label='About ChromeRemoteWayland...')
        about_item.connect('activate', self._on_about)
        self.menu.append(logs_item)
        self.menu.append(about_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label='Quit Tray Icon')
        quit_item.connect('activate', lambda *_: Gtk.main_quit())
        self.menu.append(quit_item)

        self.menu.show_all()

    def _periodic_refresh(self):
        self.refresh_async()
        return True

    def refresh_async(self):
        if self._polling:
            return
        self._polling = True

        def worker():
            try:
                snap = hm.get_status_snapshot()
                GLib.idle_add(self._apply_snapshot, snap)
            finally:
                self._polling = False

        threading.Thread(target=worker, daemon=True).start()

    def _maybe_notify_client_changes(self, snap):
        current_map = {c['jid']: c for c in snap.get('connected_clients', [])}
        last_denied = snap.get('last_denied')
        denied_ts = last_denied['timestamp'] if last_denied else None

        if self._known_clients is None:
            self._known_clients = current_map
            self._known_denied_ts = denied_ts
            return

        if snap.get('notify_connections', True):
            for jid, client in current_map.items():
                if jid not in self._known_clients:
                    route = f" via {client['connection']}" if client.get('connection') else ''
                    send_notification(
                        'Remote client connected',
                        f"{client['email']} connected{route}.",
                        icon_name='crd-wayland-connected',
                    )
            for jid, client in self._known_clients.items():
                if jid not in current_map:
                    send_notification(
                        'Remote client disconnected',
                        f"{client['email']} ended the remote session.",
                        icon_name='crd-wayland-online',
                    )
            if denied_ts and denied_ts != self._known_denied_ts:
                send_notification(
                    'Remote access denied (invalid PIN)',
                    f"Rejected connection attempt from {last_denied['email']}.",
                    icon_name='crd-wayland-warn',
                    urgency='critical',
                )

        self._known_clients = current_map
        self._known_denied_ts = denied_ts

    def _apply_snapshot(self, snap):
        self._snapshot = snap
        self._maybe_notify_client_changes(snap)
        self._updating_menu = True
        try:
            icon_name = ICON_MAP.get(snap['level'], 'crd-wayland-unregistered')
            self.indicator.set_icon_full(icon_name, snap['headline'])

            clients = snap.get('connected_clients', [])
            if clients:
                c0 = clients[0]
                route_part = f" · {c0['connection']}" if c0.get('connection') else ''
                extra_tip = f' (+{len(clients) - 1})' if len(clients) > 1 else ''
                self.indicator.set_title(
                    f"ChromeRemoteWayland — In Use: {c0['email']}{route_part}{extra_tip}"
                )
            else:
                self.indicator.set_title(f"ChromeRemoteWayland — {snap['headline']}")

            bullet = {
                'connected': '◉',
                'online': '●',
                'warn': '◐',
                'offline': '○',
                'unregistered': '◌',
            }.get(snap['level'], '○')
            self.status_item.set_label(f"{bullet} {snap['headline']}")

            if clients:
                c = clients[0]
                parts = [c['email']]
                if c.get('connection'):
                    parts.append(c['connection'])
                parts.append(format_duration(c.get('connected_at')))
                extra = f' (+{len(clients) - 1} more)' if len(clients) > 1 else ''
                self.client_item.set_label(f"Client: {' · '.join(parts)}{extra}")
            elif snap['host_active'] == 'active':
                self.client_item.set_label('Client: No active remote session')
            else:
                self.client_item.set_label('Client: Host not running')

            wd_state = snap['watchdog_state']
            if not snap['watchdog_enabled'] and not snap['watchdog_active']:
                wd_text = 'Watchdog: Disabled'
            else:
                reason = wd_state.get('last_reason', 'active')
                age = format_age(wd_state.get('last_check_ts'))
                recoveries = int(wd_state.get('total_recoveries', 0))
                rec_part = f' · {recoveries} auto-recoveries' if recoveries else ''
                wd_text = f'Watchdog: {reason} ({age}){rec_part}'
            self.detail_item.set_label(wd_text)

            has_host = bool(snap['pkg_installed'] and snap['host'])
            running = snap['host_active'] in ('active', 'activating', 'reloading')

            self.toggle_host_item.set_label('Stop Remote Access' if running else 'Start Remote Access')
            self.toggle_host_item.set_sensitive(has_host)
            self.restart_host_item.set_sensitive(has_host)
            self.check_now_item.set_sensitive(has_host)
            self.remove_reg_item.set_sensitive(bool(snap['host']))
            self.reset_portal_item.set_sensitive(has_host)

            self.autostart_host_item.set_active(snap['host_enabled'])
            self.autostart_host_item.set_sensitive(has_host)
            self.watchdog_item.set_active(snap['watchdog_enabled'] or snap['watchdog_active'])
            self.autostart_tray_item.set_active(snap['tray_enabled'])
            self.notify_item.set_active(snap.get('notify_connections', True))
        finally:
            self._updating_menu = False

    def _confirm_if_client_connected(self, action_label):
        clients = (self._snapshot or {}).get('connected_clients', [])
        if not clients:
            return True
        emails = ', '.join(sorted({c['email'] for c in clients}))
        dialog = Gtk.MessageDialog(
            flags=Gtk.DialogFlags.MODAL,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.YES_NO,
            text=f'{action_label} while a remote client is connected?',
        )
        dialog.format_secondary_text(
            f'Active remote session: {emails}.\n\n'
            'Continuing will immediately disconnect the active remote session.'
        )
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.YES

    def _run_bg(self, fn, error_title):
        def worker():
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(show_message, None, error_title, str(exc), Gtk.MessageType.ERROR)
            finally:
                GLib.idle_add(self.refresh_async)

        threading.Thread(target=worker, daemon=True).start()

    def _on_toggle_host(self, *_):
        if not self._snapshot:
            return
        running = self._snapshot['host_active'] in ('active', 'activating', 'reloading')
        if running:
            if not self._confirm_if_client_connected('Stop Remote Access'):
                return
            self._run_bg(hm.stop_host, 'Could not stop remote access')
        else:
            self._run_bg(hm.start_host, 'Could not start remote access')

    def _on_restart_host(self, *_):
        if not self._confirm_if_client_connected('Restart Remote Access'):
            return
        self._run_bg(hm.restart_host, 'Could not restart remote access')

    def _on_run_watchdog_now(self, *_):
        self._run_bg(hm.run_watchdog_now, 'Watchdog check failed')

    def _on_toggle_host_autostart(self, item):
        if self._updating_menu:
            return
        desired = item.get_active()
        self._run_bg(lambda: hm.set_host_autostart(desired), 'Could not change autostart')

    def _on_toggle_watchdog(self, item):
        if self._updating_menu:
            return
        desired = item.get_active()
        self._run_bg(lambda: hm.set_watchdog_enabled(desired), 'Could not change watchdog state')

    def _on_toggle_tray_autostart(self, item):
        if self._updating_menu:
            return
        desired = item.get_active()
        self._run_bg(lambda: hm.set_tray_autostart(desired), 'Could not change tray autostart')

    def _on_toggle_notifications(self, item):
        if self._updating_menu:
            return
        desired = item.get_active()

        def save():
            prefs = hm.read_tray_prefs()
            prefs['notify_connections'] = desired
            hm.write_tray_prefs(prefs)

        self._run_bg(save, 'Could not save notification preference')

    def _open_registration_wizard(self):
        if self._reg_dialog is not None:
            self._reg_dialog.present()
            return
        dlg = RegistrationDialog(on_success=self.refresh_async)
        self._reg_dialog = dlg
        dlg.connect('destroy', lambda *_: setattr(self, '_reg_dialog', None))

    def _on_remove_registration(self, *_):
        host = hm.active_host_info()
        if not host:
            return
        dialog = Gtk.Dialog(title='Remove Machine Registration')
        dialog.set_border_width(12)
        box = dialog.get_content_area()
        box.set_spacing(10)

        clients = (self._snapshot or {}).get('connected_clients', [])
        active_warn = ''
        if clients:
            emails = GLib.markup_escape_text(', '.join(sorted({c['email'] for c in clients})))
            active_warn = (
                f'\n\n<span foreground="#f59e0b"><b>Active remote session: {emails}.</b></span>\n'
                'Removing registration will immediately disconnect this remote session.'
            )

        lbl = Gtk.Label()
        lbl.set_xalign(0)
        lbl.set_line_wrap(True)
        lbl.set_markup(
            f"<b>Remove local registration for \"{GLib.markup_escape_text(host['host_name'])}\"?</b>\n\n"
            'This will stop remote access and delete the local Chrome Remote Desktop host '
            'configuration files so you can unregister this PC or link it to a different Google account.'
            + active_warn
        )
        box.pack_start(lbl, False, False, 0)

        clear_tok = Gtk.CheckButton(label='Also reset saved KDE screen-sharing permission (portal token)')
        box.pack_start(clear_tok, False, False, 0)

        dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
        rm_btn = dialog.add_button('Remove Registration', Gtk.ResponseType.OK)
        rm_btn.get_style_context().add_class('destructive-action')
        dialog.show_all()

        response = dialog.run()
        wipe_token = clear_tok.get_active()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return

        def worker():
            try:
                hm.remove_registration(clear_portal_token=wipe_token)
                GLib.idle_add(
                    show_message,
                    None,
                    'Machine registration removed',
                    'Local host credentials were removed and remote access was stopped.\n\n'
                    'You can now use "Register / Switch Google Account..." to link a new account, '
                    'or remove the old entry from your previous Google account on the web.',
                    Gtk.MessageType.INFO,
                    hm.ACCESS_URL,
                    'Open Chrome Remote Desktop Web',
                )
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(show_message, None, 'Could not remove registration', str(exc), Gtk.MessageType.ERROR)
            finally:
                GLib.idle_add(self.refresh_async)

        threading.Thread(target=worker, daemon=True).start()

    def _on_reset_portal(self, *_):
        clients = (self._snapshot or {}).get('connected_clients', [])
        msg_type = Gtk.MessageType.WARNING if clients else Gtk.MessageType.QUESTION
        secondary = (
            'This clears the saved portal token and restarts the host so KDE will ask you to choose '
            'which physical monitor to share.'
        )
        if clients:
            emails = ', '.join(sorted({c['email'] for c in clients}))
            secondary += (
                f'\n\nWARNING: Active remote session ({emails}) will be disconnected immediately.'
            )
        dialog = Gtk.MessageDialog(
            flags=Gtk.DialogFlags.MODAL,
            message_type=msg_type,
            buttons=Gtk.ButtonsType.YES_NO,
            text='Reset KDE screen-sharing permission?',
        )
        dialog.format_secondary_text(secondary)
        response = dialog.run()
        dialog.destroy()
        if response == Gtk.ResponseType.YES:
            self._run_bg(hm.reset_portal_permission, 'Could not reset monitor permission')

    def _on_view_logs(self, *_):
        if self._log_dialog is not None:
            self._log_dialog.present()
            return
        dlg = LogViewerDialog()
        self._log_dialog = dlg
        dlg.connect('destroy', lambda *_: setattr(self, '_log_dialog', None))

    def _on_about(self, *_):
        about = Gtk.AboutDialog()
        about.set_program_name('ChromeRemoteWayland')
        about.set_version(hm.VERSION)
        about.set_comments(
            'Share your existing KDE Plasma Wayland physical desktop through Chrome Remote Desktop '
            'with multi-monitor deadlock protection, PipeWire resize guard, self-healing watchdog, '
            'and native tray controls.\n\n'
            'Built upon Nyvrane/crd-wayland-monitor (MIT License).'
        )
        about.set_website(hm.GITHUB_URL)
        about.set_website_label('GitHub · Kxinha/ChromeRemoteWayland')
        about.set_copyright(
            'Copyright (c) 2026 ChromeRemoteWayland contributors\n'
            'Based on crd-wayland-monitor by Nyvrane (MIT License)'
        )
        about.set_license_type(Gtk.License.MIT_X11)
        about.set_authors([
            'Kxinha (ChromeRemoteWayland)',
            'Nyvrane (original crd-wayland-monitor)',
        ])
        about.run()
        about.destroy()


def acquire_single_instance_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(f'{os.getpid()}\n')
    handle.flush()
    return handle


def signal_running_instance_setup():
    try:
        pid = int(LOCK_PATH.read_text().strip())
        os.kill(pid, signal.SIGUSR1)
        return True
    except (OSError, ValueError):
        return False


try:
    from gi.repository import GLibUnix
    _unix_signal_add = GLibUnix.signal_add
except (ImportError, AttributeError):
    _unix_signal_add = GLib.unix_signal_add


def main():
    parser = argparse.ArgumentParser(description='ChromeRemoteWayland system tray icon.')
    parser.add_argument('--setup', action='store_true', help='Open the Google account registration wizard immediately.')
    args = parser.parse_args()

    lock = acquire_single_instance_lock()
    if lock is None:
        if args.setup and signal_running_instance_setup():
            return 0
        print('ChromeRemoteWayland tray is already running.', file=sys.stderr)
        return 0

    app = TrayApp(open_setup_on_start=args.setup)
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (Gtk.main_quit(), False)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (Gtk.main_quit(), False)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, lambda *_: (app._open_registration_wizard(), True)[1])
    Gtk.main()
    return 0


if __name__ == '__main__':
    sys.exit(main())
