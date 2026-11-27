#!/usr/bin/python3
"""System tray controller, Control Center window, updater, and setup wizard for ChromeRemoteWayland.

Uses GTK3 + optional AyatanaAppIndicator3 (StatusNotifierItem) so it works natively on:
  - KDE Plasma Wayland (system tray + optional Control Center window)
  - GNOME Wayland (system tray via AppIndicator extension AND standalone Control Center window)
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
AppIndicator3 = None
try:
    gi.require_version('AyatanaAppIndicator3', '0.1')
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ImportError, ValueError):
    try:
        gi.require_version('AppIndicator3', '0.1')
        from gi.repository import AppIndicator3
    except (ImportError, ValueError):
        AppIndicator3 = None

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
        self.set_default_size(580, 490)
        self.set_border_width(12)
        self._busy = False
        self._desktop = hm.detect_desktop()
        self._distro = hm.detect_distro()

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
                f'<small>Link this {GLib.markup_escape_text(self._desktop["label"])} desktop '
                'to your Google account in 3 quick steps.</small>'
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
            '2. Skip downloading the .deb file if the host package is already installed.\n'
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
            hint = GLib.markup_escape_text(self._distro['crd_hint'])
            self.pkg_label.set_markup(
                '<span foreground="#f59e0b"><b>Chrome Remote Desktop host package not found.</b></span>\n'
                f'<small>{hint} Then click Re-check.</small>'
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
        portal = self._desktop['portal_name']
        show_message(
            self,
            f'Registered "{host_name}" successfully!',
            f'Wayland remote access is starting now.\n\n'
            f'If {portal} shows a screen-sharing permission popup, select your physical monitor and approve it once. '
            'Future starts will reuse the saved permission automatically.',
            msg_type=Gtk.MessageType.INFO,
            extra_url=hm.ACCESS_URL,
            extra_label='Open Chrome Remote Desktop Web',
        )
        self.destroy()


class UpdateDialog(Gtk.Dialog):
    """In-app update checker & safe installer supporting user, AppImage, and system packages."""

    def __init__(self, snapshot=None, initial_info=None, on_updated=None):
        super().__init__(title='ChromeRemoteWayland — Software Updates')
        self.set_default_size(520, 290)
        self.set_border_width(14)
        self._snapshot = snapshot or {}
        self._info = initial_info
        self._on_updated = on_updated
        self._busy = False

        box = self.get_content_area()
        box.set_spacing(10)

        self.header_lbl = Gtk.Label(xalign=0)
        self.header_lbl.set_line_wrap(True)
        box.pack_start(self.header_lbl, False, False, 0)

        self.detail_lbl = Gtk.Label(xalign=0)
        self.detail_lbl.set_line_wrap(True)
        box.pack_start(self.detail_lbl, False, False, 0)

        self.restart_host_chk = Gtk.CheckButton(label='Restart remote host service after updating')
        box.pack_start(self.restart_host_chk, False, False, 2)

        self.remote_warn_lbl = Gtk.Label(xalign=0)
        self.remote_warn_lbl.set_line_wrap(True)
        box.pack_start(self.remote_warn_lbl, False, False, 0)

        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.spinner = Gtk.Spinner()
        self.status_lbl = Gtk.Label(xalign=0)
        self.status_lbl.set_line_wrap(True)
        status_row.pack_start(self.spinner, False, False, 0)
        status_row.pack_start(self.status_lbl, True, True, 0)
        box.pack_start(status_row, False, False, 4)

        self.check_btn = self.add_button('Check Again', 200)
        self.open_btn = self.add_button('Open Release Page', 201)
        self.install_btn = self.add_button('Install Update', 202)
        self.install_btn.get_style_context().add_class('suggested-action')
        self.close_btn = self.add_button('Close', Gtk.ResponseType.CLOSE)
        self.connect('response', self._on_response)

        self.show_all()
        self.restart_host_chk.hide()
        self.remote_warn_lbl.hide()
        self.install_btn.hide()

        if self._info:
            self._render_info(self._info)
        else:
            self._start_check()

    def _set_busy(self, busy, msg=''):
        self._busy = busy
        self.status_lbl.set_text(msg)
        self.check_btn.set_sensitive(not busy)
        self.install_btn.set_sensitive(not busy)
        self.close_btn.set_sensitive(not busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()

    def _start_check(self):
        self._set_busy(True, 'Checking GitHub / GitLab for new releases...')
        self.header_lbl.set_markup(f'<b>Current Version:</b> v{GLib.markup_escape_text(hm.VERSION)}')
        self.detail_lbl.set_text('')

        def worker():
            info = hm.check_for_updates(force=True)
            GLib.idle_add(self._on_check_done, info)

        threading.Thread(target=worker, daemon=True).start()

    def _on_check_done(self, info):
        self._set_busy(False, '')
        self._info = info
        self._render_info(info)

    def _render_info(self, info):
        mode = info.get('install_mode', hm.detect_install_mode())
        cur = info.get('current_version', hm.VERSION)
        latest = info.get('latest_version', cur)
        src = info.get('source', 'github')

        if info.get('error'):
            self.header_lbl.set_markup(f'<b>Could not check for updates</b> (Current: v{GLib.markup_escape_text(cur)})')
            self.detail_lbl.set_markup(f'<span foreground="#ef4444">{GLib.markup_escape_text(info["error"])}</span>')
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
            return

        if not info.get('update_available'):
            self.header_lbl.set_markup(
                f'<span foreground="#16a34a"><b>ChromeRemoteWayland is up to date (v{GLib.markup_escape_text(cur)})</b></span>'
            )
            self.detail_lbl.set_markup(
                f'<small>Latest release on {GLib.markup_escape_text(src.title())}: '
                f'<b>{GLib.markup_escape_text(info.get("latest_tag", "v" + latest))}</b> · '
                f'Install mode: <tt>{GLib.markup_escape_text(mode)}</tt></small>'
            )
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
            return

        self.header_lbl.set_markup(
            f'<b>Update available: v{GLib.markup_escape_text(cur)} → v{GLib.markup_escape_text(latest)}</b>'
        )
        if mode.startswith('system'):
            asset = info.get('package_asset', '')
            pkg_cmd = {
                'system-pacman': f'sudo pacman -U {asset}',
                'system-deb': f'sudo apt install ./{asset}',
                'system-rpm': f'sudo dnf install ./{asset}',
            }.get(mode, 'Upgrade using your system package manager')
            self.detail_lbl.set_markup(
                f'Installed as a system package (<tt>{GLib.markup_escape_text(mode)}</tt>).\n\n'
                f'Download <b>{GLib.markup_escape_text(asset)}</b> from the release page and run:\n'
                f'<tt>{GLib.markup_escape_text(pkg_cmd)}</tt>'
            )
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
        elif mode == 'appimage':
            asset = info.get('package_asset', '')
            self.detail_lbl.set_markup(
                f'Running from a portable AppImage.\n'
                f'You can update the local helper &amp; tray in-place now, or download <b>{GLib.markup_escape_text(asset)}</b>.'
            )
            self._configure_user_update_controls()
        else:
            self.detail_lbl.set_markup(
                f'Downloads <tt>{GLib.markup_escape_text(info.get("latest_tag", ""))}</tt> from '
                f'<b>{GLib.markup_escape_text(src.title())}</b>, verifies its SHA-256 checksum, '
                'and updates ChromeRemoteWayland cleanly in-place.'
            )
            self._configure_user_update_controls()

    def _configure_user_update_controls(self):
        clients = self._snapshot.get('connected_clients', [])
        self.restart_host_chk.show()
        self.install_btn.show()
        if clients:
            self.restart_host_chk.set_active(False)
            emails = GLib.markup_escape_text(', '.join(sorted({c['email'] for c in clients})))
            self.remote_warn_lbl.set_markup(
                f'<span foreground="#f59e0b"><small><b>Active remote session ({emails}):</b> '
                'Leaving host restart unchecked updates files and the tray safely without dropping your connection.</small></span>'
            )
            self.remote_warn_lbl.show()
        else:
            self.restart_host_chk.set_active(True)
            self.remote_warn_lbl.hide()

    def _on_response(self, _dialog, response_id):
        if response_id == 200:
            self._start_check()
            return
        if response_id == 201:
            url = (self._info or {}).get('release_url') or f'{hm.GITHUB_URL}/releases'
            open_url(url)
            return
        if response_id == 202 and self._info and not self._busy:
            tag = self._info['latest_tag']
            source = self._info.get('source', 'github')
            restart_host = self.restart_host_chk.get_active()
            self._set_busy(True, f'Downloading, verifying SHA-256, and installing {tag}...')

            def worker():
                try:
                    res = hm.apply_user_update(tag, source=source, restart_host=restart_host)
                    GLib.idle_add(self._on_install_done, res, None)
                except Exception as exc:  # noqa: BLE001
                    GLib.idle_add(self._on_install_done, None, str(exc))

            threading.Thread(target=worker, daemon=True).start()
            return
        if not self._busy:
            self.destroy()

    def _on_install_done(self, res, error):
        self._set_busy(False, '')
        if error:
            self.status_lbl.set_markup(f'<span foreground="#ef4444">{GLib.markup_escape_text(error)}</span>')
            return
        if self._on_updated:
            self._on_updated()
        note = (
            'The remote host and tray were restarted cleanly.'
            if res.get('restarted_host')
            else 'Files and tray were updated safely without restarting the active remote host session.'
        )
        show_message(
            self,
            f'Updated to ChromeRemoteWayland v{res["updated_to"]}!',
            note,
            msg_type=Gtk.MessageType.INFO,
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


class ControlWindow(Gtk.Window):
    """Standalone GTK3 Control Center window (works natively on GNOME & KDE Wayland)."""

    def __init__(self, controller, quit_on_close=False):
        super().__init__(title=f'ChromeRemoteWayland v{hm.VERSION}')
        self.controller = controller
        self._quit_on_close = quit_on_close
        self._syncing = False
        self.set_default_size(520, 480)
        self.set_border_width(14)
        self.connect('delete-event', self._on_delete)

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(root_box)

        # Header status card
        self.headline_lbl = Gtk.Label(xalign=0)
        self.headline_lbl.set_line_wrap(True)
        self.client_lbl = Gtk.Label(xalign=0)
        self.client_lbl.set_line_wrap(True)
        self.meta_lbl = Gtk.Label(xalign=0)
        self.meta_lbl.set_line_wrap(True)
        root_box.pack_start(self.headline_lbl, False, False, 0)
        root_box.pack_start(self.client_lbl, False, False, 0)
        root_box.pack_start(self.meta_lbl, False, False, 0)

        # GNOME AppIndicator informational tip (shown only if on GNOME without extension)
        self.gnome_tip_lbl = Gtk.Label(xalign=0)
        self.gnome_tip_lbl.set_line_wrap(True)
        root_box.pack_start(self.gnome_tip_lbl, False, False, 0)

        # Update available banner (hidden when up-to-date)
        self.update_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.update_lbl = Gtk.Label(xalign=0)
        self.update_lbl.set_line_wrap(True)
        self.update_btn = Gtk.Button(label='Install / View Update')
        self.update_btn.get_style_context().add_class('suggested-action')
        self.update_btn.connect('clicked', lambda *_: self.controller._open_update_dialog(force_check=False))
        self.update_box.pack_start(self.update_lbl, True, True, 0)
        self.update_box.pack_end(self.update_btn, False, False, 0)
        root_box.pack_start(self.update_box, False, False, 2)

        root_box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 2)

        # Primary service buttons
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.toggle_btn = Gtk.Button(label='Start Remote Access')
        self.toggle_btn.connect('clicked', lambda *_: self.controller._on_toggle_host())
        self.restart_btn = Gtk.Button(label='Restart')
        self.restart_btn.connect('clicked', lambda *_: self.controller._on_restart_host())
        self.wd_now_btn = Gtk.Button(label='Health Check Now')
        self.wd_now_btn.connect('clicked', lambda *_: self.controller._on_run_watchdog_now())
        btn_row.pack_start(self.toggle_btn, True, True, 0)
        btn_row.pack_start(self.restart_btn, False, False, 0)
        btn_row.pack_start(self.wd_now_btn, False, False, 0)
        root_box.pack_start(btn_row, False, False, 0)

        # Toggles grid
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        self.sw_host_auto = self._add_switch_row(grid, 0, 'Start Remote Access on Login', self._on_sw_host)
        self.sw_watchdog = self._add_switch_row(grid, 1, 'Self-Healing Watchdog (60s)', self._on_sw_watchdog)
        self.sw_tray_auto = self._add_switch_row(grid, 2, 'Start Tray Icon on Login', self._on_sw_tray)
        self.sw_audio = self._add_switch_row(grid, 3, 'Auto-Route Audio to Remote Session', self._on_sw_audio)
        self.sw_notify = self._add_switch_row(grid, 4, 'Notify on Client Connect / Disconnect', self._on_sw_notify)
        self.sw_updates = self._add_switch_row(grid, 5, 'Check for Updates Automatically', self._on_sw_updates)
        root_box.pack_start(grid, False, False, 4)

        root_box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 2)

        # Account & tools buttons
        acct_row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.reg_btn = Gtk.Button(label='Register / Switch Google Account...')
        self.reg_btn.connect('clicked', lambda *_: self.controller._open_registration_wizard())
        self.rm_btn = Gtk.Button(label='Remove Registration...')
        self.rm_btn.connect('clicked', lambda *_: self.controller._on_remove_registration())
        acct_row1.pack_start(self.reg_btn, True, True, 0)
        acct_row1.pack_start(self.rm_btn, False, False, 0)
        root_box.pack_start(acct_row1, False, False, 0)

        acct_row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.portal_btn = Gtk.Button(label='Reset Monitor Permission...')
        self.portal_btn.connect('clicked', lambda *_: self.controller._on_reset_portal())
        self.logs_btn = Gtk.Button(label='View Logs...')
        self.logs_btn.connect('clicked', lambda *_: self.controller._on_view_logs())
        self.chk_upd_btn = Gtk.Button(label='Check for Updates...')
        self.chk_upd_btn.connect('clicked', lambda *_: self.controller._open_update_dialog(force_check=True))
        acct_row2.pack_start(self.portal_btn, True, True, 0)
        acct_row2.pack_start(self.logs_btn, False, False, 0)
        acct_row2.pack_start(self.chk_upd_btn, False, False, 0)
        root_box.pack_start(acct_row2, False, False, 0)

        # Footer
        foot_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        web_btn = Gtk.Button(label='Open Chrome Remote Desktop Web')
        web_btn.connect('clicked', lambda *_: open_url(hm.ACCESS_URL))
        stop_all_btn = Gtk.Button(label='Stop All & Quit')
        stop_all_btn.get_style_context().add_class('destructive-action')
        stop_all_btn.connect('clicked', lambda *_: self.controller._on_stop_all_and_quit())
        about_btn = Gtk.Button(label='About')
        about_btn.connect('clicked', lambda *_: self.controller._on_about())
        foot_row.pack_start(web_btn, True, True, 0)
        foot_row.pack_end(about_btn, False, False, 0)
        foot_row.pack_end(stop_all_btn, False, False, 0)
        root_box.pack_end(foot_row, False, False, 0)

    def _add_switch_row(self, grid, row, label_text, callback):
        lbl = Gtk.Label(label=label_text, xalign=0)
        lbl.set_hexpand(True)
        sw = Gtk.Switch()
        sw.set_halign(Gtk.Align.END)
        sw.connect('notify::active', callback)
        grid.attach(lbl, 0, row, 1, 1)
        grid.attach(sw, 1, row, 1, 1)
        return sw

    def _on_delete(self, *_):
        if self._quit_on_close:
            Gtk.main_quit()
            return False
        self.hide()
        return True

    def _on_sw_host(self, sw, _pspec):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_host_autostart(sw.get_active()), 'Could not change autostart')

    def _on_sw_watchdog(self, sw, _pspec):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_watchdog_enabled(sw.get_active()), 'Could not change watchdog state')

    def _on_sw_tray(self, sw, _pspec):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_tray_autostart(sw.get_active()), 'Could not change tray autostart')

    def _on_sw_audio(self, sw, _pspec):
        if not self._syncing:
            desired = sw.get_active()
            self.controller._save_pref('auto_route_audio', desired)
            if (self.controller._snapshot or {}).get('connected_clients'):
                fn = hm.route_audio_to_remote if desired else hm.restore_audio_from_remote
                self.controller._run_bg(fn, 'Could not change remote audio routing')

    def _on_sw_notify(self, sw, _pspec):
        if not self._syncing:
            self.controller._save_pref('notify_connections', sw.get_active())

    def _on_sw_updates(self, sw, _pspec):
        if not self._syncing:
            self.controller._save_pref('check_updates', sw.get_active())

    def apply_snapshot(self, snap, update_info=None, gnome_indicator_ok=None):
        self._syncing = True
        try:
            color = {
                'connected': '#0284c7',
                'online': '#16a34a',
                'warn': '#d97706',
                'offline': '#dc2626',
                'unregistered': '#64748b',
            }.get(snap['level'], '#64748b')
            self.headline_lbl.set_markup(
                f'<span size="large" foreground="{color}"><b>● {GLib.markup_escape_text(snap["headline"])}</b></span>'
            )

            clients = snap.get('connected_clients', [])
            if clients:
                c = clients[0]
                parts = [c['email']]
                if c.get('connection'):
                    parts.append(c['connection'])
                parts.append(format_duration(c.get('connected_at')))
                extra = f' (+{len(clients) - 1} more)' if len(clients) > 1 else ''
                self.client_lbl.set_markup(
                    f'<b>Active Session:</b> {GLib.markup_escape_text(" · ".join(parts) + extra)}'
                )
            elif snap['host_active'] == 'active':
                self.client_lbl.set_markup('<b>Active Session:</b> No active remote session')
            else:
                self.client_lbl.set_markup('<b>Active Session:</b> Host not running')

            wd_state = snap['watchdog_state']
            wd_reason = wd_state.get('last_reason', 'disabled' if not snap['watchdog_enabled'] else 'active')
            desktop_lbl = snap.get('desktop', {}).get('label', 'Wayland')
            distro_lbl = snap.get('distro', {}).get('pretty_name', 'Linux')
            self.meta_lbl.set_markup(
                f'<small>{GLib.markup_escape_text(desktop_lbl)} · {GLib.markup_escape_text(distro_lbl)} · '
                f'Watchdog: {GLib.markup_escape_text(wd_reason)} ({GLib.markup_escape_text(format_age(wd_state.get("last_check_ts")))})</small>'
            )

            if snap.get('desktop', {}).get('id') == 'gnome' and gnome_indicator_ok is False:
                self.gnome_tip_lbl.set_markup(
                    '<small><span foreground="#0284c7"><b>GNOME Tip:</b></span> '
                    'Enable the <i>AppIndicator and KStatusNotifierItem Support</i> GNOME Shell extension '
                    'if you also want a top-bar tray icon. You can control everything from this window anytime.</small>'
                )
                self.gnome_tip_lbl.show()
            else:
                self.gnome_tip_lbl.hide()

            upd = update_info or snap.get('update_info')
            if upd and upd.get('update_available'):
                self.update_lbl.set_markup(
                    f'<span foreground="#0284c7"><b>Update available: v{GLib.markup_escape_text(upd["latest_version"])}</b></span>'
                )
                self.update_box.show_all()
            else:
                self.update_box.hide()

            has_host = bool(snap['pkg_installed'] and snap['host'])
            running = snap['host_active'] in ('active', 'activating', 'reloading')
            self.toggle_btn.set_label('Stop Remote Access' if running else 'Start Remote Access')
            self.toggle_btn.set_sensitive(has_host)
            self.restart_btn.set_sensitive(has_host)
            self.wd_now_btn.set_sensitive(has_host)
            self.rm_btn.set_sensitive(bool(snap['host']))
            self.portal_btn.set_sensitive(has_host)

            self.sw_host_auto.set_active(snap['host_enabled'])
            self.sw_host_auto.set_sensitive(has_host)
            self.sw_watchdog.set_active(snap['watchdog_enabled'] or snap['watchdog_active'])
            self.sw_tray_auto.set_active(snap['tray_enabled'])
            self.sw_audio.set_active(snap.get('auto_route_audio', True))
            self.sw_notify.set_active(snap.get('notify_connections', True))
            self.sw_updates.set_active(snap.get('check_updates', True))
        finally:
            self._syncing = False


class TrayApp:
    """GTK3 + optional AyatanaAppIndicator3 controller for ChromeRemoteWayland."""

    def __init__(self, open_setup_on_start=False, open_window_on_start=False, enable_indicator=True):
        self._updating_menu = False
        self._polling = False
        self._snapshot = None
        self._update_info = hm.read_cached_update_info()
        self._gnome_indicator_ok = hm.gnome_appindicator_enabled()
        self._known_clients = None
        self._known_denied_ts = None
        self._reg_dialog = None
        self._log_dialog = None
        self._upd_dialog = None
        self._ctrl_window = None

        self.indicator = None
        if enable_indicator and AppIndicator3 is not None:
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
        if enable_indicator:
            GLib.timeout_add_seconds(15, self._initial_update_check)
            GLib.timeout_add_seconds(hm.UPDATE_CACHE_TTL_S, self._periodic_update_check)

        if open_window_on_start or (enable_indicator and self.indicator is None):
            GLib.idle_add(self._open_control_window)
        if open_setup_on_start:
            GLib.idle_add(self._open_registration_wizard)

    def _build_menu(self):
        self.menu = Gtk.Menu()

        # Optional Update banner item (hidden unless update available)
        self.update_banner_item = Gtk.MenuItem(label='⬆ Update Available...')
        self.update_banner_item.connect('activate', lambda *_: self._open_update_dialog(force_check=False))
        self.menu.append(self.update_banner_item)

        # Live status header
        self.status_item = Gtk.MenuItem(label='Checking status...')
        self.status_item.set_sensitive(False)
        self.client_item = Gtk.MenuItem(label='Client: Checking...')
        self.client_item.set_sensitive(False)
        self.detail_item = Gtk.MenuItem(label='Watchdog: checking...')
        self.detail_item.set_sensitive(False)
        self.menu.append(self.status_item)
        self.menu.append(self.client_item)
        self.menu.append(self.detail_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        # Control Center window shortcut
        open_win_item = Gtk.MenuItem(label='Open Control Center...')
        open_win_item.connect('activate', lambda *_: self._open_control_window())
        self.menu.append(open_win_item)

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

        # Autostart, Watchdog, Notifications & Update checkboxes
        self.autostart_host_item = Gtk.CheckMenuItem(label='Start Remote Access on Login')
        self.autostart_host_item.connect('toggled', self._on_toggle_host_autostart)
        self.watchdog_item = Gtk.CheckMenuItem(label='Self-Healing Watchdog (60s)')
        self.watchdog_item.connect('toggled', self._on_toggle_watchdog)
        self.autostart_tray_item = Gtk.CheckMenuItem(label='Start Tray Icon on Login')
        self.autostart_tray_item.connect('toggled', self._on_toggle_tray_autostart)
        self.notify_item = Gtk.CheckMenuItem(label='Notify on Client Connect / Disconnect')
        self.notify_item.connect('toggled', self._on_toggle_notifications)
        self.auto_update_item = Gtk.CheckMenuItem(label='Check for Updates Automatically')
        self.auto_update_item.connect('toggled', self._on_toggle_auto_update)
        self.menu.append(self.autostart_host_item)
        self.menu.append(self.watchdog_item)
        self.menu.append(self.autostart_tray_item)
        self.menu.append(self.notify_item)
        self.menu.append(self.auto_update_item)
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

        check_upd_item = Gtk.MenuItem(label='Check for Updates...')
        check_upd_item.connect('activate', lambda *_: self._open_update_dialog(force_check=True))
        logs_item = Gtk.MenuItem(label='View Logs...')
        logs_item.connect('activate', self._on_view_logs)
        about_item = Gtk.MenuItem(label='About ChromeRemoteWayland...')
        about_item.connect('activate', self._on_about)
        self.menu.append(check_upd_item)
        self.menu.append(logs_item)
        self.menu.append(about_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        quit_item = Gtk.MenuItem(label='Quit Tray Icon (Keep Running in Background)')
        quit_item.connect('activate', lambda *_: Gtk.main_quit())
        stop_all_item = Gtk.MenuItem(label='Stop All Services & Quit')
        stop_all_item.connect('activate', self._on_stop_all_and_quit)
        self.menu.append(quit_item)
        self.menu.append(stop_all_item)

        self.menu.show_all()
        self.update_banner_item.hide()

    def _periodic_refresh(self):
        self.refresh_async()
        return True

    def _initial_update_check(self):
        self._check_updates_bg(force=False)
        return False

    def _periodic_update_check(self):
        self._check_updates_bg(force=False)
        return True

    def _check_updates_bg(self, force=False):
        prefs = hm.read_tray_prefs()
        if not force and not prefs.get('check_updates', True):
            return

        def worker():
            info = hm.check_for_updates(force=force)
            GLib.idle_add(self._on_update_checked, info)

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_checked(self, info):
        self._update_info = info
        if info and info.get('update_available'):
            latest = info['latest_version']
            prefs = hm.read_tray_prefs()
            if prefs.get('notified_update_version') != latest:
                prefs['notified_update_version'] = latest
                hm.write_tray_prefs(prefs)
                send_notification(
                    f'ChromeRemoteWayland v{latest} available',
                    'Open ChromeRemoteWayland → Check for Updates to install.',
                    icon_name='crd-wayland-online',
                )
        if self._snapshot:
            self._apply_snapshot(self._snapshot)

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
        upd = self._update_info or snap.get('update_info')

        if self._ctrl_window is not None:
            self._ctrl_window.apply_snapshot(snap, update_info=upd, gnome_indicator_ok=self._gnome_indicator_ok)

        if self.indicator is None:
            return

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

            if upd and upd.get('update_available'):
                self.update_banner_item.set_label(f"⬆ Update Available: v{upd['latest_version']}...")
                self.update_banner_item.show()
            else:
                self.update_banner_item.hide()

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
            self.auto_update_item.set_active(snap.get('check_updates', True))
        finally:
            self._updating_menu = False

    def _open_control_window(self):
        if self._ctrl_window is None:
            self._ctrl_window = ControlWindow(self, quit_on_close=(self.indicator is None))
            self._ctrl_window.show_all()
            if self._snapshot:
                self._ctrl_window.apply_snapshot(
                    self._snapshot,
                    update_info=self._update_info,
                    gnome_indicator_ok=self._gnome_indicator_ok,
                )
        else:
            self._ctrl_window.show()
        self._ctrl_window.present()

    def _open_update_dialog(self, force_check=False):
        if self._upd_dialog is not None:
            self._upd_dialog.present()
            return
        initial = None if force_check else self._update_info
        dlg = UpdateDialog(snapshot=self._snapshot, initial_info=initial, on_updated=self.refresh_async)
        self._upd_dialog = dlg
        dlg.connect('destroy', lambda *_: setattr(self, '_upd_dialog', None))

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

    def _save_pref(self, key, value):
        def save():
            prefs = hm.read_tray_prefs()
            prefs[key] = value
            hm.write_tray_prefs(prefs)

        self._run_bg(save, 'Could not save preference')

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

    def _on_stop_all_and_quit(self, *_):
        if not self._confirm_if_client_connected('Stop All Services & Quit'):
            return

        def worker():
            try:
                hm.stop_all_services()
                GLib.idle_add(Gtk.main_quit)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(show_message, None, 'Could not stop all services', str(exc), Gtk.MessageType.ERROR)

        threading.Thread(target=worker, daemon=True).start()

    def _on_run_watchdog_now(self, *_):
        self._run_bg(hm.run_watchdog_now, 'Watchdog check failed')

    def _on_toggle_host_autostart(self, item):
        if self._updating_menu:
            return
        self._run_bg(lambda: hm.set_host_autostart(item.get_active()), 'Could not change autostart')

    def _on_toggle_watchdog(self, item):
        if self._updating_menu:
            return
        self._run_bg(lambda: hm.set_watchdog_enabled(item.get_active()), 'Could not change watchdog state')

    def _on_toggle_tray_autostart(self, item):
        if self._updating_menu:
            return
        self._run_bg(lambda: hm.set_tray_autostart(item.get_active()), 'Could not change tray autostart')

    def _on_toggle_notifications(self, item):
        if self._updating_menu:
            return
        self._save_pref('notify_connections', item.get_active())

    def _on_toggle_auto_update(self, item):
        if self._updating_menu:
            return
        self._save_pref('check_updates', item.get_active())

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
        portal = hm.detect_desktop()['portal_name']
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

        clear_tok = Gtk.CheckButton(label=f'Also reset saved {portal} screen-sharing permission (portal token)')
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
        portal = hm.detect_desktop()['portal_name']
        clients = (self._snapshot or {}).get('connected_clients', [])
        msg_type = Gtk.MessageType.WARNING if clients else Gtk.MessageType.QUESTION
        secondary = (
            f'This clears the saved portal token and restarts the host so {portal} will ask you to choose '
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
            text=f'Reset {portal} screen-sharing permission?',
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
            'Share your existing KDE Plasma or GNOME Wayland physical desktop through '
            'Chrome Remote Desktop with multi-monitor deadlock protection, PipeWire resize guard, '
            'self-healing watchdog, live client presence, and built-in updates.\n\n'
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


def signal_running_instance(sig):
    try:
        pid = int(LOCK_PATH.read_text().strip())
        os.kill(pid, sig)
        return True
    except (OSError, ValueError):
        return False


try:
    from gi.repository import GLibUnix
    _unix_signal_add = GLibUnix.signal_add
except (ImportError, AttributeError):
    _unix_signal_add = GLib.unix_signal_add


def run_oneshot_dialog(mode):
    """Run a single GTK3 dialog/window on demand (invoked by ultra-light C crd-tray) and exit."""
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (Gtk.main_quit(), False)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (Gtk.main_quit(), False)[1])

    if mode == 'window':
        TrayApp(open_window_on_start=True, enable_indicator=False)
        Gtk.main()
        return 0
    if mode == 'setup':
        dlg = RegistrationDialog(on_success=None)
        dlg.connect('destroy', lambda *_: Gtk.main_quit())
        Gtk.main()
        return 0
    if mode == 'check-updates':
        snap = hm.get_status_snapshot()
        dlg = UpdateDialog(snapshot=snap, initial_info=None)
        dlg.connect('destroy', lambda *_: Gtk.main_quit())
        Gtk.main()
        return 0
    if mode == 'logs':
        dlg = LogViewerDialog()
        dlg.connect('destroy', lambda *_: Gtk.main_quit())
        Gtk.main()
        return 0
    if mode in ('about', 'remove-reg', 'reset-portal', 'confirm-stop', 'confirm-restart', 'confirm-stop-all'):
        app = TrayApp(open_window_on_start=False, enable_indicator=False)
        app._snapshot = hm.get_status_snapshot()
        if mode == 'about':
            app._on_about()
            return 0
        if mode == 'remove-reg':
            host = hm.active_host_info()
            if not host:
                return 0
            portal = hm.detect_desktop()['portal_name']
            dialog = Gtk.Dialog(title='Remove Machine Registration')
            dialog.set_border_width(12)
            box = dialog.get_content_area()
            box.set_spacing(10)
            clients = app._snapshot.get('connected_clients', [])
            active_warn = ''
            if clients:
                emails = GLib.markup_escape_text(', '.join(sorted({c['email'] for c in clients})))
                active_warn = (
                    f'\n\n<span foreground="#f59e0b"><b>Active remote session: {emails}.</b></span>\n'
                    'Removing registration will immediately disconnect this remote session.'
                )
            lbl = Gtk.Label(xalign=0)
            lbl.set_line_wrap(True)
            lbl.set_markup(
                f"<b>Remove local registration for \"{GLib.markup_escape_text(host['host_name'])}\"?</b>\n\n"
                'This will stop remote access and delete the local Chrome Remote Desktop host '
                'configuration files so you can unregister this PC or link it to a different Google account.'
                + active_warn
            )
            box.pack_start(lbl, False, False, 0)
            clear_tok = Gtk.CheckButton(label=f'Also reset saved {portal} screen-sharing permission (portal token)')
            box.pack_start(clear_tok, False, False, 0)
            dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
            rm_btn = dialog.add_button('Remove Registration', Gtk.ResponseType.OK)
            rm_btn.get_style_context().add_class('destructive-action')
            dialog.show_all()
            response = dialog.run()
            wipe_token = clear_tok.get_active()
            dialog.destroy()
            if response == Gtk.ResponseType.OK:
                try:
                    hm.remove_registration(clear_portal_token=wipe_token)
                    show_message(
                        None,
                        'Machine registration removed',
                        'Local host credentials were removed and remote access was stopped.',
                        Gtk.MessageType.INFO,
                        hm.ACCESS_URL,
                        'Open Chrome Remote Desktop Web',
                    )
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not remove registration', str(exc), Gtk.MessageType.ERROR)
            return 0
        if mode == 'reset-portal':
            portal = hm.detect_desktop()['portal_name']
            clients = app._snapshot.get('connected_clients', [])
            msg_type = Gtk.MessageType.WARNING if clients else Gtk.MessageType.QUESTION
            secondary = (
                f'This clears the saved portal token and restarts the host so {portal} will ask you to choose '
                'which physical monitor to share.'
            )
            if clients:
                emails = ', '.join(sorted({c['email'] for c in clients}))
                secondary += f'\n\nWARNING: Active remote session ({emails}) will be disconnected immediately.'
            dialog = Gtk.MessageDialog(
                flags=Gtk.DialogFlags.MODAL,
                message_type=msg_type,
                buttons=Gtk.ButtonsType.YES_NO,
                text=f'Reset {portal} screen-sharing permission?',
            )
            dialog.format_secondary_text(secondary)
            response = dialog.run()
            dialog.destroy()
            if response == Gtk.ResponseType.YES:
                try:
                    hm.reset_portal_permission()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not reset monitor permission', str(exc), Gtk.MessageType.ERROR)
            return 0
        if mode == 'confirm-stop':
            if app._confirm_if_client_connected('Stop Remote Access'):
                try:
                    hm.stop_host()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not stop remote access', str(exc), Gtk.MessageType.ERROR)
            return 0
        if mode == 'confirm-restart':
            if app._confirm_if_client_connected('Restart Remote Access'):
                try:
                    hm.restart_host()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not restart remote access', str(exc), Gtk.MessageType.ERROR)
            return 0
        if mode == 'confirm-stop-all':
            if app._confirm_if_client_connected('Stop All Services & Quit'):
                try:
                    hm.stop_all_services()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not stop all services', str(exc), Gtk.MessageType.ERROR)
            return 0
    return 0


def main():
    parser = argparse.ArgumentParser(description='ChromeRemoteWayland GTK3 UI & fallback system tray.')
    parser.add_argument('--tray', action='store_true', help='Run legacy Python AppIndicator tray daemon.')
    parser.add_argument('--setup', action='store_true', help='Open the Google account registration wizard.')
    parser.add_argument('--window', action='store_true', help='Open the GTK3 Control Center window.')
    parser.add_argument('--check-updates', action='store_true', help='Open the Software Updates dialog.')
    parser.add_argument('--logs', action='store_true', help='Open the Live Log Viewer dialog.')
    parser.add_argument('--about', action='store_true', help='Open the About dialog.')
    parser.add_argument('--remove-reg', action='store_true', help='Open the Remove Registration dialog.')
    parser.add_argument('--reset-portal', action='store_true', help='Open the Reset Monitor Permission dialog.')
    parser.add_argument('--confirm-stop', action='store_true', help='Confirm stopping host while a client is connected.')
    parser.add_argument('--confirm-restart', action='store_true', help='Confirm restarting host while a client is connected.')
    parser.add_argument('--confirm-stop-all', action='store_true', help='Confirm stopping all services and quitting while a client is connected.')
    args = parser.parse_args()

    # On-demand one-shot UI modes (used by ultra-light C crd-tray and desktop launcher):
    # open cleanly without holding the tray daemon lock, freeing 100% RAM on close!
    oneshot_map = [
        (args.window, 'window'),
        (args.setup, 'setup'),
        (args.check_updates, 'check-updates'),
        (args.logs, 'logs'),
        (args.about, 'about'),
        (args.remove_reg, 'remove-reg'),
        (args.reset_portal, 'reset-portal'),
        (args.confirm_stop, 'confirm-stop'),
        (args.confirm_restart, 'confirm-restart'),
        (args.confirm_stop_all, 'confirm-stop-all'),
    ]
    if not args.tray:
        for flag, mode in oneshot_map:
            if flag:
                return run_oneshot_dialog(mode)

    lock = acquire_single_instance_lock()
    if lock is None:
        if args.setup and signal_running_instance(signal.SIGUSR1):
            return 0
        if args.window and signal_running_instance(signal.SIGUSR2):
            return 0
        print('ChromeRemoteWayland tray is already running.', file=sys.stderr)
        return 0

    app = TrayApp(open_setup_on_start=args.setup, open_window_on_start=args.window)
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (Gtk.main_quit(), False)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (Gtk.main_quit(), False)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, lambda *_: (app._open_registration_wizard(), True)[1])
    _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, lambda *_: (app._open_control_window(), True)[1])
    Gtk.main()
    return 0


if __name__ == '__main__':
    sys.exit(main())
