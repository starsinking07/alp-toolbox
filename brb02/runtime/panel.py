"""On-demand GUI process (Alp Control Panel) synchronized with Alp Cooler Engine."""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from brb02.diagnostics import IS_PREVIEW_BUILD
from brb02.gui.main_window import MainWindow, _make_app_icon
from brb02.gui.theme import build_palette, build_qss
from brb02.logbuf import LOGBUF
from . import main_executable
from .engine import ENGINE_ENDPOINT, MAX_SNAPSHOT, PANEL_TITLE, _json_safe
from .panel_proxy import (
    PanelTemperatures,
    PanelWorkerProxy,
    RemoteEngineConfig,
    _AcceptedScreen,
    _PendingLightWrite,
)

__all__ = [
    'PanelTemperatures',
    'RemoteEngineConfig',
    'PanelWorkerProxy',
    'PanelWindow',
    '_PendingLightWrite',
    '_AcceptedScreen',
    '_sync_log_buffer',
    'run_panel',
    'main',
]


class PanelWindow(MainWindow):
    """MainWindow hosted inside the on-demand Alp Control Panel process."""

    def __init__(self, cfg, worker, on_flush=None, *, simulated: bool = False):
        self._on_flush = on_flush
        self._force_exit = False
        self._waiting_for_capture = False
        super().__init__(cfg, worker, simulated=simulated, own_tray=False)
        self.setWindowTitle(PANEL_TITLE)
        self.tray.showMessage = self._forward_tray_message
        if hasattr(self, '_tray_timer'):
            self._tray_timer.stop()

    def _forward_tray_message(self, title, msg, icon=QSystemTrayIcon.Information, _ms=3000):
        if hasattr(self.worker, 'show_tray_notice'):
            warning = (icon == QSystemTrayIcon.Warning)
            self.worker.show_tray_notice(str(title), str(msg), warning=warning)

    def apply_hotkey_setting(self, on: bool):
        # The engine registers global hotkeys for the whole session.
        pass

    def relaunch_as_admin(self):
        if not getattr(sys, 'frozen', False):
            self._forward_tray_message(
                '源码模式请手动提权',
                '请在「以管理员身份运行」的终端里执行: py -3.14 main.py',
            )
            return
        if hasattr(self.worker, 'request_admin_restart'):
            self.worker.request_admin_restart()

    def real_quit(self):
        if hasattr(self.worker, 'request_engine_exit'):
            self.worker.request_engine_exit()
        self.exit_panel()

    def hide_to_tray(self):
        self.close()

    def exit_panel(self):
        self._force_exit = True
        self.close()

    def open_protocol_capture(self):
        self._show()
        if not self.simulated:
            self.switch_page('control')
            self.pages['control'].brb03_panel.open_capture()

    def open_protocol_collection(self):
        self._show()
        if not self.simulated:
            self.switch_page('control')
            self.pages['control'].brb03_panel.open_collection()

    @staticmethod
    def _appearance_snapshot(cfg) -> tuple:
        return (
            bool(cfg.dark),
            str(cfg.appearance_theme_id),
            copy.deepcopy(cfg.appearance_theme_overrides),
            str(cfg.appearance_accent),
            str(cfg.appearance_card_style),
            str(cfg.appearance_background),
            int(cfg.appearance_background_blur),
            int(cfg.appearance_soft_opacity),
            int(cfg.appearance_liquid_opacity),
        )

    def sync_remote_config(self, patch_data: dict):
        if not isinstance(self.cfg, RemoteEngineConfig):
            return
        prev_appearance = self._appearance_snapshot(self.cfg)
        prev_modes = (self.cfg.curve_enabled, self.cfg.button_follow_enabled, self.cfg.tec_auto_enabled, self.cfg.brb02_onboard_curve_enabled)
        prev_overlay = self.cfg.overlay_enabled
        prev_fast = self.cfg.motion_fast_mode
        prev_preview = self.cfg.page_motion_preview
        prev_wall = (bool(self.cfg.temp_wall_enabled), float(self.cfg.temp_wall_temp))
        prev_param_push = bool(getattr(self.cfg, 'screen_param_push', False))
        def onboard_key():
            return (self.cfg.brb02_smart_engine, self.cfg.brb02_onboard_curve_active,
                    copy.deepcopy(self.cfg.brb02_onboard_curve_profiles), self.cfg.brb02_onboard_curve,
                    self.cfg.brb02_onboard_curve_level, self.cfg.brb02_onboard_curve_source)
        def curve_key():
            return (self.cfg.curve_active, list(self.cfg.curve), dict(self.cfg.curve_profiles),
                    self.cfg.curve_source, self.cfg.gpu_read_mode)
        prev_onboard, prev_curve_key, prev_gpu_mode = onboard_key(), curve_key(), self.cfg.gpu_read_mode
        if self.cfg.apply_remote(patch_data):
            remote_theme_state = (
                str(self.cfg.appearance_theme_id),
                copy.deepcopy(self.cfg.appearance_theme_overrides),
            )
            object.__setattr__(self.cfg, '_suppress_sync', True)
            try:
                if self._appearance_snapshot(self.cfg) != prev_appearance:
                    self.apply_theme(self.cfg.dark)
                modes = (self.cfg.curve_enabled, self.cfg.button_follow_enabled, self.cfg.tec_auto_enabled, self.cfg.brb02_onboard_curve_enabled)
                onboard_now, onboard = onboard_key(), getattr(self.pages.get('curve'), 'onboard', None)
                if onboard is not None:
                    if onboard_now[1:3] != prev_onboard[1:3] and '未应用' not in getattr(getattr(onboard, 'note', None), 'text', lambda: '')():
                        onboard.reload_profiles()
                    if (modes != prev_modes or onboard_now != prev_onboard) and callable(getattr(onboard, '_sync_toggle', None)):
                        onboard._sync_toggle()
                    if self.cfg.gpu_read_mode != prev_gpu_mode and getattr(onboard, 'temps', None) is not None and callable(getattr(onboard, 'on_temps', None)):
                        onboard.on_temps(*onboard.temps)
                if modes != prev_modes or onboard_now != prev_onboard:
                    self.sync_mode_exclusivity()
                if (bool(self.cfg.temp_wall_enabled), float(self.cfg.temp_wall_temp)) != prev_wall:
                    ctrl = self.pages.get('control')
                    if ctrl is not None:
                        if hasattr(ctrl, 'tgl_wall'):
                            ctrl.tgl_wall.setChecked(bool(self.cfg.temp_wall_enabled))
                        if hasattr(ctrl, 'spin_wall'):
                            ctrl.spin_wall.blockSignals(True)
                            ctrl.spin_wall.setValue(int(round(self.cfg.temp_wall_temp)))
                            ctrl.spin_wall.blockSignals(False)
                if bool(getattr(self.cfg, 'screen_param_push', False)) != prev_param_push:
                    self.sync_screen_param_push()
                if self.cfg.motion_fast_mode != prev_fast:
                    self._set_fast_mode(self.cfg.motion_fast_mode)
                if self.cfg.page_motion_preview != prev_preview:
                    self._set_page_preview(self.cfg.page_motion_preview)
                if curve_key() != prev_curve_key:
                    self.refresh_curve_cache()
                    curve_page = self.pages.get('curve')
                    if curve_page is not None:
                        try:
                            curve_page.curve.set_curve(self.cfg.curve)
                            curve_page._reload_profiles()
                            if hasattr(curve_page, 'source_bar'):
                                curve_page.source_bar.sync_from_config()
                        except Exception:
                            pass
                if self.cfg.gpu_read_mode != prev_gpu_mode:
                    about_page = self.pages.get('about')
                    cmb = getattr(about_page, 'cmb_gpu_guard', None)
                    if cmb is not None:
                        idx = cmb.findData(self.cfg.gpu_read_mode)
                        if idx >= 0:
                            cmb.blockSignals(True)
                            cmb.setCurrentIndex(idx)
                            cmb.blockSignals(False)
                if self.overlay is not None and self.cfg.overlay_enabled != prev_overlay and not self.simulated:
                    self.overlay.set_overlay_enabled(self.cfg.overlay_enabled, persist=False)
                    self._sync_overlay_ui(self.cfg.overlay_enabled)
                    if not self.cfg.overlay_enabled and not self.isVisible():
                        QTimer.singleShot(0, self.close)
            finally:
                object.__setattr__(self.cfg, '_suppress_sync', False)
            if (str(self.cfg.appearance_theme_id), self.cfg.appearance_theme_overrides) != remote_theme_state:
                self.cfg.save()

    def refresh_runtime_status(self, status: dict):
        about = self.pages.get('about')
        if about is not None and hasattr(about, 'update_runtime_status'):
            about.update_runtime_status(status)

    def closeEvent(self, event):
        ctrl_page = self.pages.get('control')
        capture = getattr(getattr(ctrl_page, 'brb03_panel', None), 'capture_dialog', None)
        if capture is not None and capture.shutdown_pending():
            if not self._waiting_for_capture:
                self._waiting_for_capture = True
                capture.begin_shutdown()
            event.ignore()
            QTimer.singleShot(150, self.close)
            return
        self._waiting_for_capture = False
        if not self._force_exit and not self.simulated and getattr(self.cfg, 'tray_close_notice', False):
            if hasattr(self.worker, 'notify_tray_close'):
                self.worker.notify_tray_close()
        if self.overlay is not None and self.cfg.overlay_enabled and not self._force_exit and not self.simulated:
            self.hide()
            self._set_ui_suspended(True)
            event.ignore()
            return
        from brb02.ai_assistant.host import shutdown_ai_assistant
        shutdown_ai_assistant(self)
        if hasattr(self.worker, 'flush_config'):
            self.worker.flush_config()
        if self._on_flush is not None:
            self._on_flush()
        if hasattr(self, 'ui_timer'):
            self.ui_timer.stop()
        if hasattr(self, '_tray_timer'):
            self._tray_timer.stop()
        if ctrl_page is not None and hasattr(ctrl_page, 'brb03_panel'):
            try:
                ctrl_page.brb03_panel.shutdown()
            except Exception:
                pass
        if not self.simulated and self.overlay is not None:
            try:
                self.overlay.shutdown(wait=False)
            except Exception:
                pass
        self._shutdown_ready = True
        self._really_quit = True
        event.accept()
        QTimer.singleShot(0, QApplication.instance().quit)


def _sync_log_buffer(text: str):
    lines = text.splitlines() if text else []
    with LOGBUF._lock:
        LOGBUF._buf.clear()
        for line in lines[-LOGBUF._buf.maxlen:]:
            LOGBUF._buf.append(line)
        LOGBUF._version += 1


def run_panel(endpoint: str) -> int:
    if not ENGINE_ENDPOINT.fullmatch(endpoint):
        raise ValueError('仅支持由 Alp Cooler Engine 创建的本地管道')
    app = QApplication(['Alp Toolbox'])
    app.setApplicationName('Alp Toolbox')
    app.setStyle('Fusion')
    app.setWindowIcon(_make_app_icon())
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[2]))
    fonts = base / 'brb02' / 'gui' / 'fonts'
    if fonts.is_dir():
        for font in sorted(fonts.glob('*.ttf')):
            QFontDatabase.addApplicationFont(str(font))

    sock = QLocalSocket(app)
    sock.setReadBufferSize(MAX_SNAPSHOT * 4)
    sock.connectToServer(endpoint)
    if not sock.waitForConnected(2500):
        return 2

    initial_rows = []
    initial_cfg = {}
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline and not initial_cfg:
        while sock.canReadLine():
            msg = json.loads(bytes(sock.readLine(MAX_SNAPSHOT)))
            if msg.get('type') == 'config':
                initial_cfg = msg.get('config') or {}
            else:
                initial_rows.append(msg)
        if not initial_cfg:
            sock.waitForReadyRead(80)

    cfg = RemoteEngineConfig()
    cfg.apply_remote(initial_cfg)
    app.setStyleSheet(build_qss(cfg.dark))
    app.setPalette(build_palette(cfg.dark))

    def send_cmd(payload: dict) -> bool:
        if sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return False
        raw = (json.dumps(_json_safe(payload), separators=(',', ':')) + '\n').encode('utf-8')
        return sock.write(raw) == len(raw)

    def flush_socket():
        if sock.state() == QLocalSocket.LocalSocketState.ConnectedState and sock.bytesToWrite() > 0:
            sock.waitForBytesWritten(300)

    is_sim = any(bool(r.get('simulated')) for r in initial_rows if isinstance(r, dict))
    worker = PanelWorkerProxy(cfg, send_fn=send_cmd)

    # Mirror panel-local LOGBUF writes to Engine so app.log stays unified.
    orig_log_write = LOGBUF.write
    def _bridged_log_write(text: str):
        orig_log_write(text)
        worker.forward_panel_log(str(text))
    LOGBUF.write = _bridged_log_write

    window = PanelWindow(cfg, worker, on_flush=flush_socket, simulated=is_sim)
    if IS_PREVIEW_BUILD and not is_sim:
        from brb02.gui.developer_preview import add_preview_entry
        add_preview_entry(window)

    def handle_message(msg: dict):
        kind = msg.get('type', 'snapshot')
        if kind == 'ack':
            worker.resolve_ack(msg)
        elif kind == 'config':
            window.sync_remote_config(msg.get('config') or {})
        elif kind == 'history_sync':
            worker.ingest_history(msg.get('history') or [])
        elif kind == 'engine_logs':
            _sync_log_buffer(str(msg.get('text', '') or ''))
        elif kind == 'show_panel':
            window._show()
        elif kind == 'switch_page':
            page_key = str(msg.get('page', '') or '')
            if page_key:
                window.switch_page(page_key)
        elif kind == 'open_capture':
            window.open_protocol_capture()
        elif kind == 'open_collection':
            window.open_protocol_collection()
        elif kind == 'panel_exit':
            window.exit_panel()
        elif kind == 'extensions_reloaded':
            window.reload_extensions(notify_engine=False)
        elif kind == 'fullscreen_probe':
            window.pages['control']._ov_fullscreen_probe(quiet=True)
            if not window.isVisible() and not (window.overlay is not None and cfg.overlay_enabled):
                window.close()
        elif kind == 'hotkey_gear':
            gear = int(msg['gear'])
            curve = window.pages['curve']
            curve.slider12.set_level(gear * 3 + 2)
            curve.gear_btns[gear].setChecked(True)
            window.pages['status'].refresh_mode_labels()
        elif kind in ('brb03_result', 'brb03_query', 'upload_count', 'upload_progress', 'upload_finished',
                      'screen_read_finished', 'device_gear', 'device_switches', 'connection_changed',
                      'capture_progress', 'capture_finished', 'pawnio_result'):
            worker.ingest_event(msg)
        elif kind == 'snapshot':
            worker.ingest(msg)
            window.refresh_runtime_status(worker.runtime_status)

    for row in initial_rows:
        handle_message(row)

    def receive():
        while sock.canReadLine():
            msg = json.loads(bytes(sock.readLine(MAX_SNAPSHOT)))
            handle_message(msg)

    sock.readyRead.connect(receive)
    sock.disconnected.connect(app.quit)
    sock.errorOccurred.connect(lambda _err: app.exit(2))
    app.setQuitOnLastWindowClosed(False)
    send_cmd({'cmd': 'panel_ready', 'pid': os.getpid()})
    try:
        return app.exec()
    finally:
        LOGBUF.write = orig_log_write


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Alp Control Panel process')
    parser.add_argument('--panel', dest='panel', help='Alp Cooler Engine local pipe endpoint')
    parser.add_argument('--viewer', dest='panel', help=argparse.SUPPRESS)
    args, rest = parser.parse_known_args(argv)
    if args.panel:
        return run_panel(args.panel)
    if getattr(sys, 'frozen', False):
        subprocess.Popen([main_executable(), *rest])
        return 0
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
