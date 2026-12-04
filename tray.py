#!/usr/bin/python3
"""Qt 6 Control Center window, dialogs, updater, setup wizard, and fallback tray for ChromeRemoteWayland.

Uses Qt 6 (PySide6 or PyQt6) so every window and dialog blends natively with
KDE Plasma 6 (Breeze Dark/Light) while also working cleanly on GNOME Wayland.
The resident system tray daemon is handled by the ultra-light C binary `crd-tray`,
with a built-in QSystemTrayIcon fallback (`--tray`) when needed.
"""
import argparse
import fcntl
import html
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

QT_BINDING = None
try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import QSize, QSocketNotifier, Qt, QTimer, Signal
    QT_BINDING = 'PySide6'
except ImportError:
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
        from PyQt6.QtCore import QSize, QSocketNotifier, Qt, QTimer, pyqtSignal as Signal
        QT_BINDING = 'PyQt6'
    except ImportError as exc:
        raise SystemExit(
            'ChromeRemoteWayland UI requires Qt 6 Python bindings (PySide6 or PyQt6).\n'
            '  Arch:         sudo pacman -S --needed pyside6\n'
            '  Debian/Ubuntu: sudo apt install -y python3-pyqt6\n'
            '  Fedora:       sudo dnf install -y python3-pyqt6\n'
            '  openSUSE:     sudo zypper install -y python3-qt6'
        ) from exc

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


class _UiBridge(QtCore.QObject):
    """Thread-safe bridge to execute callables on the Qt main thread."""

    _invoke = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._alive = True
        self._invoke.connect(self._run, Qt.ConnectionType.QueuedConnection)
        if parent is not None:
            parent.destroyed.connect(self._mark_dead)

    def _mark_dead(self, *_):
        self._alive = False

    def call(self, fn):
        if self._alive:
            try:
                self._invoke.emit(fn)
            except RuntimeError:
                pass

    def _run(self, fn):
        if self._alive:
            fn()


def esc(text):
    return html.escape(str(text or ''))


def is_dark_theme(widget=None):
    pal = widget.palette() if widget is not None else QtWidgets.QApplication.palette()
    return pal.color(QtGui.QPalette.ColorRole.Window).lightness() < 128


def status_color(level, widget=None):
    if is_dark_theme(widget):
        return {
            'connected': '#38bdf8',
            'online': '#4ade80',
            'warn': '#fbbf24',
            'offline': '#f87171',
            'unregistered': '#94a3b8',
        }.get(level, '#94a3b8')
    return {
        'connected': '#0284c7',
        'online': '#16a34a',
        'warn': '#d97706',
        'offline': '#dc2626',
        'unregistered': '#64748b',
    }.get(level, '#64748b')


def accent_colors(widget=None):
    if is_dark_theme(widget):
        return {
            'info': '#38bdf8',
            'ok': '#4ade80',
            'warn': '#fbbf24',
            'err': '#f87171',
            'muted': '#94a3b8',
        }
    return {
        'info': '#0284c7',
        'ok': '#16a34a',
        'warn': '#b45309',
        'err': '#dc2626',
        'muted': '#64748b',
    }


def icon_for_name(icon_name):
    icon_file = ICON_DIR / f'{icon_name}.svg'
    if icon_file.is_file():
        return QtGui.QIcon(str(icon_file))
    icon = QtGui.QIcon.fromTheme(icon_name)
    if not icon.isNull():
        return icon
    return QtGui.QIcon.fromTheme('preferences-desktop-remote-desktop')


def icon_for_level(level):
    return icon_for_name(ICON_MAP.get(level, 'crd-wayland-unregistered'))


def theme_icon(name):
    return QtGui.QIcon.fromTheme(name)


def make_separator():
    sep = QtWidgets.QFrame()
    sep.setFrameShape(QtWidgets.QFrame.Shape.HLine)
    sep.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
    return sep


def make_card_frame(object_name='crdCard', accent_hex=None):
    frame = QtWidgets.QFrame()
    frame.setObjectName(object_name)
    frame.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
    if accent_hex:
        frame.setStyleSheet(
            f'QFrame#{object_name} {{ '
            f'border: 1px solid {accent_hex}; '
            f'border-radius: 6px; '
            f'background-color: palette(alternate-base); '
            f'}}'
        )
    else:
        frame.setStyleSheet(
            f'QFrame#{object_name} {{ '
            f'border: 1px solid rgba(128, 128, 128, 0.28); '
            f'border-radius: 6px; '
            f'background-color: palette(alternate-base); '
            f'}}'
        )
    return frame


def make_busy_bar():
    bar = QtWidgets.QProgressBar()
    bar.setRange(0, 0)
    bar.setTextVisible(False)
    bar.setFixedHeight(6)
    bar.hide()
    return bar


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
    if shutil.which('xdg-open'):
        subprocess.Popen(
            ['xdg-open', url],
            env=hm.user_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))


def format_age(ts):
    if not ts:
        return 'never'
    delta = max(0, int(time.time() - float(ts)))
    if delta < 60:
        return f'{delta}s ago'
    if delta < 3600:
        return f'{delta // 60}m ago'
    return f'{delta // 3600}h ago'


def show_message(parent, title, text, msg_type='info', extra_url=None, extra_label=None):
    icon_map = {
        'info': QtWidgets.QMessageBox.Icon.Information,
        'warning': QtWidgets.QMessageBox.Icon.Warning,
        'error': QtWidgets.QMessageBox.Icon.Critical,
        'question': QtWidgets.QMessageBox.Icon.Question,
    }
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle('ChromeRemoteWayland')
    box.setIcon(icon_map.get(msg_type, QtWidgets.QMessageBox.Icon.Information))
    box.setText(f'<b>{esc(title)}</b>')
    box.setInformativeText(text)

    extra_btn = None
    if extra_url and extra_label:
        extra_btn = box.addButton(extra_label, QtWidgets.QMessageBox.ButtonRole.ActionRole)
    close_btn = box.addButton(QtWidgets.QMessageBox.StandardButton.Close)
    box.setDefaultButton(close_btn)
    box.exec()
    if extra_btn is not None and box.clickedButton() == extra_btn:
        open_url(extra_url)


def ensure_qapplication():
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication(sys.argv)
        app.setApplicationName('ChromeRemoteWayland')
        app.setApplicationDisplayName('ChromeRemoteWayland')
        app.setApplicationVersion(hm.VERSION)
        desktop_file = (
            'chrome-remote-wayland'
            if hm.detect_install_mode().startswith('system')
            else 'chrome-remote-wayland-tray'
        )
        app.setDesktopFileName(desktop_file)
        app.setWindowIcon(icon_for_name('crd-wayland-online'))
    return app


def install_unix_signals(app, on_sigusr1=None, on_sigusr2=None):
    r_sock, w_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    r_sock.setblocking(False)
    w_sock.setblocking(False)
    old_wakeup = signal.set_wakeup_fd(w_sock.fileno(), warn_on_full_buffer=False)

    def _noop(_signum, _frame):
        pass

    signal.signal(signal.SIGINT, _noop)
    signal.signal(signal.SIGTERM, _noop)
    if on_sigusr1 is not None:
        signal.signal(signal.SIGUSR1, _noop)
    if on_sigusr2 is not None:
        signal.signal(signal.SIGUSR2, _noop)

    notifier = QSocketNotifier(r_sock.fileno(), QSocketNotifier.Type.Read, app)

    def _on_activated(*_):
        try:
            data = r_sock.recv(64)
        except OSError:
            return
        for sig_num in data:
            if sig_num in (signal.SIGINT, signal.SIGTERM):
                app.quit()
            elif sig_num == signal.SIGUSR1 and on_sigusr1 is not None:
                on_sigusr1()
            elif sig_num == signal.SIGUSR2 and on_sigusr2 is not None:
                on_sigusr2()

    notifier.activated.connect(_on_activated)
    app._crd_sig_handles = (r_sock, w_sock, notifier, old_wakeup)


class RegistrationDialog(QtWidgets.QDialog):
    """Guided Qt 6 wizard to register this PC or switch to another Google account."""

    def __init__(self, on_success=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('ChromeRemoteWayland — Register / Switch Google Account')
        self.setWindowIcon(icon_for_name('crd-wayland-online'))
        self.resize(600, 520)
        self.setMinimumWidth(520)
        self.on_success = on_success
        self._busy = False
        self._desktop = hm.detect_desktop()
        self._distro = hm.detect_distro()
        self._bridge = _UiBridge(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        current = hm.active_host_info()
        title_lbl = QtWidgets.QLabel()
        title_lbl.setWordWrap(True)
        if current:
            owner = f" ({current['host_owner']})" if current.get('host_owner') else ''
            title_lbl.setText(
                f"<b>Switch Google Account or Re-register Machine</b><br>"
                f"<small>Currently registered as: <b>{esc(current['host_name'])}</b>"
                f"{esc(owner)}. Completing this wizard replaces the current local registration.</small>"
            )
        else:
            title_lbl.setText(
                '<b>Register This Machine with Chrome Remote Desktop</b><br>'
                f'<small>Link this {esc(self._desktop["label"])} desktop '
                'to your Google account in 3 quick steps.</small>'
            )
        layout.addWidget(title_lbl)

        # Package check banner
        self.pkg_frame = make_card_frame('crdPkgBanner', accent_colors(self)['warn'])
        pkg_layout = QtWidgets.QHBoxLayout(self.pkg_frame)
        pkg_layout.setContentsMargins(10, 8, 10, 8)
        pkg_layout.setSpacing(8)
        self.pkg_label = QtWidgets.QLabel()
        self.pkg_label.setWordWrap(True)
        self.pkg_recheck_btn = QtWidgets.QPushButton('Re-check')
        self.pkg_recheck_btn.setIcon(theme_icon('view-refresh'))
        self.pkg_recheck_btn.clicked.connect(self._refresh_pkg_banner)
        pkg_layout.addWidget(self.pkg_label, 1)
        pkg_layout.addWidget(self.pkg_recheck_btn, 0)
        layout.addWidget(self.pkg_frame)

        layout.addWidget(make_separator())

        # Step 1
        step1_lbl = QtWidgets.QLabel(
            '<b>Step 1 — Get a one-time authorization command from Google</b><br>'
            '1. Open the setup page below, then click <b>Begin</b> → <b>Next</b> → <b>Authorize</b>.<br>'
            '2. Skip downloading the .deb file if the host package is already installed.<br>'
            '3. Copy the <b>Debian Linux</b> command shown by Google.'
        )
        step1_lbl.setWordWrap(True)
        layout.addWidget(step1_lbl)

        open_btn = QtWidgets.QPushButton('Open Google Setup Page (remotedesktop.google.com/headless)')
        open_btn.setIcon(theme_icon('internet-web-browser'))
        open_btn.clicked.connect(lambda *_: open_url(hm.HEADLESS_URL))
        layout.addWidget(open_btn)

        # Step 2
        step2_lbl = QtWidgets.QLabel('<b>Step 2 — Paste the Debian Linux command here</b>')
        layout.addWidget(step2_lbl)

        self.cmd_edit = QtWidgets.QPlainTextEdit()
        self.cmd_edit.setPlaceholderText(
            'DISPLAY= /opt/google/chrome-remote-desktop/start-host --code="..." --redirect-url="..."'
        )
        self.cmd_edit.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.cmd_edit.setWordWrapMode(QtGui.QTextOption.WrapMode.WrapAnywhere)
        self.cmd_edit.setMinimumHeight(82)
        layout.addWidget(self.cmd_edit, 1)

        # Step 3
        step3_lbl = QtWidgets.QLabel('<b>Step 3 — Choose Device Name &amp; PIN (at least 6 digits)</b>')
        layout.addWidget(step3_lbl)

        form = QtWidgets.QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        self.name_entry = QtWidgets.QLineEdit(current['host_name'] if current else hm.default_device_name())
        self.pin_entry = QtWidgets.QLineEdit()
        self.pin_entry.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.pin_entry.setPlaceholderText('6+ digits')
        self.pin2_entry = QtWidgets.QLineEdit()
        self.pin2_entry.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.pin2_entry.setPlaceholderText('Re-enter PIN')

        form.addRow('Device Name:', self.name_entry)
        form.addRow('PIN (6+ digits):', self.pin_entry)
        form.addRow('Confirm PIN:', self.pin2_entry)
        layout.addLayout(form)

        # Progress / status
        self.progress = make_busy_bar()
        self.status_lbl = QtWidgets.QLabel()
        self.status_lbl.setWordWrap(True)
        layout.addWidget(self.progress)
        layout.addWidget(self.status_lbl)

        # Buttons
        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QtWidgets.QPushButton('Cancel')
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.submit_btn = QtWidgets.QPushButton('Register && Activate')
        self.submit_btn.setIcon(theme_icon('dialog-ok-apply'))
        self.submit_btn.setDefault(True)
        self.submit_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.submit_btn)
        layout.addLayout(btn_row)

        self._refresh_pkg_banner()

    def _on_cancel(self, *_):
        self.reject()

    def _refresh_pkg_banner(self, *_):
        if hm.crd_package_installed():
            self.pkg_frame.hide()
            self.submit_btn.setEnabled(not self._busy)
        else:
            warn_col = accent_colors(self)['warn']
            hint = esc(self._distro['crd_hint'])
            self.pkg_label.setText(
                f'<span style="color:{warn_col}"><b>Chrome Remote Desktop host package not found.</b></span><br>'
                f'<small>{hint} Then click Re-check.</small>'
            )
            self.pkg_frame.show()
            self.submit_btn.setEnabled(False)

    def _set_busy(self, busy, message=''):
        self._busy = busy
        self.status_lbl.setText(message)
        self.submit_btn.setEnabled((not busy) and hm.crd_package_installed())
        self.cancel_btn.setEnabled(not busy)
        self.cmd_edit.setEnabled(not busy)
        self.name_entry.setEnabled(not busy)
        self.pin_entry.setEnabled(not busy)
        self.pin2_entry.setEnabled(not busy)
        self.progress.setVisible(busy)

    def reject(self):
        if not self._busy:
            super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
            return
        super().closeEvent(event)

    def _on_submit(self, *_):
        raw_cmd = self.cmd_edit.toPlainText()
        name = self.name_entry.text()
        pin = self.pin_entry.text()
        pin2 = self.pin2_entry.text()

        try:
            hm.parse_headless_command(raw_cmd)
            hm.validate_registration_inputs(name, pin, pin2)
        except ValueError as err:
            err_col = accent_colors(self)['err']
            self.status_lbl.setText(f'<span style="color:{err_col}">{esc(err)}</span>')
            return

        self._set_busy(True, 'Registering with Google (approve system authentication prompt if shown)...')

        def worker():
            try:
                meta = hm.register_host(raw_cmd, name, pin, pin2, replace_existing=True)
                self._bridge.call(lambda: self._on_done(meta, None))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self._bridge.call(lambda: self._on_done(None, err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_done(self, meta, error):
        self._set_busy(False, '')
        if error:
            err_col = accent_colors(self)['err']
            self.status_lbl.setText(f'<span style="color:{err_col}">{esc(error)}</span>')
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
            msg_type='info',
            extra_url=hm.ACCESS_URL,
            extra_label='Open Chrome Remote Desktop Web',
        )
        self.accept()


class UpdateDialog(QtWidgets.QDialog):
    """In-app Qt 6 update checker & safe installer supporting user, AppImage, and system packages."""

    def __init__(self, snapshot=None, initial_info=None, on_updated=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('ChromeRemoteWayland — Software Updates')
        self.setWindowIcon(icon_for_name('crd-wayland-online'))
        self.resize(540, 300)
        self.setMinimumWidth(480)
        self._snapshot = snapshot or {}
        self._info = initial_info
        self._on_updated = on_updated
        self._busy = False
        self._bridge = _UiBridge(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.header_lbl = QtWidgets.QLabel()
        self.header_lbl.setWordWrap(True)
        layout.addWidget(self.header_lbl)

        self.detail_lbl = QtWidgets.QLabel()
        self.detail_lbl.setWordWrap(True)
        self.detail_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.detail_lbl)

        self.restart_host_chk = QtWidgets.QCheckBox('Restart remote host service after updating')
        self.restart_host_chk.hide()
        layout.addWidget(self.restart_host_chk)

        self.remote_warn_lbl = QtWidgets.QLabel()
        self.remote_warn_lbl.setWordWrap(True)
        self.remote_warn_lbl.hide()
        layout.addWidget(self.remote_warn_lbl)

        layout.addStretch(1)

        self.progress = make_busy_bar()
        self.status_lbl = QtWidgets.QLabel()
        self.status_lbl.setWordWrap(True)
        layout.addWidget(self.progress)
        layout.addWidget(self.status_lbl)

        btn_row = QtWidgets.QHBoxLayout()
        self.check_btn = QtWidgets.QPushButton('Check Again')
        self.check_btn.setIcon(theme_icon('view-refresh'))
        self.check_btn.clicked.connect(self._start_check)
        self.open_btn = QtWidgets.QPushButton('Open Release Page')
        self.open_btn.setIcon(theme_icon('internet-web-browser'))
        self.open_btn.clicked.connect(self._on_open_release)
        self.install_btn = QtWidgets.QPushButton('Install Update')
        self.install_btn.setIcon(theme_icon('system-software-update'))
        self.install_btn.setDefault(True)
        self.install_btn.clicked.connect(self._on_install)
        self.install_btn.hide()
        self.close_btn = QtWidgets.QPushButton('Close')
        self.close_btn.clicked.connect(self._on_close)

        btn_row.addWidget(self.check_btn)
        btn_row.addWidget(self.open_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.install_btn)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

        if self._info:
            self._render_info(self._info)
        else:
            self._start_check()

    def _on_close(self, *_):
        self.reject()

    def _set_busy(self, busy, msg=''):
        self._busy = busy
        self.status_lbl.setText(msg)
        self.check_btn.setEnabled(not busy)
        self.install_btn.setEnabled(not busy)
        self.close_btn.setEnabled(not busy)
        self.progress.setVisible(busy)

    def _start_check(self, *_):
        self._set_busy(True, 'Checking GitHub / GitLab for new releases...')
        self.header_lbl.setText(f'<b>Current Version:</b> v{esc(hm.VERSION)}')
        self.detail_lbl.setText('')

        def worker():
            info = hm.check_for_updates(force=True)
            self._bridge.call(lambda: self._on_check_done(info))

        threading.Thread(target=worker, daemon=True).start()

    def _on_check_done(self, info):
        self._set_busy(False, '')
        self._info = info
        self._render_info(info)

    def _render_info(self, info):
        cols = accent_colors(self)
        mode = info.get('install_mode', hm.detect_install_mode())
        cur = info.get('current_version', hm.VERSION)
        latest = info.get('latest_version', cur)
        src = info.get('source', 'github')

        if info.get('error'):
            self.header_lbl.setText(f'<b>Could not check for updates</b> (Current: v{esc(cur)})')
            self.detail_lbl.setText(f'<span style="color:{cols["err"]}">{esc(info["error"])}</span>')
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
            return

        if not info.get('update_available'):
            self.header_lbl.setText(
                f'<span style="color:{cols["ok"]}"><b>ChromeRemoteWayland is up to date (v{esc(cur)})</b></span>'
            )
            self.detail_lbl.setText(
                f'<small>Latest release on {esc(src.title())}: '
                f'<b>{esc(info.get("latest_tag", "v" + latest))}</b> · '
                f'Install mode: <code>{esc(mode)}</code></small>'
            )
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
            return

        self.header_lbl.setText(f'<b>Update available: v{esc(cur)} → v{esc(latest)}</b>')
        if mode.startswith('system'):
            asset = info.get('package_asset', '')
            pkg_cmd = {
                'system-pacman': f'sudo pacman -U {asset}',
                'system-deb': f'sudo apt install ./{asset}',
                'system-rpm': f'sudo dnf install ./{asset}',
            }.get(mode, 'Upgrade using your system package manager')
            self.detail_lbl.setText(
                f'Installed as a system package (<code>{esc(mode)}</code>).<br><br>'
                f'Download <b>{esc(asset)}</b> from the release page and run:<br>'
                f'<code>{esc(pkg_cmd)}</code>'
            )
            self.install_btn.hide()
            self.restart_host_chk.hide()
            self.remote_warn_lbl.hide()
        elif mode == 'appimage':
            asset = info.get('package_asset', '')
            self.detail_lbl.setText(
                f'Running from a portable AppImage.<br>'
                f'You can update the local helper &amp; tray in-place now, or download <b>{esc(asset)}</b>.'
            )
            self._configure_user_update_controls()
        else:
            self.detail_lbl.setText(
                f'Downloads <code>{esc(info.get("latest_tag", ""))}</code> from '
                f'<b>{esc(src.title())}</b>, verifies its SHA-256 checksum, '
                'and updates ChromeRemoteWayland cleanly in-place.'
            )
            self._configure_user_update_controls()

    def _configure_user_update_controls(self):
        clients = self._snapshot.get('connected_clients', [])
        self.restart_host_chk.show()
        self.install_btn.show()
        if clients:
            self.restart_host_chk.setChecked(False)
            emails = esc(', '.join(sorted({c['email'] for c in clients})))
            warn_col = accent_colors(self)['warn']
            self.remote_warn_lbl.setText(
                f'<span style="color:{warn_col}"><small><b>Active remote session ({emails}):</b> '
                'Leaving host restart unchecked updates files and the tray safely without dropping your connection.</small></span>'
            )
            self.remote_warn_lbl.show()
        else:
            self.restart_host_chk.setChecked(True)
            self.remote_warn_lbl.hide()

    def _on_open_release(self, *_):
        url = (self._info or {}).get('release_url') or f'{hm.GITHUB_URL}/releases'
        open_url(url)

    def _on_install(self, *_):
        if not self._info or self._busy:
            return
        tag = self._info['latest_tag']
        source = self._info.get('source', 'github')
        restart_host = self.restart_host_chk.isChecked()
        self._set_busy(True, f'Downloading, verifying SHA-256, and installing {tag}...')

        def worker():
            try:
                res = hm.apply_user_update(tag, source=source, restart_host=restart_host)
                self._bridge.call(lambda: self._on_install_done(res, None))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self._bridge.call(lambda: self._on_install_done(None, err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_install_done(self, res, error):
        self._set_busy(False, '')
        if error:
            err_col = accent_colors(self)['err']
            self.status_lbl.setText(f'<span style="color:{err_col}">{esc(error)}</span>')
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
            msg_type='info',
        )
        self.accept()

    def reject(self):
        if not self._busy:
            super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
            return
        super().closeEvent(event)


class LogViewerDialog(QtWidgets.QDialog):
    """Live Qt 6 journal log viewer for the host service and self-healing watchdog."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('ChromeRemoteWayland — Logs')
        self.setWindowIcon(icon_for_name('crd-wayland-online'))
        self.resize(780, 500)
        self.current_unit = hm.HOST_UNIT
        self._bridge = _UiBridge(self)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        toolbar = QtWidgets.QHBoxLayout()
        self.host_btn = QtWidgets.QRadioButton('Host Service')
        self.host_btn.setChecked(True)
        self.wd_btn = QtWidgets.QRadioButton('Watchdog')
        self.host_btn.toggled.connect(self._on_host_toggled)
        self.wd_btn.toggled.connect(self._on_wd_toggled)

        refresh_btn = QtWidgets.QPushButton('Refresh')
        refresh_btn.setIcon(theme_icon('view-refresh'))
        refresh_btn.clicked.connect(self._on_refresh)
        copy_btn = QtWidgets.QPushButton('Copy')
        copy_btn.setIcon(theme_icon('edit-copy'))
        copy_btn.clicked.connect(self._copy_logs)

        toolbar.addWidget(self.host_btn)
        toolbar.addWidget(self.wd_btn)
        toolbar.addStretch(1)
        toolbar.addWidget(refresh_btn)
        toolbar.addWidget(copy_btn)
        layout.addLayout(toolbar)

        self.view = QtWidgets.QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.view.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.view, 1)

        footer = QtWidgets.QHBoxLayout()
        footer.addStretch(1)
        close_btn = QtWidgets.QPushButton('Close')
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

        self._load(hm.HOST_UNIT)

    def _on_host_toggled(self, checked):
        if checked:
            self._load(hm.HOST_UNIT)

    def _on_wd_toggled(self, checked):
        if checked:
            self._load(hm.WATCHDOG_UNIT)

    def _on_refresh(self, *_):
        self._load(self.current_unit)

    def _load(self, unit):
        self.current_unit = unit
        self.view.setPlainText('Loading logs...')

        def worker():
            text = hm.fetch_logs(unit, lines=150)
            self._bridge.call(lambda: self._set_text(text))

        threading.Thread(target=worker, daemon=True).start()

    def _set_text(self, text):
        self.view.setPlainText(text)
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _copy_logs(self, *_):
        clipboard = QtWidgets.QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.view.toPlainText())


class RemoveRegistrationDialog(QtWidgets.QDialog):
    """Confirmation dialog for removing local Chrome Remote Desktop registration."""

    def __init__(self, host_info, clients=None, portal_name='Wayland', parent=None):
        super().__init__(parent)
        self.setWindowTitle('Remove Machine Registration')
        self.setWindowIcon(icon_for_name('crd-wayland-warn'))
        self.setMinimumWidth(460)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        active_warn = ''
        if clients:
            emails = esc(', '.join(sorted({c['email'] for c in clients})))
            warn_col = accent_colors(self)['warn']
            active_warn = (
                f'<br><br><span style="color:{warn_col}"><b>Active remote session: {emails}.</b></span><br>'
                'Removing registration will immediately disconnect this remote session.'
            )

        lbl = QtWidgets.QLabel(
            f"<b>Remove local registration for \"{esc(host_info['host_name'])}\"?</b><br><br>"
            'This will stop remote access and delete the local Chrome Remote Desktop host '
            'configuration files so you can unregister this PC or link it to a different Google account.'
            + active_warn
        )
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        self.clear_tok_chk = QtWidgets.QCheckBox(
            f'Also reset saved {portal_name} screen-sharing permission (portal token)'
        )
        layout.addWidget(self.clear_tok_chk)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QtWidgets.QPushButton('Cancel')
        cancel_btn.clicked.connect(self.reject)
        rm_btn = QtWidgets.QPushButton('Remove Registration')
        rm_btn.setIcon(theme_icon('edit-delete'))
        rm_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(rm_btn)
        layout.addLayout(btn_row)

    @property
    def clear_portal_token(self):
        return self.clear_tok_chk.isChecked()


class AboutDialog(QtWidgets.QDialog):
    """Native Qt 6 About dialog for ChromeRemoteWayland."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('About ChromeRemoteWayland')
        self.setWindowIcon(icon_for_name('crd-wayland-online'))
        self.setMinimumWidth(440)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(10)

        icon_lbl = QtWidgets.QLabel()
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setPixmap(icon_for_name('crd-wayland-online').pixmap(QSize(56, 56)))
        layout.addWidget(icon_lbl)

        title_lbl = QtWidgets.QLabel(f'<h3>ChromeRemoteWayland</h3><p>Version {esc(hm.VERSION)} ({esc(QT_BINDING)} / Qt {esc(QtCore.qVersion())})</p>')
        title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title_lbl)

        desc_lbl = QtWidgets.QLabel(
            'Share your existing KDE Plasma or GNOME Wayland physical desktop through '
            'Chrome Remote Desktop with multi-monitor deadlock protection, PipeWire resize guard, '
            'automatic remote audio routing, self-healing watchdog, live client presence, and built-in updates.<br><br>'
            'Built upon Nyvrane/crd-wayland-monitor (MIT License).'
        )
        desc_lbl.setWordWrap(True)
        desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(desc_lbl)

        link_lbl = QtWidgets.QLabel(
            f'<a href="{esc(hm.GITHUB_URL)}">GitHub · Kxinha/ChromeRemoteWayland</a>'
        )
        link_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        link_lbl.setOpenExternalLinks(True)
        layout.addWidget(link_lbl)

        meta_lbl = QtWidgets.QLabel(
            '<small>Authors: Kxinha (ChromeRemoteWayland), Nyvrane (original crd-wayland-monitor)<br>'
            'License: MIT · Copyright (c) 2026 ChromeRemoteWayland contributors</small>'
        )
        meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        meta_lbl.setWordWrap(True)
        layout.addWidget(meta_lbl)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QtWidgets.QPushButton('Close')
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)


class ControlWindow(QtWidgets.QWidget):
    """Native Qt 6 Control Center window (blends with KDE Plasma 6 Breeze & GNOME Wayland)."""

    def __init__(self, controller, quit_on_close=False):
        super().__init__()
        self.controller = controller
        self._quit_on_close = quit_on_close
        self._syncing = False
        self.setWindowTitle(f'ChromeRemoteWayland v{hm.VERSION}')
        self.setWindowIcon(icon_for_name('crd-wayland-online'))
        self.resize(560, 520)
        self.setMinimumWidth(520)

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Status header card
        status_card = make_card_frame('crdStatusCard')
        card_layout = QtWidgets.QHBoxLayout(status_card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(12)

        self.status_icon_lbl = QtWidgets.QLabel()
        self.status_icon_lbl.setFixedSize(40, 40)
        self.status_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_icon_lbl.setPixmap(icon_for_level('unregistered').pixmap(QSize(36, 36)))
        card_layout.addWidget(self.status_icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QtWidgets.QVBoxLayout()
        text_col.setSpacing(4)
        self.headline_lbl = QtWidgets.QLabel('<b>Checking status...</b>')
        self.headline_lbl.setWordWrap(True)
        self.client_lbl = QtWidgets.QLabel('<b>Active Session:</b> Checking...')
        self.client_lbl.setWordWrap(True)
        self.meta_lbl = QtWidgets.QLabel('')
        self.meta_lbl.setWordWrap(True)
        text_col.addWidget(self.headline_lbl)
        text_col.addWidget(self.client_lbl)
        text_col.addWidget(self.meta_lbl)
        card_layout.addLayout(text_col, 1)
        root.addWidget(status_card)

        # Optional banner when system tray daemon is stopped (in standalone window mode)
        self.tray_stopped_frame = make_card_frame('crdTrayStoppedBanner', accent_colors(self)['warn'])
        tray_banner_layout = QtWidgets.QHBoxLayout(self.tray_stopped_frame)
        tray_banner_layout.setContentsMargins(12, 8, 12, 8)
        tray_banner_layout.setSpacing(8)
        self.tray_stopped_lbl = QtWidgets.QLabel('System tray icon daemon is not currently running.')
        self.tray_stopped_lbl.setWordWrap(True)
        self.start_tray_btn = QtWidgets.QPushButton('Start Tray Icon')
        self.start_tray_btn.setIcon(theme_icon('media-playback-start'))
        self.start_tray_btn.clicked.connect(self.controller._on_start_tray)
        tray_banner_layout.addWidget(self.tray_stopped_lbl, 1)
        tray_banner_layout.addWidget(self.start_tray_btn, 0)
        self.tray_stopped_frame.hide()
        root.addWidget(self.tray_stopped_frame)

        # GNOME AppIndicator informational tip (shown only if on GNOME without extension)
        self.gnome_tip_lbl = QtWidgets.QLabel()
        self.gnome_tip_lbl.setWordWrap(True)
        self.gnome_tip_lbl.hide()
        root.addWidget(self.gnome_tip_lbl)

        # Update available banner (hidden when up-to-date)
        self.update_frame = make_card_frame('crdUpdateBanner', accent_colors(self)['info'])
        upd_layout = QtWidgets.QHBoxLayout(self.update_frame)
        upd_layout.setContentsMargins(12, 8, 12, 8)
        upd_layout.setSpacing(8)
        self.update_lbl = QtWidgets.QLabel()
        self.update_lbl.setWordWrap(True)
        self.update_btn = QtWidgets.QPushButton('Install / View Update')
        self.update_btn.setIcon(theme_icon('system-software-update'))
        self.update_btn.clicked.connect(self.controller._on_open_update_cached)
        upd_layout.addWidget(self.update_lbl, 1)
        upd_layout.addWidget(self.update_btn, 0)
        self.update_frame.hide()
        root.addWidget(self.update_frame)

        # Primary service controls
        btn_row = QtWidgets.QHBoxLayout()
        btn_row.setSpacing(8)
        self.toggle_btn = QtWidgets.QPushButton('Start Remote Access')
        self.toggle_btn.setIcon(theme_icon('media-playback-start'))
        self.toggle_btn.clicked.connect(self.controller._on_toggle_host)
        self.restart_btn = QtWidgets.QPushButton('Restart')
        self.restart_btn.setIcon(theme_icon('view-refresh'))
        self.restart_btn.clicked.connect(self.controller._on_restart_host)
        self.wd_now_btn = QtWidgets.QPushButton('Health Check Now')
        self.wd_now_btn.setIcon(theme_icon('security-high'))
        self.wd_now_btn.clicked.connect(self.controller._on_run_watchdog_now)
        btn_row.addWidget(self.toggle_btn, 1)
        btn_row.addWidget(self.restart_btn, 0)
        btn_row.addWidget(self.wd_now_btn, 0)
        root.addLayout(btn_row)

        # Settings group
        prefs_group = QtWidgets.QGroupBox('Preferences && Automation')
        prefs_layout = QtWidgets.QVBoxLayout(prefs_group)
        prefs_layout.setSpacing(7)
        self.sw_host_auto = self._add_check(prefs_layout, 'Start Remote Access on Login', self._on_sw_host)
        self.sw_watchdog = self._add_check(prefs_layout, 'Self-Healing Watchdog (60s)', self._on_sw_watchdog)
        self.sw_tray_auto = self._add_check(prefs_layout, 'Start Tray Icon on Login', self._on_sw_tray)
        self.sw_audio = self._add_check(prefs_layout, 'Auto-Route Audio to Remote Session', self._on_sw_audio)
        self.sw_notify = self._add_check(prefs_layout, 'Notify on Client Connect / Disconnect', self._on_sw_notify)
        self.sw_updates = self._add_check(prefs_layout, 'Check for Updates Automatically', self._on_sw_updates)
        root.addWidget(prefs_group)

        # Account & tools
        tools_group = QtWidgets.QGroupBox('Account && Tools')
        tools_layout = QtWidgets.QVBoxLayout(tools_group)
        tools_layout.setSpacing(8)

        acct_row1 = QtWidgets.QHBoxLayout()
        acct_row1.setSpacing(8)
        self.reg_btn = QtWidgets.QPushButton('Register / Switch Google Account...')
        self.reg_btn.setIcon(theme_icon('user-identity'))
        self.reg_btn.clicked.connect(self.controller._open_registration_wizard)
        self.rm_btn = QtWidgets.QPushButton('Remove Registration...')
        self.rm_btn.setIcon(theme_icon('edit-delete'))
        self.rm_btn.clicked.connect(self.controller._on_remove_registration)
        acct_row1.addWidget(self.reg_btn, 1)
        acct_row1.addWidget(self.rm_btn, 0)
        tools_layout.addLayout(acct_row1)
        self.display_btn = QtWidgets.QPushButton('Choose Shared Display...')
        self.display_btn.setIcon(theme_icon('video-display'))
        self.display_btn.clicked.connect(self.controller._on_choose_display)
        tools_layout.addWidget(self.display_btn)

        acct_row2 = QtWidgets.QHBoxLayout()
        acct_row2.setSpacing(8)
        self.portal_btn = QtWidgets.QPushButton('Reset Monitor Permission...')
        self.portal_btn.setIcon(theme_icon('video-display'))
        self.portal_btn.clicked.connect(self.controller._on_reset_portal)
        self.logs_btn = QtWidgets.QPushButton('View Logs...')
        self.logs_btn.setIcon(theme_icon('utilities-log-viewer'))
        self.logs_btn.clicked.connect(self.controller._on_view_logs)
        self.chk_upd_btn = QtWidgets.QPushButton('Check for Updates...')
        self.chk_upd_btn.setIcon(theme_icon('system-software-update'))
        self.chk_upd_btn.clicked.connect(self.controller._on_open_update_force)
        acct_row2.addWidget(self.portal_btn, 1)
        acct_row2.addWidget(self.logs_btn, 0)
        acct_row2.addWidget(self.chk_upd_btn, 0)
        tools_layout.addLayout(acct_row2)
        root.addWidget(tools_group)

        root.addStretch(1)

        # Footer
        foot_row = QtWidgets.QHBoxLayout()
        foot_row.setSpacing(8)
        web_btn = QtWidgets.QPushButton('Open Chrome Remote Desktop Web')
        web_btn.setIcon(theme_icon('internet-web-browser'))
        web_btn.clicked.connect(lambda *_: open_url(hm.ACCESS_URL))
        self.stop_all_btn = QtWidgets.QPushButton('Stop All && Quit')
        self.stop_all_btn.setIcon(theme_icon('process-stop'))
        self.stop_all_btn.clicked.connect(self.controller._on_stop_all_and_quit)
        about_btn = QtWidgets.QPushButton('About')
        about_btn.setIcon(theme_icon('help-about'))
        about_btn.clicked.connect(self.controller._on_about)
        foot_row.addWidget(web_btn, 1)
        foot_row.addWidget(self.stop_all_btn, 0)
        foot_row.addWidget(about_btn, 0)
        root.addLayout(foot_row)

    def _add_check(self, layout, label_text, callback):
        chk = QtWidgets.QCheckBox(label_text)
        chk.toggled.connect(callback)
        layout.addWidget(chk)
        return chk

    def closeEvent(self, event):
        if self._quit_on_close:
            event.accept()
            QtWidgets.QApplication.quit()
            return
        event.ignore()
        self.hide()

    def _on_sw_host(self, checked):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_host_autostart(checked), 'Could not change autostart')

    def _on_sw_watchdog(self, checked):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_watchdog_enabled(checked), 'Could not change watchdog state')

    def _on_sw_tray(self, checked):
        if not self._syncing:
            self.controller._run_bg(lambda: hm.set_tray_autostart(checked), 'Could not change tray autostart')

    def _on_sw_audio(self, checked):
        if not self._syncing:
            self.controller._save_pref('auto_route_audio', checked)
            if (self.controller._snapshot or {}).get('connected_clients'):
                fn = hm.route_audio_to_remote if checked else hm.restore_audio_from_remote
                self.controller._run_bg(fn, 'Could not change remote audio routing')

    def _on_sw_notify(self, checked):
        if not self._syncing:
            self.controller._save_pref('notify_connections', checked)

    def _on_sw_updates(self, checked):
        if not self._syncing:
            self.controller._save_pref('check_updates', checked)

    def apply_snapshot(self, snap, update_info=None, gnome_indicator_ok=None):
        self._syncing = True
        try:
            level = snap['level']
            color = status_color(level, self)
            cols = accent_colors(self)
            icon = icon_for_level(level)
            self.setWindowIcon(icon)
            self.status_icon_lbl.setPixmap(icon.pixmap(QSize(36, 36)))
            self.headline_lbl.setText(
                f'<span style="font-size:12pt; color:{color};"><b>● {esc(snap["headline"])}</b></span>'
            )

            clients = snap.get('connected_clients', [])
            if clients:
                c = clients[0]
                parts = [c['email']]
                if c.get('connection'):
                    parts.append(c['connection'])
                parts.append(format_duration(c.get('connected_at')))
                extra = f' (+{len(clients) - 1} more)' if len(clients) > 1 else ''
                self.client_lbl.setText(
                    f'<b>Active Session:</b> {esc(" · ".join(parts) + extra)}'
                )
            elif snap['host_active'] == 'active':
                self.client_lbl.setText('<b>Active Session:</b> No active remote session')
            else:
                self.client_lbl.setText('<b>Active Session:</b> Host not running')

            wd_state = snap['watchdog_state']
            wd_reason = wd_state.get('last_reason', 'disabled' if not snap['watchdog_enabled'] else 'active')
            desktop_lbl = snap.get('desktop', {}).get('label', 'Wayland')
            distro_lbl = snap.get('distro', {}).get('pretty_name', 'Linux')
            self.meta_lbl.setText(
                f'<span style="color:{cols["muted"]};"><small>{esc(desktop_lbl)} · {esc(distro_lbl)} · '
                f'Watchdog: {esc(wd_reason)} ({esc(format_age(wd_state.get("last_check_ts")))})</small></span>'
            )

            show_tray_banner = self._quit_on_close and not snap.get('tray_active', False)
            self.tray_stopped_frame.setVisible(show_tray_banner)

            if snap.get('desktop', {}).get('id') == 'gnome' and gnome_indicator_ok is False:
                self.gnome_tip_lbl.setText(
                    f'<small><span style="color:{cols["info"]};"><b>GNOME Tip:</b></span> '
                    'Enable the <i>AppIndicator and KStatusNotifierItem Support</i> GNOME Shell extension '
                    'if you also want a top-bar tray icon. You can control everything from this window anytime.</small>'
                )
                self.gnome_tip_lbl.show()
            else:
                self.gnome_tip_lbl.hide()

            upd = update_info or snap.get('update_info')
            if upd and upd.get('update_available'):
                self.update_lbl.setText(
                    f'<span style="color:{cols["info"]};"><b>Update available: v{esc(upd["latest_version"])}</b></span>'
                )
                self.update_frame.show()
            else:
                self.update_frame.hide()

            has_host = bool(snap['pkg_installed'] and snap['host'])
            running = snap['host_active'] in ('active', 'activating', 'reloading')
            self.toggle_btn.setText('Stop Remote Access' if running else 'Start Remote Access')
            self.toggle_btn.setIcon(theme_icon('media-playback-stop' if running else 'media-playback-start'))
            self.toggle_btn.setEnabled(has_host)
            self.restart_btn.setEnabled(has_host)
            self.wd_now_btn.setEnabled(has_host)
            self.rm_btn.setEnabled(bool(snap['host']))
            self.display_btn.setEnabled(has_host)
            self.portal_btn.setEnabled(has_host)

            self.sw_host_auto.setChecked(snap['host_enabled'])
            self.sw_host_auto.setEnabled(has_host)
            self.sw_watchdog.setChecked(snap['watchdog_enabled'] or snap['watchdog_active'])
            self.sw_tray_auto.setChecked(snap['tray_enabled'])
            self.sw_audio.setChecked(snap.get('auto_route_audio', True))
            self.sw_notify.setChecked(snap.get('notify_connections', True))
            self.sw_updates.setChecked(snap.get('check_updates', True))
        finally:
            self._syncing = False


class TrayApp(QtCore.QObject):
    """Qt 6 controller + optional QSystemTrayIcon fallback for ChromeRemoteWayland."""

    def __init__(self, open_setup_on_start=False, open_window_on_start=False, enable_indicator=True):
        super().__init__()
        self._bridge = _UiBridge(self)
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

        self.tray_icon = None
        self.menu = None
        if enable_indicator and QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            self.tray_icon = QtWidgets.QSystemTrayIcon(icon_for_level('unregistered'), self)
            self.tray_icon.setToolTip('ChromeRemoteWayland')
            self._build_menu()
            self.tray_icon.setContextMenu(self.menu)
            self.tray_icon.activated.connect(self._on_tray_activated)
            self.tray_icon.show()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(5000)
        self._refresh_timer.timeout.connect(self.refresh_async)
        self._refresh_timer.start()

        if enable_indicator:
            QTimer.singleShot(15000, self._on_periodic_update_check)
            self._update_timer = QTimer(self)
            self._update_timer.setInterval(hm.UPDATE_CACHE_TTL_S * 1000)
            self._update_timer.timeout.connect(self._on_periodic_update_check)
            self._update_timer.start()

        QTimer.singleShot(0, self.refresh_async)

        if open_window_on_start or (enable_indicator and self.tray_icon is None):
            QTimer.singleShot(0, self._open_control_window)
        if open_setup_on_start:
            QTimer.singleShot(0, self._open_registration_wizard)

    def _on_tray_activated(self, reason):
        if reason in (
            QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
            QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._open_control_window()

    def _build_menu(self):
        self.menu = QtWidgets.QMenu()

        # Optional Update banner item (hidden unless update available)
        self.update_banner_action = self.menu.addAction('⬆ Update Available...')
        self.update_banner_action.triggered.connect(self._on_open_update_cached)
        self.update_banner_action.setVisible(False)

        # Live status header
        self.status_action = self.menu.addAction('Checking status...')
        self.status_action.setEnabled(False)
        self.client_action = self.menu.addAction('Client: Checking...')
        self.client_action.setEnabled(False)
        self.detail_action = self.menu.addAction('Watchdog: checking...')
        self.detail_action.setEnabled(False)
        self.menu.addSeparator()

        # Control Center window shortcut
        open_win = self.menu.addAction('Open Control Center...')
        open_win.triggered.connect(self._open_control_window)

        # Host runtime controls
        self.toggle_host_action = self.menu.addAction('Start Remote Access')
        self.toggle_host_action.triggered.connect(self._on_toggle_host)
        self.restart_host_action = self.menu.addAction('Restart Remote Access')
        self.restart_host_action.triggered.connect(self._on_restart_host)
        self.check_now_action = self.menu.addAction('Run Watchdog Health Check Now')
        self.check_now_action.triggered.connect(self._on_run_watchdog_now)
        self.menu.addSeparator()

        # Autostart, Watchdog, Audio, Notifications & Update checkboxes
        self.autostart_host_action = self._add_check_action(
            self.menu, 'Start Remote Access on Login', self._on_toggle_host_autostart
        )
        self.watchdog_action = self._add_check_action(
            self.menu, 'Self-Healing Watchdog (60s)', self._on_toggle_watchdog
        )
        self.autostart_tray_action = self._add_check_action(
            self.menu, 'Start Tray Icon on Login', self._on_toggle_tray_autostart
        )
        self.auto_audio_action = self._add_check_action(
            self.menu, 'Auto-Route Audio to Remote Session', self._on_toggle_auto_audio
        )
        self.notify_action = self._add_check_action(
            self.menu, 'Notify on Client Connect / Disconnect', self._on_toggle_notifications
        )
        self.auto_update_action = self._add_check_action(
            self.menu, 'Check for Updates Automatically', self._on_toggle_auto_update
        )
        self.menu.addSeparator()

        # Google Account & Machine submenu
        account_sub = self.menu.addMenu('Google Account && Machine')
        self.register_action = account_sub.addAction('Register / Switch Google Account...')
        self.register_action.triggered.connect(self._open_registration_wizard)
        self.remove_reg_action = account_sub.addAction('Remove Machine Registration...')
        self.remove_reg_action.triggered.connect(self._on_remove_registration)
        self.reset_portal_action = account_sub.addAction('Reset Monitor Permission (Pick Display)...')
        self.reset_portal_action.triggered.connect(self._on_reset_portal)
        account_sub.addSeparator()
        open_access = account_sub.addAction('Open Chrome Remote Desktop Web')
        open_access.triggered.connect(lambda *_: open_url(hm.ACCESS_URL))
        open_headless = account_sub.addAction('Open Google Headless Setup Page')
        open_headless.triggered.connect(lambda *_: open_url(hm.HEADLESS_URL))

        check_upd = self.menu.addAction('Check for Updates...')
        check_upd.triggered.connect(self._on_open_update_force)
        logs_act = self.menu.addAction('View Logs...')
        logs_act.triggered.connect(self._on_view_logs)
        about_act = self.menu.addAction('About ChromeRemoteWayland...')
        about_act.triggered.connect(self._on_about)
        self.menu.addSeparator()

        quit_act = self.menu.addAction('Quit Tray Icon (Keep Running in Background)')
        quit_act.triggered.connect(QtWidgets.QApplication.quit)
        stop_all_act = self.menu.addAction('Stop All Services && Quit')
        stop_all_act.triggered.connect(self._on_stop_all_and_quit)

    def _add_check_action(self, menu, label, slot):
        act = QtGui.QAction(label, menu)
        act.setCheckable(True)
        act.toggled.connect(slot)
        menu.addAction(act)
        return act

    def _on_periodic_update_check(self, *_):
        self._check_updates_bg(force=False)

    def _on_open_update_cached(self, *_):
        self._open_update_dialog(force_check=False)

    def _on_open_update_force(self, *_):
        self._open_update_dialog(force_check=True)

    def _on_upd_dialog_destroyed(self, *_):
        self._upd_dialog = None

    def _on_reg_dialog_destroyed(self, *_):
        self._reg_dialog = None

    def _on_log_dialog_destroyed(self, *_):
        self._log_dialog = None

    def _check_updates_bg(self, force=False):
        prefs = hm.read_tray_prefs()
        if not force and not prefs.get('check_updates', True):
            return

        def worker():
            info = hm.check_for_updates(force=force)
            self._bridge.call(lambda: self._on_update_checked(info))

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
                self._bridge.call(lambda: self._apply_snapshot(snap))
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

        if self.tray_icon is not None and snap.get('auto_route_audio', True):
            if not self._known_clients and current_map:
                self._run_bg(hm.route_audio_to_remote, 'Could not route remote audio')
            elif self._known_clients and not current_map:
                self._run_bg(hm.restore_audio_from_remote, 'Could not restore audio output')

        self._known_clients = current_map
        self._known_denied_ts = denied_ts

    def _apply_snapshot(self, snap):
        self._snapshot = snap
        if self.tray_icon is not None:
            self._maybe_notify_client_changes(snap)
        upd = self._update_info or snap.get('update_info')

        if self._ctrl_window is not None:
            self._ctrl_window.apply_snapshot(snap, update_info=upd, gnome_indicator_ok=self._gnome_indicator_ok)

        if self.tray_icon is None:
            return

        self._updating_menu = True
        try:
            self.tray_icon.setIcon(icon_for_level(snap['level']))

            clients = snap.get('connected_clients', [])
            if clients:
                c0 = clients[0]
                route_part = f" · {c0['connection']}" if c0.get('connection') else ''
                extra_tip = f' (+{len(clients) - 1})' if len(clients) > 1 else ''
                self.tray_icon.setToolTip(
                    f"ChromeRemoteWayland — In Use: {c0['email']}{route_part}{extra_tip}"
                )
            else:
                self.tray_icon.setToolTip(f"ChromeRemoteWayland — {snap['headline']}")

            if upd and upd.get('update_available'):
                self.update_banner_action.setText(f"⬆ Update Available: v{upd['latest_version']}...")
                self.update_banner_action.setVisible(True)
            else:
                self.update_banner_action.setVisible(False)

            bullet = {
                'connected': '◉',
                'online': '●',
                'warn': '◐',
                'offline': '○',
                'unregistered': '◌',
            }.get(snap['level'], '○')
            self.status_action.setText(f"{bullet} {snap['headline']}")

            if clients:
                c = clients[0]
                parts = [c['email']]
                if c.get('connection'):
                    parts.append(c['connection'])
                parts.append(format_duration(c.get('connected_at')))
                extra = f' (+{len(clients) - 1} more)' if len(clients) > 1 else ''
                self.client_action.setText(f"Client: {' · '.join(parts)}{extra}")
            elif snap['host_active'] == 'active':
                self.client_action.setText('Client: No active remote session')
            else:
                self.client_action.setText('Client: Host not running')

            wd_state = snap['watchdog_state']
            if not snap['watchdog_enabled'] and not snap['watchdog_active']:
                wd_text = 'Watchdog: Disabled'
            else:
                reason = wd_state.get('last_reason', 'active')
                age = format_age(wd_state.get('last_check_ts'))
                recoveries = int(wd_state.get('total_recoveries', 0))
                rec_part = f' · {recoveries} auto-recoveries' if recoveries else ''
                wd_text = f'Watchdog: {reason} ({age}){rec_part}'
            self.detail_action.setText(wd_text)

            has_host = bool(snap['pkg_installed'] and snap['host'])
            running = snap['host_active'] in ('active', 'activating', 'reloading')

            self.toggle_host_action.setText('Stop Remote Access' if running else 'Start Remote Access')
            self.toggle_host_action.setEnabled(has_host)
            self.restart_host_action.setEnabled(has_host)
            self.check_now_action.setEnabled(has_host)
            self.remove_reg_action.setEnabled(bool(snap['host']))
            self.reset_portal_action.setEnabled(has_host)

            self.autostart_host_action.setChecked(snap['host_enabled'])
            self.autostart_host_action.setEnabled(has_host)
            self.watchdog_action.setChecked(snap['watchdog_enabled'] or snap['watchdog_active'])
            self.autostart_tray_action.setChecked(snap['tray_enabled'])
            self.auto_audio_action.setChecked(snap.get('auto_route_audio', True))
            self.notify_action.setChecked(snap.get('notify_connections', True))
            self.auto_update_action.setChecked(snap.get('check_updates', True))
        finally:
            self._updating_menu = False

    def _parent_window(self):
        if self._ctrl_window is not None and self._ctrl_window.isVisible():
            return self._ctrl_window
        return None

    def _open_control_window(self, *_):
        if self._ctrl_window is None:
            self._ctrl_window = ControlWindow(self, quit_on_close=(self.tray_icon is None))
            if self._snapshot:
                self._ctrl_window.apply_snapshot(
                    self._snapshot,
                    update_info=self._update_info,
                    gnome_indicator_ok=self._gnome_indicator_ok,
                )
        self._ctrl_window.show()
        self._ctrl_window.raise_()
        self._ctrl_window.activateWindow()

    def _open_update_dialog(self, force_check=False):
        if self._upd_dialog is not None:
            self._upd_dialog.raise_()
            self._upd_dialog.activateWindow()
            return
        initial = None if force_check else self._update_info
        dlg = UpdateDialog(
            snapshot=self._snapshot,
            initial_info=initial,
            on_updated=self.refresh_async,
            parent=self._parent_window(),
        )
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._upd_dialog = dlg
        dlg.destroyed.connect(self._on_upd_dialog_destroyed)
        dlg.show()

    def _confirm_if_client_connected(self, action_label):
        clients = (self._snapshot or {}).get('connected_clients', [])
        if not clients:
            return True
        emails = ', '.join(sorted({c['email'] for c in clients}))
        res = QtWidgets.QMessageBox.warning(
            self._parent_window(),
            'ChromeRemoteWayland',
            f'<b>{esc(action_label)} while a remote client is connected?</b><br><br>'
            f'Active remote session: {esc(emails)}.<br><br>'
            'Continuing will immediately disconnect the active remote session.',
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return res == QtWidgets.QMessageBox.StandardButton.Yes

    def _run_bg(self, fn, error_title):
        def worker():
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self._bridge.call(lambda: show_message(self._parent_window(), error_title, err_msg, 'error'))
            finally:
                self._bridge.call(self.refresh_async)

        threading.Thread(target=worker, daemon=True).start()

    def _save_pref(self, key, value):
        def save():
            prefs = hm.read_tray_prefs()
            prefs[key] = value
            hm.write_tray_prefs(prefs)

        self._run_bg(save, 'Could not save preference')

    def _on_start_tray(self, *_):
        self._run_bg(hm.start_tray, 'Could not start system tray icon')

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
                self._bridge.call(QtWidgets.QApplication.quit)
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self._bridge.call(
                    lambda: show_message(self._parent_window(), 'Could not stop all services', err_msg, 'error')
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_run_watchdog_now(self, *_):
        self._run_bg(hm.run_watchdog_now, 'Watchdog check failed')

    def _on_toggle_host_autostart(self, checked):
        if not self._updating_menu:
            self._run_bg(lambda: hm.set_host_autostart(checked), 'Could not change autostart')

    def _on_toggle_watchdog(self, checked):
        if not self._updating_menu:
            self._run_bg(lambda: hm.set_watchdog_enabled(checked), 'Could not change watchdog state')

    def _on_toggle_tray_autostart(self, checked):
        if not self._updating_menu:
            self._run_bg(lambda: hm.set_tray_autostart(checked), 'Could not change tray autostart')

    def _on_toggle_auto_audio(self, checked):
        if not self._updating_menu:
            self._save_pref('auto_route_audio', checked)
            if (self._snapshot or {}).get('connected_clients'):
                fn = hm.route_audio_to_remote if checked else hm.restore_audio_from_remote
                self._run_bg(fn, 'Could not change remote audio routing')

    def _on_toggle_notifications(self, checked):
        if not self._updating_menu:
            self._save_pref('notify_connections', checked)

    def _on_toggle_auto_update(self, checked):
        if not self._updating_menu:
            self._save_pref('check_updates', checked)

    def _open_registration_wizard(self, *_):
        if self._reg_dialog is not None:
            self._reg_dialog.raise_()
            self._reg_dialog.activateWindow()
            return
        dlg = RegistrationDialog(on_success=self.refresh_async, parent=self._parent_window())
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._reg_dialog = dlg
        dlg.destroyed.connect(self._on_reg_dialog_destroyed)
        dlg.show()

    def _on_remove_registration(self, *_):
        host = hm.active_host_info()
        if not host:
            return
        portal = hm.detect_desktop()['portal_name']
        clients = (self._snapshot or {}).get('connected_clients', [])
        dlg = RemoveRegistrationDialog(host, clients=clients, portal_name=portal, parent=self._parent_window())
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        wipe_token = dlg.clear_portal_token

        def worker():
            try:
                hm.remove_registration(clear_portal_token=wipe_token)
                self._bridge.call(
                    lambda: show_message(
                        self._parent_window(),
                        'Machine registration removed',
                        'Local host credentials were removed and remote access was stopped.\n\n'
                        'You can now use "Register / Switch Google Account..." to link a new account, '
                        'or remove the old entry from your previous Google account on the web.',
                        'info',
                        hm.ACCESS_URL,
                        'Open Chrome Remote Desktop Web',
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                self._bridge.call(
                    lambda: show_message(self._parent_window(), 'Could not remove registration', err_msg, 'error')
                )
            finally:
                self._bridge.call(self.refresh_async)

        threading.Thread(target=worker, daemon=True).start()

    def _on_choose_display(self, *_):
        current = hm.monitor_number()
        all_label = 'All screens (pick one in the Chrome Remote Desktop side panel)'
        items = [all_label]
        numbers = [None]
        known = hm.known_displays()
        for display in known:
            items.append('Only ' + hm.describe_display(display))
            numbers.append(display['number'])
        if current and current not in numbers:
            items.append(f'Only screen {current} (not seen on the last start)')
            numbers.append(current)
        hint = '' if known else '\nStart the host once to see the screen names.'
        choice, accepted = QtWidgets.QInputDialog.getItem(
            self._parent_window(), 'Choose Shared Display',
            'Applying a change restarts the running host. Reconnect afterwards.' + hint,
            items, numbers.index(current) if current in numbers else 0, False,
        )
        if not accepted:
            return
        display = numbers[items.index(choice)]
        if display != current and self._confirm_if_client_connected('Change shared display'):
            self._run_bg(lambda: hm.set_monitor_number(display), 'Could not change shared display')

    def _on_reset_portal(self, *_):
        portal = hm.detect_desktop()['portal_name']
        clients = (self._snapshot or {}).get('connected_clients', [])
        secondary = (
            f'This clears the saved portal token and restarts the host so {portal} will ask you to choose '
            'which physical monitor to share.'
        )
        if clients:
            emails = ', '.join(sorted({c['email'] for c in clients}))
            secondary += f'\n\nWARNING: Active remote session ({emails}) will be disconnected immediately.'

        box = QtWidgets.QMessageBox(self._parent_window())
        box.setWindowTitle('ChromeRemoteWayland')
        box.setIcon(
            QtWidgets.QMessageBox.Icon.Warning if clients else QtWidgets.QMessageBox.Icon.Question
        )
        box.setText(f'<b>Reset {esc(portal)} screen-sharing permission?</b>')
        box.setInformativeText(secondary)
        box.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        if box.exec() == QtWidgets.QMessageBox.StandardButton.Yes:
            self._run_bg(hm.reset_portal_permission, 'Could not reset monitor permission')

    def _on_view_logs(self, *_):
        if self._log_dialog is not None:
            self._log_dialog.raise_()
            self._log_dialog.activateWindow()
            return
        dlg = LogViewerDialog(parent=self._parent_window())
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._log_dialog = dlg
        dlg.destroyed.connect(self._on_log_dialog_destroyed)
        dlg.show()

    def _on_about(self, *_):
        AboutDialog(parent=self._parent_window()).exec()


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


def run_oneshot_dialog(mode):
    """Run a single Qt 6 dialog/window on demand (invoked by ultra-light C crd-tray) and exit."""
    app = ensure_qapplication()
    app.setQuitOnLastWindowClosed(True)
    install_unix_signals(app)

    if mode == 'window':
        controller = TrayApp(open_window_on_start=True, enable_indicator=False)
        app._crd_controller = controller
        return app.exec()
    if mode == 'setup':
        RegistrationDialog(on_success=None).exec()
        return 0
    if mode == 'check-updates':
        snap = hm.get_status_snapshot()
        UpdateDialog(snapshot=snap, initial_info=None).exec()
        return 0
    if mode == 'logs':
        LogViewerDialog().exec()
        return 0
    if mode == 'about':
        AboutDialog().exec()
        return 0
    if mode in ('remove-reg', 'reset-portal', 'confirm-stop', 'confirm-restart', 'confirm-stop-all'):
        snap = hm.get_status_snapshot()
        if mode == 'remove-reg':
            host = hm.active_host_info()
            if not host:
                return 0
            portal = hm.detect_desktop()['portal_name']
            dlg = RemoveRegistrationDialog(
                host, clients=snap.get('connected_clients', []), portal_name=portal
            )
            if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                try:
                    hm.remove_registration(clear_portal_token=dlg.clear_portal_token)
                    show_message(
                        None,
                        'Machine registration removed',
                        'Local host credentials were removed and remote access was stopped.',
                        'info',
                        hm.ACCESS_URL,
                        'Open Chrome Remote Desktop Web',
                    )
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not remove registration', str(exc), 'error')
            return 0
        if mode == 'reset-portal':
            portal = hm.detect_desktop()['portal_name']
            clients = snap.get('connected_clients', [])
            secondary = (
                f'This clears the saved portal token and restarts the host so {portal} will ask you to choose '
                'which physical monitor to share.'
            )
            if clients:
                emails = ', '.join(sorted({c['email'] for c in clients}))
                secondary += f'\n\nWARNING: Active remote session ({emails}) will be disconnected immediately.'
            box = QtWidgets.QMessageBox()
            box.setWindowTitle('ChromeRemoteWayland')
            box.setIcon(
                QtWidgets.QMessageBox.Icon.Warning if clients else QtWidgets.QMessageBox.Icon.Question
            )
            box.setText(f'<b>Reset {esc(portal)} screen-sharing permission?</b>')
            box.setInformativeText(secondary)
            box.setStandardButtons(
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No
            )
            box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
            if box.exec() == QtWidgets.QMessageBox.StandardButton.Yes:
                try:
                    hm.reset_portal_permission()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not reset monitor permission', str(exc), 'error')
            return 0

        controller = TrayApp(open_window_on_start=False, enable_indicator=False)
        controller._refresh_timer.stop()
        controller._snapshot = snap
        if mode == 'confirm-stop':
            if controller._confirm_if_client_connected('Stop Remote Access'):
                try:
                    hm.stop_host()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not stop remote access', str(exc), 'error')
            return 0
        if mode == 'confirm-restart':
            if controller._confirm_if_client_connected('Restart Remote Access'):
                try:
                    hm.restart_host()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not restart remote access', str(exc), 'error')
            return 0
        if mode == 'confirm-stop-all':
            if controller._confirm_if_client_connected('Stop All Services & Quit'):
                try:
                    hm.stop_all_services()
                except Exception as exc:  # noqa: BLE001
                    show_message(None, 'Could not stop all services', str(exc), 'error')
            return 0
    return 0


def main():
    parser = argparse.ArgumentParser(description='ChromeRemoteWayland Qt 6 UI & fallback system tray.')
    parser.add_argument('--tray', action='store_true', help='Run Python QSystemTrayIcon fallback daemon.')
    parser.add_argument('--setup', action='store_true', help='Open the Google account registration wizard.')
    parser.add_argument('--window', action='store_true', help='Open the Qt 6 Control Center window.')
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

    app = ensure_qapplication()
    app.setQuitOnLastWindowClosed(False)
    controller = TrayApp(open_setup_on_start=args.setup, open_window_on_start=args.window)
    install_unix_signals(
        app,
        on_sigusr1=controller._open_registration_wizard,
        on_sigusr2=controller._open_control_window,
    )
    app._crd_controller = controller
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
