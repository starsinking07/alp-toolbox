# -*- coding: utf-8 -*-
"""History trend chart widgets extracted from brb02.gui.pages."""
from __future__ import annotations

import datetime as _dt
import time

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QPushButton, QSizePolicy, QWidget

from .theme import chart_color

MAX_RPM = 4800


class SeriesPill(QPushButton):
    def __init__(self, label: str, color: str):
        super().__init__(f'● {label}')
        self.setObjectName('SeriesPill')
        self.color = color
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self._apply()
        self.toggled.connect(lambda _on: self._apply())

    def _apply(self):
        on = self.isChecked()
        red, green, blue, _alpha = QColor(self.color).getRgb()
        rgb = f'{red},{green},{blue}'
        bg = f'rgba({rgb},0.14)' if on else 'transparent'
        self.setStyleSheet(
            f'QPushButton {{ border:none; border-radius:13px; padding:5px 14px; font-size:12px;'
            f' color:{self.color if on else "#98a2b3"};'
            f' background:{bg}; }}')

    def set_color(self, color):
        if color != self.color:
            self.color = color
            self._apply()


class HistoryChart(QWidget):
    """趋势图 + 系列胶囊 + 摘要瓦片 (功能 #3)。"""

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.dark = False
        self.show = {'cpu': True, 'gpu': True, 'fan': True}
        self.setMinimumHeight(260)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_dark(self, dark):
        self.dark = dark

    def paintEvent(self, ev):
        hist = list(self.ctx['worker'].history)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        grid = QColor(chart_color('grid', self.dark))
        tick = QColor(chart_color('tick', self.dark))
        pad_l, pad_r, pad_t, pad_b = 56, 52, 12, 26
        plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b

        if len(hist) >= 2:
            t_end = hist[-1][0]
            window = min(1800.0, max(t_end - hist[0][0], 60.0))
            t_start = t_end - window
        else:
            t_end, t_start, window = time.time(), time.time() - 1800.0, 1800.0

        def x_of(t):
            return pad_l + plot_w * (t - t_start) / window

        def y_rpm(r):
            return pad_t + plot_h * (1 - max(0.0, min(1.0, r / MAX_RPM)))

        def y_temp(v):
            return pad_t + plot_h * (1 - max(0.0, min(1.0, (v - 20) / 90.0)))

        f = QFont(); f.setPointSize(8); p.setFont(f)
        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = pad_t + plot_h * frac
            p.setPen(QPen(grid, 1))
            p.drawLine(int(pad_l), int(y), int(w - pad_r), int(y))
        # RPM 纵轴: 数据映射 y_rpm 高转速在顶部, 标签必须 4800(顶) → 0(底) (v3.56 修正颠倒)
        for frac, lbl in ((0.0, '4800'), (0.25, '3600'), (0.5, '2400'), (0.75, '1200'), (1.0, '0')):
            y = pad_t + plot_h * frac
            p.setPen(tick)
            p.drawText(QRectF(0, y - 8, pad_l - 8, 16), Qt.AlignRight | Qt.AlignVCenter, lbl + 'RPM')
        for frac, lbl in ((0.0, '110'), (0.25, '88'), (0.5, '65'), (0.75, '43'), (1.0, '20')):
            y = pad_t + plot_h * frac
            p.setPen(tick)
            p.drawText(QRectF(w - pad_r + 6, y - 8, pad_r - 8, 16), Qt.AlignLeft | Qt.AlignVCenter, lbl + '°C')
        for i in range(5):
            t = t_start + window * i / 4
            x = x_of(t)
            p.setPen(QPen(grid, 1))
            p.drawLine(int(x), int(pad_t), int(x), int(pad_t + plot_h))
            p.setPen(tick)
            lbl = _dt.datetime.fromtimestamp(t).strftime('%H:%M')
            p.drawText(QRectF(x - 26, pad_t + plot_h + 5, 52, 14), Qt.AlignCenter, lbl)

        if len(hist) < 2:
            p.setPen(tick)
            p.drawText(self.rect(), Qt.AlignCenter, '等待更多样本…')
            return

        series = [('cpu', 1, chart_color('cpu', self.dark)),
                  ('gpu', 2, chart_color('gpu', self.dark)),
                  ('fan', 3, chart_color('fan', self.dark))]
        GAP = 5.0
        for key, idx, color in series:
            if not self.show[key]:
                continue
            pts = []
            for (t, c, g, r, _cp, _gp) in hist:
                if t < t_start - 5:
                    continue
                v = {1: c, 2: g, 3: r}[idx]
                if v is None:
                    continue
                y = y_rpm(v) if key == 'fan' else y_temp(v)
                pts.append((t, x_of(t), y))
            if len(pts) < 2:
                continue
            p.setPen(QPen(QColor(color), 2.4))
            prev = None
            for (t, x, y) in pts:
                if prev is None or t - prev[0] > GAP:
                    prev = (t, x, y)
                    continue
                p.drawLine(QPointF(prev[1], prev[2]), QPointF(x, y))
                prev = (t, x, y)


class MiniHistory(QWidget):
    """状态页迷你历史图 (对齐原版 温度与风扇历史 卡)。"""

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.dark = False
        self.setMinimumHeight(210)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_dark(self, dark):
        self.dark = dark

    def paintEvent(self, ev):
        hist = list(self.ctx['worker'].history)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        grid = QColor(chart_color('grid', self.dark))
        tick = QColor(chart_color('tick', self.dark))
        pad_l, pad_r, pad_t, pad_b = 10, 10, 8, 8
        plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
        p.setPen(QPen(grid, 1))
        p.drawRoundedRect(QRectF(pad_l, pad_t, plot_w, plot_h), 10, 10)
        if len(hist) < 2:
            p.setPen(tick)
            p.drawText(self.rect(), Qt.AlignCenter, '等待数据…')
            return
        t_end = hist[-1][0]
        window = min(1800.0, max(t_end - hist[0][0], 60.0))
        t_start = t_end - window

        def x_of(t):
            return pad_l + plot_w * (t - t_start) / window

        def y_of(frac):
            return pad_t + plot_h * (1 - frac)

        f = QFont(); f.setPointSize(8); p.setFont(f)
        for key, idx, ck in (('cpu', 1, 'cpu'), ('gpu', 2, 'gpu'),
                             ('fan', 3, 'fan'), ('total', 4, 'cpu')):
            color = chart_color(ck, self.dark)
            pts = []
            for (t, c, g, r, _cp, _gp) in hist:
                if key == 'total':
                    v = (c or 0) + (g or 0)      # 温度和 (示意)
                    frac = max(0.0, min(1.0, (v - 40) / 100))
                else:
                    v = {1: c, 2: g, 3: r}[idx]
                    if not v:
                        continue
                    frac = (max(0.0, min(1.0, v / MAX_RPM)) if key == 'fan'
                            else max(0.0, min(1.0, (v - 25) / 70)))
                pts.append((t, x_of(t), y_of(frac)))
            if len(pts) >= 2:
                p.setPen(QPen(QColor(color), 1.6))
                prev = None
                for (t, x, y) in pts:
                    if prev is None or t - prev[0] > 5:
                        prev = (t, x, y)
                        continue
                    p.drawLine(QPointF(prev[1], prev[2]), QPointF(x, y))
                    prev = (t, x, y)
        p.setPen(tick)
        for i in (0, 1):
            t = t_start + window * i
            x = x_of(t)
            lbl = _dt.datetime.fromtimestamp(t).strftime('%H:%M')
            p.drawText(QRectF(min(x, w - 60), pad_t + plot_h - 18, 60, 14),
                       Qt.AlignLeft, lbl)
