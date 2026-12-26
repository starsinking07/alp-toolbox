"""BRB02 板载曲线草稿。仅显式应用或开启开关时提交。"""
from itertools import combinations
from math import isfinite

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QComboBox, QGridLayout, QHBoxLayout, QLabel,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

from brb02.config import ONBOARD_DEFAULT, estimate_onboard as estimate, onboard_points
from .theme import active_theme
from .curve_editor import CurveEditor, TEMPS


def fit_four(curve):
    # 与 19 点编辑器使用相同采样网格，固定两端，枚举中间两点使平方误差最小。
    samples = []
    for t, pct in zip(TEMPS, CurveEditor.resample_pairs(curve, 4800)):
        rpm = max(samples[-1][1] if samples else 0, min(4800, round(48 * pct)))
        samples.append([int(t), rpm])
    choices = ([samples[0], a, b, samples[-1]] for a, b in combinations(samples[1:-1], 2))
    return onboard_points(min(choices, key=lambda pts: sum(
        (estimate(pts, t) - r) ** 2 for t, r in samples)))


class CurvePlot(QWidget):
    moved = Signal(int, int, int)

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.points = onboard_points(ONBOARD_DEFAULT)
        self.drag = None
        self.temp = None
        self.setMinimumSize(260, 196)

    def area(self):
        return QRectF(44, 15, self.width() - 74, self.height() - 44)

    def pos_for(self, t, r):
        a = self.area()
        return QPointF(a.left() + a.width() * t / 110, a.bottom() - a.height() * r / 4800)

    def paintEvent(self, event):
        a = self.area()
        if a.width() <= 0 or a.height() <= 0:
            return
        theme = active_theme()
        dark = getattr(theme, 'dark', self.ctx.get('dark', False))
        primary = getattr(theme, 'primary', None) or getattr(theme, 'palette', {}).get('primary')
        fallback = '#ff4b26' if dark else '#2f6df6'
        accent = QColor(primary or getattr(self.ctx.get('theme'), 'primary', fallback))
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        ink = QColor('#d1d5db' if dark else '#475569')
        for rpm in range(0, 4801, 1200):
            y = self.pos_for(0, rpm).y()
            p.setPen(ink)
            p.drawText(QPointF(1, y + 4), str(rpm))
            p.setPen(QColor(128, 128, 128, 55))
            p.drawLine(QPointF(a.left(), y), QPointF(a.right(), y))
        p.setPen(ink)
        for t in (0, 25, 50, 75, 110):
            p.drawText(self.pos_for(t, 0) + QPointF(-8, 20), f'{t}°')
        if self.temp:
            x = self.pos_for(min(110, max(0, self.temp)), 0).x()
            p.setPen(QPen(accent, 1.5, Qt.DashLine))
            p.drawLine(QPointF(x, a.top()), QPointF(x, a.bottom()))
        p.setPen(QPen(accent, 2.5))
        dots = [self.pos_for(*pt) for pt in self.points]
        prev = self.pos_for(0, self.points[0][1])
        for dot in dots + [self.pos_for(110, self.points[-1][1])]:
            p.drawLine(prev, dot)
            prev = dot
        p.setBrush(QColor('white'))
        for dot in dots:
            p.drawEllipse(dot, 6, 6)
        p.end()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            d, i = min(((self.pos_for(*pt) - e.position()).manhattanLength(), i)
                       for i, pt in enumerate(self.points))
            self.drag = i if d <= 16 else None

    def mouseMoveEvent(self, e):
        if self.drag is not None:
            a = self.area()
            if a.width() <= 0 or a.height() <= 0:
                return
            self.moved.emit(self.drag, round(110 * (e.position().x() - a.left()) / a.width()),
                            round(4800 * (a.bottom() - e.position().y()) / a.height()))

    def mouseReleaseEvent(self, e):
        self.drag = None


def apply_profile(ctx, name, profile):
    cfg = ctx['cfg']
    result = ctx['worker'].apply_brb02_onboard_curve(**profile, enable=True)
    if result.get('ok'):
        cfg.brb02_smart_engine = 'onboard'
        cfg.brb02_onboard_curve = onboard_points(profile['points'])
        cfg.brb02_onboard_curve_source = profile['source']
        cfg.brb02_onboard_curve_level = profile['level']
        if name is not None:
            cfg.brb02_onboard_curve_active = name
            cfg.brb02_onboard_curve_profiles[name] = profile
        cfg.save()
        flush = getattr(ctx['worker'], 'flush_config', None)
        if callable(flush):
            flush()
    ctx['main'].sync_mode_exclusivity()
    return result


class OnboardEditor(QWidget):
    def __init__(self, ctx, toggle=None, *, write_slot=None):
        super().__init__()
        self.ctx, self.toggle = ctx, toggle
        self.write_slot = write_slot
        cfg = ctx['cfg']
        self.temps = (None, None)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if not write_slot:
            profiles = QHBoxLayout()
            self.profiles = QComboBox()
            self.profiles.currentTextChanged.connect(self.select_profile)
            profiles.addWidget(QLabel('方案'))
            profiles.addWidget(self.profiles, 1)
            for text, callback in [('＋ 新建', self.new_profile), ('保存方案', self.save_profile),
                                   ('删除', self.delete_profile)]:
                button = QPushButton(text)
                button.clicked.connect(callback)
                profiles.addWidget(button)
            layout.addLayout(profiles)
        top = QHBoxLayout()
        self.source, self.level = QComboBox(), QComboBox()
        self.source.addItems(['CPU', 'GPU'])
        self.level.addItems(['L1 低噪', 'L2 平衡', 'L3 强效', 'L4 超频'])
        self.source.setCurrentIndex(int(cfg.brb02_onboard_curve_source == 'gpu'))
        self.level.setCurrentIndex(cfg.brb02_onboard_curve_level - 1)
        self.level.setToolTip(
            '选择将四点曲线保存到散热器 LV1–LV4 中的哪一个硬件档位并立即启用；'
            '日常推荐保持 L4 超频（最高支持 4800 RPM），也可分档保存多套曲线'
        )
        if toggle is not None:
            top.addWidget(QLabel('启用'))
            top.addWidget(toggle)
        self.level.setEnabled(not write_slot)
        for w in (QLabel('温源'), self.source, QLabel('设备档位'), self.level):
            top.addWidget(w)
        top.addStretch()
        layout.addLayout(top)
        row = QHBoxLayout()
        self.plot = CurvePlot(ctx)
        row.addWidget(self.plot, 1)
        grid = QGridLayout()
        row.addLayout(grid)
        layout.addLayout(row)
        self.spins = []
        for i in range(4):
            pair = (QSpinBox(), QSpinBox())
            self.spins.append(pair)
            grid.addWidget(QLabel(f'点 {i+1}'), i, 0)
            for j, box in enumerate(pair):
                box.setRange(0, (110, 4800)[j])
                box.setSuffix((' °C', ' RPM')[j])
                box.setKeyboardTracking(False)
                box.valueChanged.connect(lambda _, k=i: self.move_point(
                    k, *(b.value() for b in self.spins[k])))
                grid.addWidget(box, i, j + 1)
        self.live, self.note = QLabel(), QLabel()
        self.live.setWordWrap(True)
        layout.addWidget(self.live)
        buttons = QGridLayout()
        for i, (label, fn) in enumerate((
                ('从 19 点曲线拟合', self.fit),
                ('读取设备曲线', self.read), ('重置默认', lambda: self.load(ONBOARD_DEFAULT)),
                ('应用到散热器', self.apply))):
            if write_slot and i in (1, 2):
                continue
            button = QPushButton(label)
            if i == 3:
                self.apply_button = button
            button.clicked.connect(fn)
            buttons.addWidget(button, i // 2, i % 2)
        layout.addLayout(buttons)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.plot.moved.connect(self.move_point)
        self.source.currentIndexChanged.connect(self.changed)
        self.level.currentIndexChanged.connect(self.changed)
        if write_slot:
            self.load_slot(0)
        else:
            toggle.toggled = self.switch
            self.reload_profiles()
            self.note.setText('编辑和保存方案只修改本地草稿，点击「应用到散热器」后生效')

    def fit(self):
        cfg = self.ctx['cfg']
        curve = cfg.button_profiles[self.level.currentIndex()]['curve'] if self.write_slot else cfg.curve
        self.load(fit_four(curve))

    def load_slot(self, index):
        p = self.ctx['cfg'].button_profiles[index]
        self.level.setCurrentIndex(index)
        self.source.setCurrentIndex(int(p.get('onboard_source') == 'gpu'))
        self.load(p.get('onboard_curve', ONBOARD_DEFAULT))
        self.apply_button.setText(f'写入 LV{index + 1} 到设备')

    def draft(self):
        return dict(points=onboard_points(self.plot.points), source=self.source.currentText().lower(),
                    level=self.level.currentIndex() + 1)

    def reload_profiles(self, selected=None):
        cfg = self.ctx['cfg']
        with QSignalBlocker(self.profiles):
            self.profiles.clear()
            self.profiles.addItems(['默认'] + sorted(set(cfg.brb02_onboard_curve_profiles) - {'默认'}))
            self.profiles.setCurrentText(selected or cfg.brb02_onboard_curve_active)
        self.select_profile(self.profiles.currentText())

    def select_profile(self, name):
        cfg = self.ctx['cfg']
        p = cfg.onboard_profile(name)
        if not p:
            return
        self.source.setCurrentIndex(int(p['source'] == 'gpu'))
        self.level.setCurrentIndex(p['level'] - 1)
        self.load(p['points'])

    def save_profile(self):
        cfg = self.ctx['cfg']
        cfg.brb02_onboard_curve_profiles[self.profiles.currentText()] = self.draft()
        cfg.save()
        self.note.setText('方案已保存，未写入设备')

    def new_profile(self):
        cfg = self.ctx['cfg']
        profiles = cfg.brb02_onboard_curve_profiles
        profiles.setdefault('默认', cfg.onboard_profile('默认'))
        i = 1
        while f'方案{i}' in profiles:
            i += 1
        name = f'方案{i}'
        profiles[name] = self.draft()
        cfg.save()
        self.reload_profiles(name)

    def delete_profile(self):
        cfg = self.ctx['cfg']
        name = self.profiles.currentText()
        if name == '默认':
            return
        cfg.brb02_onboard_curve_profiles.pop(name, None)
        if cfg.brb02_onboard_curve_active == name:
            cfg.brb02_onboard_curve_active = '默认'
        cfg.save()
        self.reload_profiles()

    def load(self, points):
        self.plot.points = onboard_points(points)
        for pair, pt in zip(self.spins, self.plot.points):
            for box, value in zip(pair, pt):
                with QSignalBlocker(box):
                    box.setValue(value)
        self.changed()

    def move_point(self, i, t, r):
        pts = self.plot.points
        lo, low = pts[i-1] if i else (-1, 0)
        hi, high = pts[i+1] if i < 3 else (111, 4800)
        pts[i] = [max(lo+1, min(hi-1, t)), max(low, min(high, r))]
        self.load(pts)

    def changed(self):
        self.note.setText('未应用')
        self.on_temps(*self.temps)

    def on_temps(self, cpu, gpu):
        self.temps = cpu, gpu
        is_gpu = self.source.currentIndex() == 1
        t = gpu if is_gpu else cpu
        self.plot.temp = None
        if is_gpu and self.ctx['cfg'].gpu_read_mode == 'never':
            self.live.setText('独显温度采集已关闭，请在「关于 → 独显休眠保护」开启后再选 GPU 温源')
        elif not isinstance(t, (float, int)) or not isfinite(t) or t <= 1:
            self.live.setText('GPU 温度暂不可用，请检查独显休眠保护或选择 CPU' if is_gpu else '等待温源数据')
        else:
            self.plot.temp = t
            self.live.setText(f'{self.source.currentText()} {t:.1f} °C  ·  估算目标 {estimate(self.plot.points, t)} RPM')
        self.plot.update()

    def read(self):
        result = self.ctx['worker'].read_brb02_onboard_curve(self.level.currentIndex()+1)
        if result['ok']:
            if result.get('source'):
                self.source.setCurrentIndex(int(result['source'] == 'gpu'))
            self.load(result['points'])
        self.note.setText(result['message'] + (' · 未应用' if result['ok'] else ''))

    def switch(self, on):
        try:
            self.ctx['main'].set_exclusive_mode('onboard' if on else 'manual')
        finally:
            self._sync_toggle()

    def _sync_toggle(self):
        with QSignalBlocker(self.toggle):
            self.toggle.setChecked(bool(self.ctx['cfg'].brb02_onboard_curve_enabled))

    def apply(self):
        if self.write_slot:
            self.write_slot(self.draft())
            return
        self.setEnabled(False)
        try:
            result = apply_profile(self.ctx, self.profiles.currentText(), self.draft())
            if result.get('ok'):
                self.reload_profiles()
            self.note.setText(result['message'])
        finally:
            self._sync_toggle()
            self.setEnabled(True)
