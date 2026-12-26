"""BRB03 controls with device readback and explicit user changes."""
import time
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog,
    QDialogButtonBox, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSlider, QSpinBox, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtCore import QObject, QSignalBlocker, QTimer, Qt
from . import motion
from .widgets import CopyButton, Toggle, make_card
from .light_preview import Brb03LightPreviewWidget
from .gear_slider import GEAR_COLORS, GearSlider
from .brb03_curve import Brb03Curve, Brb03CurvePlanDialog
from brb02 import diagnostics
from brb02.brb03_profiles import (
    DEFAULT_BRB03_CURVE, apply_resonance_to_brb03_points, decode_brb03_share_code,
    delete_brb03_profile, encode_brb03_share_code, list_brb03_profile_names,
    record_brb03_fixed_preset, resolve_brb03_curve_plan, resolve_brb03_curve_profile,
    resolve_brb03_fixed_rpm, save_brb03_profile,
)
from brb02.device_models import GEAR_NAMES, gear_state
from brb02.brb03_protocol import DECORATIVE_MODES, MAX_RPM, MIN_RPM
from brb02.brb03_cooling import CURVE_TEMPERATURE_SOURCES, estimate_rpm, recognized
from brb02.lighting_specs import logo_spec, strip_spec
from brb02.logbuf import LOGBUF
from brb02.runtime.dgpu_guard import GPU_STATE_NOT_POLLED

# Display order follows the official panel. The IDs are the device's 1-based presets.
RGB_PRESETS = (
    (1, '彩色流动'), (3, '呼吸'), (5, '闪烁'), (7, '律动'),
    (2, '彩色循环'), (4, '常亮'), (6, '响应'), (8, '刷新'),
)

MANUAL_RPMS = tuple(MIN_RPM + step * (MAX_RPM - MIN_RPM) // 14 for step in range(15))
QUICK_STEPS = (0, 3, 7, 11, 14)
_GEAR_BTN_COLORS = ('#22c55e', '#3b82f6', '#a855f7', '#ff7a18')


def _icon_box(glyph: str) -> QFrame:
    box = QFrame()
    box.setObjectName('IconBox')
    box.setFixedSize(40, 40)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    ch = QLabel(glyph)
    ch.setObjectName('IconChar')
    ch.setAlignment(Qt.AlignCenter)
    lay.addWidget(ch)
    return box


def _setting_row(title: str, desc: str = '', icon: str = '⚙', widget: QWidget | None = None,
                 *, expand_widget: bool = False) -> QFrame:
    row = QFrame()
    row.setObjectName('SettingRow')
    lay = QHBoxLayout(row)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(12)
    lay.addWidget(_icon_box(icon))
    col = QVBoxLayout()
    col.setSpacing(2)
    t_lbl = QLabel(title)
    t_lbl.setObjectName('RowTitle')
    col.addWidget(t_lbl)
    if desc:
        d_lbl = QLabel(desc)
        d_lbl.setObjectName('RowDesc')
        d_lbl.setWordWrap(True)
        col.addWidget(d_lbl)
    lay.addLayout(col, 1)
    if widget is not None:
        if expand_widget:
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        else:
            widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        lay.addWidget(widget, 1 if expand_widget else 0, Qt.AlignVCenter)
    return row


def _color_swatch_icon(rgb: tuple[int, int, int]) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(*rgb))
    p.setPen(QPen(QColor(128, 128, 128, 110), 1))
    p.drawRoundedRect(1, 1, 14, 14, 4, 4)
    p.end()
    return QIcon(pm)


class Brb03Controls(QWidget):
    def __init__(self, worker, parent=None, integrated=False):
        super().__init__(parent)
        self.integrated = integrated
        self.worker = worker
        self.connected = False
        self.busy = False
        self.loaded = False
        self._observed_cooling = None
        self._cooling_known = False
        self._curve_loaded = False
        self._draft_curve_plan: list[int] | None = None
        self._fixed_preset_gear = None
        self._usb_high_gear_ts = 0.0
        self._usb_high_gear_pending = False
        self._fan_on_confirmed = True
        self._scene_lock_confirmed = False

        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 8)
        box.setSpacing(14)

        self.buttons = []
        self.gear = QComboBox()
        self.gear.setAccessibleName('风扇档位')
        for i, name in enumerate(GEAR_NAMES, 1):
            self.gear.addItem(name, i)
        self.gear.setPlaceholderText('请选择要编辑的档位')
        self.gear.setCurrentIndex(-1)
        self.gear.currentIndexChanged.connect(self.read_fan_preset)

        self.rpm = QSpinBox()
        self.rpm.setRange(MIN_RPM, MAX_RPM)
        self.rpm.setSuffix(' RPM')
        self.rpm.setAccessibleName('目标转速')
        self.rpm.setValue(2100)
        self.fan_actions = QWidget()
        apply_row = QHBoxLayout(self.fan_actions)
        apply_row.setContentsMargins(0, 0, 0, 0)
        apply_row.setSpacing(10)
        apply_row.addWidget(self.rpm)
        self._button(apply_row, '应用转速', self.apply_fan, primary=True)  # buttons[0]

        # ---- 设备设置（设置页内嵌或独立入口顶部）----
        dev_card, _, dev_layout = make_card(
            'BRB03 设备读写与固件开关',
            '连接后自动读取当前配置；点击应用后写入设备并核对回读。'
            if integrated else '先读取当前配置，再启用本次连接的控制；每次写入后自动回读。',
        )
        ctrl_top = QHBoxLayout()
        ctrl_top.setSpacing(10)
        self.enable = QCheckBox('启用本次连接的测试控制')
        self.enable.toggled.connect(self._enabled)
        self.enable.setVisible(not integrated)
        ctrl_top.addWidget(self.enable)
        ctrl_top.addStretch(1)
        self.refresh = QPushButton('读取当前配置')
        self.refresh.clicked.connect(lambda: self.submit('refresh'))
        ctrl_top.addWidget(self.refresh)
        self.btn_ext_status = QPushButton('读取扩展状态')
        self.btn_ext_status.setToolTip('读取 0x09 场景锁、0x0A 供电判定、0x21 独立风扇开关与 0x23 温源')
        self.btn_ext_status.clicked.connect(lambda: self.submit('read_extended_status'))
        ctrl_top.addWidget(self.btn_ext_status)
        dev_layout.addLayout(ctrl_top)

        self.smart = Toggle(False)
        self.smart.setToolTip('USB 停滞约 5 秒 / BLE 断链即自动停转熄灯；与通电自启任一开启时冷启动即进入工作态')
        self.power = Toggle(False)
        self.power.setToolTip('接入电源后自动开启（与智能启停均关闭时冷启动才保持待机，非 Windows 开机自启）')
        self.fan_switch_toggle = Toggle(True)
        self.fan_switch_toggle.setAccessibleName('独立风扇开关')
        self.fan_switch_toggle.toggled = self._toggle_fan_switch
        self.scene_lock_toggle = Toggle(False)
        self.scene_lock_toggle.setAccessibleName('锁定机身短按')
        self.scene_lock_toggle.toggled = self._toggle_scene_lock
        dev_layout.addWidget(_setting_row('设备智能启停', 'USB 停滞约 5 秒 / BLE 断链即自动停转熄灯（独立于温控；与通电自启任一开启时冷启动即工作）', '⚡', self.smart))
        dev_layout.addWidget(_setting_row('设备通电自启', '接入电源后自动开机（与智能启停均关闭时冷启动才保持待机，非 Windows 开机自启）', '🔌', self.power))
        dev_layout.addWidget(_setting_row('独立风扇开关', '点击直接写入 0x20 启停风扇；标志灯为档位联动时固件可能会重新开启风扇', '🌀', self.fan_switch_toggle))
        dev_layout.addWidget(_setting_row('锁定机身短按', '点击写入 0x08 场景状态，启用后屏蔽部分机身短按切换防误触', '🔒', self.scene_lock_toggle))

        switch_bottom = QHBoxLayout()
        switch_bottom.setSpacing(10)
        self.status = QLabel('尚未读取配置')
        self.status.setObjectName('CardHint')
        self.status.setWordWrap(True)
        switch_bottom.addWidget(self.status, 1)
        self._button(
            switch_bottom,
            '应用开关',
            lambda: self.submit('switches', smart_startstop=self.smart.isChecked(), power_on=self.power.isChecked()),
            primary=True,
        )  # buttons[1]
        self.switch_row = switch_bottom
        dev_layout.addLayout(switch_bottom)
        box.addWidget(dev_card)

        # ---- 灯效设置页（透明多卡片容器，1:1 对齐 BRB02 灯效页面风格）----
        self._rgb_confirmed = None
        self.light_section = QWidget()
        lights = QVBoxLayout(self.light_section)
        lights.setContentsMargins(0, 0, 0, 0)
        lights.setSpacing(16)
        lights.setAlignment(Qt.AlignTop)

        light_head = QHBoxLayout()
        light_title = QLabel('灯效设置')
        light_title.setObjectName('PageTitle')
        light_head.addWidget(light_title)
        light_head.addStretch(1)
        self.light_refresh = QPushButton('读取设备配置')
        self.light_refresh.clicked.connect(lambda: self.submit('refresh'))
        light_head.addWidget(self.light_refresh)
        lights.addLayout(light_head)
        self.light_preview = Brb03LightPreviewWidget()
        lights.addWidget(self.light_preview)

        master_card, _, master_lay = make_card(
            '灯光总控',
            '总开关点击即写入并回读；切换至「响应（0x16）」或「律动（0x15）」并开启总开关后，后台自动推送按键/系统音频电平流。',
        )
        self.rgb_on = Toggle()
        self.rgb_on.setAccessibleName('RGB 灯光')
        self.rgb_on.toggled = self._toggle_rgb
        self.rgb_switch_row = _setting_row('RGB 灯光', '关闭后机身灯带熄灭，开启后跟随下方灯带预设', '🔆', self.rgb_on)
        master_lay.addWidget(self.rgb_switch_row)
        lights.addWidget(master_card)

        self.brightness = {}
        self.colors = {}
        self.color_buttons = {}
        self.color_rows = {}
        self.light_rows = {}
        light_meta = [
            ('rgb_effect', '机身 RGB 灯带', '设置灯效预设、音频律动灵敏度、亮度与色调'),
            ('decorative', 'BLACKSHARK 标志灯', '支持随电脑温度分段变色，或按风扇档位独立配置外观'),
            ('gear_light', '三颗档位指示灯', '低噪亮 1 颗 · 平衡亮 2 颗 · 强效亮 3 颗 · 智享三灯彩色循环'),
        ]
        for key, card_title, card_desc in light_meta:
            card, _, section = make_card(card_title, card_desc)
            self.light_rows[key] = card
            if key == 'rgb_effect':
                self.preset = QComboBox()
                self.preset.setMinimumWidth(140)
                self.preset.setAccessibleName('机身 RGB 灯效预设')
                for preset_id, name in RGB_PRESETS:
                    self.preset.addItem(name, preset_id)
                self.preset.currentIndexChanged.connect(self.read_rgb_preset)
                section.addWidget(_setting_row('灯效预设', '支持彩色流动、呼吸、律动、响应等 8 种设备预设', '✨', self.preset))

                self.audio_sens = QComboBox()
                self.audio_sens.setMinimumWidth(140)
                self.audio_sens.setAccessibleName('律动灵敏度')
                self.audio_sens.setToolTip('仅在预设为「律动」时生效，用于调节声音升档阈值')
                for label, level_key in (('灵敏度: 高', 'high'), ('灵敏度: 中', 'medium'), ('灵敏度: 低', 'low')):
                    self.audio_sens.addItem(label, level_key)
                current_sens = str(getattr(getattr(worker, 'config', None), 'audio_sens', 'medium') or 'medium').lower()
                sens_idx = self.audio_sens.findData(current_sens)
                self.audio_sens.setCurrentIndex(sens_idx if sens_idx >= 0 else 1)
                self.audio_sens.currentIndexChanged.connect(self._audio_sens_changed)
                self.rgb_audio_sens_row = _setting_row('律动灵敏度', '仅在「律动（0x15）」生效；觉得总是满档可往下调', '🔉', self.audio_sens)
                section.addWidget(self.rgb_audio_sens_row)

                self._observed_rgb_color_mode = None
                self._rgb_color_mode_dirty = False
                self.rgb_color_mode = QComboBox()
                self.rgb_color_mode.setMinimumWidth(140)
                self.rgb_color_mode.setAccessibleName('机身 RGB 颜色模式')
                self.rgb_color_mode.addItem('单色', 1)
                self.rgb_color_mode.addItem('彩色', 0x0A)
                self.rgb_color_mode.setToolTip('对应固件色表标志：单色(0x01) 使用下方自选色调，彩色(0x0A) 使用内置渐变（常亮仅单色有效）')
                self.rgb_color_mode.currentIndexChanged.connect(lambda _idx: (
                    setattr(self, '_rgb_color_mode_dirty', True),
                    self._sync_rgb_preset_controls(),
                ))
                self.rgb_color_mode_row = _setting_row('颜色模式', '彩色(0x0A)=内置循环变色，单色(0x01)=使用下方自选色调', '🎚️', self.rgb_color_mode)
                section.addWidget(self.rgb_color_mode_row)

                self._observed_rgb_speed = None
                self._rgb_speed_dirty = False
                speed_wrap = QWidget()
                sph = QHBoxLayout(speed_wrap)
                sph.setContentsMargins(0, 0, 0, 0)
                sph.setSpacing(10)
                self.rgb_speed = QSlider(Qt.Horizontal)
                self.rgb_speed.setRange(250, 15000)
                self.rgb_speed.setSingleStep(50)
                self.rgb_speed.setValue(1000)
                self.rgb_speed.setAccessibleName('机身 RGB 动画周期')
                self.rgb_speed.setToolTip('按当前预设生效的固件周期区间调节，数值越小动画越快')
                self.rgb_speed.setMinimumWidth(140)
                self.rgb_speed_label = QLabel('1000')
                self.rgb_speed_label.setMinimumWidth(46)
                self.rgb_speed_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.rgb_speed.valueChanged.connect(lambda v: (
                    self.rgb_speed_label.setText(str(v)),
                    setattr(self, '_rgb_speed_dirty', True),
                ))
                sph.addWidget(self.rgb_speed, 1)
                sph.addWidget(self.rgb_speed_label)
                self.rgb_speed_row = _setting_row(
                    '动画周期', '「响应(0x16)」需等单波跑完才解锁下一波，调至 300 ms 连点最跟手',
                    '⏱️', speed_wrap, expand_widget=True,
                )
                section.addWidget(self.rgb_speed_row)
            elif key == 'decorative':
                self.logo_group = QComboBox()
                self.logo_group.setMinimumWidth(160)
                self.logo_group.addItem('随电脑温度变色', 0)
                self.logo_group.addItem('随控制模式变色', 1)
                self.logo_group.addItem('随风扇档位变色', 2)
                self.logo_group.setCurrentIndex(self.logo_group.findData(2))
                self.logo_slot = QComboBox()
                self.logo_slot.setMinimumWidth(140)
                for name in GEAR_NAMES:
                    self.logo_slot.addItem(name)
                self.logo_mode = QComboBox()
                self.logo_mode.setMinimumWidth(160)
                for mode, name in enumerate(DECORATIVE_MODES):
                    self.logo_mode.addItem(name, mode)
                self.logo_mode.setPlaceholderText('未知模式（请选择支持的模式）')
                self.logo_mode.currentIndexChanged.connect(lambda _index: (self._sync_logo_mode_controls(), self.sync()))
                self.logo_group.currentIndexChanged.connect(self.logo_group_changed)
                self.logo_slot.currentIndexChanged.connect(self.read_logo)
                section.addWidget(_setting_row('联动方式', '支持随系统温度区间、控制模式（固定/曲线）或风扇档位切换', '🎛', self.logo_group))
                section.addWidget(_setting_row('分段 / 档位', '分别编辑各温度段、控制模式或档位下的标志灯效果', '🔖', self.logo_slot))
                section.addWidget(_setting_row('显示模式', '设置标志灯呼吸、常亮或响应等显示效果', '✨', self.logo_mode))
                self._observed_logo_speed = None
                self._logo_speed_dirty = False
                l_wrap = QWidget()
                lh = QHBoxLayout(l_wrap)
                lh.setContentsMargins(0, 0, 0, 0)
                lh.setSpacing(10)
                self.logo_speed = QSlider(Qt.Horizontal)
                self.logo_speed.setRange(200, 15000)
                self.logo_speed.setSingleStep(100)
                self.logo_speed.setValue(3000)
                self.logo_speed.setAccessibleName('标志灯动画周期')
                self.logo_speed.setToolTip('标志灯原始周期参数（约 1 ms/刻），数值越小越快；彩色循环需大于 0')
                self.logo_speed.setMinimumWidth(140)
                self.logo_speed_label = QLabel('3000')
                self.logo_speed_label.setMinimumWidth(46)
                self.logo_speed_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.logo_speed.valueChanged.connect(lambda v: (
                    self.logo_speed_label.setText(str(v)),
                    setattr(self, '_logo_speed_dirty', True),
                ))
                lh.addWidget(self.logo_speed, 1)
                lh.addWidget(self.logo_speed_label)
                self.logo_speed_row = _setting_row('动画周期', '数值越小越快（常亮无需周期，彩色循环需为正周期）', '⏱️', l_wrap, expand_widget=True)
                section.addWidget(self.logo_speed_row)
                if not diagnostics.BRB03_LOGO_WRITES_ENABLED:
                    info = QLabel('此测试版标志灯只读，暂不应用灯效。')
                    info.setObjectName('CardHint')
                    info.setWordWrap(True)
                    section.addWidget(info)
            elif key == 'gear_light':
                self.slot = QComboBox()
                self.slot.setMinimumWidth(140)
                for i, name in enumerate(GEAR_NAMES):
                    self.slot.addItem(name, i)
                self.slot.currentIndexChanged.connect(self.read_gear_light)
                section.addWidget(_setting_row('指示档位', '选择需要查看或调整颜色与亮度的档位', '🎛', self.slot))
                self._observed_gear_cycle_speed = None
                self._gear_cycle_speed_dirty = False
                gs_wrap = QWidget()
                gsh = QHBoxLayout(gs_wrap)
                gsh.setContentsMargins(0, 0, 0, 0)
                gsh.setSpacing(10)
                self.gear_cycle_speed = QSlider(Qt.Horizontal)
                self.gear_cycle_speed.setRange(2000, 15000)
                self.gear_cycle_speed.setSingleStep(500)
                self.gear_cycle_speed.setValue(5000)
                self.gear_cycle_speed.setAccessibleName('智享三灯跑色周期')
                self.gear_cycle_speed.setToolTip('仅在智享档生效：2000–15000 约对应 2–15 秒完成一圈 10 色循环')
                self.gear_cycle_speed.setMinimumWidth(140)
                self.gear_cycle_speed_label = QLabel('5.0 秒/圈')
                self.gear_cycle_speed_label.setMinimumWidth(68)
                self.gear_cycle_speed_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.gear_cycle_speed.valueChanged.connect(lambda v: (
                    self.gear_cycle_speed_label.setText(f'{v / 1000:.1f} 秒/圈'),
                    setattr(self, '_gear_cycle_speed_dirty', True),
                ))
                gsh.addWidget(self.gear_cycle_speed, 1)
                gsh.addWidget(self.gear_cycle_speed_label)
                self.gear_cycle_speed_row = _setting_row(
                    '智享跑色周期',
                    '控制智享档三颗指示灯 10 色跑马循环一周的时长（数值越小越快）',
                    '⏱️',
                    gs_wrap,
                    expand_widget=True,
                )
                section.addWidget(self.gear_cycle_speed_row)
                self.gear_cycle_speed_row.setVisible(self.slot.currentData() == 3)

            slider_wrap = QWidget()
            sh = QHBoxLayout(slider_wrap)
            sh.setContentsMargins(0, 0, 0, 0)
            sh.setSpacing(10)
            value = QSlider(Qt.Horizontal)
            value.setRange(0, 100)
            value.setValue(80)
            value.setAccessibleName(card_title + '亮度')
            value.setMinimumWidth(140)
            self.brightness[key] = value
            percent = QLabel('80%')
            percent.setMinimumWidth(42)
            percent.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            value.valueChanged.connect(lambda amount, label=percent: label.setText(f'{amount}%'))
            sh.addWidget(value, 1)
            sh.addWidget(percent)
            section.addWidget(_setting_row('亮度', '调节当前灯区发光强度 (0–100%)', '💡', slider_wrap, expand_widget=True))

            self.colors[key] = (0, 255, 0)
            color = QPushButton('#00FF00')
            color.setMinimumWidth(116)
            color.setCursor(Qt.PointingHandCursor)
            self.color_buttons[key] = color
            self._apply_color_button(key)
            color.clicked.connect(lambda checked=False, k=key: self.choose_color(k))
            color_row = _setting_row('色调', '点击选择当前灯区自定义 RGB 颜色', '🎨', color)
            self.color_rows[key] = color_row
            section.addWidget(color_row)

            act_row = QHBoxLayout()
            act_row.addStretch(1)
            button_text = '暂不可应用' if key == 'decorative' and not diagnostics.BRB03_LOGO_WRITES_ENABLED else '应用'
            self._button(act_row, button_text, lambda checked=False, k=key: self.apply_light(k), primary=True)
            # buttons[2]=rgb_effect, buttons[3]=decorative, buttons[4]=gear_light
            section.addLayout(act_row)
            lights.addWidget(card)

        for combo in (self.preset, self.audio_sens, self.rgb_color_mode, self.logo_group,
                      self.logo_slot, self.logo_mode, self.slot):
            combo.currentIndexChanged.connect(self._update_light_preview)
        for slider in (self.rgb_speed, self.logo_speed, self.gear_cycle_speed, *self.brightness.values()):
            slider.valueChanged.connect(self._update_light_preview)

        self.light_status = QLabel('')
        self.light_status.setObjectName('CardHint')
        self.light_status.setWordWrap(True)
        lights.addWidget(self.light_status)
        self._sync_rgb_preset_controls()
        self._sync_logo_mode_controls()
        box.addWidget(self.light_section)

        # ---- 风扇控制页（透明多卡片容器，1:1 对齐 BRB02 风扇曲线界面）----
        self.fan_section = QWidget()
        fan = QVBoxLayout(self.fan_section)
        fan.setContentsMargins(0, 0, 0, 0)
        fan.setSpacing(16)
        fan.setAlignment(Qt.AlignTop)

        fan_head = QHBoxLayout()
        fan_title = QLabel('风扇控制')
        fan_title.setObjectName('PageTitle')
        fan_head.addWidget(fan_title)
        fan_head.addStretch(1)
        self.indicator = QLabel('BLACKSHARK  ○ ○ ○')
        self.indicator.setObjectName('StatCap')
        self.indicator.setStyleSheet(
            'font-size:12px; font-weight:700; padding:5px 14px;'
            'border-radius:14px; background:rgba(47,109,246,0.10); color:#2f6df6;'
        )
        fan_head.addWidget(self.indicator, 0, Qt.AlignVCenter)
        fan.addLayout(fan_head)

        # 卡片 1：曲线方案与智能模式切换
        self.curve_profile_box, _, prof_col = make_card(None)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        prof_lbl = QLabel('方案')
        prof_lbl.setObjectName('RowTitle')
        prow.addWidget(prof_lbl)
        self.curve_profile_combo = QComboBox()
        self.curve_profile_combo.setMinimumWidth(150)
        self.curve_profile_combo.setAccessibleName('BRB03 温控曲线方案')
        self.curve_profile_combo.currentTextChanged.connect(self.switch_curve_profile)
        prow.addWidget(self.curve_profile_combo)
        self.btn_curve_new = QPushButton('＋ 新建')
        self.btn_curve_new.clicked.connect(self.new_curve_profile)
        self.btn_curve_save = QPushButton('保存')
        self.btn_curve_save.clicked.connect(self.save_current_curve_profile)
        self.btn_curve_del = QPushButton('删除')
        self.btn_curve_del.clicked.connect(self.delete_current_curve_profile)
        self.btn_curve_reset = QPushButton('重置')
        self.btn_curve_reset.clicked.connect(self.reset_curve_draft)
        for btn in (self.btn_curve_new, self.btn_curve_save, self.btn_curve_del):
            prow.addWidget(btn)
        prow.addStretch(1)
        self.tgl_smart_brb03 = Toggle(False)
        self.tgl_smart_brb03.toggled = self._smart_toggle_changed
        prow.addWidget(QLabel('智能变频'))
        prow.addWidget(self.tgl_smart_brb03)
        prow.addWidget(self.btn_curve_reset)
        prof_col.addLayout(prow)

        prow_tools = QHBoxLayout()
        prow_tools.setSpacing(8)
        dark = bool(getattr(worker.config, 'dark', False))
        accent = getattr(worker.config, 'appearance_accent', None)
        self.btn_share_code = CopyButton('分享码')
        self.btn_share_code.set_dark(dark, accent)
        self.btn_share_code.setToolTip('将当前四点曲线编码为 ALP1 分享码并复制到剪贴板')
        self.btn_share_code.clicked.connect(self.copy_share_code)
        self.btn_import_code = QPushButton('导入码')
        self.btn_import_code.setToolTip('粘贴 ALP1 分享码（支持 Pro/BRB03 互通）并创建为新方案')
        self.btn_import_code.clicked.connect(lambda: self.import_share_code())
        self.btn_resonance = QPushButton('共振避让…')
        self.btn_resonance.setToolTip('一键将落入共振转速区间的曲线点位向两侧安全移出')
        self.btn_resonance.clicked.connect(self.resonance_dialog)
        self.curve_plan_button = QPushButton('19 点温控方案…')
        self.curve_plan_button.setToolTip('编辑 19 个温度点并生成设备可用的四点草稿')
        self.curve_plan_button.clicked.connect(self.edit_curve_plan)
        self.lbl_curve_tool_hint = QLabel('')
        self.lbl_curve_tool_hint.setObjectName('CardHint')
        self.lbl_curve_tool_hint.setWordWrap(True)
        for btn in (self.btn_share_code, self.btn_import_code, self.btn_resonance, self.curve_plan_button):
            prow_tools.addWidget(btn)
        prow_tools.addWidget(self.lbl_curve_tool_hint, 1)
        prof_col.addLayout(prow_tools)
        fan.addWidget(self.curve_profile_box)

        # 卡片 2：四档快捷按钮与手动固定转速调速
        gear_card, _, gear_lay = make_card('风扇档位', None)
        self.gear_state_label = QLabel('当前机身档位：待读取')
        self.gear_state_label.setObjectName('CardHint')
        self.gear_state_label.setWordWrap(True)
        gear_lay.addWidget(self.gear_state_label)
        gear_lay.addWidget(self.gear)
        self.gear.hide()

        quick_gear_row = QHBoxLayout()
        quick_gear_row.setSpacing(12)
        self.gear_quick_btns = []
        self.gear_quick_group = QButtonGroup(self)
        self.gear_quick_group.setExclusive(False)
        for idx, name in enumerate(GEAR_NAMES):
            sub = '温控曲线' if idx == 3 else f'{resolve_brb03_fixed_rpm(worker.config, idx + 1)} RPM'
            btn = QPushButton(f'{name}\n{sub}')
            btn.setObjectName('GearBtn')
            btn.setCheckable(True)
            btn.setMinimumHeight(64)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet('QPushButton#GearBtn:checked { border: 1px solid transparent; }')
            btn.clicked.connect(lambda _checked=False, g_idx=idx: self.gear.setCurrentIndex(g_idx))
            self.gear_quick_group.addButton(btn, idx)
            quick_gear_row.addWidget(btn, 1)
            self.gear_quick_btns.append(btn)
        gear_lay.addLayout(quick_gear_row)
        self.gear_quick_slide = motion.attach_selection_slide(
            gear_card, self.gear_quick_group,
            color_fn=lambda button: _GEAR_BTN_COLORS[self.gear_quick_group.id(button)], radius=16,
            border_width=1.6, fill_alpha=(15, 24),
        )
        self.gear_quick_slide.set_dark(dark, accent)

        self.manual_panel = self._make_manual_panel()
        self.speed_slider.set_dark(dark, accent)
        gear_lay.addWidget(self.manual_panel)
        fan.addWidget(gear_card)

        # 卡片 3：温控曲线图表与 2×2 四点锚点瓦片
        graph_card, _, graph_lay = make_card(None)
        graph_top = QHBoxLayout()
        graph_top.setSpacing(10)
        graph_titles = QVBoxLayout()
        graph_titles.setSpacing(2)
        gt_lbl = QLabel('温控曲线')
        gt_lbl.setObjectName('CardTitle')
        graph_titles.addWidget(gt_lbl)
        graph_hint = QLabel('实线为编辑值，虚线为设备回读 · 蓝点为 CPU 估算，橙点为 GPU 估算')
        graph_hint.setWordWrap(True)
        graph_hint.setObjectName('CardHint')
        graph_titles.addWidget(graph_hint)
        graph_top.addLayout(graph_titles, 1)
        self.graph_unit = QComboBox()
        self.graph_unit.addItem('RPM', False)
        self.graph_unit.addItem('百分比', True)
        self.graph_unit.setToolTip('百分比以 4000 RPM 为 100%，最低可设 30%。')
        self.graph_unit.setCurrentIndex(int(getattr(worker.config, 'brb03_fan_percent', False)))
        self.graph_unit.currentIndexChanged.connect(self.graph_unit_changed)
        graph_top.addWidget(self.graph_unit, 0, Qt.AlignTop)
        graph_lay.addLayout(graph_top)

        self.fan_graph = Brb03Curve(getattr(worker.config, 'dark', False))
        self.fan_graph.setMinimumHeight(230)
        self.fan_graph.set_percent(self.graph_unit.currentData())
        self.fan_graph.fixedRpmChanged.connect(self.rpm.setValue)
        graph_lay.addWidget(self.fan_graph)

        self.live_temperatures = QLabel()
        self.live_temperatures.setObjectName('CardHint')
        self.live_temperatures.setWordWrap(True)
        graph_lay.addWidget(self.live_temperatures)
        self.curve_estimate = QLabel()
        self.curve_estimate.setObjectName('CardHint')
        self.curve_estimate.setWordWrap(True)
        self.curve_estimate.hide()
        graph_lay.addWidget(self.curve_estimate)

        self.curve_box = QWidget()
        curve_layout = QVBoxLayout(self.curve_box)
        curve_layout.setContentsMargins(0, 4, 0, 0)
        curve_layout.setSpacing(10)

        points_grid = QGridLayout()
        points_grid.setHorizontalSpacing(10)
        points_grid.setVerticalSpacing(10)
        self.curve_spins = []
        for i in range(4):
            tile = QFrame()
            tile.setObjectName('StatTile')
            tl = QHBoxLayout(tile)
            tl.setContentsMargins(14, 10, 14, 10)
            tl.setSpacing(8)
            pt_lbl = QLabel(f'温控点 {i + 1}')
            pt_lbl.setObjectName('RowTitle')
            tl.addWidget(pt_lbl)
            tl.addStretch(1)
            temp = QSpinBox()
            temp.setRange(0, 110)
            temp.setSuffix(' °C')
            temp.setValue(20 * (i + 1))
            temp.setMinimumWidth(88)
            speed = QSpinBox()
            speed.setRange(1200, 4000)
            speed.setSuffix(' RPM')
            speed.setValue(1200)
            speed.setMinimumWidth(112)
            for widget in (temp, speed):
                widget.setKeyboardTracking(False)
                widget.valueChanged.connect(self.draft_changed)
                tl.addWidget(widget)
            self.curve_spins.append((temp, speed))
            points_grid.addWidget(tile, i // 2, i % 2)
        curve_layout.addLayout(points_grid)

        source_row = QHBoxLayout()
        source_row.setSpacing(10)
        source_label = QLabel('智享温源')
        source_label.setObjectName('RowTitle')
        self.curve_source = QComboBox()
        self.curve_source.setAccessibleName('智享温源')
        self.curve_source.setToolTip('选择散热器控制曲线参考的传感器，点击「应用智享曲线」后生效。')
        self.curve_source.setPlaceholderText('待读取')
        self.curve_source.setMinimumWidth(120)
        for value, name in CURVE_TEMPERATURE_SOURCES.items():
            self.curve_source.addItem(f'{name} 温度', value)
        self.curve_source.setCurrentIndex(-1)
        source_label.setBuddy(self.curve_source)
        source_row.addWidget(source_label)
        source_row.addWidget(self.curve_source)
        self.temperature_feed = QCheckBox('为设备曲线提供电脑温度（需工具箱持续运行）')
        self.temperature_feed.setChecked(getattr(worker.config, 'brb03_curve_temperature', True))
        self.temperature_feed.toggled.connect(self.temperature_feed_changed)
        source_row.addWidget(self.temperature_feed)
        source_row.addStretch(1)
        self.curve_actions = QHBoxLayout()
        self.curve_actions.setContentsMargins(0, 0, 0, 0)
        source_row.addLayout(self.curve_actions)
        curve_layout.addLayout(source_row)

        self.fan_graph.pointsChanged.connect(self.graph_changed)
        graph_lay.addWidget(self.curve_box)
        self.curve_box.hide()

        self.fan_status = QLabel('')
        self.fan_status.setObjectName('CardHint')
        self.fan_status.setWordWrap(True)
        graph_lay.addWidget(self.fan_status)
        fan.addWidget(graph_card)

        # 卡片 4：进程情景联动
        self.scene_card, _, sc_layout = make_card(
            '进程情景联动',
            '前台进程命中进程子串时自动应用 BRB03 固定转速 / 曲线方案 / 灯效预设，离开后自动恢复。',
        )
        self.tgl_scene_brb03 = Toggle(bool(getattr(worker.config, 'scene_enabled', False)))
        self.tgl_scene_brb03.toggled = self._scene_enabled_changed
        sc_layout.addWidget(_setting_row('启用情景联动', '开启后每 1 秒检测前台应用窗口，命中即应用对应方案', '🎮', self.tgl_scene_brb03))
        sc_grid = QGridLayout()
        sc_grid.setHorizontalSpacing(8)
        sc_grid.setVerticalSpacing(8)
        for col_i, head_txt in enumerate(('配置', '启用', '进程子串 (逗号分隔)', '固定转速', '曲线方案', '灯效预设')):
            hlbl = QLabel(head_txt)
            hlbl.setObjectName('StatCap')
            sc_grid.addWidget(hlbl, 0, col_i)
        self.scene_edits = []
        scene_rows = list(getattr(worker.config, 'scene_profiles', None) or [])
        while len(scene_rows) < 4:
            scene_rows.append({'name': f'配置{chr(65 + len(scene_rows))}', 'enabled': False, 'rpm': 0, 'scheme': '', 'light_mode': -1, 'processes': []})
        for row_i in range(4):
            prof = scene_rows[row_i]
            row_name = QLabel(str(prof.get('name', f'配置{chr(65 + row_i)}')))
            row_name.setObjectName('RowTitle')
            sc_grid.addWidget(row_name, row_i + 1, 0)
            tg = Toggle(bool(prof.get('enabled', False)))
            tg.toggled = (lambda on, i=row_i: self._scene_row_changed(i, 'enabled', bool(on)))
            wrap = QWidget()
            wl = QHBoxLayout(wrap)
            wl.setContentsMargins(0, 0, 0, 0)
            wl.addWidget(tg)
            sc_grid.addWidget(wrap, row_i + 1, 1)
            procs = QLineEdit(', '.join(prof.get('processes') or []))
            procs.setPlaceholderText('如: game, steam')
            procs.setMinimumWidth(120)
            procs.textChanged.connect(lambda txt, i=row_i: self._scene_row_changed(
                i, 'processes', [s.strip() for s in txt.split(',') if s.strip()]))
            sc_grid.addWidget(procs, row_i + 1, 2)
            sp = QSpinBox()
            sp.setRange(0, MAX_RPM)
            sp.setSpecialValueText('不变')
            sp.setFixedWidth(78)
            sp.setAlignment(Qt.AlignCenter)
            sp.setValue(max(0, min(MAX_RPM, int(prof.get('rpm', 0) or 0))))
            sp.valueChanged.connect(lambda v, i=row_i: self._scene_row_changed(i, 'rpm', int(v)))
            sc_grid.addWidget(sp, row_i + 1, 3)
            cb_scheme = QComboBox()
            sc_grid.addWidget(cb_scheme, row_i + 1, 4)
            cb_light = QComboBox()
            cb_light.addItem('(不变)', -1)
            for pid, pname in RGB_PRESETS:
                cb_light.addItem(pname, int(pid))
            light_val = int(prof.get('light_mode', -1))
            if light_val == 0x11:
                light_val = 1
            cb_light.setCurrentIndex(max(0, cb_light.findData(light_val)))
            cb_light.currentIndexChanged.connect(
                lambda idx, c=cb_light, i=row_i: self._scene_row_changed(i, 'light_mode', int(c.itemData(idx))))
            sc_grid.addWidget(cb_light, row_i + 1, 5)
            self.scene_edits.append((tg, procs, sp, cb_scheme, cb_light))
        sc_layout.addLayout(sc_grid)
        fan.addWidget(self.scene_card)
        box.addWidget(self.fan_section)

        signal = getattr(worker, 'brb03ControlFinished', None)
        if hasattr(signal, 'connect'):
            signal.connect(self.finished)
        status_signal = getattr(worker, 'statusChanged', None)
        if hasattr(status_signal, 'connect'):
            status_signal.connect(self.on_device_status)
        self.rpm.valueChanged.connect(self.draft_changed)
        self.curve_source.currentIndexChanged.connect(self.sync)
        self.reload_curve_profiles()
        self.refresh_graph()
        self.sync()

    def _make_manual_panel(self):
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(10)
        sub_lbl = QLabel('手动转速预设 · 选择快捷转速或拖动 15 级滑条，再点「应用转速」写入设备')
        sub_lbl.setObjectName('CardHint')
        sub_lbl.setWordWrap(True)
        layout.addWidget(sub_lbl)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.speed_buttons = {}
        for step, color in zip(QUICK_STEPS, GEAR_COLORS):
            rpm = MANUAL_RPMS[step]
            button = QPushButton(f'{rpm} RPM')
            button.setObjectName('GearBtn')
            button.setMinimumHeight(46)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(f'QPushButton#GearBtn:checked {{ border-color:{color}; }}')
            button.clicked.connect(lambda _checked=False, speed=rpm: self.choose_manual_speed(speed))
            self.speed_buttons[rpm] = button
            row.addWidget(button)
        layout.addLayout(row)
        self.speed_slider = GearSlider(step_suffix='级')
        self.speed_slider.setAccessibleName('手动转速级别')
        self.speed_slider.setFocusPolicy(Qt.StrongFocus)
        self.speed_slider.gestureStarted = self._capture_manual_speed
        self.speed_slider.levelPreviewed = lambda level: self.choose_manual_speed(MANUAL_RPMS[level])
        layout.addWidget(self.speed_slider)
        self.manual_actions = QHBoxLayout()
        self.manual_actions.setContentsMargins(0, 0, 0, 0)
        self.manual_actions.addStretch(1)
        layout.addLayout(self.manual_actions)
        return container

    def load_fixed_preset(self, gear, rpm):
        self._fixed_preset_gear = None
        if gear in (1, 2, 3) and type(rpm) is int and (rpm == 0 or MIN_RPM <= rpm <= MAX_RPM):
            # A new readback supersedes the draft, even within the same slider step.
            self.speed_slider.set_level(self.speed_slider.level)
            self._fixed_preset_gear = gear
            # 0 can be read back while stopped. The editor only writes valid running RPM.
            self.rpm.setValue(max(MIN_RPM, rpm))

    def _capture_manual_speed(self):
        rpm = self.rpm.value()
        return lambda: self.choose_manual_speed(rpm)

    def choose_manual_speed(self, rpm):
        self.rpm.setValue(rpm)
        self._sync_manual_selection()

    def _sync_manual_selection(self):
        rpm = self.rpm.value()
        level = min(range(len(MANUAL_RPMS)), key=lambda i: abs(MANUAL_RPMS[i] - rpm))
        confirmed = self._fixed_preset_gear is not None and self._fixed_preset_gear == self.gear.currentData()
        self.speed_slider.show_selection = confirmed and rpm == MANUAL_RPMS[level]
        if self.speed_slider.level != level:
            self.speed_slider.set_level(level)
        else:
            self.speed_slider.update()
        for speed, button in self.speed_buttons.items():
            button.setChecked(confirmed and speed == rpm)

    def _smart_toggle_changed(self, on: bool):
        if not self.quick_set_smart(bool(on)):
            is_curve = isinstance(self._observed_cooling, tuple) and len(self._observed_cooling) > 2 and self._observed_cooling[2] == 'curve'
            if hasattr(self, 'tgl_smart_brb03'):
                self.tgl_smart_brb03.blockSignals(True)
                self.tgl_smart_brb03.setChecked(bool(is_curve))
                self.tgl_smart_brb03.blockSignals(False)

    def _active_profile_name(self) -> str:
        name = self.curve_profile_combo.currentText() if hasattr(self, 'curve_profile_combo') else ''
        return str(name or getattr(self.worker.config, 'brb03_curve_active', '默认') or '默认').strip() or '默认'

    def edit_curve_plan(self):
        if not self.curve_plan_button.isEnabled():
            return
        observed = self._observed_cooling
        config = self.worker.config
        active = self._active_profile_name()
        saved_plan = (
            list(self._draft_curve_plan)
            if self._draft_curve_plan is not None
            else resolve_brb03_curve_plan(config, active)
        )
        dialog = Brb03CurvePlanDialog(
            self.points(), saved_plan,
            dark=self.fan_graph.dark, accent=self.fan_graph.accent,
            percent=self.fan_graph.percent, parent=self.fan_section.window(),
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if not self.curve_plan_button.isEnabled() or self._observed_cooling != observed:
                self.fan_status.setText('设备档位或曲线已更新，请重新打开 19 点温控方案。')
                return
            self._draft_curve_plan = list(dialog.rpms)
            profiles = getattr(config, 'brb03_curve_profiles', None) or {}
            if active != '默认' and active in profiles:
                updated = dict(profiles)
                entry = dict(updated[active])
                entry['plan'] = list(dialog.rpms)
                updated[active] = entry
                config.brb03_curve_profiles = updated
                config.save()
                self._sync_engine_config({'brb03_curve_profiles': config.brb03_curve_profiles})
            else:
                config.brb03_curve_plan = list(dialog.rpms)
                config.save()
                self._sync_engine_config({'brb03_curve_plan': config.brb03_curve_plan})
            self.load_points(dialog.fitted)
            self.sync()
            self.fan_status.setText(
                f'四点草稿已填入，预计最大差值 {dialog.error} RPM。点「应用智享曲线」写入。')
        finally:
            dialog.deleteLater()

    def set_status(self, text):
        for label in (self.status, self.fan_status, self.light_status):
            label.setText(text)

    def _button(self, row, title, action, *, primary: bool = False):
        button = QPushButton(title)
        if primary:
            button.setObjectName('Primary')
            button.setMinimumWidth(96)
            button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(action)
        self.buttons.append(button)
        row.addWidget(button)

    def _apply_color_button(self, key: str):
        btn = self.color_buttons.get(key)
        rgb = self.colors.get(key)
        if btn is None or rgb is None:
            return
        btn.setText(QColor(*rgb).name().upper())
        btn.setIcon(_color_swatch_icon(rgb))
        if len(self.colors) == 3:
            self._update_light_preview()

    def _update_light_preview(self):
        self.light_preview.set_zones(
            preset=self.preset.currentData() or 1, speed=self.rgb_speed.value(),
            brightness=self.brightness['rgb_effect'].value(), color=self.colors['rgb_effect'],
            color_mode=self.rgb_color_mode.currentData(), audio_sens=self.audio_sens.currentData(),
            rgb_on=self._rgb_confirmed is None or bool(self.rgb_on.isChecked()),
            logo_mode=self.logo_mode.currentData(), logo_speed=self.logo_speed.value(),
            logo_brightness=self.brightness['decorative'].value(), logo_color=self.colors['decorative'],
            slot=self.slot.currentData() or 0, gear_cycle_speed=self.gear_cycle_speed.value(),
            gear_brightness=self.brightness['gear_light'].value(), gear_color=self.colors['gear_light'],
        )

    def _toggle_rgb(self, on):
        if self._rgb_confirmed is None or not self.submit('rgb_switch', on=on):
            self.rgb_on.setChecked(bool(self._rgb_confirmed))
        self._update_light_preview()

    def _toggle_fan_switch(self, on):
        if not self.loaded or not self.enable.isChecked() or not self.submit('fan_switch', on=bool(on)):
            self.fan_switch_toggle.setChecked(bool(self._fan_on_confirmed))

    def _toggle_scene_lock(self, on):
        if not self.loaded or not self.enable.isChecked() or not self.submit('scene_lock', locked=bool(on)):
            self.scene_lock_toggle.setChecked(bool(self._scene_lock_confirmed))

    def choose_color(self, key):
        c = QColorDialog.getColor(QColor(*self.colors[key]), self, '选择灯光颜色')
        if c.isValid():
            self.colors[key] = (c.red(), c.green(), c.blue())
            self._apply_color_button(key)

    def apply_light(self,key):
        data={'brightness':self.brightness[key].value(),'rgb':self.colors[key]}
        if key=='rgb_effect':
            preset_id = self.preset.currentData()
            data['preset'] = preset_id
            spec = strip_spec(preset_id or 4)
            if spec['force_single_color']:
                if (getattr(self, '_observed_rgb_color_mode', None) in (1, 0x0A)
                        or getattr(self, '_rgb_color_mode_dirty', False)):
                    data['color_mode'] = 1
            elif spec['supports_color_mode'] and hasattr(self, 'rgb_color_mode') and (
                getattr(self, '_rgb_color_mode_dirty', False)
                or getattr(self, '_observed_rgb_color_mode', None) in (1, 0x0A)
            ):
                data['color_mode'] = self.rgb_color_mode.currentData()
            if spec['period_range'] is not None and hasattr(self, 'rgb_speed') and (
                getattr(self, '_rgb_speed_dirty', False)
                or (isinstance(getattr(self, '_observed_rgb_speed', None), int) and 250 <= self._observed_rgb_speed <= 15000)
            ):
                data['speed'] = self.rgb_speed.value()
        if key=='gear_light':
            slot_idx = self.slot.currentData()
            data['slot'] = slot_idx
            if slot_idx == 3 and hasattr(self, 'gear_cycle_speed') and (
                getattr(self, '_gear_cycle_speed_dirty', False)
                or (isinstance(getattr(self, '_observed_gear_cycle_speed', None), int)
                    and 2000 <= self._observed_gear_cycle_speed <= 15000)
            ):
                data['speed'] = self.gear_cycle_speed.value()
        if key=='decorative':
            mode_val = self.logo_mode.currentData()
            data.update(group=self.logo_group.currentData(),slot=self.logo_slot.currentIndex(),mode=mode_val)
            lspec = logo_spec(0 if mode_val is None else mode_val)
            if lspec['period_range'] is not None:
                data['speed'] = self.logo_speed.value()
            key='logo_profile'
        self.submit(key,**data)

    def _sync_rgb_preset_controls(self):
        preset = self.preset.currentData() or 4
        spec = strip_spec(preset)
        if hasattr(self, 'rgb_audio_sens_row'):
            self.rgb_audio_sens_row.setVisible(preset == 7)
        if hasattr(self, 'rgb_color_mode_row'):
            self.rgb_color_mode_row.setVisible(spec['supports_color_mode'])
        color_row = getattr(self, 'color_rows', {}).get('rgb_effect')
        if color_row is not None:
            use_rgb = spec['supports_rgb'] and (spec['force_single_color'] or self.rgb_color_mode.currentData() == 1)
            color_row.setVisible(use_rgb)
        if hasattr(self, 'rgb_speed_row'):
            rng = spec['period_range']
            self.rgb_speed_row.setVisible(rng is not None)
            if rng is not None:
                lo, default, hi = rng
                self.rgb_speed.blockSignals(True)
                self.rgb_speed.setRange(lo, hi)
                cur = self.rgb_speed.value()
                if cur < lo or cur > hi:
                    self.rgb_speed.setValue(default)
                self.rgb_speed.blockSignals(False)
                self.rgb_speed_label.setText(str(self.rgb_speed.value()))

    def _sync_logo_mode_controls(self):
        mode = self.logo_mode.currentData()
        spec = logo_spec(0 if mode is None else mode)
        color_row = getattr(self, 'color_rows', {}).get('decorative')
        if color_row is not None:
            color_row.setVisible(spec['supports_rgb'])
        if hasattr(self, 'logo_speed_row'):
            rng = spec['period_range']
            self.logo_speed_row.setVisible(rng is not None)
            if rng is not None:
                lo, default, hi = rng
                self.logo_speed.blockSignals(True)
                self.logo_speed.setRange(lo, hi)
                cur = self.logo_speed.value()
                if cur < lo or cur > hi:
                    self.logo_speed.setValue(default)
                self.logo_speed.blockSignals(False)
                self.logo_speed_label.setText(str(self.logo_speed.value()))

    def _enabled(self,on):
        self.worker.set_brb03_controls(on);self.sync()

    def _audio_sens_changed(self, _index: int):
        if not hasattr(self, 'audio_sens'):
            return
        val = str(self.audio_sens.currentData() or 'medium')
        cfg = getattr(self.worker, 'config', None)
        if cfg is not None:
            cfg.audio_sens = val
            if hasattr(cfg, 'save'):
                cfg.save()
        if hasattr(self.worker, 'set_audio_sensitivity'):
            self.worker.set_audio_sensitivity(val)

    def read_rgb_preset(self,*_):
        self.sync()
        if self.connected and self.loaded and not self.busy:self.submit('read_rgb_preset',preset=self.preset.currentData())

    def _reset_fan_drafts(self):
        self._fixed_preset_gear = None
        self._curve_loaded = False
        with QSignalBlocker(self.curve_source):
            self.curve_source.setCurrentIndex(-1)

    def read_fan_preset(self, *_):
        gear = self.gear.currentData()
        self._reset_fan_drafts()
        self.refresh_graph()
        self.sync()
        if self.connected and self.loaded and not self.busy:
            if gear == 4:
                self.submit('curve_preset')
            elif gear in (1, 2, 3):
                self.submit('fixed_preset', gear=gear)

    @staticmethod
    def _logo_slot_names(group):
        if group == 0:
            return ('常态', '负载', '峰值')
        if group == 1:
            return ('固定转速', '温控曲线')
        return GEAR_NAMES

    def logo_group_changed(self,*_):
        self.logo_slot.blockSignals(True);self.logo_slot.clear()
        for name in self._logo_slot_names(self.logo_group.currentData()):self.logo_slot.addItem(name)
        self.logo_slot.blockSignals(False);self.read_logo()

    def read_logo(self,*_):
        if self.connected and self.loaded and not self.busy:self.submit('read_logo',group=self.logo_group.currentData(),slot=self.logo_slot.currentIndex())

    def _sync_gear_cycle_row(self):
        if hasattr(self, 'gear_cycle_speed_row'):
            self.gear_cycle_speed_row.setVisible(self.slot.currentData() == 3)

    def read_gear_light(self,*_):
        self._sync_gear_cycle_row()
        if self.connected and self.loaded and not self.busy:self.submit('read_gear_light',slot=self.slot.currentData())

    def points(self):return [[t.value(),r.value()] for t,r in self.curve_spins]
    def graph_changed(self,points):
        self.load_points(points);self.sync()
    def load_points(self,points):
        for (temp,speed),(t,r) in zip(self.curve_spins,points):
            for widget,value in ((temp,t),(speed,r)):
                widget.blockSignals(True);widget.setValue(value);widget.blockSignals(False)
        self._curve_loaded=True;self.refresh_graph()
    def load_curve(self, cooling):
        self.curve_source.setCurrentIndex(self.curve_source.findData(cooling.get('index')))
        self.load_points(cooling['curve'])

    def draft_changed(self,*_):self.refresh_graph();self.sync()

    def _sync_engine_config(self, patch: dict):
        sync_fn = getattr(self.worker, 'sync_config_patch', None)
        if callable(sync_fn):
            try:
                sync_fn(patch)
            except Exception:
                pass

    def reload_curve_profiles(self):
        cfg = self.worker.config
        names = list_brb03_profile_names(cfg)
        active = str(getattr(cfg, 'brb03_curve_active', '默认') or '默认')
        if active not in names:
            active = '默认'
        with QSignalBlocker(self.curve_profile_combo):
            self.curve_profile_combo.clear()
            for nm in names:
                self.curve_profile_combo.addItem(nm, nm)
            idx = self.curve_profile_combo.findText(active)
            self.curve_profile_combo.setCurrentIndex(max(0, idx))
        self._draft_curve_plan = resolve_brb03_curve_plan(cfg, active)
        self._reload_scene_scheme_combos(names)

    def _reload_scene_scheme_combos(self, names: list[str] | None = None):
        cfg = self.worker.config
        profile_names = names if names is not None else list_brb03_profile_names(cfg)
        profs = list(getattr(cfg, 'scene_profiles', None) or [])
        for idx, row in enumerate(getattr(self, 'scene_edits', ())):
            cb_scheme = row[3]
            cur_val = str((profs[idx] if idx < len(profs) else {}).get('scheme', '') or '')
            with QSignalBlocker(cb_scheme):
                cb_scheme.clear()
                cb_scheme.addItem('(方案不变)', '')
                for nm in profile_names:
                    cb_scheme.addItem(nm, nm)
                found = cb_scheme.findData(cur_val)
                cb_scheme.setCurrentIndex(max(0, found))

    def _current_curve_draft(self) -> tuple[list[list[int]], int]:
        if self._curve_loaded:
            pts = self.points()
            src = self.curve_source.currentData()
            return pts, (1 if src == 1 else 0)
        return resolve_brb03_curve_profile(self.worker.config, self.curve_profile_combo.currentText())

    def _show_curve_draft(self, points, source: int, *, hint: str = ''):
        with QSignalBlocker(self.gear):
            self.gear.setCurrentIndex(3)
        with QSignalBlocker(self.curve_source):
            self.curve_source.setCurrentIndex(max(0, self.curve_source.findData(1 if source == 1 else 0)))
        self.load_points(points)
        self.sync()
        if hint:
            self.lbl_curve_tool_hint.setText(hint)

    def switch_curve_profile(self, name: str):
        clean = str(name or '').strip()
        if not clean:
            return
        cfg = self.worker.config
        pts, src = resolve_brb03_curve_profile(cfg, clean)
        self._draft_curve_plan = resolve_brb03_curve_plan(cfg, clean)
        cfg.brb03_curve_active = clean
        if hasattr(cfg, 'save'):
            cfg.save()
        self._sync_engine_config({'brb03_curve_active': cfg.brb03_curve_active})
        self._show_curve_draft(pts, src, hint=f'已加载方案「{clean}」，点击「应用智享曲线」生效')

    def apply_curve_profile_by_name(self, name: str, *, apply_now: bool = False) -> bool:
        clean = str(name or '').strip()
        if not clean:
            return False
        cfg = self.worker.config
        if clean != '默认' and clean not in (getattr(cfg, 'brb03_curve_profiles', None) or {}):
            return False
        pts, src = resolve_brb03_curve_profile(cfg, clean)
        self._draft_curve_plan = resolve_brb03_curve_plan(cfg, clean)
        cfg.brb03_curve_active = clean
        if hasattr(cfg, 'save'):
            cfg.save()
        self.reload_curve_profiles()
        self._show_curve_draft(pts, src, hint=f'已切换至方案「{clean}」')
        if apply_now and self.connected and not self.busy:
            return self.quick_switch_gear(4)
        return True

    def new_curve_profile(self, name: str | None = None) -> bool:
        if name is None:
            text, ok = QInputDialog.getText(self, '新建 BRB03 曲线方案', '请输入新方案名称：')
            if not ok or not text.strip():
                return False
            name = text.strip()
        pts, src = self._current_curve_draft()
        cfg = self.worker.config
        plan = (
            list(self._draft_curve_plan)
            if self._draft_curve_plan is not None
            else resolve_brb03_curve_plan(cfg, self._active_profile_name())
        )
        saved = save_brb03_profile(cfg, name, pts, src, plan)
        self._sync_engine_config({
            'brb03_curve_profiles': cfg.brb03_curve_profiles,
            'brb03_curve_active': cfg.brb03_curve_active,
        })
        self.reload_curve_profiles()
        self._show_curve_draft(pts, src, hint=f'已新建方案「{saved}」')
        self.sync()
        return True

    def save_current_curve_profile(self) -> str:
        active = self.curve_profile_combo.currentText() or '默认'
        pts, src = self._current_curve_draft()
        cfg = self.worker.config
        plan = (
            list(self._draft_curve_plan)
            if self._draft_curve_plan is not None
            else resolve_brb03_curve_plan(cfg, active)
        )
        saved = save_brb03_profile(cfg, active, pts, src, plan)
        self._sync_engine_config({
            'brb03_curve_profiles': cfg.brb03_curve_profiles,
            'brb03_curve_active': cfg.brb03_curve_active,
            'brb03_default_curve': cfg.brb03_default_curve,
            'brb03_default_curve_source': cfg.brb03_default_curve_source,
            'brb03_curve_plan': cfg.brb03_curve_plan,
        })
        self.reload_curve_profiles()
        self.lbl_curve_tool_hint.setText(f'已保存方案「{saved}」')
        return saved

    def delete_current_curve_profile(self) -> bool:
        active = self.curve_profile_combo.currentText() or '默认'
        cfg = self.worker.config
        if not delete_brb03_profile(cfg, active):
            return False
        for scene in getattr(cfg, 'scene_profiles', ()) or ():
            if isinstance(scene, dict) and scene.get('scheme') == active:
                scene['scheme'] = ''
        if hasattr(cfg, 'save'):
            cfg.save()
        self._sync_engine_config({
            'brb03_curve_profiles': cfg.brb03_curve_profiles,
            'brb03_curve_active': cfg.brb03_curve_active,
            'scene_profiles': cfg.scene_profiles,
        })
        self.reload_curve_profiles()
        pts, src = resolve_brb03_curve_profile(cfg, '默认')
        self._draft_curve_plan = resolve_brb03_curve_plan(cfg, '默认')
        self._show_curve_draft(pts, src, hint=f'已删除方案「{active}」，已切回「默认」')
        self.sync()
        return True

    def reset_curve_draft(self):
        pts = [list(pt) for pt in DEFAULT_BRB03_CURVE]
        self._draft_curve_plan = []
        self._show_curve_draft(pts, 0, hint='已恢复默认四点草稿，点击「应用智享曲线」写入设备')

    def copy_share_code(self) -> str:
        pts, src = self._current_curve_draft()
        name = self.curve_profile_combo.currentText() or '默认'
        code = encode_brb03_share_code(name, pts, src)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(code)
            self.btn_share_code.trigger_copied()
        self.lbl_curve_tool_hint.setText(f'已复制「{name}」分享码（4 点，可与 Pro 互通）')
        return code

    def import_share_code(self, raw_code: str | None = None) -> bool:
        text = raw_code
        if text is None:
            prefill = ''
            cb = QApplication.clipboard()
            if cb is not None:
                clip = (cb.text() or '').strip()
                if clip.startswith('ALP1:'):
                    prefill = clip
            value, ok = QInputDialog.getText(
                self,
                '导入风扇曲线分享码',
                '请粘贴 ALP1: 开头的曲线分享码（支持 Pro/BRB03 互通）：',
                QLineEdit.Normal,
                prefill,
            )
            if not ok:
                return False
            text = value
        try:
            decoded = decode_brb03_share_code(text)
        except ValueError as exc:
            self.lbl_curve_tool_hint.setText(f'导入失败：{exc}')
            if raw_code is None:
                QMessageBox.warning(self, '导入分享码失败', str(exc))
            return False
        cfg = self.worker.config
        existing = getattr(cfg, 'brb03_curve_profiles', None) or {}
        base = decoded['name'] or '导入方案'
        cand = base
        idx = 1
        while cand == '默认' or cand in existing:
            suffix = '(导入)' if idx == 1 else f'(导入{idx})'
            cand = f'{base[: max(1, 24 - len(suffix))]}{suffix}'
            idx += 1
        saved = save_brb03_profile(cfg, cand, decoded['points'], decoded['source'])
        self._draft_curve_plan = []
        self._sync_engine_config({
            'brb03_curve_profiles': cfg.brb03_curve_profiles,
            'brb03_curve_active': cfg.brb03_curve_active,
        })
        self.reload_curve_profiles()
        self._show_curve_draft(
            decoded['points'],
            decoded['source'],
            hint=f'已导入方案「{saved}」（来自 {decoded["origin_model"]}，已自动拟合为 BRB03 4 点）',
        )
        self.sync()
        return True

    def resonance_dialog(self):
        cfg = self.worker.config
        dlg = QDialog(self)
        dlg.setWindowTitle('风扇共振区间避让 (BRB03)')
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)
        desc = QLabel('设置产生异响或共振的转速区间，确定后将四点曲线落入该区间的点位向两侧移出。')
        desc.setWordWrap(True)
        lay.addWidget(desc)
        form = QHBoxLayout()
        sp_min = QSpinBox()
        sp_min.setRange(MIN_RPM, MAX_RPM - 50)
        sp_min.setSingleStep(50)
        sp_min.setSuffix(' RPM')
        cur_min = int(getattr(cfg, 'resonance_avoid_min', 0) or 0)
        sp_min.setValue(max(MIN_RPM, min(MAX_RPM - 50, cur_min)) if cur_min >= MIN_RPM else 2200)
        sp_max = QSpinBox()
        sp_max.setRange(MIN_RPM + 50, MAX_RPM)
        sp_max.setSingleStep(50)
        sp_max.setSuffix(' RPM')
        cur_max = int(getattr(cfg, 'resonance_avoid_max', 0) or 0)
        sp_max.setValue(max(MIN_RPM + 50, min(MAX_RPM, cur_max)) if cur_max >= MIN_RPM + 50 else 2600)
        form.addWidget(QLabel('下限'))
        form.addWidget(sp_min)
        form.addWidget(QLabel('上限'))
        form.addWidget(sp_max)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        try:
            if dlg.exec() == QDialog.Accepted:
                self.apply_resonance_band(sp_min.value(), sp_max.value())
        finally:
            dlg.deleteLater()

    def apply_resonance_band(self, low_rpm: int, high_rpm: int) -> int:
        low, high = sorted((int(low_rpm), int(high_rpm)))
        low = max(MIN_RPM, min(MAX_RPM - 50, low))
        high = max(low + 50, min(MAX_RPM, high))
        cfg = self.worker.config
        cfg.resonance_avoid_min = low
        cfg.resonance_avoid_max = high
        pts, src = self._current_curve_draft()
        new_pts, changed = apply_resonance_to_brb03_points(pts, low, high)
        if hasattr(cfg, 'save'):
            cfg.save()
        self._sync_engine_config({'resonance_avoid_min': low, 'resonance_avoid_max': high})
        self._show_curve_draft(new_pts, src, hint=f'已避开 {low}–{high} RPM 共振区间（调整 {changed} 点）')
        return changed

    def _scene_enabled_changed(self, on: bool):
        cfg = self.worker.config
        cfg.scene_enabled = bool(on)
        if hasattr(cfg, 'save'):
            cfg.save()
        self._sync_engine_config({'scene_enabled': cfg.scene_enabled})

    def _scene_row_changed(self, row_idx: int, key: str, value):
        cfg = self.worker.config
        profs = list(getattr(cfg, 'scene_profiles', None) or [])
        while len(profs) <= row_idx:
            profs.append({'name': f'配置{chr(65 + len(profs))}', 'enabled': False, 'rpm': 0, 'scheme': '', 'light_mode': -1, 'processes': []})
        profs[row_idx] = dict(profs[row_idx])
        profs[row_idx][key] = value
        cfg.scene_profiles = profs
        if hasattr(cfg, 'save'):
            cfg.save()
        self._sync_engine_config({'scene_profiles': cfg.scene_profiles})

    def quick_switch_gear(self, gear: int) -> bool:
        try:
            g = int(gear)
        except (TypeError, ValueError):
            return False
        if g not in (1, 2, 3, 4) or not self.connected or self.busy:
            return False
        selector = getattr(self.worker, 'select_brb03_gear', None)
        if callable(selector):
            return bool(selector(g))
        cfg = self.worker.config
        if getattr(self.worker.device, 'allow_controls', False) is not True:
            self.worker.set_brb03_controls(True)
        if g == 4:
            pts, src = resolve_brb03_curve_profile(cfg)
            return self.submit('curve', points=pts, temperature_source=src)
        cfg.brb03_last_fixed_gear = g
        if hasattr(cfg, 'save'):
            cfg.save()
        rpm = resolve_brb03_fixed_rpm(cfg, g, getattr(self.worker.device, 'last_cooling', None))
        return self.submit('fixed', gear=g, rpm=rpm)

    def quick_set_smart(self, on: bool) -> bool:
        target = 4 if on else int(getattr(self.worker.config, 'brb03_last_fixed_gear', 2) or 2)
        if target not in (1, 2, 3, 4):
            target = 2
        return self.quick_switch_gear(target)

    def refresh_graph(self):
        gear = self.gear.currentData()
        cooling = getattr(getattr(self.worker, 'device', None), 'last_cooling', None)
        with QSignalBlocker(self.gear_quick_group):
            for idx, btn in enumerate(self.gear_quick_btns):
                sub = '温控曲线' if idx == 3 else f'{resolve_brb03_fixed_rpm(self.worker.config, idx + 1, cooling)} RPM'
                with QSignalBlocker(btn):
                    btn.setText(f'{GEAR_NAMES[idx]}\n{sub}')
                    btn.setChecked(self.gear.currentIndex() == idx)
        self.gear_quick_slide.refresh_selection()
        curve = gear == 4
        fixed = gear in (1, 2, 3)
        self.curve_box.setVisible(curve)
        self.curve_plan_button.setVisible(curve)
        self.manual_panel.setVisible(fixed)
        actions = self.manual_actions if fixed else self.curve_actions
        if actions.indexOf(self.fan_actions) < 0:
            actions.addWidget(self.fan_actions)
            self.fan_actions.show()
        self.rpm.setVisible(fixed and self._fixed_preset_gear == gear)
        self._sync_manual_selection()
        if curve and self._curve_loaded:
            points = self.points()
        elif fixed and self._fixed_preset_gear == gear:
            points = [[0, self.rpm.value()], [110, self.rpm.value()]]
        else:
            points = []
        self.fan_graph.set_points(points, editable=self.buttons[0].isEnabled())
        self.buttons[0].setText('应用智享曲线' if curve else '应用转速')
    def graph_unit_changed(self, _index):
        percent = bool(self.graph_unit.currentData())
        self.fan_graph.set_percent(percent)
        self.worker.config.brb03_fan_percent = percent
        self.worker.config.save()

    def temperature_feed_changed(self,on):
        self.worker.config.brb03_curve_temperature=bool(on);self.worker.config.save()
    def apply_fan(self):
        if not self.buttons[0].isEnabled():
            return
        if self.gear.currentData() == 4:
            if self.curve_valid():
                self.submit('curve', points=self.points(), temperature_source=self.curve_source.currentData())
        else:
            self.submit('fixed',gear=self.gear.currentData(),rpm=self.rpm.value())
    def update_device_state(self, cooling, *, reload_editor=False):
        c = cooling or {}
        rpm, level, mode = c.get('rpm'), c.get('level'), c.get('mode')
        state = gear_state(level)
        legacy_fixed = (type(rpm) is int and 0 <= rpm <= MAX_RPM
                        and state['level'] is not None and c.get('format') != 'unparsed')
        self._cooling_known = recognized(c) or legacy_fixed
        if mode is None and legacy_fixed:
            mode = 'fixed'
        matching = ((level in (1, 2, 3) and mode == 'fixed')
                    or (level == 4 and mode == 'curve'))
        observed = (level, rpm, mode, c.get('index'), tuple(tuple(p) for p in c.get('curve') or []))
        if cooling and not self.busy and (reload_editor or observed != self._observed_cooling):
            self._observed_cooling = observed
            self._reset_fan_drafts()
            # BRB03 can report a new gear with the previous cooling form. Keep
            # that readback in the chart, but don't seed another gear's draft from it.
            with QSignalBlocker(self.gear):
                self.gear.setCurrentIndex(level - 1 if matching else -1)
            if matching and mode == 'curve':
                self.load_curve(c)
            elif matching:
                self.load_fixed_preset(level, rpm)
            self.refresh_graph()
            self.sync()
        if self._usb_high_gear_pending and not self.busy:
            elapsed = time.monotonic() - self._usb_high_gear_ts
            conn = str(getattr(self.worker.device, 'conn_type', '') or '').lower()
            if elapsed <= 8.0 and conn == 'usb' and level == 1:
                self._usb_high_gear_pending = False
                notice = '检测到 USB 切入强效/智享后自动回落低噪档，通常为电脑 USB 口供电不足；高档位请改接独立供电或使用蓝牙。'
                self._usb_power_drop_notice = notice
                self.fan_status.setText(notice)
            elif elapsed > 8.0 or level in (3, 4):
                self._usb_high_gear_pending = False
        led_text = '三灯彩色循环' if state['rainbow'] else f"亮{state['led_count']}颗"
        description = f"当前机身档位：{state['name']} · {led_text}"
        if state['level'] is not None and mode in ('fixed', 'curve'):
            description += ' · 设备回读：' + (f'固定转速 {rpm} RPM' if mode == 'fixed' else '温控曲线')
            if level == 4 and mode == 'fixed':
                description += '（物理按键切入智享默认走固定高速档；点「应用智享曲线」可恢复曲线控速）'
            elif not matching:
                description += '。档位与回读类型不一致；请选择要编辑的档位，读取预设。'
        self.gear_state_label.setText(description)
        self.indicator.setText('BLACKSHARK  ' + ' '.join('●' if i < state['led_count'] else '○' for i in range(3)))
        if hasattr(self, 'tgl_smart_brb03'):
            self.tgl_smart_brb03.blockSignals(True)
            self.tgl_smart_brb03.setChecked(mode == 'curve')
            self.tgl_smart_brb03.blockSignals(False)
        self._update_telemetry(cooling, getattr(self.worker, '_last_status', None) or {})

    def on_device_status(self, status):
        if self.connected:
            self._update_telemetry(self.worker.device.last_cooling, status)
            if status.get('power_good') is False:
                self.fan_status.setText('⚡ 设备报告供电不足（0x06 power_good=0）：强效/智享档将被固件自动降回低噪档，请换独立供电')
            elif status.get('status_byte') == 0 and status.get('rpm') == 0:
                self.fan_status.setText('设备处于运行状态机待机/停机态（0x06 status=0）；实时转速为 0 RPM')

    def _update_telemetry(self, cooling, status):
        from .pages import _gpu_read_disabled, _gpu_source_hint
        cpu, gpu = self.worker.temps.snapshot()
        rpm = status.get('rpm') if self.connected and not status.get('stale') else None
        gpu_source = getattr(self.worker.temps, 'gpu_temp_source', None)
        cfg = getattr(self.worker, 'config', None)
        disabled = _gpu_read_disabled(gpu_source, cfg)
        self.live_temperatures.setToolTip(_gpu_source_hint(gpu_source, cfg) if disabled else '')
        cpu_text=f'{cpu:.0f}' if isinstance(cpu,(int,float)) and cpu>0 else '--'
        if disabled:
            gpu_text = '已关闭'
        elif isinstance(gpu,(int,float)) and gpu>0:
            gpu_text = f'{gpu:.0f} °C'
        elif gpu_source == GPU_STATE_NOT_POLLED:
            gpu_text = '休眠中'
        else:
            gpu_text = '-- °C'
        self.live_temperatures.setText(f'电脑温度：CPU {cpu_text} °C / GPU {gpu_text} · 实际转速 {rpm if rpm is not None else "--"} RPM')
        c = cooling or {}
        points = c.get('curve') if c.get('mode') == 'curve' else None
        if points:
            cpu_rpm = estimate_rpm(points, cpu)
            gpu_rpm = estimate_rpm(points, gpu)
            source = c.get('temperature_source')
            source_text = f'设备回读温源：{source or "未知"}'
            extra = ''
            if source == 'GPU' and gpu_source == GPU_STATE_NOT_POLLED:
                extra = _gpu_source_hint(gpu_source, cfg) if disabled else '（独显休眠保护中，GPU 唤醒后自动恢复或在「关于」页切始终读取）'
            self.curve_estimate.setText(
                f'{source_text} · 曲线估算：CPU {cpu_rpm if cpu_rpm is not None else "—"} RPM'
                f' / GPU {gpu_rpm if gpu_rpm is not None else "—"} RPM{extra}')
        self.curve_estimate.setVisible(bool(points))
        self.fan_graph.set_readback(cooling, cpu, gpu)

    def set_connected(self,on):
        if bool(on) != self.connected:
            self.loaded = False
            self._observed_cooling = None
            self._cooling_known = False
            self._usb_high_gear_pending = False
            self._reset_fan_drafts()
            previous = self.gear.blockSignals(True)
            self.gear.setCurrentIndex(-1)
            self.gear.blockSignals(previous)
            self.refresh_graph()
        self.connected=bool(on)
        if not self.connected:
            self.curve_source.setCurrentIndex(-1)
            self._rgb_confirmed = None
            self.rgb_on.setChecked(False)
            self._fan_on_confirmed = True
            self._scene_lock_confirmed = False
            self.fan_switch_toggle.setChecked(True)
            self.scene_lock_toggle.setChecked(False)
            self.fan_graph.set_readback(None, None, None)
            self.live_temperatures.clear()
            self.curve_estimate.hide()
        if self.integrated and self.connected and getattr(self.worker.device,'allow_controls',False) is not True:
            self.worker.set_brb03_controls(True)
        self.enable.blockSignals(True);self.enable.setChecked(getattr(self.worker.device,'allow_controls',False) is True);self.enable.blockSignals(False);self.sync()

    @staticmethod
    def _restore_scroll_position(bar, value):
        bar.setValue(value)
        user_scrolled = False

        def on_scroll_action(_action):
            nonlocal user_scrolled
            user_scrolled = True

        def restore_after_layout():
            QObject.disconnect(connection)
            if not user_scrolled and not bar.isSliderDown():
                bar.setValue(value)

        connection = bar.actionTriggered.connect(on_scroll_action)
        # Bind the callback to the scrollbar's lifetime, including page teardown.
        QTimer.singleShot(0, bar, restore_after_layout)

    def sync(self):
        ready=self.connected and not self.busy
        scroll_positions = {}
        focus = QApplication.focusWidget()
        for section in (self.light_section, self.fan_section):
            parent = section.parentWidget()
            while parent is not None and not isinstance(parent, QScrollArea):
                parent = parent.parentWidget()
            if parent is not None:
                bar = parent.verticalScrollBar()
                scroll_positions[bar] = bar.value()
        if focus is not None:
            in_controls = self.isAncestorOf(focus) or any(
                section.isAncestorOf(focus) for section in (self.light_section, self.fan_section)
            )
            if (not ready and in_controls) or (
                focus in self.buttons and (not self.loaded or not self.enable.isChecked())
            ):
                focus.clearFocus()
        self.refresh.setEnabled(ready);self.enable.setEnabled(ready);self.temperature_feed.setEnabled(ready)
        if hasattr(self, 'btn_ext_status'):
            self.btn_ext_status.setEnabled(ready)
        for b in self.buttons:b.setEnabled(ready and self.loaded and self.enable.isChecked())
        gear = self.gear.currentData()
        fan_ready = ready and self.loaded and self._cooling_known
        fixed_ready = fan_ready and gear in (1, 2, 3) and self._fixed_preset_gear == gear
        curve_ready = fan_ready and gear == 4 and self.curve_valid()
        self.buttons[0].setEnabled(self.enable.isChecked() and (fixed_ready or curve_ready))
        self.curve_plan_button.setEnabled(curve_ready)
        self.manual_panel.setEnabled(fixed_ready)
        self.buttons[3].setEnabled(diagnostics.BRB03_LOGO_WRITES_ENABLED and ready and self.loaded
                                   and self.enable.isChecked() and self.logo_mode.currentData() is not None)
        for btn in getattr(self, 'gear_quick_btns', ()):
            btn.setEnabled(ready and self.loaded)
        if hasattr(self, 'tgl_smart_brb03'):
            self.tgl_smart_brb03.setEnabled(ready and self.loaded)
        if hasattr(self, 'curve_profile_combo'):
            self.curve_profile_combo.setEnabled(not self.busy)
            self.btn_curve_new.setEnabled(not self.busy)
            self.btn_curve_save.setEnabled(not self.busy)
            self.btn_curve_del.setEnabled(not self.busy and self.curve_profile_combo.currentText() != '默认')
            self.btn_curve_reset.setEnabled(not self.busy)
            self.btn_share_code.setEnabled(not self.busy)
            self.btn_import_code.setEnabled(not self.busy)
            self.btn_resonance.setEnabled(not self.busy)
        for w in (self.gear,self.rpm,self.preset,self.slot,self.logo_group,self.logo_slot,self.logo_mode,*self.brightness.values(),*self.color_buttons.values(),self.smart,self.power):w.setEnabled(ready and self.loaded)
        for sw_w in (getattr(self, 'fan_switch_toggle', None), getattr(self, 'scene_lock_toggle', None)):
            if sw_w is not None:
                sw_w.setEnabled(ready and self.loaded and self.enable.isChecked())
        if hasattr(self, 'gear_cycle_speed'):
            self.gear_cycle_speed.setEnabled(ready and self.loaded)
        self._sync_gear_cycle_row()
        if hasattr(self, 'audio_sens'):
            self.audio_sens.setEnabled(ready and self.loaded and self.preset.currentData() == 7)
        for extra_w in (getattr(self, 'rgb_color_mode', None), getattr(self, 'rgb_speed', None)):
            if extra_w is not None:
                extra_w.setEnabled(ready and self.loaded)
        if hasattr(self, 'logo_speed'):
            self.logo_speed.setEnabled(ready and self.loaded and diagnostics.BRB03_LOGO_WRITES_ENABLED)
        self._sync_rgb_preset_controls()
        self._sync_logo_mode_controls()
        if not diagnostics.BRB03_LOGO_WRITES_ENABLED:
            self.logo_mode.setEnabled(False)
            self.brightness['decorative'].setEnabled(False)
            self.color_buttons['decorative'].setEnabled(False)
        self.rgb_on.setEnabled(ready and self.loaded and self.enable.isChecked() and self._rgb_confirmed is not None)
        self._update_light_preview()
        self.light_refresh.setEnabled(ready)
        self.rpm.setEnabled(fixed_ready)
        self.curve_source.setEnabled(ready and self.loaded and self._curve_loaded)
        for pair in self.curve_spins:
            for widget in pair:widget.setEnabled(ready and self.loaded and self._curve_loaded)
        self.fan_graph.set_editable(self.buttons[0].isEnabled())
        for bar, value in scroll_positions.items():
            self._restore_scroll_position(bar, value)

    def curve_valid(self):
        source = self.curve_source.currentData()
        if not self._curve_loaded or source not in CURVE_TEMPERATURE_SOURCES:
            return False
        from brb02.brb03_protocol import cooling_curve
        try:
            cooling_curve(source, self.points(), gear=4)
        except ValueError:
            return False
        return True

    def submit(self,action,**values):
        if self.busy:
            return False
        if self.worker.request_brb03_control(action, values):
            conn = str(getattr(self.worker.device, 'conn_type', '') or '').lower()
            if conn == 'usb' and ((action == 'fixed' and values.get('gear') == 3) or action == 'curve'):
                self._usb_high_gear_ts = time.monotonic()
                self._usb_high_gear_pending = True
            elif action in ('fixed', 'curve'):
                self._usb_high_gear_pending = False
            self.busy = True
            self.set_status('读取或设置中…')
            self.sync()
            return True
        self.set_status('暂不能操作：请先连接并启用控制，或等待采集/查询结束')
        return False

    def finished(self,result):
        action = result.get('action')
        if not self.busy and not (
            (self.integrated and self.connected and action == 'refresh')
            or (self.connected and action == 'device_push')
        ):
            return
        if action != 'device_push':
            self.busy = False
        data=dict(result.get('snapshot',{}))
        if 'logo_profile' in data:data['decorative']=data['logo_profile']
        if result.get('action')=='refresh' and result.get('ok'):self.loaded=True
        cooling=data.get('cooling')
        if cooling:
            self.update_device_state(cooling, reload_editor=True)
        preset = data.get('fixed_preset') or {}
        gear = self.gear.currentData()
        rpm = preset.get('rpm')
        if result.get('ok') and preset and preset.get('level') == gear:
            self.load_fixed_preset(gear, rpm)
            record_brb03_fixed_preset(self.worker.config, gear, rpm, save=True)
        if result.get('ok') and isinstance(cooling, dict) and cooling.get('mode') == 'fixed':
            if cooling.get('level') in (1, 2, 3) and isinstance(cooling.get('rpm'), int) and cooling['rpm'] > 0:
                record_brb03_fixed_preset(self.worker.config, cooling['level'], cooling['rpm'], save=True)
        if gear == 4 and result.get('ok') and data.get('curve_preset'):
            self.load_curve(data['curve_preset'])
        if result.get('ok') and result.get('action') in ('curve', 'curve_preset'):
            curve_src = data.get('curve_preset') or (cooling if isinstance(cooling, dict) and cooling.get('mode') == 'curve' else None)
            if isinstance(curve_src, dict) and curve_src.get('curve') and getattr(self.worker.config, 'brb03_curve_active', '默认') == '默认':
                self.worker.config.brb03_default_curve = [list(pt) for pt in curve_src['curve']]
                self.worker.config.brb03_default_curve_source = 1 if curve_src.get('index') == 1 else 0
                if hasattr(self.worker.config, 'save'):
                    self.worker.config.save()
        self.refresh_graph()
        gear_light=data.get('gear_light')
        if gear_light and (action != 'gear_light' or result.get('ok')):
            self.slot.blockSignals(True);self.slot.setCurrentIndex(gear_light['slot']);self.slot.blockSignals(False)
            self.brightness['gear_light'].setValue(gear_light['brightness']);self.colors['gear_light']=tuple(gear_light['rgb']);self._apply_color_button('gear_light')
            if hasattr(self, 'gear_cycle_speed') and isinstance(gear_light.get('speed'), int):
                g_spd = gear_light['speed']
                self._observed_gear_cycle_speed = g_spd
                clamped = max(self.gear_cycle_speed.minimum(), min(self.gear_cycle_speed.maximum(), g_spd))
                self.gear_cycle_speed.blockSignals(True)
                self.gear_cycle_speed.setValue(clamped)
                self.gear_cycle_speed.blockSignals(False)
                self.gear_cycle_speed_label.setText(f'{clamped / 1000:.1f} 秒/圈')
                self._gear_cycle_speed_dirty = False
            self._sync_gear_cycle_row()
        switches=data.get('switches')
        if switches:self.smart.setChecked(switches['smart_startstop']);self.power.setChecked(switches['power_on'])
        if 'fan_on' in data:
            self._fan_on_confirmed = bool(data['fan_on'])
            self.fan_switch_toggle.setChecked(self._fan_on_confirmed)
        elif action == 'fan_switch' and not result.get('ok'):
            self.fan_switch_toggle.setChecked(bool(self._fan_on_confirmed))
        if 'scene_lock' in data:
            self._scene_lock_confirmed = bool(data['scene_lock'])
            self.scene_lock_toggle.setChecked(self._scene_lock_confirmed)
        elif action == 'scene_lock' and not result.get('ok'):
            self.scene_lock_toggle.setChecked(bool(self._scene_lock_confirmed))
        if 'rgb_on' in data and self.connected:
            self._rgb_confirmed = bool(data['rgb_on'])
            self.rgb_on.setChecked(self._rgb_confirmed)
        elif result.get('action') == 'rgb_switch':
            self._rgb_confirmed = None
            self.rgb_on.setChecked(False)

        for key in ('rgb_effect','decorative'):
            if data.get(key) and (action not in ('rgb_effect', 'logo_profile', 'decorative') or result.get('ok')):
                self.brightness[key].setValue(data[key]['brightness']);self.colors[key]=tuple(data[key]['rgb'])
                self._apply_color_button(key)
                if key=='decorative':
                    item=data[key];self.logo_group.blockSignals(True);self.logo_slot.blockSignals(True);self.logo_mode.blockSignals(True)
                    group_val = item.get('group', 2)
                    grp_idx = self.logo_group.findData(group_val)
                    self.logo_group.setCurrentIndex(grp_idx if grp_idx >= 0 else 0);self.logo_slot.clear()
                    for name in self._logo_slot_names(group_val):self.logo_slot.addItem(name)
                    self.logo_slot.setCurrentIndex(item.get('slot',0));self.logo_mode.setCurrentIndex(self.logo_mode.findData(item.get('mode',0)))
                    self.logo_group.blockSignals(False);self.logo_slot.blockSignals(False);self.logo_mode.blockSignals(False)
                    self._sync_logo_mode_controls()
                    if hasattr(self, 'logo_speed') and isinstance(item.get('speed'), int):
                        lsp = item['speed']
                        self._observed_logo_speed = lsp
                        clamped = max(self.logo_speed.minimum(), min(self.logo_speed.maximum(), lsp))
                        self.logo_speed.blockSignals(True)
                        self.logo_speed.setValue(clamped)
                        self.logo_speed.blockSignals(False)
                        self.logo_speed_label.setText(str(clamped))
                        self._logo_speed_dirty = False
                if key == 'rgb_effect':
                    index = self.preset.findData(data[key]['effect'])
                    if index >= 0:
                        self.preset.blockSignals(True)
                        self.preset.setCurrentIndex(index)
                        self.preset.blockSignals(False)
                    if hasattr(self, 'rgb_color_mode') and 'color_mode' in data[key]:
                        cm_val = data[key]['color_mode']
                        self._observed_rgb_color_mode = cm_val
                        cm_idx = self.rgb_color_mode.findData(cm_val)
                        if cm_idx >= 0:
                            self.rgb_color_mode.blockSignals(True)
                            self.rgb_color_mode.setCurrentIndex(cm_idx)
                            self.rgb_color_mode.blockSignals(False)
                        self._rgb_color_mode_dirty = False
                    self._sync_rgb_preset_controls()
                    if hasattr(self, 'rgb_speed') and isinstance(data[key].get('speed'), int):
                        sp_val = data[key]['speed']
                        self._observed_rgb_speed = sp_val
                        if 250 <= sp_val <= 15000:
                            clamped = max(self.rgb_speed.minimum(), min(self.rgb_speed.maximum(), sp_val))
                            self.rgb_speed.blockSignals(True)
                            self.rgb_speed.setValue(clamped)
                            self.rgb_speed.blockSignals(False)
                            self.rgb_speed_label.setText(str(clamped))
                        self._rgb_speed_dirty = False
        message = result.get('message', '操作结束')
        if result.get('action') == 'curve':
            LOGBUF.write(f'[BRB03 智享] {message}')
        self.set_status(message)
        if getattr(self, '_usb_power_drop_notice', ''):
            self.fan_status.setText(self._usb_power_drop_notice)
            self._usb_power_drop_notice = ''
        self.sync()
        if cooling and not self._cooling_known:
            self.fan_status.setText('散热配置格式尚未解析，风扇写入已禁用；原始应答保留在诊断中，灯光仍可设置。')
