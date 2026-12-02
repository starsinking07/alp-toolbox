"""BRB03 controls with device readback and explicit user changes."""
import time
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDialog,
    QDialogButtonBox, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSlider, QSpinBox, QVBoxLayout, QWidget,
)
from PySide6.QtGui import QColor
from PySide6.QtCore import QSignalBlocker, Qt
from .widgets import Toggle, make_card
from .gear_slider import GEAR_COLORS, GearSlider
from .brb03_curve import Brb03Curve, Brb03CurvePlanDialog
from brb02 import diagnostics
from brb02.brb03_profiles import (
    DEFAULT_BRB03_CURVE, apply_resonance_to_brb03_points, decode_brb03_share_code,
    delete_brb03_profile, encode_brb03_share_code, list_brb03_profile_names,
    record_brb03_fixed_preset, resolve_brb03_curve_profile, resolve_brb03_fixed_rpm,
    save_brb03_profile,
)
from brb02.device_models import GEAR_NAMES,gear_state
from brb02.brb03_protocol import DECORATIVE_MODES, MAX_RPM, MIN_RPM
from brb02.brb03_cooling import CURVE_TEMPERATURE_SOURCES, estimate_rpm, recognized
from brb02.logbuf import LOGBUF
from brb02.runtime.dgpu_guard import GPU_STATE_NOT_POLLED

# Display order follows the official panel. The IDs are the device's 1-based presets.
RGB_PRESETS = (
    (1, '彩色流动'), (3, '呼吸'), (5, '闪烁'), (7, '律动'),
    (2, '彩色循环'), (4, '常亮'), (6, '响应'), (8, '刷新'),
)

MANUAL_RPMS = tuple(MIN_RPM + step * (MAX_RPM - MIN_RPM) // 14 for step in range(15))
QUICK_STEPS = (0, 3, 7, 11, 14)


class Brb03Controls(QWidget):
    def __init__(self,worker,parent=None,integrated=False):
        super().__init__(parent);self.integrated=integrated;self.worker=worker;self.connected=False;self.busy=False;self.loaded=False;self._observed_cooling=None;self._cooling_known=False;self._curve_loaded=False
        self._fixed_preset_gear = None
        self._usb_high_gear_ts = 0.0
        self._usb_high_gear_pending = False
        box=QVBoxLayout(self);box.setContentsMargins(0,0,0,8);box.setSpacing(10)
        title=QLabel('设备控制');title.setObjectName('RowTitle');box.addWidget(title)
        hint=QLabel('连接后自动读取当前配置；点击应用后写入，并自动核对设备回读。' if integrated else '先读取当前配置，再启用本次连接的控制；每次写入后自动回读。');hint.setWordWrap(True);box.addWidget(hint)
        self.enable=QCheckBox('启用本次连接的测试控制');self.enable.toggled.connect(self._enabled);box.addWidget(self.enable);self.enable.setVisible(not integrated)
        self.refresh=QPushButton('读取当前配置');self.refresh.clicked.connect(lambda:self.submit('refresh'));box.addWidget(self.refresh)
        self.buttons=[]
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
        apply_row.addWidget(self.rpm)
        self._button(apply_row, '应用转速', self.apply_fan)
        row=QHBoxLayout();self.switch_row=row;self.smart=QCheckBox('设备智能启停');self.power=QCheckBox('设备通电自启');row.addWidget(self.smart);row.addWidget(self.power)
        self._button(row,'应用开关',lambda:self.submit('switches',smart_startstop=self.smart.isChecked(),power_on=self.power.isChecked()));box.addLayout(row)
        self.smart.setToolTip('设备端启停，由散热器固件执行；与电脑温度阈值启停不同')
        self.power.setToolTip('散热器接入电源后自动开启；不是Windows启动工具箱')
        self._rgb_confirmed = None
        row = self.rgb_switch_row = QHBoxLayout()
        row.addWidget(QLabel('RGB 灯光'))
        self.rgb_on = Toggle()
        self.rgb_on.setAccessibleName('RGB 灯光')
        self.rgb_on.toggled = self._toggle_rgb
        row.addWidget(self.rgb_on)
        row.addStretch()
        light_refresh = QPushButton('读取设备配置')
        light_refresh.clicked.connect(lambda: self.submit('refresh'))
        self.light_refresh = light_refresh
        row.addWidget(light_refresh)
        box.addLayout(row)
        self.brightness={};self.colors={};self.color_buttons={};self.light_rows={}
        for key,title in [('rgb_effect','机身RGB灯带'),('decorative','BLACKSHARK 标志灯'),('gear_light','三颗档位指示灯')]:
            card, _, section = make_card(title)
            self.light_rows[key] = card
            row = QHBoxLayout()
            section.addLayout(row)
            if key=='rgb_effect':
                self.preset=QComboBox()
                self.preset.setAccessibleName('机身 RGB 灯效预设')
                for preset_id, name in RGB_PRESETS:
                    self.preset.addItem(name, preset_id)
                self.preset.currentIndexChanged.connect(self.read_rgb_preset)
                row.addWidget(self.preset)
                self.audio_sens = QComboBox()
                self.audio_sens.setAccessibleName('律动灵敏度')
                self.audio_sens.setToolTip('仅在预设为「律动」时生效，用于调节声音升档阈值')
                for label, level_key in (('灵敏度: 高', 'high'), ('灵敏度: 中', 'medium'), ('灵敏度: 低', 'low')):
                    self.audio_sens.addItem(label, level_key)
                current_sens = str(getattr(getattr(worker, 'config', None), 'audio_sens', 'medium') or 'medium').lower()
                sens_idx = self.audio_sens.findData(current_sens)
                self.audio_sens.setCurrentIndex(sens_idx if sens_idx >= 0 else 1)
                self.audio_sens.currentIndexChanged.connect(self._audio_sens_changed)
                row.addWidget(self.audio_sens)
            if key=='decorative':
                self.logo_group=QComboBox();self.logo_group.addItem('随电脑温度变色',0);self.logo_group.addItem('随风扇档位变色',2);self.logo_group.setCurrentIndex(1)
                self.logo_slot=QComboBox()
                for name in GEAR_NAMES:self.logo_slot.addItem(name)
                self.logo_mode=QComboBox()
                for mode,name in enumerate(DECORATIVE_MODES):self.logo_mode.addItem(name,mode)
                self.logo_mode.setPlaceholderText('未知模式（请选择支持的模式）')
                self.logo_mode.currentIndexChanged.connect(lambda _index:self.sync())
                row.addWidget(self.logo_group);row.addWidget(self.logo_slot);row.addWidget(self.logo_mode)
                self.logo_group.currentIndexChanged.connect(self.logo_group_changed);self.logo_slot.currentIndexChanged.connect(self.read_logo)
            if key=='gear_light':
                self.slot=QComboBox()
                for i,name in enumerate(GEAR_NAMES):self.slot.addItem(name,i)
                self.slot.currentIndexChanged.connect(self.read_gear_light)
                row.addWidget(self.slot)
            if key=='decorative':
                if not diagnostics.BRB03_LOGO_WRITES_ENABLED:
                    info = QLabel('此测试版标志灯只读，暂不应用灯效。')
                    info.setWordWrap(True)
                    section.addWidget(info)
                row=QHBoxLayout();section.addLayout(row);row.addWidget(QLabel('标志灯外观'))
            value = QSlider(Qt.Horizontal)
            value.setRange(0, 100)
            value.setValue(80)
            value.setAccessibleName(title + '亮度')
            value.setMinimumWidth(76)
            self.brightness[key] = value
            row.addWidget(QLabel('亮度'))
            row.addWidget(value, 1)
            percent = QLabel('80%')
            percent.setMinimumWidth(36)
            value.valueChanged.connect(lambda amount, label=percent: label.setText(f'{amount}%'))
            row.addWidget(percent)
            self.colors[key]=(0,255,0);color=QPushButton('选择颜色');self.color_buttons[key]=color;color.clicked.connect(lambda checked=False,k=key:self.choose_color(k));row.addWidget(color)
            button_text = '暂不可应用' if key == 'decorative' and not diagnostics.BRB03_LOGO_WRITES_ENABLED else '应用'
            self._button(row, button_text, lambda checked=False, k=key: self.apply_light(k))
        self.fan_section,_,fan=make_card('风扇控制');fan.setAlignment(Qt.AlignTop)
        self.gear_state_label=QLabel('机身档位：待读取');self.gear_state_label.setWordWrap(True);fan.addWidget(self.gear_state_label)
        self.indicator=QLabel('BLACKSHARK  ○ ○ ○');self.indicator.setObjectName('StatVal');fan.addWidget(self.indicator)
        fan_hint = QLabel('选择档位后读取设备预设。低噪、平衡和强效可设固定转速，智享按温控曲线运行。点击应用后写入。')
        fan_hint.setWordWrap(True)
        fan.addWidget(fan_hint)
        quick_gear_row = QHBoxLayout()
        quick_gear_row.setSpacing(8)
        self.gear_quick_btns = []
        self.gear_quick_group = QButtonGroup(self)
        self.gear_quick_group.setExclusive(False)
        for idx, (name, color) in enumerate(zip(GEAR_NAMES, ('#22c55e', '#3b82f6', '#a855f7', '#ff7a18'))):
            btn = QPushButton(name)
            btn.setObjectName('GearBtn')
            btn.setCheckable(True)
            btn.setMinimumHeight(40)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(f'QPushButton#GearBtn:checked {{ border-color:{color}; }}')
            btn.clicked.connect(lambda _checked=False, g_idx=idx: self.gear.setCurrentIndex(g_idx))
            self.gear_quick_group.addButton(btn, idx)
            quick_gear_row.addWidget(btn, 1)
            self.gear_quick_btns.append(btn)
        fan.addLayout(quick_gear_row)
        gear_row = QHBoxLayout()
        gear_label = QLabel('风扇档位')
        gear_label.setBuddy(self.gear)
        gear_row.addWidget(gear_label)
        gear_row.addWidget(self.gear)
        gear_row.addStretch()
        self.curve_plan_button = QPushButton('19 点温控方案…')
        self.curve_plan_button.setToolTip('编辑 19 个温度点并生成设备可用的四点草稿')
        self.curve_plan_button.clicked.connect(self.edit_curve_plan)
        gear_row.addWidget(self.curve_plan_button)
        fan.addLayout(gear_row)

        self.curve_profile_box = QWidget()
        prof_col = QVBoxLayout(self.curve_profile_box)
        prof_col.setContentsMargins(0, 4, 0, 4)
        prof_col.setSpacing(6)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        prow.addWidget(QLabel('曲线方案'))
        self.curve_profile_combo = QComboBox()
        self.curve_profile_combo.setMinimumWidth(130)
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
        for btn in (self.btn_curve_new, self.btn_curve_save, self.btn_curve_del, self.btn_curve_reset):
            prow.addWidget(btn)
        prow.addStretch(1)
        prof_col.addLayout(prow)

        prow_tools = QHBoxLayout()
        prow_tools.setSpacing(8)
        self.btn_share_code = QPushButton('分享码')
        self.btn_share_code.setToolTip('将当前四点曲线编码为 ALP1 分享码并复制到剪贴板')
        self.btn_share_code.clicked.connect(self.copy_share_code)
        self.btn_import_code = QPushButton('导入码')
        self.btn_import_code.setToolTip('粘贴 ALP1 分享码（支持 Pro/BRB03 互通）并创建为新方案')
        self.btn_import_code.clicked.connect(lambda: self.import_share_code())
        self.btn_resonance = QPushButton('共振避让…')
        self.btn_resonance.setToolTip('一键将落入共振转速区间的曲线点位向两侧安全移出')
        self.btn_resonance.clicked.connect(self.resonance_dialog)
        self.lbl_curve_tool_hint = QLabel('')
        self.lbl_curve_tool_hint.setObjectName('CardHint')
        self.lbl_curve_tool_hint.setWordWrap(True)
        for btn in (self.btn_share_code, self.btn_import_code, self.btn_resonance):
            prow_tools.addWidget(btn)
        prow_tools.addWidget(self.lbl_curve_tool_hint, 1)
        prof_col.addLayout(prow_tools)
        fan.addWidget(self.curve_profile_box)
        self.manual_panel = self._make_manual_panel()
        fan.addWidget(self.manual_panel)
        graph_options = QHBoxLayout()
        graph_hint = QLabel('实线为编辑值，虚线为设备回读。蓝点为 CPU 估算，橙点为 GPU 估算。编辑后点击应用。')
        graph_hint.setWordWrap(True)
        graph_hint.setObjectName('RowDesc')
        graph_options.addWidget(graph_hint, 1)
        self.graph_unit = QComboBox()
        self.graph_unit.addItem('RPM', False)
        self.graph_unit.addItem('百分比', True)
        self.graph_unit.setToolTip('百分比以 4000 RPM 为 100%，最低可设 30%。')
        self.graph_unit.setCurrentIndex(int(getattr(worker.config, 'brb03_fan_percent', False)))
        graph_options.addWidget(self.graph_unit)
        fan.addLayout(graph_options)
        self.fan_graph = Brb03Curve(getattr(worker.config, 'dark', False))
        self.fan_graph.set_percent(self.graph_unit.currentData())
        self.fan_graph.fixedRpmChanged.connect(self.rpm.setValue)
        self.graph_unit.currentIndexChanged.connect(self.graph_unit_changed)
        fan.addWidget(self.fan_graph)
        self.curve_box=QWidget();curve_layout=QVBoxLayout(self.curve_box);curve_layout.setContentsMargins(0,0,0,0)
        source_row = QHBoxLayout()
        source_label = QLabel('智享温源')
        self.curve_source = QComboBox()
        self.curve_source.setAccessibleName('智享温源')
        self.curve_source.setToolTip('选择散热器控制曲线参考的传感器，点击「应用智享曲线」后生效。')
        self.curve_source.setPlaceholderText('待读取')
        for value, name in CURVE_TEMPERATURE_SOURCES.items():
            self.curve_source.addItem(f'{name} 温度', value)
        self.curve_source.setCurrentIndex(-1)
        source_label.setBuddy(self.curve_source)
        source_row.addWidget(source_label)
        source_row.addWidget(self.curve_source, 1)
        curve_layout.addLayout(source_row)
        self.curve_spins=[]
        for i in range(4):
            r=QHBoxLayout();r.addWidget(QLabel(f'温控点 {i+1}'))
            temp=QSpinBox();temp.setRange(0,110);temp.setSuffix(' °C');temp.setValue(20*(i+1))
            speed=QSpinBox();speed.setRange(1200,4000);speed.setSuffix(' RPM');speed.setValue(1200)
            for widget in (temp,speed):widget.setKeyboardTracking(False);widget.valueChanged.connect(self.draft_changed);r.addWidget(widget)
            self.curve_spins.append((temp,speed));curve_layout.addLayout(r)
        self.fan_graph.pointsChanged.connect(self.graph_changed);fan.addWidget(self.curve_box);self.curve_box.hide()
        self.temperature_feed=QCheckBox('为设备曲线提供电脑温度（需工具箱持续运行）')
        self.temperature_feed.setChecked(getattr(worker.config,'brb03_curve_temperature',True));self.temperature_feed.toggled.connect(self.temperature_feed_changed);curve_layout.addWidget(self.temperature_feed)
        self.live_temperatures = QLabel()
        self.live_temperatures.setWordWrap(True)
        fan.addWidget(self.live_temperatures)
        self.curve_estimate = QLabel()
        self.curve_estimate.setObjectName('RowDesc')
        self.curve_estimate.setWordWrap(True)
        self.curve_estimate.hide()
        fan.addWidget(self.curve_estimate)
        self.curve_actions = QVBoxLayout()
        fan.addLayout(self.curve_actions)
        self.curve_actions.addWidget(self.fan_actions)
        box.addWidget(self.fan_section)
        self.light_section,_,lights=make_card('RGB、LOGO 与档位指示灯');lights.setAlignment(Qt.AlignTop)
        light_hint=QLabel('总开关点击即写入并回读。灯效预设、标志灯和档位灯分别编辑，点击应用后写入。三颗指示灯随档位点亮（低噪 1 颗 / 平衡 2 颗 / 强效 3 颗 / 智享三灯彩色循环）；切换至「响应（0x16）」或「律动（0x15）」并开启总开关后，后台自动推送按键/系统音频电平流（律动灵敏度可在上方下拉框实时调整）。');light_hint.setWordWrap(True);lights.addWidget(light_hint)
        box.removeItem(self.rgb_switch_row)
        self.rgb_switch_row.setParent(None)
        lights.addLayout(self.rgb_switch_row)
        for card in self.light_rows.values():
            lights.addWidget(card)
        self.fan_status=QLabel('');self.fan_status.setWordWrap(True);fan.addWidget(self.fan_status)
        self.scene_card, _, sc_layout = make_card(
            '进程情景联动',
            '前台进程命中进程子串时自动应用 BRB03 固定转速 / 曲线方案 / 灯效预设，离开后自动恢复。',
        )
        self.tgl_scene_brb03 = Toggle(bool(getattr(worker.config, 'scene_enabled', False)))
        self.tgl_scene_brb03.toggled = self._scene_enabled_changed
        sc_top = QHBoxLayout()
        sc_top.addWidget(QLabel('启用情景联动'))
        sc_top.addStretch(1)
        sc_top.addWidget(self.tgl_scene_brb03)
        sc_layout.addLayout(sc_top)
        sc_grid = QGridLayout()
        sc_grid.setHorizontalSpacing(6)
        sc_grid.setVerticalSpacing(6)
        for col_i, head_txt in enumerate(('配置', '启用', '进程子串 (逗号分隔)', '固定转速', '曲线方案', '灯效预设')):
            hlbl = QLabel(head_txt)
            hlbl.setObjectName('StatVal')
            sc_grid.addWidget(hlbl, 0, col_i)
        self.scene_edits = []
        scene_rows = list(getattr(worker.config, 'scene_profiles', None) or [])
        while len(scene_rows) < 4:
            scene_rows.append({'name': f'配置{chr(65 + len(scene_rows))}', 'enabled': False, 'rpm': 0, 'scheme': '', 'light_mode': -1, 'processes': []})
        for row_i in range(4):
            prof = scene_rows[row_i]
            sc_grid.addWidget(QLabel(str(prof.get('name', f'配置{chr(65 + row_i)}'))), row_i + 1, 0)
            tg = Toggle(bool(prof.get('enabled', False)))
            tg.toggled = (lambda on, i=row_i: self._scene_row_changed(i, 'enabled', bool(on)))
            wrap = QWidget(); wl = QHBoxLayout(wrap); wl.setContentsMargins(0, 0, 0, 0); wl.addWidget(tg)
            sc_grid.addWidget(wrap, row_i + 1, 1)
            procs = QLineEdit(', '.join(prof.get('processes') or []))
            procs.setPlaceholderText('如: game, steam')
            procs.setMinimumWidth(110)
            procs.textChanged.connect(lambda txt, i=row_i: self._scene_row_changed(
                i, 'processes', [s.strip() for s in txt.split(',') if s.strip()]))
            sc_grid.addWidget(procs, row_i + 1, 2)
            sp = QSpinBox()
            sp.setRange(0, MAX_RPM)
            sp.setSpecialValueText('不变')
            sp.setFixedWidth(72)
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
        self.light_status=QLabel('');self.light_status.setWordWrap(True);lights.addWidget(self.light_status)
        box.addWidget(self.light_section)
        self.status=QLabel('尚未读取配置');self.status.setWordWrap(True);box.addWidget(self.status)
        signal=getattr(worker,'brb03ControlFinished',None)
        if hasattr(signal,'connect'):signal.connect(self.finished)
        status_signal = getattr(worker, 'statusChanged', None)
        if hasattr(status_signal, 'connect'):
            status_signal.connect(self.on_device_status)
        self.rpm.valueChanged.connect(self.draft_changed)
        self.curve_source.currentIndexChanged.connect(self.sync)
        self.reload_curve_profiles()
        self.refresh_graph()
        self.sync()

    def _make_manual_panel(self):
        card, _, layout = make_card('手动转速', '选择快捷转速或拖动滑条，再点「应用转速」。')
        row = QHBoxLayout()
        self.speed_buttons = {}
        for step, color in zip(QUICK_STEPS, GEAR_COLORS):
            rpm = MANUAL_RPMS[step]
            button = QPushButton(f'{rpm} RPM')
            button.setObjectName('GearBtn')
            button.setMinimumHeight(46)
            button.setCheckable(True)
            button.setStyleSheet(f'QPushButton#GearBtn:checked {{ border-color:{color}; }}')
            button.clicked.connect(lambda _checked=False, speed=rpm: self.choose_manual_speed(speed))
            self.speed_buttons[rpm] = button
            row.addWidget(button)
        layout.addLayout(row)
        self.speed_slider = GearSlider(step_suffix='级')
        self.speed_slider.setAccessibleName('手动转速级别')
        self.speed_slider.setFocusPolicy(Qt.StrongFocus)
        self.speed_slider.levelPreviewed = lambda level: self.choose_manual_speed(MANUAL_RPMS[level])
        layout.addWidget(self.speed_slider)
        self.manual_actions = QVBoxLayout()
        layout.addLayout(self.manual_actions)
        return card

    def load_fixed_preset(self, gear, rpm):
        self._fixed_preset_gear = None
        if gear in (1, 2, 3) and type(rpm) is int and (rpm == 0 or MIN_RPM <= rpm <= MAX_RPM):
            self._fixed_preset_gear = gear
            # 0 can be read back while stopped. The editor only writes valid running RPM.
            self.rpm.setValue(max(MIN_RPM, rpm))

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

    def edit_curve_plan(self):
        if not self.curve_plan_button.isEnabled():
            return
        observed = self._observed_cooling
        config = self.worker.config
        dialog = Brb03CurvePlanDialog(
            self.points(), getattr(config, 'brb03_curve_plan', None),
            dark=self.fan_graph.dark, accent=self.fan_graph.accent,
            percent=self.fan_graph.percent, parent=self.fan_section.window(),
        )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if not self.curve_plan_button.isEnabled() or self._observed_cooling != observed:
                self.fan_status.setText('设备档位或曲线已更新，请重新打开 19 点温控方案。')
                return
            config.brb03_curve_plan = dialog.rpms
            config.save()
            self.load_points(dialog.fitted)
            self.sync()
            self.fan_status.setText(
                f'四点草稿已填入，预计最大差值 {dialog.error} RPM。点「应用智享曲线」写入。')
        finally:
            dialog.deleteLater()

    def set_status(self,text):
        for label in (self.status,self.fan_status,self.light_status):label.setText(text)

    def _button(self,row,title,action):
        button=QPushButton(title);button.clicked.connect(action);self.buttons.append(button);row.addWidget(button)

    def _toggle_rgb(self, on):
        if self._rgb_confirmed is None or not self.submit('rgb_switch', on=on):
            self.rgb_on.setChecked(bool(self._rgb_confirmed))

    def choose_color(self,key):
        c=QColorDialog.getColor(QColor(*self.colors[key]),self,'选择灯光颜色')
        if c.isValid():self.colors[key]=(c.red(),c.green(),c.blue());self.color_buttons[key].setText(c.name().upper())

    def apply_light(self,key):
        data={'brightness':self.brightness[key].value(),'rgb':self.colors[key]}
        if key=='rgb_effect':data['preset']=self.preset.currentData()
        if key=='gear_light':data['slot']=self.slot.currentData()
        if key=='decorative':
            data.update(group=self.logo_group.currentData(),slot=self.logo_slot.currentIndex(),mode=self.logo_mode.currentData());key='logo_profile'
        self.submit(key,**data)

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

    def logo_group_changed(self,*_):
        self.logo_slot.blockSignals(True);self.logo_slot.clear()
        for name in (('常态','负载','峰值') if self.logo_group.currentData()==0 else GEAR_NAMES):self.logo_slot.addItem(name)
        self.logo_slot.blockSignals(False);self.read_logo()

    def read_logo(self,*_):
        if self.connected and self.loaded and not self.busy:self.submit('read_logo',group=self.logo_group.currentData(),slot=self.logo_slot.currentIndex())

    def read_gear_light(self,*_):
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
        saved = save_brb03_profile(self.worker.config, name, pts, src, getattr(self.worker.config, 'brb03_curve_plan', None))
        cfg = self.worker.config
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
        saved = save_brb03_profile(cfg, active, pts, src, getattr(cfg, 'brb03_curve_plan', None))
        self._sync_engine_config({
            'brb03_curve_profiles': cfg.brb03_curve_profiles,
            'brb03_curve_active': cfg.brb03_curve_active,
            'brb03_default_curve': cfg.brb03_default_curve,
            'brb03_default_curve_source': cfg.brb03_default_curve_source,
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
        self._show_curve_draft(pts, src, hint=f'已删除方案「{active}」，已切回「默认」')
        self.sync()
        return True

    def reset_curve_draft(self):
        pts = [list(pt) for pt in DEFAULT_BRB03_CURVE]
        self._show_curve_draft(pts, 0, hint='已恢复默认四点草稿，点击「应用智享曲线」写入设备')

    def copy_share_code(self) -> str:
        pts, src = self._current_curve_draft()
        name = self.curve_profile_combo.currentText() or '默认'
        code = encode_brb03_share_code(name, pts, src)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(code)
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
        for idx, btn in enumerate(getattr(self, 'gear_quick_btns', ())):
            btn.blockSignals(True)
            btn.setChecked(self.gear.currentIndex() == idx)
            btn.blockSignals(False)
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
        self._update_telemetry(cooling, getattr(self.worker, '_last_status', None) or {})

    def on_device_status(self, status):
        if self.connected:
            self._update_telemetry(self.worker.device.last_cooling, status)

    def _update_telemetry(self, cooling, status):
        cpu, gpu = self.worker.temps.snapshot()
        rpm = status.get('rpm') if self.connected and not status.get('stale') else None
        gpu_source = getattr(self.worker.temps, 'gpu_temp_source', None)
        cpu_text=f'{cpu:.0f}' if isinstance(cpu,(int,float)) and cpu>0 else '--'
        if isinstance(gpu,(int,float)) and gpu>0:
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
                extra = '（独显休眠保护中，GPU 唤醒后自动恢复或在「关于」页切始终读取）'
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
            self.fan_graph.set_readback(None, None, None)
            self.live_temperatures.clear()
            self.curve_estimate.hide()
        if self.integrated and self.connected and getattr(self.worker.device,'allow_controls',False) is not True:
            self.worker.set_brb03_controls(True)
        self.enable.blockSignals(True);self.enable.setChecked(getattr(self.worker.device,'allow_controls',False) is True);self.enable.blockSignals(False);self.sync()

    def sync(self):
        ready=self.connected and not self.busy
        self.refresh.setEnabled(ready);self.enable.setEnabled(ready);self.temperature_feed.setEnabled(ready)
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
        if hasattr(self, 'audio_sens'):
            self.audio_sens.setEnabled(ready and self.loaded and self.preset.currentData() == 7)
        if not diagnostics.BRB03_LOGO_WRITES_ENABLED:
            self.logo_mode.setEnabled(False)
            self.brightness['decorative'].setEnabled(False)
            self.color_buttons['decorative'].setEnabled(False)
        self.rgb_on.setEnabled(ready and self.loaded and self.enable.isChecked() and self._rgb_confirmed is not None)
        self.light_refresh.setEnabled(ready)
        self.rpm.setEnabled(fixed_ready)
        self.curve_source.setEnabled(ready and self.loaded and self._curve_loaded)
        for pair in self.curve_spins:
            for widget in pair:widget.setEnabled(ready and self.loaded and self._curve_loaded)
        self.fan_graph.set_editable(self.buttons[0].isEnabled())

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
        if not self.busy and not (self.integrated and self.connected and result.get('action')=='refresh'):return
        self.busy=False;data=dict(result.get('snapshot',{}))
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
        if gear_light:
            self.slot.blockSignals(True);self.slot.setCurrentIndex(gear_light['slot']);self.slot.blockSignals(False)
            self.brightness['gear_light'].setValue(gear_light['brightness']);self.colors['gear_light']=tuple(gear_light['rgb']);self.color_buttons['gear_light'].setText(QColor(*self.colors['gear_light']).name().upper())
        switches=data.get('switches')
        if switches:self.smart.setChecked(switches['smart_startstop']);self.power.setChecked(switches['power_on'])
        if 'rgb_on' in data and self.connected:
            self._rgb_confirmed = bool(data['rgb_on'])
            self.rgb_on.setChecked(self._rgb_confirmed)
        elif result.get('action') == 'rgb_switch':
            self._rgb_confirmed = None
            self.rgb_on.setChecked(False)

        for key in ('rgb_effect','decorative'):
            if key in data:
                self.brightness[key].setValue(data[key]['brightness']);self.colors[key]=tuple(data[key]['rgb'])
                self.color_buttons[key].setText(QColor(*self.colors[key]).name().upper())
                if key=='decorative':
                    item=data[key];self.logo_group.blockSignals(True);self.logo_slot.blockSignals(True)
                    self.logo_group.setCurrentIndex(0 if item.get('group')==0 else 1);self.logo_slot.clear()
                    for name in (('常态','负载','峰值') if item.get('group')==0 else GEAR_NAMES):self.logo_slot.addItem(name)
                    self.logo_slot.setCurrentIndex(item.get('slot',0));self.logo_mode.setCurrentIndex(self.logo_mode.findData(item.get('mode',0)))
                    self.logo_group.blockSignals(False);self.logo_slot.blockSignals(False)
                if key == 'rgb_effect':
                    index = self.preset.findData(data[key]['effect'])
                    if index >= 0:
                        self.preset.blockSignals(True)
                        self.preset.setCurrentIndex(index)
                        self.preset.blockSignals(False)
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
