# -*- coding: utf-8 -*-
"""Physical button-follow settings page extracted from brb02.gui.pages."""
from __future__ import annotations

import copy

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from .brb02_onboard_curve import OnboardEditor
from .curve_editor import CurveEditor, TEMPS
from .widgets import Toggle, make_card

MAX_RPM = 4800


def _button_setting_row(title: str, desc: str = '', icon: str = '⚙', widget: QWidget | None = None):
    w = QFrame()
    w.setObjectName('SettingRow')
    h = QHBoxLayout(w)
    h.setContentsMargins(14, 12, 14, 12)
    h.setSpacing(12)
    box = QFrame()
    box.setObjectName('IconBox')
    box.setFixedSize(40, 40)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    ch = QLabel(icon)
    ch.setObjectName('IconChar')
    ch.setAlignment(Qt.AlignCenter)
    lay.addWidget(ch)
    h.addWidget(box)
    col = QVBoxLayout()
    col.setSpacing(2)
    t = QLabel(title)
    t.setObjectName('RowTitle')
    col.addWidget(t)
    if desc:
        d = QLabel(desc)
        d.setObjectName('RowDesc')
        d.setWordWrap(True)
        col.addWidget(d)
    h.addLayout(col, 1)
    if widget is not None:
        widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        h.addWidget(widget, 0, Qt.AlignVCenter)
    return w


class ButtonPage(QWidget):
    """物理按键控制页 (0.1.10): 档位归散热器物理按键, 工具箱「跟随」; LV1-LV4 各档独立配置。

    与旧版 (塞在曲线页底部) 的三点改进:
    1. **不卡**: 转速输入走 500ms debounce, 只在停止输入后写配置; 设备写入交给 worker 线程
       (GUI 线程直接写 4 档要 ~1.5s); 单行同步不再重建整卡。
    2. **转速输入**: 后缀不再被选中; 每行带常用预设 (静音/标准/强劲/超频/极限)。
    3. **预设曲线**: 一键套用设备四档出厂曲线或静音曲线, 套完仍可拖圆点微调。
    """

    RPM_PRESETS = (('静音 1100', 1100), ('标准 1600', 1600), ('强劲 2100', 2100),
                   ('超频 4000', 4000), ('极限 4800', 4800))
    # 前四条 = 设备四档出厂曲线 (2026-10-11 真机 0x26 form=1 读回, 逐档递增)
    CURVE_PRESETS = (
        ('设备 LV1 低噪', [(20, 1200), (40, 1512), (60, 2134), (80, 2756)]),
        ('设备 LV2 平衡', [(20, 1512), (40, 2134), (60, 2756), (80, 3378)]),
        ('设备 LV3 强效', [(20, 1823), (40, 2445), (60, 3378), (80, 4000)]),
        ('设备 LV4 超频', [(20, 2134), (40, 3067), (60, 4000), (80, 4000)]),
        ('静音 (低转速)', [(20, 800), (40, 1000), (60, 1400), (80, 1800)]),
    )

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.cfg = ctx['cfg']
        self.dark = ctx.get('dark', False)
        self._edit_idx = 0
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)
        head = QLabel('物理按键控制')
        head.setObjectName('PageTitle')
        v.addWidget(head)

        # 转速输入的 debounce: 停止输入 500ms 后才落盘/写设备 (旧版每敲一键都写, 卡)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self._commit)
        self._pending = None          # 待提交的档位下标

        card, _, cv = make_card(
            '跟随物理按键',
            '档位由机身按键决定。板载曲线由设备按每秒同步的温度调速，主机曲线由工具箱计算。'
            '同步全部档位会写入固定和板载档，跳过主机曲线档。')
        self.tgl_follow = Toggle(bool(getattr(self.cfg, 'button_follow_enabled', False)))
        self.tgl_follow.toggled = self._follow_toggled
        cv.addWidget(_button_setting_row('跟随物理按键', '开启后 TEC 自动档位停用（档位只由设备决定）',
                                         '🎛️', self.tgl_follow))

        self.lbl_level = QLabel('当前设备档位：—')
        self.lbl_level.setObjectName('CardHint')
        cv.addWidget(self.lbl_level)

        self.btn_read = QPushButton('从设备读取 4 档曲线（建议先点一次）')
        self.btn_read.setToolTip(
            '设备出厂时四档曲线各不相同（LV1 低噪 → LV4 超频），而默认值是四档都固定 1200\n'
            '—— 直接开启会把出厂差异压平。先点这里把设备四档曲线读回来作为初始配置，\n'
            '各档即等于设备原生行为，再逐档微调。')
        self.btn_read.clicked.connect(self._read_from_device)
        cv.addWidget(self.btn_read)
        self.btn_sync = QPushButton('同步全部档位到设备')
        self.btn_sync.clicked.connect(self._sync_all_slots)
        cv.addWidget(self.btn_sync)
        self._slot_drafts = {}

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        for c, h in enumerate(('档位', '该档行为', '固定转速', '常用转速', '智能变频曲线')):
            lab = QLabel(h)
            lab.setObjectName('CardHint')
            grid.addWidget(lab, 0, c)
        self.cmb_mode, self.spin_rpm, self.cmb_preset, self.btn_edit = [], [], [], []
        for i in range(4):
            lab = QLabel(f'LV{i + 1}')
            lab.setObjectName('StatVal')
            grid.addWidget(lab, i + 1, 0)
            cmb = QComboBox()
            cmb.addItem('固定转速', 'fixed')
            cmb.addItem('板载四点曲线', 'onboard_curve')
            cmb.addItem('主机 19 点曲线', 'curve')
            cmb.setMinimumWidth(112)
            cmb.currentIndexChanged.connect(lambda _x, k=i: self._preview_mode(k))
            grid.addWidget(cmb, i + 1, 1)
            self.cmb_mode.append(cmb)
            sp = QSpinBox()
            sp.setRange(0, MAX_RPM)
            sp.setSingleStep(100)
            sp.setSuffix(' RPM')
            sp.setMinimumWidth(108)
            sp.setKeyboardTracking(False)      # ← 关键: 打字过程不触发 valueChanged (防中途值落盘)
            sp.valueChanged.connect(lambda _x, k=i: self._row_changed(k))
            grid.addWidget(sp, i + 1, 2)
            self.spin_rpm.append(sp)
            pc = QComboBox()
            pc.addItem('预设…', None)
            for name, val in self.RPM_PRESETS:
                pc.addItem(name, val)
            pc.setMinimumWidth(104)
            pc.currentIndexChanged.connect(lambda _x, k=i: self._preset_picked(k))
            grid.addWidget(pc, i + 1, 3)
            self.cmb_preset.append(pc)
            eb = QPushButton('编辑曲线')
            eb.clicked.connect(lambda _c=False, k=i: self._show_curve(k))
            grid.addWidget(eb, i + 1, 4)
            self.btn_edit.append(eb)
        cv.addLayout(grid)

        crow = QHBoxLayout()
        crow.setSpacing(10)
        crow.addWidget(QLabel('套用预设曲线'))
        self.cmb_curve_preset = QComboBox()
        self.cmb_curve_preset.addItem('选择一条预设…', None)
        for name, pts in self.CURVE_PRESETS:
            self.cmb_curve_preset.addItem(name, pts)
        self.cmb_curve_preset.setMinimumWidth(240)
        self.cmb_curve_preset.currentIndexChanged.connect(self._curve_preset_picked)
        crow.addWidget(self.cmb_curve_preset)
        crow.addStretch(1)
        cv.addLayout(crow)

        self.curve = CurveEditor(self.dark)
        self.curve.changed = self._curve_changed
        self.curve.setMinimumHeight(180)
        cv.addWidget(self.curve)
        self.onboard = OnboardEditor(ctx, write_slot=self._write_slot)
        cv.addWidget(self.onboard)
        self.lbl_editing = QLabel('')
        self.lbl_editing.setObjectName('CardHint')
        cv.addWidget(self.lbl_editing)
        v.addWidget(card)
        v.addStretch(1)
        # 物理按键换档 → 立即刷新"当前设备档位"显示 (信号跨线程, 连绑定方法以保证排队到 GUI 线程)
        try:
            self.ctx['worker'].deviceGearChanged.connect(self._on_gear_changed)
        except Exception:
            pass
        self._load_ui()

    def tick_ui(self):
        """主窗口心跳调用 (每 3s): 跟随模式下刷新当前档位显示 (兜底, 防漏信号)。"""
        if getattr(self, 'tgl_follow', None) is not None and self.tgl_follow.isChecked():
            self._update_level()

    def sync_mode_state(self):
        """控制方式互斥: 本页是模式持有者, 按配置**回填总开关** + 刷新启用态。"""
        self.tgl_follow.blockSignals(True)
        self.tgl_follow.setChecked(bool(getattr(self.cfg, 'button_follow_enabled', False)))
        self.tgl_follow.blockSignals(False)
        self._sync_enabled()

    def _on_gear_changed(self, lvl, rpm):
        """worker 报来物理按键换档 → 立即刷新档位显示。"""
        if getattr(self, 'tgl_follow', None) is not None and self.tgl_follow.isChecked():
            self._update_level()

    # ---- 配置读写 ----
    def _profiles(self):
        return getattr(self.cfg, 'button_profiles', None) or []

    def _profile(self, i):
        ps = self._profiles()
        p = ps[i] if i < len(ps) and isinstance(ps[i], dict) else {}
        return p

    def _load_ui(self, only=0):
        """回填配置。单档回滚保留其他档位的未提交草稿。"""
        for i in ([only - 1] if only else range(4)):
            p = self._profile(i)
            cmb, sp, pc = self.cmb_mode[i], self.spin_rpm[i], self.cmb_preset[i]
            cmb.blockSignals(True)
            sp.blockSignals(True)
            pc.blockSignals(True)
            cmb.setCurrentIndex(max(0, cmb.findData(p.get('mode', 'fixed'))))
            sp.setValue(int(p.get('rpm') or 0))
            pc.setCurrentIndex(0)
            cmb.blockSignals(False)
            sp.blockSignals(False)
            pc.blockSignals(False)
        if only:
            if not self.onboard.isHidden() and self._edit_idx != only - 1:
                self._slot_drafts[self._edit_idx] = self.onboard.draft()
            self._slot_drafts.pop(only - 1, None)
        else:
            self._slot_drafts.clear()
        if not only or self._edit_idx == only - 1:
            self.onboard.hide()
            self._show_curve(self._edit_idx)
        self._sync_enabled()

    def _sync_enabled(self):
        """整卡随总开关启用/禁用; 每行再按该档模式细化。"""
        on = self.tgl_follow.isChecked()
        for w in (self.lbl_level, self.curve, self.lbl_editing, self.btn_sync,
                  self.onboard, self.cmb_curve_preset):
            w.setEnabled(on)
        self.cmb_curve_preset.setEnabled(on and self.onboard.isHidden())
        for i in range(4):
            is_curve = self.cmb_mode[i].currentData() != 'fixed'
            self.cmb_mode[i].setEnabled(on)
            self.spin_rpm[i].setEnabled(on and not is_curve)
            self.cmb_preset[i].setEnabled(on and not is_curve)
            self.btn_edit[i].setEnabled(on and is_curve)
        if not on:
            self.lbl_level.setText('当前设备档位：—（未开启跟随）')
        else:
            self._update_level()

    def _update_level(self):
        lvl = getattr(self.ctx['worker'], '_last_dev_level', None)
        lvl = int(lvl) if isinstance(lvl, int) and 1 <= lvl <= 4 else 1
        p = self._profile(lvl - 1)
        desc = (f'固定 {p.get("rpm")} RPM' if p.get('mode') != 'curve'
                else '智能变频（该档曲线）')
        if p.get('mode') == 'onboard_curve':
            desc = '板载四点曲线'
        self.lbl_level.setText(f'当前设备档位：LV{lvl} → {desc}')

    def _show_curve(self, idx):
        if not self.onboard.isHidden():
            self._slot_drafts[self._edit_idx] = self.onboard.draft()
        self._edit_idx = idx
        onboard = self.cmb_mode[idx].currentData() == 'onboard_curve'
        self.onboard.setVisible(onboard)
        self.curve.setVisible(not onboard)
        self.cmb_curve_preset.setEnabled(not onboard and self.tgl_follow.isChecked())
        if onboard:
            self.onboard.load_slot(idx)
            draft = self._slot_drafts.get(idx)
            if draft:
                self.onboard.source.setCurrentIndex(int(draft['source'] == 'gpu'))
                self.onboard.load(draft['points'])
            self.lbl_editing.setText(f'LV{idx+1} 板载草稿 · 点击写入或同步全部档位后生效')
            return
        p = self._profile(idx)
        self.curve.blockSignals(True)
        self.curve.set_curve(p.get('curve') or [])
        self.curve.blockSignals(False)
        self.lbl_editing.setText(
            f'正在编辑 LV{idx + 1} 的曲线 —— 拖圆点即改, 停止拖动后自动保存')

    def _write_slot(self, draft):
        self._slot_drafts[draft['level'] - 1] = draft
        self._apply_slots(draft['level'])

    def _sync_all_slots(self):
        if not self.onboard.isHidden():
            self._slot_drafts[self._edit_idx] = self.onboard.draft()
        self._apply_slots(0)

    def _apply_slots(self, only):
        self._save_timer.stop()
        if only and self._pending is not None and self._pending != only - 1:
            self._commit()
        self._pending = None
        profiles = copy.deepcopy(self.cfg.button_profiles)
        for i in ([only - 1] if only else range(4)):
            p = profiles[i]
            p.update(mode=self.cmb_mode[i].currentData(), rpm=self.spin_rpm[i].value())
            if p['mode'] == 'onboard_curve' and i in self._slot_drafts:
                draft = self._slot_drafts[i]
                p.update(onboard_curve=draft['points'], onboard_source=draft['source'])
        self.setEnabled(False)
        try:
            try:
                result = self.ctx['worker'].apply_button_profiles(profiles, only=only)
            except Exception as exc:
                result = dict(ok=False, button_profiles=self.cfg.button_profiles,
                              message=f'写入结果未确认 · {exc or type(exc).__name__}')
            self.cfg.button_profiles = result['button_profiles']
            if not result['ok']:
                self._load_ui(only)
            self.lbl_editing.setText(result['message'])
            self.onboard.note.setText(result['message'])
            self._update_level()
        finally:
            self.setEnabled(True)

    # ---- 交互 (全部走 debounce, 不即时写盘/写设备) ----
    def _schedule(self, idx):
        if self._pending is not None and self._pending != idx:
            self._commit()
        self._pending = idx
        self._save_timer.start()          # 重复触发自动重置计时 (只保留最后一次)

    def _commit(self):
        """debounce 到期: 离线落盘 / 在线固定档走可回滚写槽核验，失败自动恢复配置与界面。"""
        i = self._pending
        self._pending = None
        if i is None:
            return
        cfg = self.cfg
        ps = cfg.button_profiles
        mode = self.cmb_mode[i].currentData()
        if mode == 'onboard_curve':
            return  # 预览不能激活跟随后台写入。
        if (mode == 'fixed' and cfg.button_follow_enabled
                and getattr(self.ctx['worker'].device, 'connected', False)
                and hasattr(self.ctx['worker'], 'apply_button_profiles')):
            self._apply_slots(i + 1)
            return
        ps[i]['mode'] = mode
        ps[i]['rpm'] = int(self.spin_rpm[i].value())
        cfg.save()
        is_curve = ps[i]['mode'] == 'curve'
        self.spin_rpm[i].setEnabled(not is_curve)
        self.cmb_preset[i].setEnabled(not is_curve)
        self.btn_edit[i].setEnabled(is_curve)
        if not is_curve and cfg.button_follow_enabled:
            self.ctx['worker'].request_button_push(i + 1)

    def _preview_mode(self, idx):
        # 切下拉只预览，不能把之前的定时提交套用到新的模式。
        if self._pending == idx:
            self._save_timer.stop()
            self._pending = None
        self._sync_enabled()
        if self.cmb_mode[idx].currentData() != 'fixed' or idx == self._edit_idx:
            self._show_curve(idx)

        if self.cmb_mode[idx].currentData() != self._profile(idx).get('mode'):
            self.lbl_editing.setText(f'LV{idx+1} 模式预览 · 点击「同步全部档位到设备」确认')

    def _row_changed(self, idx):
        self._schedule(idx)

    def _preset_picked(self, idx):
        pc = self.cmb_preset[idx]
        val = pc.currentData()
        if val is None:
            return
        self.spin_rpm[idx].setValue(int(val))
        pc.blockSignals(True)
        pc.setCurrentIndex(0)
        pc.blockSignals(False)
        self._schedule(idx)

    def _curve_changed(self, pct_list):
        cfg = self.cfg
        i = getattr(self, '_edit_idx', 0)
        cfg.button_profiles[i]['curve'] = [
            [t, int(p / 100 * MAX_RPM)] for t, p in zip(TEMPS, pct_list)]
        cfg.save()

    def _curve_preset_picked(self, _x):
        pts = self.cmb_curve_preset.currentData()
        if not pts:
            return
        i = getattr(self, '_edit_idx', 0)
        self.cfg.button_profiles[i]['curve'] = [list(p) for p in pts]
        self.cfg.button_profiles[i]['mode'] = 'curve'
        self.cfg.save()
        self.cmb_mode[i].blockSignals(True)
        self.cmb_mode[i].setCurrentIndex(max(0, self.cmb_mode[i].findData('curve')))
        self.cmb_mode[i].blockSignals(False)
        self._show_curve(i)
        self._sync_enabled()
        self.cmb_curve_preset.blockSignals(True)
        self.cmb_curve_preset.setCurrentIndex(0)
        self.cmb_curve_preset.blockSignals(False)
        self.lbl_editing.setText(
            f'已把预设曲线套用到 LV{i + 1}（模式同步改为智能变频，可继续拖圆点微调）')

    def _read_from_device(self):
        self._save_timer.stop()
        self._pending = None
        n = self.ctx['worker'].read_device_button_profiles()
        if n:
            self._load_ui()
        self.lbl_editing.setText(
            f'已从设备读回 {n}/4 档曲线作为初始配置（= 设备出厂行为，可逐档微调）'
            if n else '读取失败：设备未连接？详见「关于」页日志')

    def _follow_toggled(self, on):
        cfg = self.cfg
        main = self.ctx.get('main')
        if on:
            # 互斥 (2026-10-11 用户要求): 开启按键控制会自动关掉"智能变频/档位自动切换"并置灰
            if main is not None and hasattr(main, 'set_exclusive_mode'):
                main.set_exclusive_mode('follow')
            else:                                     # 无主窗口 (自检环境) 时退化为直接改配置
                cfg.button_follow_enabled = True
                cfg.curve_enabled = False
                cfg.tec_auto_enabled = False
                cfg.save()
        else:
            cfg.button_follow_enabled = False
            cfg.save()
            if main is not None and hasattr(main, 'sync_mode_exclusivity'):
                main.sync_mode_exclusivity()
        self._sync_enabled()
