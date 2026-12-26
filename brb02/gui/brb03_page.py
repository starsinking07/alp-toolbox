"""Embedded Fengshen (BRB03) experiment panel; showing it performs no device IO."""
import threading
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                               QComboBox, QSpinBox, QCheckBox, QLineEdit, QPlainTextEdit)
from brb02 import brb03_protocol as wire
from brb02.brb03_connection import Brb03USB, Brb03Session
from brb02.brb03_ble import Brb03BLE


class Brb03Controller(QObject):
    finished = Signal(object)

    def __init__(self, parent=None, transport_factory=None, ble_factory=None):
        super().__init__(parent)
        self.transport_factory = transport_factory or Brb03USB.open
        self.ble_factory = ble_factory or Brb03BLE.open
        self.session = None
        self.cancel = threading.Event()
        self.thread = None

    def is_running(self):
        return self.thread is not None and self.thread.is_alive()

    def _disconnect(self):
        session, self.session = self.session, None
        if session is not None:
            session.close()

    def submit(self, action, packet=None, allow_fixed=False):
        if self.is_running() or self.cancel.is_set():
            return False
        if action not in ('connect', 'connect_ble', 'disconnect', 'request'):
            raise ValueError('Unknown BRB03 action')
        if action == 'request':
            Brb03Session.validate(packet, allow_fixed)
        def execute():
            result = {'ok': False, 'action': action}
            try:
                if self.cancel.is_set():
                    raise InterruptedError('正在退出')
                if action == 'disconnect':
                    self._disconnect()
                    result.update(ok=True, message='BRB03 已断开')
                else:
                    if action in ('connect', 'connect_ble'):
                        self._disconnect()
                        transport = (self.ble_factory(cancel=self.cancel) if action == 'connect_ble'
                                     else self.transport_factory())
                        self.session = Brb03Session(transport, self.cancel)
                    if self.session is None:
                        raise ConnectionError('请先连接风神 BRB03 USB 或蓝牙')
                    response = self.session.request(wire.query(0x01) if action in ('connect', 'connect_ble') else packet,
                                                    allow_fixed=allow_fixed)
                    # These are matched raw replies, not a claim that a setting
                    # took effect; the supplement establishes no general status code.
                    message = (f'收到 BRB03 0x{response.command:02X} 匹配应答：'
                               f'{response.payload.hex(" ") or "（空载荷）"}')
                    if response.raw:
                        message += '\n接收原帧：' + response.raw.hex(' ')
                    if response.command == 0x24:
                        message += '\n仅收到 ACK，请读取散热配置核对，不能据此判定转速已生效'
                    if response.command == 0x01:
                        try:
                            message += '\n固件版本：' + wire.firmware_version(response)
                        except ValueError:
                            message += '\n固件版本未能解码，已保留原始载荷'
                    result.update(ok=True, message=message)
            except Exception as exc:
                result['message'] = str(exc)
                if self.session is not None:
                    result['unparsed'] = [raw.hex(' ') for raw in list(self.session.unsolicited)[-4:]]
                # Without a verified sequence/status envelope, a late reply after
                # a timeout cannot safely be paired with the next request.
                if action in ('connect', 'connect_ble', 'request'):
                    self._disconnect()
            finally:
                if self.cancel.is_set():
                    self._disconnect()
                if self.session is not None:
                    result['unparsed'] = [raw.hex(' ') for raw in list(self.session.unsolicited)[-4:]]
                result['connected'] = self.session is not None
                self.finished.emit(result)
        self.thread = threading.Thread(target=execute, name='BRB03-Controller', daemon=True)
        self.thread.start()
        return True

    def stop(self):
        self.cancel.set()
        if not self.is_running() and self.session is not None:
            self.thread = threading.Thread(target=self._disconnect, name='BRB03-Close', daemon=True)
            self.thread.start()


class SharedBrb03Controller(QObject):
    """UI adapter only: the main worker owns connection, IO and shutdown."""
    finished = Signal(object)

    def __init__(self, worker, parent=None):
        super().__init__(parent)
        self.worker = worker
        self.busy = False
        self.closed = False
        signal = getattr(worker, 'brb03QueryFinished', None)
        if hasattr(signal, 'connect'): signal.connect(self._finished)

    def _finished(self, result):
        if self.closed: return
        self.busy = False
        self.finished.emit(result)

    def submit(self, action, packet=None, allow_fixed=False):
        if self.closed or self.busy or action != 'request': return False
        method = getattr(self.worker, 'request_brb03', None)
        if method is None: return False
        self.busy = bool(method(packet, allow_fixed))
        return self.busy

    def is_running(self): return self.busy

    def stop(self):
        self.closed = True
        self.busy = False


class Brb03Page(QWidget):
    def __init__(self, ctx, parent=None, controller=None, shared_worker=None):
        super().__init__(parent)
        self.shared_worker = shared_worker
        self._capture_ctx = ctx
        self.controller = (SharedBrb03Controller(shared_worker, self) if shared_worker is not None
                           else controller if controller is not None else Brb03Controller(self))
        self.controller.finished.connect(self._finished)
        self.connected = self.busy = self.closing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(10)
        title = QLabel('USB / 蓝牙实验控制')
        title.setObjectName('RowTitle')
        layout.addWidget(title)
        description = QLabel('依据补充协议与提供的 BRB03 蓝牙实机抓包适配；本工具箱尚待真机验证。'
                             '蓝牙连接时可能弹出 Windows 配对提示，请按提示完成。')
        description.setObjectName('RowDesc')
        description.setWordWrap(True)
        layout.addWidget(description)
        self.status = QLabel('未连接 · 展开面板不会扫描或写入设备')
        self.status.setObjectName('RowDesc')
        layout.addWidget(self.status)
        self.capture_button = QPushButton('一键读取 / 录制官方软件通信')
        self.capture_button.setObjectName('Primary')
        self.capture_button.clicked.connect(self.open_capture)
        self.capture_button.setVisible(shared_worker is not None)
        layout.addWidget(self.capture_button)
        self.controls=None
        if shared_worker is not None:
            from .brb03_controls import Brb03Controls
            self.controls=Brb03Controls(shared_worker,self,integrated=True);layout.addWidget(self.controls)
        self.manual_toggle = QCheckBox('显示手动调试（可选）')
        layout.addWidget(self.manual_toggle)
        self.advanced_box = QWidget()
        outer_layout = layout
        layout = QVBoxLayout(self.advanced_box)
        layout.setContentsMargins(0,0,0,0)
        outer_layout.addWidget(self.advanced_box)
        self.advanced_box.hide()
        self.manual_toggle.toggled.connect(self.advanced_box.setVisible)
        row = QHBoxLayout()
        self.connect_button = QPushButton('连接风神 USB（BRB03）')
        self.ble_connect_button = QPushButton('连接风神蓝牙（BRB03）')
        self.disconnect_button = QPushButton('断开')
        self.connect_button.clicked.connect(lambda: self._submit('connect'))
        self.ble_connect_button.clicked.connect(lambda: self._submit('connect_ble'))
        self.disconnect_button.clicked.connect(lambda: self._submit('disconnect'))
        row.addWidget(self.connect_button)
        row.addWidget(self.ble_connect_button)
        row.addWidget(self.disconnect_button)
        row.addStretch()
        layout.addLayout(row)
        self.query_combo = QComboBox()
        for label, command in [('固件版本', 0x01), ('散热配置（原始应答）', 0x25),
                               ('控制来源（原始应答）', 0x23),
                               ('开关状态（原始应答）', 0x03), ('当前装饰灯（原始应答）', 0x29),
                               ('当前 RGB 灯效（原始应答）', 0x13),
                               ('RGB 开关（带查询参数）', 0x11),
                               ('指定 RGB 灯效（带查询参数）', 0x14),
                               ('装饰灯配置（带查询参数）', 0x18),
                               ('档位灯配置（带查询参数）', 0x28),
                               ('指定散热配置（带查询参数）', 0x26)]:
            self.query_combo.addItem(label, command)
        self.query_button = QPushButton('读取')
        self.query_button.clicked.connect(self._query)
        row = QHBoxLayout()
        row.addWidget(self.query_combo, 1)
        row.addWidget(self.query_button)
        layout.addLayout(row)
        self.query_parameters = QWidget()
        query_layout = QVBoxLayout(self.query_parameters)
        query_layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.query_values, self.query_labels = [], []
        for number in (1, 2):
            label = QLabel(f'查询参数 {number}（原始字节）')
            value = QSpinBox()
            value.setRange(0, 255)
            value.setToolTip('按官方配置或抓包填写；字段语义未确认，默认 0 不代表已验证的索引。')
            row.addWidget(label)
            row.addWidget(value, 1)
            self.query_labels.append(label)
            self.query_values.append(value)
            value.valueChanged.connect(self._query_selection)
        query_layout.addLayout(row)
        self.query_preview = QLineEdit()
        self.query_preview.setReadOnly(True)
        query_layout.addWidget(self.query_preview)
        layout.addWidget(self.query_parameters)
        self.query_combo.currentIndexChanged.connect(self._query_selection)
        self._query_selection()
        layout.addWidget(QLabel('固定转速帧预览'))
        row = QHBoxLayout()
        row.addWidget(QLabel('首字段（本次实测为1）'))
        self.index = QSpinBox()
        self.index.setRange(0, 255)
        self.index.setValue(1)
        row.addWidget(self.index)
        self.fixed_gear=QComboBox()
        for gear in range(1,4):self.fixed_gear.addItem(f'档位 {gear}',gear)
        row.addWidget(self.fixed_gear)
        row.addWidget(QLabel('目标转速'))
        self.rpm = QSpinBox()
        self.rpm.setRange(wire.MIN_RPM, wire.MAX_RPM)
        self.rpm.setSuffix(' RPM')
        self.rpm.setSingleStep(50)
        row.addWidget(self.rpm)
        layout.addLayout(row)
        self.frame_preview = QLineEdit()
        self.frame_preview.setReadOnly(True)
        layout.addWidget(self.frame_preview)
        self.fixed_gear.currentIndexChanged.connect(self._preview)
        self.index.valueChanged.connect(self._preview)
        self.rpm.valueChanged.connect(self._preview)
        self.allow_fixed = QCheckBox('允许实验性固定转速下发（尚未真机验证，默认关闭）')
        self.allow_fixed.toggled.connect(self._sync)
        layout.addWidget(self.allow_fixed)
        self.send_button = QPushButton('发送固定转速（实验）')
        self.send_button.clicked.connect(self._fixed)
        layout.addWidget(self.send_button)
        unsupported = QLabel('蓝牙连接与查询已按补充抓包适配，本工具箱仍需真机确认。'
                             'v3提供手动控制与独立回读；曲线写入、自动控制和升级仍未开放。'
                             '调试应答仅作协议证据；设置效果请对照独立回读。')
        unsupported.setObjectName('RowDesc')
        unsupported.setWordWrap(True)
        layout.addWidget(unsupported)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(100)
        self.output.setFixedHeight(130)
        self.output.setPlaceholderText('连接与查询的应答会显示在这里')
        layout.addWidget(self.output)
        if shared_worker is not None:
            title.setText('BRB03 控制与配置采集')
            description.setText('连接沿用首页和上方设备设置。设备控制与配置采集共用当前连接。')
            for button in (self.connect_button, self.ble_connect_button, self.disconnect_button):
                button.hide()
            setter = getattr(shared_worker, 'set_brb03_fixed_experiment', None)
            if setter is not None: self.allow_fixed.toggled.connect(setter)
        self._preview()
        self._sync()

    def open_collection(self):
        if self.shared_worker is None:return
        from .brb03_collection_wizard import Brb03CollectionWizard
        if not hasattr(self,'collection_dialog') or self.collection_dialog.case and self.collection_dialog.case.closed:
            self.collection_dialog=Brb03CollectionWizard(self._capture_ctx,self)
        self.collection_dialog.show();self.collection_dialog.raise_();self.collection_dialog.activateWindow()

    def open_capture(self):
        if self.shared_worker is None:return
        from .protocol_capture_dialog import ProtocolCaptureDialog
        dialog=getattr(self,'capture_dialog',None)
        if dialog is None:
            self.capture_dialog=dialog=ProtocolCaptureDialog(self._capture_ctx,self)
        dialog.show();dialog.raise_();dialog.activateWindow()

    def set_shared_state(self, connected):
        self.connected = bool(connected)
        if self.controls:self.controls.set_connected(connected)
        self.allow_fixed.blockSignals(True)
        self.allow_fixed.setChecked(bool(getattr(self.shared_worker.device, 'allow_fixed_experiment', False)))
        self.allow_fixed.blockSignals(False)
        self.status.setText('沿用主连接 · 黑鲨风神已连接' if connected else '等待主连接识别黑鲨风神')
        self._sync()

    def _preview(self, *_):
        self.frame_preview.setText(wire.cooling_fixed(self.index.value(), self.rpm.value(),gear=self.fixed_gear.currentData()).hex(' ').upper())

    def _sync(self, *_):
        idle = not self.busy and not self.closing
        self.connect_button.setEnabled(idle)
        self.ble_connect_button.setEnabled(idle)
        self.disconnect_button.setEnabled(idle and self.connected)
        self.query_button.setEnabled(idle and self.connected)
        self.send_button.setEnabled(idle and self.connected and self.allow_fixed.isChecked())

    def _submit(self, action, packet=None, allow_fixed=False):
        if self.busy or self.closing:
            return
        try:
            accepted = self.controller.submit(action, packet, allow_fixed)
        except Exception as exc:
            self.output.appendPlainText(str(exc))
            return
        if accepted:
            self.busy = True
            self.status.setText('BRB03 请求处理中…')
            self._sync()

    def _query(self):
        self._submit('request', self._query_packet())

    def _query_packet(self):
        command = self.query_combo.currentData()
        count = wire.READ_ARITY[command]
        return wire.query(command, *(value.value() for value in self.query_values[:count]))

    def _query_selection(self, *_):
        first = self.query_values[0]
        minimum = 1 if self.query_combo.currentData() == 0x14 else 0
        first.blockSignals(True)
        first.setMinimum(minimum)
        first.blockSignals(False)
        count = wire.READ_ARITY[self.query_combo.currentData()]
        self.query_parameters.setVisible(count > 0)
        for index, (label, value) in enumerate(zip(self.query_labels, self.query_values)):
            label.setVisible(index < count)
            value.setVisible(index < count)
        self.query_preview.setText(self._query_packet().hex(' ').upper())

    def _fixed(self):
        if self.connected and self.allow_fixed.isChecked():
            self._submit('request', wire.cooling_fixed(self.index.value(), self.rpm.value(),gear=self.fixed_gear.currentData()), True)

    def _finished(self, result):
        if self.closing:
            return
        self.busy = False
        self.connected = result['connected']
        self.status.setText('黑鲨风神已连接' if self.connected else '黑鲨风神未连接')
        self.output.appendPlainText(result['message'])
        for raw in result.get('unparsed', []):
            self.output.appendPlainText('其他/未解析回包：'+raw)
        self._sync()

    def shutdown(self):
        self.closing = True
        for name in ('collection_dialog','capture_dialog'):
            dialog=getattr(self,name,None)
            if dialog is not None:dialog.begin_shutdown()
        self.controller.stop()

    def is_busy(self):
        return (self.controller.is_running() or any(
            dialog is not None and dialog.shutdown_pending()
            for dialog in (getattr(self,'collection_dialog',None),getattr(self,'capture_dialog',None))))
