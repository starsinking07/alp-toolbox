"""Developer window using the standard GUI with a separate, in-memory device."""
import os
import subprocess
import sys
from tempfile import TemporaryDirectory

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QHBoxLayout,
                               QLabel, QMessageBox, QPushButton, QWidget)

from PySide6.QtGui import QAction

from .main_window import APP_NAME, MainWindow, _make_app_icon
from ..logbuf import LOGBUF
from ..preview_device import PreviewConfig, PreviewWorker
from ..process_lifecycle import independent_environment


def add_preview_entry(window):
    button = QPushButton('开发者模式')
    button.setToolTip('在独立窗口中模拟黑鲨风神或风神 Pro')
    button.clicked.connect(lambda: _launch_preview(window))
    about = window.ensure_page('about')
    about.layout().insertWidget(1, button, alignment=Qt.AlignLeft)

    menu = window.tray.contextMenu()
    action = QAction('开发者模式（设备模拟）', menu)
    menu.insertAction(menu.actions()[-1], action)
    action.triggered.connect(lambda: _launch_preview(window))


def _launch_preview(parent):
    from ..runtime import main_executable
    args = [main_executable()]
    if not getattr(sys, 'frozen', False):
        from pathlib import Path
        args.append(str(Path(__file__).resolve().parents[2] / 'main.py'))
    try:
        subprocess.Popen([*args, '--developer-preview'], env=independent_environment(),
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except OSError as exc:
        QMessageBox.warning(parent, '开发者模式', f'无法打开模拟窗口。\n{exc}')


class DeveloperWindow(MainWindow):
    def __init__(self):
        cfg = PreviewConfig(hotkeys_enabled=False, overlay_enabled=False,
                            restore_on_start=False, device_model='BRB03', fixed_rpm=1600)
        cfg._normalize()
        worker = PreviewWorker(cfg)
        super().__init__(cfg, worker, simulated=True)
        self.setWindowTitle(f'{APP_NAME} — 开发者模式（模拟）')

        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 2, 0, 8)
        label = QLabel('开发者模式 · 模拟')
        label.setObjectName('RowTitle')
        layout.addWidget(label)
        self.model = self._choice(layout, '设备机型', (
            ('黑鲨风神 (BRB03)', 'BRB03'), ('黑鲨风神 Pro (BRB02)', 'BRB02')))
        self.channel = self._choice(layout, '连接方式', (('USB', 'usb'), ('蓝牙 BLE', 'ble')))
        self.online = QCheckBox('在线')
        self.online.setChecked(True)
        layout.addWidget(self.online)
        self.gear = self._choice(layout, '模拟机身换档', ())
        self._gear_model = None
        self.gear.setToolTip('模拟机身按键换档')
        self.vary = QCheckBox('动态读数')
        self.vary.setChecked(True)
        self.vary.toggled.connect(worker.set_varying)
        layout.addWidget(self.vary)
        self.fail_next = QPushButton('模拟一次超时')
        self.fail_next.setCheckable(True)
        self.fail_next.setToolTip('下一次 BRB03 写入返回超时')
        self.fail_next.toggled.connect(self._set_failure)
        layout.addWidget(self.fail_next)
        layout.addStretch()
        self.titlebar.parentWidget().layout().insertWidget(1, bar)
        self.apply_theme(cfg.dark)

        worker.connectionChanged.connect(self._sync_connection)
        worker.infoChanged.connect(self._sync_gear)
        worker.brb03ControlFinished.connect(self._sync_failure)
        self.model.currentIndexChanged.connect(self._apply_device)
        self.channel.currentIndexChanged.connect(self._apply_device)
        self.online.toggled.connect(self._apply_device)
        self.gear.currentIndexChanged.connect(lambda _: worker.simulate_gear(self.gear.currentData()))
        LOGBUF.write('[开发者模式] 当前窗口使用模拟设备和会话内配置')
        self._apply_device()

    @staticmethod
    def _choice(layout, name, choices):
        combo = QComboBox()
        combo.setAccessibleName(name)
        for text, value in choices:
            combo.addItem(text, value)
        layout.addWidget(combo)
        return combo

    def _apply_device(self, *_):
        model = self.cfg.device_model = self.model.currentData()
        self.worker.configure(model, self.channel.currentData(), self.online.isChecked())

    def _sync_connection(self, connected, _message):
        dev = self.worker.device
        for widget, value in ((self.model, dev.model_id), (self.channel, dev.conn_type)):
            old = widget.blockSignals(True)
            widget.setCurrentIndex(widget.findData(value))
            widget.blockSignals(old)
        old = self.online.blockSignals(True)
        self.online.setChecked(connected)
        self.online.blockSignals(old)
        self.cfg.device_model = dev.model_id
        control = self.pages['control']
        for widget, index in ((control.cmb_model, control.cmb_model.findData(dev.model_id)),
                              (control.cmb_conn, control.cmb_conn.findText('USB' if dev.conn_type == 'usb' else '蓝牙 BLE'))):
            blocked = widget.blockSignals(True)
            widget.setCurrentIndex(index)
            widget.blockSignals(blocked)
        standard = dev.model_id == 'BRB03'
        if dev.model_id != self._gear_model:
            blocked = self.gear.blockSignals(True)
            self.gear.clear()
            for number, name in enumerate(('低噪', '平衡', '强效', '智享') if standard
                                          else ('机身 1 档', '机身 2 档', '机身 3 档', '机身 4 档'), 1):
                self.gear.addItem(name, number)
            self.gear.blockSignals(blocked)
            self._gear_model = dev.model_id
        self.gear.setEnabled(connected)
        self.fail_next.setEnabled(connected and standard)
        if not connected or not standard:
            self.fail_next.setChecked(False)

    def _sync_gear(self, info):
        level = (info.get('cooling') or {}).get('level')
        if level is not None:
            old = self.gear.blockSignals(True)
            self.gear.setCurrentIndex(self.gear.findData(level))
            self.gear.blockSignals(old)

    def _set_failure(self, enabled):
        self.worker.fail_next = enabled

    def _sync_failure(self, _result):
        self.fail_next.setChecked(self.worker.fail_next)


def run_preview(load_fonts):
    # Qt and the existing theme renderer cache files in the Windows profile.
    # This entry runs in its own process, so the complete profile can be temporary.
    with TemporaryDirectory(prefix='alp-preview-profile-') as folder:
        os.environ.update(APPDATA=folder, LOCALAPPDATA=folder)
        app = QApplication([sys.argv[0]])
        app.setApplicationName(f'{APP_NAME} Preview')
        app.setStyle('Fusion')
        app.setWindowIcon(_make_app_icon())
        load_fonts()
        window = DeveloperWindow()
        window.show()
        result = app.exec()
        window.deleteLater()
        from PySide6.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        return result
