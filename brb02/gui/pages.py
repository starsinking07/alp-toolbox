# -*- coding: utf-8 -*-
"""页面: 状态 / 曲线 / 设置(控制) / 设备 / 关于 — 对齐 FanControl 真机截图视觉。"""
from __future__ import annotations

import colorsys
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import weakref

from PySide6.QtCore import QRectF, QSignalBlocker, QStandardPaths, Qt, QTimer, QSize, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap, QIcon
from PySide6.QtWidgets import QGraphicsOpacityEffect
from PySide6.QtWidgets import (
    QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QApplication,
    QDialog, QDialogButtonBox, QSlider, QSizePolicy, QSpinBox, QStackedLayout,
    QVBoxLayout, QWidget,
)

from .appearance import AppearanceSettings, load_theme_image
from .curve_editor import CurveEditor, TEMPS, DEFAULT_PCT
from .curve_source_bar import CurveSourceBar, sync_gpu_guard
from .extensions_ui import ExtensionCard, ExtensionsPanel, make_extension_subcard
from .gear_slider import GEAR_COLORS, GearSlider
from .glass import GlassFrame
from .brb03_page import Brb03Page
from .brb02_onboard_curve import OnboardEditor, apply_profile, estimate, fit_four
from .brb03_curve import Brb03Curve, cooling_points
from . import motion
from brb02 import protocol
from brb02.curve_share import avoid_resonance_band, decode_curve_code, encode_curve_code
from brb02.diagnostics import APP_VERSION, BUILD_LABEL
from brb02.device_models import model_info
from brb02.lighting_specs import period_to_slider, slider_to_period, strip_spec
from brb02.github_mirror import MIRROR_OPTIONS, resolve_mirror_prefix, rewrite_github_url, validate_mirror_prefix
from brb02 import overlay_extension, runtime_health as health
from brb02.overlay_extension import INSTALLER_NAME, overlay_extension_info
from brb02.logbuf import LOGBUF
from brb02.temps import (
    REASON_DRIVER, REASON_INIT, REASON_LHM, REASON_NO_ADMIN, REASON_NO_PAWNIO,
    _PAWNIO_REPAIR_BUSY, _PAWNIO_REPAIR_LOCK, _cached_driver_info, _pawnio_setup_path, _repair_pawnio_driver,
)
from brb02.runtime.dgpu_guard import GPU_STATE_NOT_POLLED, GPU_STATE_UNAVAILABLE
from .theme import active_theme, appearance_colors, chart_color, temp_color
from .widgets import ConnPill, CopyButton, FanIcon, SemiGauge, Toggle, make_card, style_combo_popup

try:
    from shiboken6 import isValid as _qt_valid
except ImportError:
    def _qt_valid(obj) -> bool:
        return obj is not None

GEARS = list(zip(('静音', '标准', '强劲', '超频', '极限'), GEAR_COLORS))
MAX_RPM = 4800
# 档位基准转速的配置键 (⚠️ 与 GEARS 的**显示名**不同, 历史遗留两套命名; 2026-10-18 修正)
GEAR_PRESET_KEYS = ['低噪', '平衡', '强效', '超频', '极限']


def _card(title=None, hint=None):
    return make_card(title, hint)


class _ClickLabel(QLabel):
    """可点击的 QLabel —— 用于"CPU 温度读不到"横幅的修复入口。"""

    clicked = Signal()

    def mouseReleaseEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(ev)


def _format_pawnio_service(svc: dict | None) -> str:
    if not svc:
        return '状态未知'
    state = {
        'running': '运行中', 'stopped': '已停止', 'start_pending': '正在启动',
        'stop_pending': '正在停止', 'paused': '已暂停', 'missing': '服务缺失',
        'error': '查询失败',
    }.get(svc.get('state'), '状态未知')
    start_type = svc.get('startType')
    if start_type and start_type not in ('missing', 'unknown'):
        state += f'({start_type})'
    if svc.get('driverExists') is False:
        state += '，驱动文件缺失'
    return state


def _cpu_reason_text(reason: str | None, lhm_error=None) -> str:
    """CPU 温度不可用的横幅文案: 说清"为什么"+"怎么办", 不写模糊的"驱动未就绪"。"""
    if reason == REASON_LHM and health.is_motw_load_error(lhm_error):
        return health.motw_banner_text()
    return {
        REASON_NO_ADMIN: 'CPU 温度需要管理员权限 —— 点此查看解决办法',
        REASON_NO_PAWNIO: 'CPU 温度缺少 PawnIO 驱动 —— 点此一键安装',
        REASON_DRIVER: 'PawnIO 驱动需排查 —— 点此查看处理办法',
        REASON_LHM: '温度模块加载失败 —— 点此查看日志排查',
    }.get(reason or '', 'CPU 温度暂不可用 —— 点此查看原因')


def _stat_tile(caption: str, sub: str | None = None):
    tile = QFrame()
    tile.setObjectName('StatTile')
    wl = QVBoxLayout(tile)
    wl.setContentsMargins(16, 12, 16, 12)
    wl.setSpacing(3)
    cap = QLabel(caption)
    cap.setObjectName('StatCap')
    val = QLabel('--')
    val.setObjectName('StatVal')
    wl.addWidget(cap)
    wl.addWidget(val)
    if sub is not None:
        s = QLabel(sub)
        s.setObjectName('StatCap')
        wl.addWidget(s)
    return tile, val


def _icon_box(kind: str) -> QFrame:
    """图标框: kind 支持 CPU/GPU/FAN 矢量图标或任意字符字形"""
    box = QFrame()
    box.setObjectName('IconBox')
    box.setFixedSize(40, 40)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    if kind.lower() in ('cpu', 'gpu', 'fan', 'cooler'):
        from .widgets import draw_icon_pixmap
        ch = QLabel()
        ch.setAlignment(Qt.AlignCenter)
        ch.setStyleSheet('background: transparent;')
        ch.setPixmap(draw_icon_pixmap(kind.lower(), 20, '#66758a'))
        lay.addWidget(ch)
    else:
        ch = QLabel(kind)
        ch.setObjectName('IconChar')
        ch.setAlignment(Qt.AlignCenter)
        lay.addWidget(ch)
    return box


def _setting_row(title: str, desc: str = '', icon: str = '⚙', widget: QWidget | None = None):
    w = QFrame()
    w.setObjectName('SettingRow')
    h = QHBoxLayout(w)
    h.setContentsMargins(14, 12, 14, 12)
    h.setSpacing(12)
    h.addWidget(_icon_box(icon))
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


def _pill(text: str, color: str, bg_alpha=0.12) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f'color:{color}; background:rgba({int(color[1:3],16)},{int(color[3:5],16)},'
        f'{int(color[5:7],16)},{bg_alpha}); border-radius:11px; padding:3px 12px;')
    lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    return lbl


def _dim_widget(w: QWidget, dim: bool, tip: str = ''):
    """依赖禁用的可视化: 透明度压暗 + tooltip 说明 (自定义 QSS 不渲染 disabled 态)。"""
    w.setEnabled(not dim)
    w.setToolTip(tip)
    if dim:
        eff = w.graphicsEffect()
        if not isinstance(eff, QGraphicsOpacityEffect):
            eff = QGraphicsOpacityEffect(w)
            w.setGraphicsEffect(eff)
        eff.setOpacity(0.45)
    elif w.graphicsEffect() is not None:
        w.setGraphicsEffect(None)


# ================= 状态页 =================
class _CoolerPhoto(QLabel):
    def __init__(self):
        super().__init__()
        self.setObjectName('CoolerProductPhoto')
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self._hero_mode = False
        self._painted_by_card = False
        self.setMaximumWidth(268)
        self.setFixedHeight(118)

    def set_hero_mode(self, hero: bool, *, painted_by_card: bool = False):
        self._painted_by_card = bool(hero and painted_by_card)
        if self._hero_mode == hero:
            self.update()
            return
        self._hero_mode = hero
        self.setMaximumWidth(372 if hero else 268)
        self.setFixedHeight(134 if hero else 118)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return QSize(360, 134) if self._hero_mode else QSize(252, 118)

    def minimumSizeHint(self):
        return QSize(140, 134) if self._hero_mode else QSize(108, 118)

    def paintEvent(self, event):
        if self._painted_by_card:
            return
        photo = self.pixmap()
        if photo.isNull():
            return
        bounds = self.rect() if self._hero_mode else self.rect().adjusted(4, 6, -4, -6)
        size = photo.size().scaled(bounds.size(), Qt.KeepAspectRatio)
        x = (bounds.right() - size.width() + 1) if self._hero_mode else (bounds.x() + (bounds.width() - size.width()) / 2)
        y = (bounds.bottom() - size.height() + 1) if self._hero_mode else (bounds.y() + (bounds.height() - size.height()) / 2)
        target = QRectF(x, y, size.width(), size.height())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawPixmap(target, photo, QRectF(photo.rect()))
        painter.end()


_GPU_SLEEP_TOOLTIP = '独显休眠保护中（独显唤醒时自动读取，也可在「关于」页切换为始终读取）'


def _gpu_read_disabled(gpu_source, cfg):
    return gpu_source == GPU_STATE_NOT_POLLED and getattr(cfg, 'gpu_read_mode', 'auto') == 'never'


def _gpu_temp_available(source, gpu, cfg):
    return (source not in (GPU_STATE_UNAVAILABLE, GPU_STATE_NOT_POLLED, 'init')
            and not _gpu_read_disabled(source, cfg) and getattr(cfg, 'gpu_read_mode', 'auto') != 'never'
            and (gpu or 0) > 0)


def _gpu_source_hint(gpu_source: str | None, cfg=None) -> str:
    """Return consistent tooltip describing the current GPU temperature source."""
    if _gpu_read_disabled(gpu_source, cfg):
        return '独显读取已关闭。当前已选择「不读取独显」，可在「关于」页的「独显休眠保护」切回「自动休眠保护」或「始终读取独显温度」。'
    if not isinstance(gpu_source, str):
        return ''
    return {
        GPU_STATE_UNAVAILABLE: '当前驱动未提供可用的 GPU 温度',
        GPU_STATE_NOT_POLLED: _GPU_SLEEP_TOOLTIP,
        'lhm': '温度来源为 LibreHardwareMonitor',
        'wddm': '温度来源为 Windows 显卡驱动',
        'init': '正在读取 GPU 温度',
    }.get(gpu_source, '')


def _gpu_model_display(gpu_name: str, gpu_source: str | None, cfg=None) -> tuple[str, str]:
    """Return display pill/label text and tooltip for GPU model and sleep state."""
    if _gpu_read_disabled(gpu_source, cfg):
        return gpu_name or '已关闭', _gpu_source_hint(gpu_source, cfg)
    if gpu_name:
        return gpu_name, (_GPU_SLEEP_TOOLTIP if gpu_source == GPU_STATE_NOT_POLLED else '')
    if gpu_source == GPU_STATE_NOT_POLLED:
        return '独显休眠中', _GPU_SLEEP_TOOLTIP
    return '未识别', ''


def brb02_mode_text(cfg):
    if cfg.brb02_onboard_curve_enabled:
        return '板载四点曲线'
    if cfg.button_follow_enabled:
        return '物理按键跟随'
    if cfg.curve_enabled:
        return '智能变频'
    return '档位自动切换' if cfg.tec_auto_enabled else '手动模式'


class StatusPage(QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.dark = ctx.get('dark', False)
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        # hero
        hero, _, hv = _card()
        self.hero_card = hero
        row = QHBoxLayout()
        row.setSpacing(16)
        icon_wrap = QFrame()
        icon_wrap.setFixedSize(64, 64)
        self.icon_wrap = icon_wrap
        icon_wrap.setStyleSheet(
            f"background:{'#1a2029' if self.dark else '#e8eefc'}; border-radius:18px;")
        il = QVBoxLayout(icon_wrap)
        il.setContentsMargins(0, 0, 0, 0)
        self.fan_icon = FanIcon(36, '#ff4b26' if self.dark else '#2f6df6',
                                bg='#1a2029' if self.dark else '#e8eefc')   # = icon_wrap 底色, opaque 重绘不拖整窗
        il.addWidget(self.fan_icon, 0, Qt.AlignCenter)
        row.addWidget(icon_wrap, 0, Qt.AlignVCenter)

        details = QWidget()
        col = QVBoxLayout(details)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(7)
        name_row = QHBoxLayout()
        name_row.setSpacing(10)
        self.lbl_name = QLabel('未识别散热器')
        self.lbl_name.setStyleSheet('font-size:22px; font-weight:800; background:transparent;')
        name_row.addWidget(self.lbl_name)
        self.lbl_conn = ConnPill(self.dark)      # 呼吸圈连接胶囊 (§9 pulse-ring)
        name_row.addWidget(self.lbl_conn)
        self.lbl_ready = QLabel('')
        name_row.addWidget(self.lbl_ready)
        name_row.addStretch(1)
        col.addLayout(name_row)
        self.lbl_mode = QLabel('手动模式')
        self.lbl_mode.setObjectName('CardHint')
        self.lbl_mode.setWordWrap(True)
        col.addWidget(self.lbl_mode)
        row.addWidget(details, 1, Qt.AlignVCenter)

        self._hero_actions = QWidget()
        self._hero_actions_layout = QHBoxLayout(self._hero_actions)
        self._hero_actions_layout.setContentsMargins(0, 5, 0, 0)
        self._hero_actions_layout.setSpacing(14)
        self.smart_control = QWidget()
        smart_wrap = QHBoxLayout(self.smart_control)
        smart_wrap.setContentsMargins(0, 0, 0, 0)
        smart_wrap.setSpacing(6)
        cap = QLabel('智能变频')
        self.smart_caption = cap
        cap.setAlignment(Qt.AlignCenter)
        cap.setObjectName('StatCap')
        smart_wrap.addWidget(cap)
        self.tgl_smart = Toggle(ctx['cfg'].curve_enabled,
                                '#ff4b26' if self.dark else '#2f6df6')
        self.tgl_smart.toggled = self._smart_toggled
        smart_wrap.addWidget(self.tgl_smart, 0, Qt.AlignCenter)
        self._hero_actions_layout.addWidget(self.smart_control, 0, Qt.AlignVCenter)

        self.btn_disconnect = QPushButton('断开')
        self.btn_disconnect.setObjectName('Primary')
        self.btn_disconnect.setCursor(Qt.PointingHandCursor)
        self.btn_disconnect.clicked.connect(self._disconnect)
        self._hero_actions_layout.insertWidget(0, self.btn_disconnect, 0, Qt.AlignVCenter)
        col.addWidget(self._hero_actions, 0, Qt.AlignLeft)
        self.product_photo = _CoolerPhoto()
        self.product_photo.hide()
        self._photo_source = None
        self._photo_pack = None
        self._follow_since = None
        self._follow_readback = None
        self._follow_accept_cached_target = bool(self.ctx['cfg'].button_follow_enabled)
        self._product_pixmaps = {}
        row.addWidget(self.product_photo, 1, Qt.AlignBottom | Qt.AlignRight)
        hv.addLayout(row)
        v.addWidget(hero)
        self.power_warn_banner = QLabel('')
        self.power_warn_banner.setObjectName('PowerWarnBanner')
        self.power_warn_banner.setWordWrap(True)
        self.power_warn_banner.setStyleSheet(
            'QLabel#PowerWarnBanner {'
            '  background: rgba(245, 158, 11, 0.14);'
            '  border: 1px solid rgba(245, 158, 11, 0.45);'
            '  border-radius: 10px;'
            '  color: #b45309;'
            '  padding: 8px 14px;'
            '  font-size: 13px;'
            '  font-weight: 600;'
            '}'
        )
        self.power_warn_banner.hide()
        v.addWidget(self.power_warn_banner)
        # 主题扫描线: 已下线 (2026-10-25) —— 常驻半透明大面积动画在真机上
        # 持续拖动整窗刷新 (perf_log 实证), 流畅度优先。attach_scan 保留未调用。

        # 三联仪表
        gauges = GlassFrame()
        gauges.setProperty('card', True)
        g = QGridLayout(gauges)
        g.setContentsMargins(18, 14, 18, 14)
        self._last_cpu = None
        self._last_gpu = None                  # 主题切换时重刷仪表色用 (自检③)
        self.gauge_cpu = SemiGauge('CPU 温度', '°C', self.dark, icon_kind='cpu')
        self.gauge_gpu = SemiGauge('GPU 温度', '°C', self.dark, icon_kind='gpu')
        self.gauge_fan = SemiGauge('风扇转速', 'RPM', self.dark, icon_kind='fan')
        for i, gw in enumerate((self.gauge_cpu, self.gauge_gpu, self.gauge_fan)):
            g.addWidget(gw, 0, i)
        v.addWidget(gauges)

        # 控制与保护 (头部带型号胶囊)
        stats, _, sv = _card()
        stats_head = QHBoxLayout()
        gear_ic = QLabel('◔')
        gear_ic.setStyleSheet('font-size:15px; background:transparent;')
        stats_head.addWidget(gear_ic)
        st_title = QLabel('控制与保护')
        st_title.setObjectName('CardTitle')
        stats_head.addWidget(st_title)
        stats_head.addStretch(1)
        self.pill_cpu_model = _pill('未识别', '#2f6df6')
        self.pill_gpu_model = _pill('未识别', '#2f6df6')
        stats_head.addWidget(self.pill_cpu_model)
        stats_head.addWidget(self.pill_gpu_model)
        sv.addLayout(stats_head)
        grid = QGridLayout()
        grid.setSpacing(12)
        self.stat_lbls = {}
        stat_defs = (('控制模式', '✦'), ('温度状态', '◎'), ('工作模式', '❋'),
                     ('目标转速', '❊'), ('当前转速', '✳'))
        for i, (key, glyph) in enumerate(stat_defs):
            tile = QFrame()
            tile.setObjectName('StatTile')
            wl = QVBoxLayout(tile)
            wl.setContentsMargins(16, 12, 16, 12)
            wl.setSpacing(4)
            cap_row = QHBoxLayout()
            cap_row.setSpacing(6)
            g_ic = QLabel(glyph)
            g_ic.setStyleSheet('font-size:12px; color:#98a2b3; background:transparent;')
            cap_row.addWidget(g_ic)
            cap = QLabel(key)
            cap.setObjectName('StatCap')
            if key == '目标转速':
                self.target_caption = cap
            cap_row.addWidget(cap)
            cap_row.addStretch(1)
            wl.addLayout(cap_row)
            val = QLabel('--')
            val.setObjectName('StatVal')
            wl.addWidget(val)
            self.stat_lbls[key] = val
            grid.addWidget(tile, 0, i)
        sv.addLayout(grid)
        v.addWidget(stats)

        # 底部: 迷你曲线 (RPM 轴) + 迷你历史 两列
        bottom = QHBoxLayout()
        bottom.setSpacing(16)
        mini, self.lbl_curve_reference, mv = _card('风扇速度曲线')
        self.curve_caption = QLabel('RPM')
        self.curve_caption.setObjectName('CardHint')
        self.curve_caption.setWordWrap(True)
        mv.addWidget(self.curve_caption)
        self.mini_curve = CurveEditor(self.dark, rpm_axis=True, editable=False)
        self.mini_curve.setMinimumHeight(200)
        mv.addWidget(self.mini_curve)
        self.standard_curve = Brb03Curve(self.dark)
        self.standard_curve.hide()
        mv.addWidget(self.standard_curve)
        # 2026-10-28: 曲线页改完立刻同步到这张卡片, 不再等下一次状态刷新 (原来最多差 1 拍)
        try:
            self.ctx['main'].curveChanged.connect(self._sync_mini_curve)
        except Exception:
            pass
        bottom.addWidget(mini, 5)

        # 功耗统计卡 (CPU / GPU / 散热器风扇: 当前 + 平均)
        minh, _, mhv = _card('功耗统计')
        pgrid = QGridLayout()
        pgrid.setSpacing(12)
        self.pw_cur, self.pw_avg, self.power_tiles = {}, {}, {}
        for i, (key, cap) in enumerate((('cpu', 'CPU 功耗'), ('gpu', 'GPU 功耗'),
                                        ('fan', '散热器风扇'))):
            tile = QFrame()
            tile.setObjectName('StatTile')
            tv = QVBoxLayout(tile)
            tv.setContentsMargins(14, 10, 14, 10)
            tv.setSpacing(3)
            c = QLabel(cap)
            c.setObjectName('StatCap')
            tv.addWidget(c)
            cur = QLabel('-- W')
            cur.setObjectName('StatVal')
            tv.addWidget(cur)
            avg = QLabel('平均 --')
            avg.setObjectName('StatCap')
            tv.addWidget(avg)
            pgrid.addWidget(tile, 0, i)
            self.power_tiles[key] = tile
            self.pw_cur[key] = cur
            self.pw_avg[key] = avg
        mhv.addLayout(pgrid)
        mh_hint = QLabel('平均值为最近 30 分钟统计 · 散热器功耗为功耗计实测标定 (按转速插值)')
        self.lbl_power_hint = mh_hint
        mh_hint.setObjectName('CardHint')
        mhv.addWidget(mh_hint)
        bottom.addWidget(minh, 3)
        v.addLayout(bottom, 1)

    def set_dark(self, dark):
        self.dark = dark
        pack = active_theme()
        colors = self.ctx['theme'].t
        self.fan_icon.color = colors['primary']
        self.fan_icon._bg = colors['tile'] if pack is not None else ('#1a2029' if dark else '#e8eefc')
        self.icon_wrap.setStyleSheet(
            f"background:{self.fan_icon._bg}; border-radius:18px;")
        if pack is not None:
            pill_qss = (f"background:{colors['tile']}; color:{colors['fg']}; "
                        f"border:1px solid {colors['border']}; border-radius:11px; "
                        f"padding:4px 12px; font-size:12px; font-weight:600;")
        else:
            pill_qss = ('background: rgba(47,109,246,0.12); color: #2f6df6; '
                        'border: none; border-radius: 11px; padding: 4px 12px; '
                        'font-size: 12px; font-weight: 600;')
        for pill in (self.pill_cpu_model, self.pill_gpu_model):
            pill.setStyleSheet(pill_qss)
        is_cp = pack is not None and pack.id == 'cyberpunk2077'
        accent_val_qss = f"color:{colors['primary']};" if is_cp else ''
        for key in ('控制模式', '温度状态'):
            if key in self.stat_lbls:
                self.stat_lbls[key].setStyleSheet(accent_val_qss)
        self.lbl_conn.set_dark(dark)
        self.mini_curve.dark = dark          # 风扇速度曲线 (自绘, 颜色随 dark)
        for gw in (self.gauge_cpu, self.gauge_gpu, self.gauge_fan):
            gw.dark = dark
        self._sync_product_photo(model_info(self.ctx['worker'].device)['model'])
        self._reapply_gauge_colors()

    def _sync_product_photo(self, detected):
        cfg = self.ctx['cfg']
        model = next((value for value in (detected, cfg.last_device_model, cfg.device_model)
                      if value in ('BRB02', 'BRB03')), 'BRB02')
        pack = active_theme()
        hero_path = pack.hero_path if pack is not None else ''
        hero_source = ('hero', hero_path)
        product_source = ('product', model)
        if pack is self._photo_pack and self._photo_source in (hero_source, product_source):
            return
        self._photo_pack = pack
        pixmap = QPixmap.fromImage(load_theme_image(hero_path)) if hero_path else QPixmap()
        if pixmap.isNull():
            if model not in self._product_pixmaps:
                image = Path(__file__).with_name('product_images') / f'{model}.png'
                self._product_pixmaps[model] = QPixmap(str(image))
            pixmap = self._product_pixmaps[model]
            self._photo_source = product_source
            accessible_name = '黑鲨风神 Pro 产品图' if model == 'BRB02' else '黑鲨风神产品图'
            self.hero_card._hero_art_pixmap = None
            self.product_photo.set_hero_mode(False)
        else:
            self._photo_source = hero_source
            accessible_name = '主题首页图片'
            self.hero_card._hero_art_pixmap = pixmap
            self.product_photo.set_hero_mode(True, painted_by_card=True)
        self.hero_card.update()
        self.product_photo.setPixmap(pixmap)
        self.product_photo.setAccessibleName(accessible_name)
        self.product_photo.setVisible(not pixmap.isNull())
        self.icon_wrap.setVisible(pixmap.isNull())

    def _gauge_temperature_color(self, temperature):
        if temperature and temperature <= 75:
            return self.ctx['theme'].primary
        return temp_color(temperature, self.dark)

    def _reapply_gauge_colors(self):
        """主题切换后立即用当前值重算三仪表颜色。"""
        prim = self.ctx['theme'].primary
        self.gauge_cpu.set_color(self._gauge_temperature_color(self._last_cpu)
                                 if self._last_cpu else prim)
        self.gauge_gpu.set_color(self._gauge_temperature_color(self._last_gpu)
                                 if self._last_gpu else prim)
        self.gauge_fan.set_color(prim)

    def sync_mode_state(self):
        """控制方式互斥: 按配置**回填智能变频开关** + 被顶掉时置灰说明 (2026-10-11)。

        ⚠️ 必须回填开关本身 (旧版只置灰) —— 否则从托盘改配置后页面开关不动。
        """
        cfg = self.ctx['cfg']
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03':
            conn = bool(self.ctx['main'].is_connected)
            cooling = getattr(self.ctx['worker'].device, 'last_cooling', None) or {}
            is_curve = (cooling.get('mode') == 'curve')
            self.tgl_smart.blockSignals(True)
            self.tgl_smart.setChecked(is_curve)
            self.tgl_smart.blockSignals(False)
            self.tgl_smart.setEnabled(conn)
            self.tgl_smart.setToolTip('开启按智享温控曲线运行；关闭切回固定转速档位' if conn else '请先连接黑鲨风神')
            return
        self.tgl_smart.blockSignals(True)
        self.tgl_smart.setChecked(bool(cfg.curve_enabled or cfg.brb02_onboard_curve_enabled))
        self.tgl_smart.blockSignals(False)
        blocked, why = False, ''
        if getattr(cfg, 'button_follow_enabled', False):
            blocked, why = True, '已开启「物理按键控制」—— 智能变频开关已停用'
        elif getattr(cfg, 'tec_auto_enabled', False):
            blocked, why = True, '已开启「档位自动切换」—— 智能变频开关已停用'
        self.tgl_smart.setEnabled(not blocked)
        self.tgl_smart.setToolTip(why)

    def sync_smart(self, on: bool):
        self.tgl_smart.blockSignals(True)
        self.tgl_smart.setChecked(on or self.ctx['cfg'].brb02_onboard_curve_enabled)
        self.tgl_smart.blockSignals(False)
        self.refresh_mode_labels()

    def _show_onboard(self):
        cfg = self.ctx['cfg']
        if not cfg.brb02_onboard_curve_enabled or getattr(self.ctx['worker'].device, 'model_id', '') != 'BRB02':
            return False
        source = cfg.brb02_onboard_curve_source
        temp = getattr(self, '_onboard_temps', (None, None))[int(source == 'gpu')]
        target = estimate(cfg.brb02_onboard_curve, temp) if temp else None
        self.lbl_mode.setText(f'板载四点曲线 · {source.upper()} · L{cfg.brb02_onboard_curve_level}')
        self.stat_lbls['控制模式'].setText('板载四点曲线')
        self.stat_lbls['工作模式'].setText('曲线目标')
        self.target_caption.setText('估算目标')
        value = f'{target} RPM' if target is not None else '等待温度'
        self.stat_lbls['目标转速'].setText(value)
        self.gauge_fan.status_word = f'估算 {value}'
        self.gauge_fan.update()
        self.mini_curve.set_curve(CurveEditor.resample_pairs(cfg.brb02_onboard_curve, MAX_RPM))
        self.mini_curve.set_current_temp(temp or None)
        self.curve_caption.setText(f'板载四点曲线 · {source.upper()}')
        return True

    def _follows_pro_button(self):
        return (getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02'
                and self.ctx['cfg'].button_follow_enabled)

    def _follow_target(self) -> tuple[int | None, int | None]:
        """返回当前目标与智能启停接管的档位。设备回读的零值本身不能证明启停介入。"""
        if not self.ctx['main'].is_connected:
            return None, None
        worker = self.ctx['worker']
        target = getattr(worker, '_last_sent_rpm', None)
        level = getattr(worker, '_last_dev_level', None)
        source = getattr(worker, '_last_send_source', '')
        if (target is not None and level in (1, 2, 3, 4)
                and getattr(worker, '_last_tec_sent', None) == level):
            fresh = (self._follow_since is not None
                     and getattr(worker, '_last_send_ts', 0) > self._follow_since)
            # 面板重开时，启停请求可能早于页面创建，直到温度回升才有下一次下发。
            if (source == 'startstop' and target == 0 and self.ctx['cfg'].start_stop_enabled
                    and (fresh or self._follow_accept_cached_target)):
                self._follow_accept_cached_target = True
                return target, level
            if fresh and source in ('button-fixed', 'button-curve', 'tempwall', 'startstop'):
                self._follow_accept_cached_target = True
                return target, None
            if self._follow_accept_cached_target and source in ('button-fixed', 'button-curve'):
                return target, None
        if self._follow_readback is None:
            return None, None
        observed_level, rpm = self._follow_readback
        return (rpm if level in (None, observed_level) else None), None

    def _show_follow_status(self, measured=None):
        target, stop_level = self._follow_target()
        self.stat_lbls['控制模式'].setText('物理按键跟随')
        worker = self.ctx['worker']
        level = getattr(worker, '_last_dev_level', None)
        profiles = self.ctx['cfg'].button_profiles
        current = profiles[level - 1] if level in (1, 2, 3, 4) else {}
        if stop_level is not None:
            profile = self.ctx['cfg'].button_profiles[stop_level - 1]
            self.lbl_mode.setText('智能启停 · 已请求停转')
            self.stat_lbls['工作模式'].setText('智能启停')
            self.target_caption.setText(f'L{stop_level} 档位设定')
            value = '曲线调速' if profile['mode'] != 'fixed' else f"{profile['rpm']} RPM"
            gauge_word = '已请求停转 · 0 RPM'
        elif (current.get('mode') == 'onboard_curve' and self.ctx['main'].is_connected
              and getattr(worker, '_last_send_source', '') != 'tempwall'):
            source = current['onboard_source']
            temp = getattr(self, '_onboard_temps', (None, None))[int(source == 'gpu')]
            self.lbl_mode.setText(f'物理按键跟随 · LV{level} 板载曲线')
            self.stat_lbls['工作模式'].setText('板载四点曲线')
            self.target_caption.setText(f'{source.upper()} 估算目标')
            value = (f"{estimate(current['onboard_curve'], temp)} RPM"
                     if temp and 1 < temp < float('inf') else '等待温度')
            gauge_word = f'估算 {value}'
        else:
            self.lbl_mode.setText('物理按键跟随 · 目标待读取' if target is None
                                  else f'物理按键跟随 · 目标 {target} RPM')
            self.stat_lbls['工作模式'].setText('按键档位')
            self.target_caption.setText('目标转速')
            value = f'{target} RPM' if target is not None else '--'
            gauge_word = f'目标 {target}RPM' if target is not None else ''
        self.stat_lbls['目标转速'].setText(value)
        gauge = self.gauge_fan
        if measured is None:
            measured = getattr(self.ctx['main'], 'last_rpm', 0)
        connected = self.ctx['main'].is_connected
        if connected and (measured is None or getattr(self.ctx['main'], '_rpm_pending', False)):
            gauge.set_value(None, '--', gauge_word or '读取中', self.ctx['theme'].primary)
            return
        gauge.set_value(measured / MAX_RPM * 100 if connected else None,
                        str(measured) if connected else '--',
                        gauge_word, self.ctx['theme'].primary)

    def on_follow_gear(self, level, rpm):
        if self._follows_pro_button() and self.ctx['main'].is_connected:
            self._follow_accept_cached_target = True
            self._follow_readback = (level, rpm) if rpm is not None and rpm >= 0 else None
            self.refresh_mode_labels()

    def refresh_mode_labels(self):
        was_following = self._follow_since is not None
        if self._follows_pro_button():
            if not was_following or not self.ctx['main'].is_connected:
                self._follow_since = time.time()
                self._follow_readback = None
            self._show_follow_status()
            return
        if was_following:
            self.target_caption.setText('目标转速')
            self._follow_since = None
            self._follow_readback = None
            self._follow_accept_cached_target = False
            if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02':
                gauge = self.gauge_fan
                target = self.ctx['cfg'].fixed_rpm if not self.ctx['cfg'].curve_enabled else None
                gauge.status_word = f'目标 {target}RPM' if target is not None else ''
                gauge.update()
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03':
            self.on_info(getattr(self.ctx['main'], '_info_cache', {}))
            return
        """模式相关标签以 cfg.curve_enabled 为唯一数据源, 开关切换时立即刷新"""
        if self._show_onboard():
            return
        self.target_caption.setText('目标转速')
        smart = self.ctx['cfg'].curve_enabled
        if smart:
            self.lbl_mode.setText('智能变频 · 根据实时温度自动调节转速')
            self.stat_lbls['控制模式'].setText('智能变频')
            self.stat_lbls['工作模式'].setText('曲线目标')
            target = getattr(self.ctx['worker'], '_last_sent_rpm', None)
            if target:
                self.stat_lbls['目标转速'].setText(f'{target} RPM')
        else:
            mode = brb02_mode_text(self.ctx['cfg'])
            self.lbl_mode.setText(f'{mode} · 当前固定 {self.ctx["cfg"].fixed_rpm} RPM')
            self.stat_lbls['控制模式'].setText(mode)
            self.stat_lbls['工作模式'].setText('固定转速')
            self.stat_lbls['目标转速'].setText(f'{self.ctx["cfg"].fixed_rpm} RPM')

    def _disconnect(self):
        if self.ctx['main'].is_connected:
            self.ctx['worker'].pause_connection()
            self.btn_disconnect.setText('连接')
        else:
            self.ctx['worker'].resume_connection()
            self.btn_disconnect.setText('断开')

    def _smart_toggled(self, on):
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03':
            control_page = self.ctx['main'].pages.get('control')
            panel = getattr(control_page, 'brb03_panel', None)
            controls = getattr(panel, 'controls', None)
            ok = bool(controls is not None and controls.quick_set_smart(bool(on)))
            if not ok:
                cooling = getattr(self.ctx['worker'].device, 'last_cooling', None) or {}
                self.tgl_smart.blockSignals(True)
                self.tgl_smart.setChecked(cooling.get('mode') == 'curve')
                self.tgl_smart.blockSignals(False)
            return
        cfg = self.ctx['cfg']
        smart = 'onboard' if cfg.brb02_smart_engine == 'onboard' else 'curve'
        self.ctx['main'].set_exclusive_mode(smart if on else 'manual')

    def _update_power_warning(self, power_good):
        if not self.ctx['main'].is_connected or power_good is not False:
            self.power_warn_banner.hide()
            return
        model = getattr(self.ctx['worker'].device, 'model_id', '')
        if model == 'BRB03':
            text = ('⚡ 检测到散热器供电不足：固件每 200ms 巡检，强效/智享档将被设备自动降回低噪档'
                    '（恢复供电后需重新切档），请改用独立高功率 USB-C 供电')
        else:
            text = '⚡ 检测到散热器供电不足：固件将强制切回固定 1 档保护，请改用独立高功率 PD / USB-C 供电'
        self.power_warn_banner.setText(text)
        self.power_warn_banner.show()

    def on_status(self, st: dict):
        if st.get('stale'):
            self._update_power_warning(None)
        elif 'power_good' in st:
            self._update_power_warning(st.get('power_good'))
        rpm = None if st.get('pending') else st.get('rpm')
        self.fan_icon.set_rpm(rpm or 0)
        if rpm is None:
            target = getattr(self.ctx['worker'], '_last_sent_rpm', None)
            word = f'目标 {target}RPM' if target is not None else '读取中'
            self.gauge_fan.set_value(None, '--', word, self.ctx['theme'].primary)
            self.stat_lbls['当前转速'].setText('--')
            if (self.ctx['cfg'].curve_enabled and getattr(self, '_display_model', '') == 'BRB02'
                    and not self._follows_pro_button()):
                self.stat_lbls['目标转速'].setText(f'{target} RPM' if target is not None else '读取中')
            self.update_power(None)
            self._show_onboard()
            return
        if self._follows_pro_button():
            if self._follow_since is None:
                self._follow_since = time.time()
            self._show_follow_status(rpm)
            self.stat_lbls['当前转速'].setText(f'{rpm} RPM' if self.ctx['main'].is_connected else '--')
            self.update_power(rpm)
            return
        pct = rpm / model_info(self.ctx['worker'].device)['max_rpm'] * 100
        target = getattr(self.ctx['worker'], '_last_sent_rpm', None)
        word = (f'目标 {target}RPM' if target is not None
                else ('过热' if pct > 90 else ('偏高' if pct > 75 else ('正常' if pct > 30 else '良好'))))
        accent = self.ctx['theme'].primary
        self.gauge_fan.set_value(pct, str(rpm), word, accent)
        self.stat_lbls['当前转速'].setText(f'{rpm} RPM')
        if self.ctx['cfg'].curve_enabled and getattr(self, '_display_model', '') == 'BRB02':
            self.stat_lbls['目标转速'].setText(f'{target} RPM' if target is not None else '--')
        self.update_power(rpm)
        self._show_onboard()

    _POWER_CURVE = ((0, 1.5), (1200, 1.5), (2134, 3.0), (2800, 7.6), (2912, 7.6), (3534, 10.6), (4000, 12.5), (4800, 15.0))

    @staticmethod
    def _est_cooler_power(rpm: int) -> float:
        """散热器功耗估算 (W): 2026-10-02 功耗计实测标定 (蓝牙独立供电 15.1V, 无热负载)。
        实测点: 1200→1.5 / 2134→3.0 / 2800→7.6 / 2912→7.6 / 3534→10.6, 分段线性插值;
        4000→12.5 为外推值 (实测最高到 3534)。
        注: 功耗由转速决定 (档位 = 风扇性能预设, 设备无制冷片), 与档位无直接关系。"""
        pts = StatusPage._POWER_CURVE
        r = max(0, min(int(rpm), pts[-1][0]))
        for (r0, w0), (r1, w1) in zip(pts, pts[1:]):
            if r0 <= r <= r1:
                if r1 == r0:
                    return w0
                return round(w0 + (w1 - w0) * (r - r0) / (r1 - r0), 1)
        return pts[-1][1]

    def update_power(self, rpm: int | None):
        """功耗统计卡 (每秒随状态刷新)"""
        t = self.ctx['worker'].temps
        cpu_now = t.cpu_power
        gpu_now = t.gpu_power
        self.pw_cur['cpu'].setText(f'{cpu_now:.0f} W' if cpu_now and cpu_now > 0 else '- W')
        gpu_source = getattr(t, 'gpu_temp_source', None)
        disabled = _gpu_read_disabled(gpu_source, self.ctx['cfg'])
        gpu_power = f'{gpu_now:.0f} W' if gpu_now and gpu_now > 0 else '- W'
        self.pw_cur['gpu'].setText('已关闭' if disabled else gpu_power)
        self.pw_cur['gpu'].setToolTip(
            _gpu_source_hint(gpu_source, self.ctx['cfg'])
            if gpu_source == GPU_STATE_NOT_POLLED and (disabled or not gpu_now or gpu_now <= 0) else ''
        )
        standard = getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03'
        self.power_tiles['fan'].setVisible(not standard)
        self.pw_cur['fan'].setText('-- W' if standard or rpm is None else f'{self._est_cooler_power(rpm)} W')
        # 平均 (最近 30 分钟历史)
        hist = list(self.ctx['worker'].history)
        window = time.time() - 1800
        cpu_ps = [cp for (tt, _c, _g, _r, cp, _gp) in hist if tt >= window and cp and cp > 0]
        gpu_ps = [gp for (tt, _c, _g, _r, _cp, gp) in hist if tt >= window and gp and gp > 0]
        fan_est = [self._est_cooler_power(r) for (tt, _c, _g, r, _cp, _gp) in hist if tt >= window and r is not None]
        self.pw_avg['cpu'].setText(f'平均 {sum(cpu_ps)/len(cpu_ps):.0f} W' if cpu_ps else '平均 --')
        self.pw_avg['gpu'].setText(f'平均 {sum(gpu_ps)/len(gpu_ps):.0f} W' if gpu_ps else '平均 --')
        self.pw_avg['fan'].setText('--' if standard else f'平均 {sum(fan_est)/len(fan_est):.0f} W (估算)'
                                   if fan_est else '平均 --')

    def _sync_mini_curve(self):
        """曲线页保存后立即刷新状态页卡片 (原来要等下一拍状态刷新, 表现为"慢半拍")。"""
        try:
            self.mini_curve.set_curve(self.ctx['main'].curve_pct())
        except Exception:
            pass
        self._sync_curve_caption()

    def on_temps(self, cpu, gpu):
        self._last_cpu, self._last_gpu = cpu, gpu
        names = self.ctx['worker'].temps
        gpu_source = getattr(names, 'gpu_temp_source', None)
        disabled = _gpu_read_disabled(gpu_source, self.ctx['cfg'])
        gpu_hint = _gpu_source_hint(gpu_source, self.ctx['cfg'])
        for gauge, val in ((self.gauge_cpu, cpu), (self.gauge_gpu, gpu)):
            c = self._gauge_temperature_color(val)
            if gauge is self.gauge_gpu and gpu_source == GPU_STATE_NOT_POLLED and (not val or disabled):
                val = 0
                word = '已关闭' if disabled else '休眠'
            else:
                word = '过热' if val > 85 else ('偏高' if val > 75 else ('正常' if val else ''))
            if gauge is self.gauge_gpu:
                gauge.setToolTip(gpu_hint)
            gauge.set_value(val or 0, f'{val:.0f}' if val else '--', word, c)
        self._sync_curve_caption()
        t = max(cpu or 0, gpu or 0)
        self.stat_lbls['温度状态'].setText(
            '过热' if t > 85 else ('偏高' if t > 75 else ('正常' if t else '--')))
        if names.cpu_name:
            self.pill_cpu_model.setText(names.cpu_name)
        gpu_label, gpu_tip = _gpu_model_display(names.gpu_name, gpu_source, self.ctx['cfg'])
        self.pill_gpu_model.setText(gpu_label)
        self._onboard_temps = cpu, gpu
        if self._follows_pro_button():
            self._show_follow_status()
        else:
            self._show_onboard()
        self.pill_gpu_model.setToolTip(gpu_tip)

    def _sync_curve_caption(self):
        cfg = self.ctx['cfg']
        cpu, gpu = self._last_cpu, self._last_gpu
        graph_temp = {'cpu': cpu, 'gpu': gpu}.get(cfg.curve_source, max(cpu or 0, gpu or 0))
        self.mini_curve.set_current_temp(graph_temp or None)
        if getattr(self, '_display_model', '') == 'BRB03':
            self.curve_caption.setText('设备回读 · RPM' if self.standard_curve.points else '等待设备回读')
        else:
            source = {'cpu': 'CPU', 'gpu': 'GPU'}.get(cfg.curve_source, 'CPU / GPU 较高值')
            mode = '智能变频方案' if cfg.curve_enabled else '温控方案预览'
            self.curve_caption.setText(f'{mode} · 标线 {source}')

    def on_info(self, info: dict):
        identity = model_info(self.ctx['worker'].device)
        self.lbl_name.setText(identity['device_name'])
        self._sync_product_photo(identity['model'])
        self.lbl_power_hint.setText('BRB03 暂无风扇功耗标定数据；CPU / GPU 功耗来自主机传感器' if identity['model'] == 'BRB03'
                                   else '平均值为最近 30 分钟统计 · 散热器功耗为功耗计实测标定 (按转速插值)')
        changed = getattr(self, '_display_model', None) != identity['model']
        self._display_model = identity['model']
        standard = identity['model'] == 'BRB03'
        self.mini_curve.setVisible(not standard)
        self.standard_curve.setVisible(standard)
        self.standard_curve.set_points(cooling_points(info.get('cooling')) if standard else [])
        self._sync_curve_caption()
        if changed and identity['model'] != 'BRB03': self.refresh_mode_labels()
        if identity['model'] == 'BRB03':
            self.target_caption.setText('目标转速')
            conn = self.ctx['main'].is_connected
            if not conn:
                self._update_power_warning(None)
            cooling = info.get('cooling') or {}
            is_curve = (cooling.get('mode') == 'curve')
            self.btn_disconnect.setText('断开' if conn else '连接')
            self.lbl_conn.set_state(conn, self.dark)
            self.tgl_smart.blockSignals(True)
            self.tgl_smart.setChecked(is_curve)
            self.tgl_smart.blockSignals(False)
            self.tgl_smart.setEnabled(bool(conn))
            self.tgl_smart.setToolTip('开启按智享温控曲线运行；关闭切回固定转速档位' if conn else '请先连接黑鲨风神')
            if hasattr(self.ctx['main'], 'titlebar'):
                self.ctx['main'].titlebar.on_mode(is_curve)
            from brb02.device_models import gear_state
            current=gear_state(cooling.get('level'))
            from brb02.brb03_cooling import estimate_rpm, mode_text
            self.lbl_mode.setText(mode_text(cooling)+' · 机身按键换档自动同步')
            self.stat_lbls['控制模式'].setText('设备曲线' if is_curve else '手动设置')
            self.stat_lbls['工作模式'].setText(current['name'])
            target_rpm = cooling.get('rpm')
            if not target_rpm and is_curve and cooling.get('curve'):
                temps = getattr(self.ctx['worker'], 'temps', None)
                cpu_t, gpu_t = (temps.snapshot() if temps is not None and hasattr(temps, 'snapshot')
                                else (getattr(temps, 'cpu', None), getattr(temps, 'gpu', None)))
                src = str(cooling.get('temperature_source') or '').upper()
                ref_temp = gpu_t if src == 'GPU' else cpu_t
                if not ref_temp or ref_temp <= 0:
                    ref_temp = cpu_t if cpu_t and cpu_t > 0 else gpu_t
                target_rpm = estimate_rpm(cooling['curve'], ref_temp)
            self.stat_lbls['目标转速'].setText(f'{target_rpm} RPM' if target_rpm else '--')
            return
        conn = self.ctx['main'].is_connected
        if not conn:
            self._update_power_warning(None)
        theme = self.ctx['theme']
        # 断开/连接按钮文案跟随真实连接态 (连接状态变化都会走到这里), 防与 _paused 脱钩
        self.btn_disconnect.setText('断开' if conn else '连接')
        self.lbl_conn.set_state(conn, self.dark)
        c = info.get('cooling')
        if self._follows_pro_button():
            if conn and self._follow_since is None:
                self._follow_since = time.time()
            if conn and c and self._follow_accept_cached_target:
                rpm = c.get('rpm')
                self._follow_readback = (c.get('level'), rpm) if rpm is not None and rpm >= 0 else None
            elif not conn:
                self._follow_readback = None
                self.stat_lbls['当前转速'].setText('--')
            self.refresh_mode_labels()
            self.mini_curve.set_curve(self.ctx['main'].curve_pct())
            return
        if self._show_onboard():
            return
        smart = self.ctx['cfg'].curve_enabled
        if smart:
            self.lbl_mode.setText('智能变频 · 根据实时温度自动调节转速')
        elif c:
            rpm_now = c.get('rpm')
            if not rpm_now:                      # 0x25 全量形态无 rpm / 异常护栏 → 显示配置值
                rpm_now = self.ctx['cfg'].fixed_rpm
            self.lbl_mode.setText(f"{brb02_mode_text(self.ctx['cfg'])} · 当前固定 {rpm_now} RPM")
        self.stat_lbls['控制模式'].setText(brb02_mode_text(self.ctx['cfg']))
        if c:
            rpm_now = c.get('rpm') or self.ctx['cfg'].fixed_rpm
            self.stat_lbls['工作模式'].setText('曲线目标' if smart else '固定转速')
            target = getattr(self.ctx['worker'], '_last_sent_rpm', None) if smart else rpm_now
            self.stat_lbls['目标转速'].setText(f'{target} RPM' if target is not None else '--')
        self.mini_curve.set_curve(self.ctx['main'].curve_pct())


# ================= 曲线页 =================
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
        from PySide6.QtCore import QPointF, QRectF
        import datetime as _dt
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
        from PySide6.QtCore import QPointF, QRectF
        import datetime as _dt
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


class CurvePage(QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.dark = ctx.get('dark', False)
        cfg = self.ctx['cfg']
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        # 页头: 标题 + 方案胶囊
        head = QHBoxLayout()
        title = QLabel('风扇曲线')
        title.setObjectName('PageTitle')
        head.addWidget(title)
        head.addStretch(1)
        v.addLayout(head)

        self.engine_combo = QComboBox()
        self.engine_combo.addItem('板载四点曲线（推荐）', 'onboard')
        self.engine_combo.addItem('主机 19 点曲线（高级）', 'host')
        self.engine_combo.currentIndexChanged.connect(self._engine_changed)
        v.addWidget(self.engine_combo)
        self.onboard_card, _, onboard_layout = _card(None)
        self.onboard = OnboardEditor(ctx, Toggle(cfg.brb02_onboard_curve_enabled))
        self.onboard.plot.setMinimumHeight(300)
        onboard_layout.addWidget(self.onboard)
        v.addWidget(self.onboard_card)

        # 方案胶囊行
        prof, _, pv = _card(None)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        lbl = QLabel('方案')
        lbl.setObjectName('RowTitle')
        prow.addWidget(lbl)
        self.cmb_profile = QComboBox()
        self.cmb_profile.setMinimumWidth(150)
        self._reload_profiles()
        self.cmb_profile.currentTextChanged.connect(self._profile_switched)
        prow.addWidget(self.cmb_profile)
        b_new = QPushButton('＋ 新建')
        b_new.clicked.connect(self._profile_new)
        b_del = QPushButton('删除')
        b_del.clicked.connect(self._profile_del)
        prow.addWidget(b_new)
        prow.addWidget(b_del)
        prow.addStretch(1)
        self.tgl_smart2 = Toggle(cfg.curve_enabled, '#ff4b26' if self.dark else '#2f6df6')
        self.tgl_smart2.toggled = self._smart_toggled
        prow.addWidget(QLabel('智能变频'))
        prow.addWidget(self.tgl_smart2)
        btn_reset = QPushButton('重置')
        btn_reset.clicked.connect(self._reset)
        prow.addWidget(btn_reset)
        pv.addLayout(prow)
        prow_tools = QHBoxLayout()
        prow_tools.setSpacing(8)
        self.b_share_code = CopyButton('分享码')
        self.b_share_code.set_dark(self.dark, getattr(cfg, 'appearance_accent', None))
        self.b_share_code.setToolTip('将当前曲线编码为紧凑 ALP1 分享码并复制到剪贴板')
        self.b_share_code.clicked.connect(self._curve_share_code)
        self.b_import_code = QPushButton('导入码')
        self.b_import_code.setToolTip('粘贴 ALP1 分享码并创建为新曲线方案')
        self.b_import_code.clicked.connect(lambda: self._curve_import_code())
        self.b_resonance = QPushButton('共振避让…')
        self.b_resonance.setToolTip('一键将落入共振转速区间的曲线点位向两侧安全移出')
        self.b_resonance.clicked.connect(self._curve_resonance_dialog)
        self.lbl_curve_tool_hint = QLabel('')
        self.lbl_curve_tool_hint.setObjectName('CardHint')
        self.lbl_curve_tool_hint.setWordWrap(True)
        prow_tools.addWidget(self.b_share_code)
        prow_tools.addWidget(self.b_import_code)
        prow_tools.addWidget(self.b_resonance)
        prow_tools.addWidget(self.lbl_curve_tool_hint, 1)
        pv.addLayout(prow_tools)
        self.source_bar = CurveSourceBar(ctx)
        pv.addWidget(self.source_bar)
        v.addWidget(prof)
        self.card_prof = prof
        # 控制方式互斥提示 (2026-10-11): 被别的模式顶掉时在这里说明原因
        self.lbl_mode_hint = QLabel('')
        self.lbl_mode_hint.setObjectName('CardHint')
        self.lbl_mode_hint.setWordWrap(True)
        pv.addWidget(self.lbl_mode_hint)

        # 手动挡位
        gears, _, gv = _card('手动挡位', '点击挡位或松开 15 点滑条后下发固定转速')
        gear_row = QHBoxLayout()
        gear_row.setSpacing(12)
        self.gear_btns = []
        self.gear_group = QButtonGroup(self)
        self.gear_group.setExclusive(True)
        for i, (name, _) in enumerate(GEARS):
            b = QPushButton()
            b.setObjectName('GearBtn')
            b.setCheckable(True)
            b.setMinimumHeight(64)
            b.setStyleSheet('QPushButton#GearBtn:checked { border: 1px solid transparent; }')
            b.setText(f'{name}\n{self._gear_rpm(i)} RPM')
            if name == '极限':
                b.setToolTip('超出官方规格 (4000 RPM), 风扇满载磨损自负; 运行时命令不写 flash')
            self.gear_group.addButton(b, i)
            gear_row.addWidget(b)
            self.gear_btns.append(b)
        self.gear_group.idClicked.connect(self._gear_clicked)
        # 挡位/滑条回填: 按 cfg.fixed_rpm 就近匹配预设档 (v3.61 修复: 此前硬编码「标准」,
        # 重启后显示与实际下发转速不符)
        try:
            gear_idx = min(range(5), key=lambda i: abs(self._gear_rpm(i) - cfg.fixed_rpm))
        except Exception:
            gear_idx = 1
        self.gear_btns[gear_idx].setChecked(True)
        gv.addLayout(gear_row)
        self.gear_slide = motion.attach_selection_slide(
            gears, self.gear_group, color_fn=lambda button: GEAR_COLORS[self.gear_group.id(button)], radius=16,
            border_width=1.6, fill_alpha=(15, 24),
        )
        self.gear_slide.set_dark(self.dark, getattr(cfg, 'appearance_accent', None))
        # 转速校准信息行 (2026-10-22): 开了补偿才显示, 让"目标/下发/实测"三者可见
        self.lbl_trim_info = QLabel('')
        self.lbl_trim_info.setObjectName('RowDesc')
        self.lbl_trim_info.setVisible(False)
        gv.addWidget(self.lbl_trim_info)
        self.slider12 = GearSlider()
        self.slider12.set_dark(self.dark, getattr(cfg, 'appearance_accent', None))
        self.slider12.levelSelected = self._level_selected
        self.slider12.set_level(gear_idx * 3 + 2)
        gv.addWidget(self.slider12)
        self.lbl_manual_hint = QLabel('智能变频运行中 — 手动挡位暂不可调 (关闭「智能变频」后可调)')
        self.lbl_manual_hint.setObjectName('CardHint')
        self.lbl_manual_hint.setWordWrap(True)
        gv.addWidget(self.lbl_manual_hint)
        v.addWidget(gears)
        self.card_gears = gears
        self._sync_manual_enabled()

        # 曲线编辑器
        editor, _, ev_ = _card(None)
        self.curve = CurveEditor(self.dark)
        self.curve.changed = self._curve_changed
        self.curve.set_curve(cfg.curve)   # 回填已保存曲线 (v3.61 修复: 此前显示默认曲线,
        #  用户一拖动就会用默认值整条覆盖 cfg.curve)
        ev_.addWidget(self.curve)
        tip = QLabel('拖动圆点调整各温度点的转速 (%) · 实际转速 = 百分比 × 4800')
        tip.setObjectName('CardHint')
        ev_.addWidget(tip)
        v.addWidget(editor)
        self.card_editor = editor


        # 智能启停 + 学习 + 预判 (网格两列)
        row_cards = QHBoxLayout()
        row_cards.setSpacing(16)
        ss, _, sv = _card('智能启停', '低温自动停转, 回升自动恢复')
        self.tgl_ss = Toggle(cfg.start_stop_enabled)
        self.tgl_ss.toggled = self._ss_toggled
        srow = QHBoxLayout()
        srow.addWidget(QLabel('低于'))
        self.spin_off = QSpinBox()
        self.spin_off.setRange(30, 80)
        self.spin_off.setSuffix('°C 关')
        self.spin_off.setValue(int(cfg.start_stop_off_below))
        self.spin_off.valueChanged.connect(self._ss_save)
        srow.addWidget(self.spin_off)
        srow.addWidget(QLabel('高于'))
        self.spin_on = QSpinBox()
        self.spin_on.setRange(35, 90)
        self.spin_on.setSuffix('°C 开')
        self.spin_on.setValue(int(cfg.start_stop_on_above))
        self.spin_on.valueChanged.connect(self._ss_save)
        srow.addWidget(self.spin_on)
        srow.addStretch(1)
        srow.addWidget(self.tgl_ss)
        sv.addLayout(srow)
        row_cards.addWidget(ss)

        pred, _, pdv = _card('温升预判 Beta', '温度快速上升时提前拉高转速')
        self.tgl_pred = Toggle(cfg.prediction_enabled)
        self.tgl_pred.toggled = self._pred_toggled
        prow2 = QHBoxLayout()
        prow2.addStretch(1)
        prow2.addWidget(self.tgl_pred)
        pdv.addLayout(prow2)
        row_cards.addWidget(pred)
        v.addLayout(row_cards)

        # 学习卡
        learn, _, lv = _card('自适应学习', '稳态温度自动贴近目标温度 · 长期运行生效')
        row2 = QHBoxLayout()
        row2.setSpacing(10)
        row2.addWidget(QLabel('目标'))
        self.spin_target = QSpinBox()
        self.spin_target.setRange(45, 90)
        self.spin_target.setSuffix('°C')
        self.spin_target.setValue(int(cfg.learning_target))
        self.spin_target.valueChanged.connect(self._learn_save)
        row2.addWidget(self.spin_target)
        row2.addWidget(QLabel('倾向'))
        self.cmb_bias = QComboBox()
        self.cmb_bias.addItems(['均衡', '散热优先', '静音优先'])
        self.cmb_bias.setCurrentIndex({'balanced': 0, 'cooling': 1, 'quiet': 2}[cfg.learning_bias])
        self.cmb_bias.currentIndexChanged.connect(self._learn_save)
        row2.addWidget(self.cmb_bias)
        row2.addStretch(1)
        b_reset = QPushButton('重置学习')
        b_reset.clicked.connect(self._learn_reset)
        row2.addWidget(b_reset)
        self.tgl_learn = Toggle(cfg.learning_enabled)
        self.tgl_learn.toggled = self._learn_toggled
        row2.addWidget(self.tgl_learn)
        lv.addLayout(row2)
        self.lbl_offsets = QLabel('暂无学习偏移')
        self.lbl_offsets.setObjectName('CardHint')
        lv.addWidget(self.lbl_offsets)
        v.addWidget(learn)

        # 历史详情
        hist, _, hv = _card('温度与风扇历史详情', '最近 30 分钟 · 每 1 秒采样')
        grid = QGridLayout()
        grid.setSpacing(12)
        self.hist_tiles = {}
        for i, key in enumerate(('CPU 峰值', 'GPU 峰值', '风扇峰值')):
            tile, val = _stat_tile(key, '平均 --')
            self.hist_tiles[key] = val.parent()
            self.hist_tiles[key]._val = val
            grid.addWidget(tile, 0, i)
        hv.addLayout(grid)
        pillrow = QHBoxLayout()
        pillrow.setSpacing(8)
        pillrow.addStretch(1)
        self.series_pills = {}
        for key, label in (('cpu', 'CPU'), ('gpu', 'GPU'), ('fan', '转速')):
            cp = SeriesPill(label, chart_color(key, self.dark))
            cp.setChecked(True)   # 默认全显示: 胶囊点亮与图表一致 (否则刚启动全是灰色分不清)
            cp.clicked.connect(lambda _, k=key, b=cp: self._toggle_series(k, b))
            pillrow.addWidget(cp)
            self.series_pills[key] = cp
        hv.addLayout(pillrow)
        self.hist_chart = HistoryChart(ctx)
        hv.addWidget(self.hist_chart, 1)
        v.addWidget(hist, 1)
        self.host_cards = (prof, editor, pred, learn)
        self._sync_engine_view()

    def _engine_changed(self):
        cfg = self.ctx['cfg']
        if getattr(self.ctx['worker'].device, 'model_id', '') != 'BRB02':
            return
        cfg.brb02_smart_engine = self.engine_combo.currentData()
        cfg.save()
        self._sync_engine_view()

    def _sync_engine_view(self):
        cfg = self.ctx['cfg']
        pro = getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02'
        onboard = pro and cfg.brb02_smart_engine == 'onboard'
        self.engine_combo.setVisible(pro)
        with QSignalBlocker(self.engine_combo):
            self.engine_combo.setCurrentIndex(int(not onboard))
        self.onboard_card.setVisible(onboard)
        self.onboard._sync_toggle()
        for card in self.host_cards:
            card.setVisible(pro and not onboard)

    def set_dark(self, dark):
        self.dark = dark
        self.curve.dark = dark
        self.hist_chart.set_dark(dark)
        self.hist_chart.update()
        for key, pill in self.series_pills.items():
            pill.set_color(chart_color(key, dark))
        self.slider12.set_dark(dark, getattr(self.ctx['cfg'], 'appearance_accent', None))

    # ---- 系列 ----
    def _toggle_series(self, key, btn):
        self.hist_chart.show[key] = btn.isChecked()
        self.hist_chart.update()

    # ---- 方案 ----
    def _reload_profiles(self):
        cfg = self.ctx['cfg']
        self.cmb_profile.blockSignals(True)
        self.cmb_profile.clear()
        names = ['默认'] + sorted(cfg.curve_profiles.keys())
        if cfg.curve_active not in names:
            cfg.curve_active = '默认'
        self.cmb_profile.addItems(names)
        self.cmb_profile.setCurrentText(cfg.curve_active)
        self.cmb_profile.blockSignals(False)
        pages = getattr(self.ctx.get('main'), 'pages', None) or {}
        control = pages.get('control')
        if control is not None:
            control.sync_scene_curve_choices()

    def _profile_switched(self, name: str):
        cfg = self.ctx['cfg']
        if not name:
            return
        cfg.curve_active = name
        if name != '默认':
            # 具名方案: 载入该方案的曲线
            cfg.curve = [list(x) for x in cfg.curve_profiles.get(name, cfg.curve)]
        # '默认' = 当前工作曲线, 不重置 (恢复出厂曲线请点"重置"按钮)
        cfg.save()
        self.ctx['main'].refresh_curve_cache()
        self.curve.set_curve(cfg.curve)
        self._reload_profiles()   # 同步下拉框 (托盘/外部切换时页面跟随)

    def _profile_new(self):
        cfg = self.ctx['cfg']
        number = 1
        while f'方案{number}' in cfg.curve_profiles:
            number += 1
        name = f'方案{number}'
        cfg.curve_profiles[name] = [list(x) for x in cfg.curve]
        cfg.curve_active = name
        cfg.save()
        self._reload_profiles()
        self.cmb_profile.setCurrentText(name)

    def _profile_del(self):
        cfg = self.ctx['cfg']
        name = cfg.curve_active
        if name == '默认':
            return
        cfg.curve_profiles.pop(name, None)
        for scene in cfg.scene_profiles:
            if scene.get('scheme') == name:
                scene['scheme'] = ''
        self._profile_switched('默认')

    def _unique_profile_name(self, base: str, existing: dict) -> str:
        clean = (base or '导入方案').strip() or '导入方案'
        if clean != '默认' and clean not in existing:
            return clean
        idx = 1
        while True:
            suffix = '(导入)' if idx == 1 else f'(导入{idx})'
            cand = f'{clean[: max(1, 24 - len(suffix))]}{suffix}'
            if cand != '默认' and cand not in existing:
                return cand
            idx += 1

    def _curve_share_code(self) -> str:
        cfg = self.ctx['cfg']
        try:
            code = encode_curve_code(
                cfg.curve_active,
                cfg.curve,
                source=getattr(cfg, 'curve_source', 'auto'),
                model='BRB02',
            )
        except ValueError as exc:
            self.lbl_curve_tool_hint.setText(f'生成分享码失败：{exc}')
            return ''
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(code)
            self.b_share_code.trigger_copied()
        self.lbl_curve_tool_hint.setText(f'已复制「{cfg.curve_active}」分享码（共 {len(cfg.curve)} 点），可直接粘贴分享')
        LOGBUF.write(f'[曲线] 已复制方案「{cfg.curve_active}」分享码')
        return code

    def _curve_import_code(self, raw_code: str | None = None) -> bool:
        cfg = self.ctx['cfg']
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
                '请粘贴 ALP1: 开头的曲线分享码：',
                QLineEdit.Normal,
                prefill,
            )
            if not ok:
                return False
            text = value
        try:
            decoded = decode_curve_code(text)
        except ValueError as exc:
            self.lbl_curve_tool_hint.setText(f'导入失败：{exc}')
            if raw_code is None:
                QMessageBox.warning(self, '导入分享码失败', str(exc))
            return False
        pcts = CurveEditor.resample_pairs(decoded['points'], MAX_RPM)
        pts19 = [[t, int(p / 100 * MAX_RPM)] for t, p in zip(TEMPS, pcts)]
        name = self._unique_profile_name(decoded['name'], cfg.curve_profiles)
        cfg.curve_profiles[name] = [list(x) for x in pts19]
        cfg.curve_active = name
        cfg.curve = [list(x) for x in pts19]
        cfg.save()
        self.curve.set_curve(cfg.curve)
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'refresh_curve_cache'):
            main.refresh_curve_cache()
        self._reload_profiles()
        self.cmb_profile.setCurrentText(name)
        self.lbl_curve_tool_hint.setText(
            f'已导入方案「{name}」（来自 {decoded["model"]} / {len(decoded["points"])} 点）')
        LOGBUF.write(f'[曲线] 已导入分享方案「{name}」')
        return True

    def _apply_resonance_band(self, low_rpm: int, high_rpm: int) -> int:
        cfg = self.ctx['cfg']
        low, high = sorted((int(low_rpm), int(high_rpm)))
        low = max(1000, min(4750, low))
        high = max(low + 50, min(MAX_RPM, high))
        cfg.resonance_avoid_min = low
        cfg.resonance_avoid_max = high
        new_pts, changed = avoid_resonance_band(
            cfg.curve, low, high, min_rpm=0, max_rpm=MAX_RPM, margin=50, step=50,
        )
        cfg.curve = new_pts
        if cfg.curve_active != '默认':
            cfg.curve_profiles[cfg.curve_active] = [list(x) for x in cfg.curve]
        cfg.save()
        self.curve.set_curve(cfg.curve)
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'refresh_curve_cache'):
            main.refresh_curve_cache()
        self.lbl_curve_tool_hint.setText(
            f'已避开 {low}–{high} RPM 共振区间（调整 {changed} 个温度点）')
        LOGBUF.write(f'[曲线] 共振避让 {low}-{high} RPM，调整 {changed} 个点位')
        return changed

    def _curve_resonance_dialog(self):
        cfg = self.ctx['cfg']
        dlg = QDialog(self)
        dlg.setWindowTitle('风扇共振区间避让')
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)
        desc = QLabel(
            '设置设备发生异响或明显振动的转速区间，点击确定后将当前曲线中落入该区间的点位向两侧安全移出。')
        desc.setWordWrap(True)
        lay.addWidget(desc)
        form = QHBoxLayout()
        sp_min = QSpinBox()
        sp_min.setRange(1000, 4750)
        sp_min.setSingleStep(50)
        sp_min.setSuffix(' RPM')
        cur_min = int(getattr(cfg, 'resonance_avoid_min', 0) or 0)
        sp_min.setValue(cur_min if cur_min >= 1000 else 2400)
        sp_max = QSpinBox()
        sp_max.setRange(1050, MAX_RPM)
        sp_max.setSingleStep(50)
        sp_max.setSuffix(' RPM')
        cur_max = int(getattr(cfg, 'resonance_avoid_max', 0) or 0)
        sp_max.setValue(cur_max if cur_max >= 1050 else 2700)
        form.addWidget(QLabel('下限'))
        form.addWidget(sp_min)
        form.addWidget(QLabel('上限'))
        form.addWidget(sp_max)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        if dlg.exec() == QDialog.Accepted:
            self._apply_resonance_band(sp_min.value(), sp_max.value())

    # ---- 挡位 ----
    def _gear_rpm(self, gear: int) -> int:
        """档位基准转速: 优先取配置里的预设值。

        ⚠️ 2026-10-18: 旧版用 `presets.get(GEARS[gear][0])` 查 "静音/标准/强劲…", 而配置里的
        键是 "低噪/平衡/强效…" ⇒ **永远查不到, 一直走硬编码兜底**, 用户改预设无效。
        现显式映射键名。
        """
        cfg = self.ctx['cfg'].presets or {}
        key = GEAR_PRESET_KEYS[gear]
        if key in cfg:
            try:
                return int(cfg[key])
            except (TypeError, ValueError):
                pass
        return [1100, 1600, 2100, 4000, 4800][gear]

    def _level_rpm(self, k: int) -> int:
        """15 档 → RPM, **严格单调递增** (每档 3 小格, 跨在相邻两个预设之间线性插值)。

        ⚠️ 2026-10-18 用户反馈"7档目标转速 1470, 比 6档还低": 旧实现是
        `base[gear] * GEAR_SUB[sub]` (70%/85%/100%) —— 进入新档位时第一小格只有 70%,
        反而低于上一档的满档 (7档 2100×0.7=1470 < 6档 1600×1.0=1600)。现改为
        "上一档基准 → 本档基准"之间三等分, 保证 1→15 档转速单调递增。
        """
        gear, sub = k // 3, k % 3
        cur = self._gear_rpm(gear)
        lo = int(cur * 0.70) if gear == 0 else self._gear_rpm(gear - 1)
        return int(lo + (cur - lo) * (sub + 1) / 3)

    def _apply_manual_rpm(self, gear: int, rpm: int):
        self.ctx['worker'].apply_fixed_rpm(rpm)
        self.ctx['worker'].gear_light_hook(gear)
        self.ctx['cfg'].fixed_rpm = rpm
        self.ctx['cfg'].save()

    def _gear_clicked(self, gear: int):
        self._apply_manual_rpm(gear, self._gear_rpm(gear))
        self.slider12.set_level(gear * 3 + 2)  # 挡位卡 → 滑条同步 (预设满档点)

    def _level_selected(self, k: int):
        gear = k // 3
        self._apply_manual_rpm(gear, self._level_rpm(k))
        self.gear_btns[gear].setChecked(True)  # 滑条 → 挡位卡同步 (基础挡位)

    def _mode_blocked_by(self):
        """本页的模式控件是否被别的控制方式顶掉; 返回 (是否禁用, 原因文案)。"""
        cfg = self.ctx['cfg']
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03':
            return True, 'BRB03 手动控制与配置读取位于设置 → 设备设置'
        if cfg.brb02_onboard_curve_enabled:
            return True, '板载四点曲线已启用，主机智能变频和手动挡位暂不可调'
        if getattr(cfg, 'button_follow_enabled', False):
            return True, ('已开启「物理按键控制」—— 档位与目标转速改由「按键」页的各档配置决定，'
                          '本页的智能变频 / 手动挡位不再生效。')
        if getattr(cfg, 'tec_auto_enabled', False):
            return True, ('已开启「档位自动切换」—— 档位改由温度决定，'
                          '本页的智能变频 / 手动挡位不再生效。')
        return False, ''

    def sync_mode_state(self):
        """控制方式互斥: 按配置**回填智能变频开关** + 被顶掉时置灰 + 说明原因 (2026-10-11)。"""
        self._sync_engine_view()
        blocked, why = self._mode_blocked_by()
        try:
            self.tgl_smart2.blockSignals(True)
            self.tgl_smart2.setChecked(bool(self.ctx['cfg'].curve_enabled))
            self.tgl_smart2.blockSignals(False)
            self.tgl_smart2.setEnabled(not blocked)
            self.card_editor.setEnabled(not blocked)
        except AttributeError:
            pass
        self.lbl_mode_hint.setText(why)
        self._sync_manual_enabled()

    def _sync_manual_enabled(self):
        """手动挡位禁用条件: 智能变频开启 (会被曲线覆盖), 或被别的控制方式顶掉。
        提示文案要**说明真正的原因** (用户 2026-10-11 反馈: 开的是物理按键控制, 却提示
        "智能变频运行中")。"""
        blocked, why = self._mode_blocked_by()
        on = bool(self.ctx['cfg'].curve_enabled) or blocked
        for b in self.gear_btns:
            b.setEnabled(not on)
        self.slider12.setEnabled(not on)
        follow = bool(self.ctx['cfg'].button_follow_enabled)
        if self.slider12.show_selection == follow:
            self.slider12.show_selection = not follow
            self.slider12.update()
            if follow:
                selected = self.gear_group.checkedButton()
                if selected is not None:
                    self.gear_group.setExclusive(False)
                    selected.setChecked(False)
                    self.gear_group.setExclusive(True)
            else:
                self.gear_btns[self.slider12.level // 3].setChecked(True)
        self.lbl_manual_hint.setVisible(on)
        if on:
            self.lbl_manual_hint.setText(
                why or '智能变频运行中 — 手动挡位暂不可调 (关闭「智能变频」后可调)')

    def _smart_toggled(self, on):
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB03':
            control_page = self.ctx['main'].pages.get('control')
            panel = getattr(control_page, 'brb03_panel', None)
            controls = getattr(panel, 'controls', None)
            ok = bool(controls is not None and controls.quick_set_smart(bool(on)))
            if not ok:
                cooling = getattr(self.ctx['worker'].device, 'last_cooling', None) or {}
                self.tgl_smart.blockSignals(True)
                self.tgl_smart.setChecked(cooling.get('mode') == 'curve')
                self.tgl_smart.blockSignals(False)
            return
        if on:
            # 互斥 (2026-10-11): 开启智能变频会自动关掉"物理按键控制/档位自动切换"并置灰
            self.ctx['main'].set_exclusive_mode('curve')
        else:
            self.ctx['cfg'].curve_enabled = False
            self.ctx['cfg'].save()
            self.ctx['main'].sync_mode_exclusivity()
        self.ctx['main'].sync_curve_toggle(on)
        self._sync_manual_enabled()

    def sync_smart(self, on):
        self.tgl_smart2.blockSignals(True)
        self.tgl_smart2.setChecked(on)
        self.tgl_smart2.blockSignals(False)
        self._sync_manual_enabled()

    def _curve_changed(self, pct_list):
        cfg = self.ctx['cfg']
        cfg.curve = [[t, int(p / 100 * MAX_RPM)] for t, p in zip(TEMPS, pct_list)]
        if cfg.curve_active != '默认':
            cfg.curve_profiles[cfg.curve_active] = [list(x) for x in cfg.curve]
        cfg.save()
        self.ctx['main'].refresh_curve_cache()
        self._update_offsets_label()


    def _reset(self):
        cfg = self.ctx['cfg']
        cfg.curve = [[t, int(p / 100 * MAX_RPM)] for t, p in zip(TEMPS, DEFAULT_PCT)]
        if cfg.curve_active != '默认':
            cfg.curve_profiles[cfg.curve_active] = [list(x) for x in cfg.curve]
        cfg.save()
        self.curve.set_curve(cfg.curve)
        self.ctx['main'].refresh_curve_cache()

    # ---- 启停/学习/预判 ----
    def _ss_toggled(self, on):
        self.ctx['cfg'].start_stop_enabled = on
        self.ctx['cfg'].save()

    def _ss_save(self, *_):
        cfg = self.ctx['cfg']
        cfg.start_stop_off_below = float(self.spin_off.value())
        cfg.start_stop_on_above = max(self.spin_on.value(), self.spin_off.value() + 2)
        cfg.save()
        # 钳制后回填 "高于" spinbox (低于+2 才允许开), 否则界面值与实际生效值不符
        self.spin_on.blockSignals(True)
        self.spin_on.setValue(int(cfg.start_stop_on_above))
        self.spin_on.blockSignals(False)

    def _learn_toggled(self, on):
        self.ctx['cfg'].learning_enabled = on
        self.ctx['cfg'].save()

    def _learn_save(self, *_):
        cfg = self.ctx['cfg']
        cfg.learning_target = float(self.spin_target.value())
        cfg.learning_bias = ['balanced', 'cooling', 'quiet'][self.cmb_bias.currentIndex()]
        cfg.save()

    def _learn_reset(self):
        self.ctx['worker'].reset_learning()
        self.lbl_offsets.setText('已重置学习偏移')

    def _update_offsets_label(self):
        offs = self.ctx['cfg'].learning_offsets or []
        nz = [(TEMPS[i], o) for i, o in enumerate(offs) if abs(o) > 0.01]
        self.lbl_offsets.setText(
            '学习偏移: ' + '  '.join(f'{t}°C {o:+.0f}%' for t, o in nz[:8]) if nz else '暂无学习偏移')

    def _pred_toggled(self, on):
        self.ctx['cfg'].prediction_enabled = on
        self.ctx['cfg'].save()

    def tick_ui(self):
        self.hist_chart.update()
        self._update_offsets_label()
        self._update_hist_tiles()

    def _update_hist_tiles(self):
        """峰值/平均瓦片: 从最近 30 分钟历史计算 (v3.55 补齐: 构造后从未更新过)。"""
        hist = list(getattr(self.ctx['worker'], 'history', []) or [])
        if len(hist) < 2:
            return
        t_start = hist[-1][0] - 1800.0
        recent = [h for h in hist if h[0] >= t_start]

        def stats(idx, temp_mode):
            vals = [h[idx] for h in recent
                    if h[idx] is not None and (h[idx] > 1 if temp_mode else True)]
            return (max(vals), sum(vals) / len(vals)) if vals else (None, None)

        cpu_pk, cpu_av = stats(1, True)
        gpu_pk, gpu_av = stats(2, True)
        fan_pk, fan_av = stats(3, False)
        for key, pk, av, unit in (('CPU 峰值', cpu_pk, cpu_av, '°C'),
                                  ('GPU 峰值', gpu_pk, gpu_av, '°C'),
                                  ('风扇峰值', fan_pk, fan_av, ' RPM')):
            tile = self.hist_tiles.get(key)
            if not tile:
                continue
            tile._val.setText(f'{pk:.0f}{unit}' if pk is not None else '--')
            for lbl in tile.findChildren(QLabel):
                if lbl.text().startswith('平均'):
                    lbl.setText(f'平均 {av:.0f}' if av is not None else '平均 --')


# ================= 设置页 (控制页) =================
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

        card, _, cv = _card(
            '跟随物理按键',
            '档位由机身按键决定。板载曲线由设备按每秒同步的温度调速，主机曲线由工具箱计算。'
            '同步全部档位会写入固定和板载档，跳过主机曲线档。')
        self.tgl_follow = Toggle(bool(getattr(self.cfg, 'button_follow_enabled', False)))
        self.tgl_follow.toggled = self._follow_toggled
        cv.addWidget(_setting_row('跟随物理按键', '开启后 TEC 自动档位停用（档位只由设备决定）',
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
        """控制方式互斥: 本页是模式持有者, 按配置**回填总开关** + 刷新启用态。

        ⚠️ 2026-10-11: 旧版只调 `_sync_enabled()` (只管置灰), **没回填开关本身** ⇒
        从托盘改了配置后, 页面开关仍停在原位 (用户反馈"状态栏开启了物理按钮切换,
        工具箱没同步")。互斥同步必须**双向**: 配置 → 控件。
        """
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
        # ⚠️ 开关切换**不写设备**: 默认配置是 4 档都 1200 RPM, 一开就写会覆盖设备出厂的
        # 四档转速。只有用户主动改某一档时才写那一档 (见 _commit)。


class _SettingsStack(QStackedLayout):
    """Measure only the current tab so hidden wide tabs never stretch the active tab."""

    def sizeHint(self):
        current = self.currentWidget()
        return current.sizeHint() if current is not None else super().sizeHint()

    def minimumSize(self):
        current = self.currentWidget()
        return current.minimumSizeHint() if current is not None else super().minimumSize()

    def hasHeightForWidth(self):
        current = self.currentWidget()
        return current is not None and current.hasHeightForWidth()

    def heightForWidth(self, width):
        current = self.currentWidget()
        return current.heightForWidth(width) if current is not None else -1


class ControlPage(QWidget):
    _lightFetched = Signal(int, object, object)
    _fwFetched = Signal(str)
    _fpsSelfTestDone = Signal(dict)
    _pawnioRepairFinished = Signal(bool, str)

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self._light_refreshing = False
        self._light_refresh_pending = False
        self._light_ui_gen = 0
        self._fps_testing = False
        self._lightFetched.connect(self._on_light_fetched)
        self._fwFetched.connect(lambda fw: self.lbl_fw.setText(fw) if fw else None)
        self._fpsSelfTestDone.connect(self._fps_on_selftest_done)
        self._pawnioRepairFinished.connect(self._show_pawnio_repair_result, Qt.ConnectionType.QueuedConnection)
        result_signal = getattr(ctx.get('worker'), 'pawnioActionFinished', None)
        connect_result = getattr(result_signal, 'connect', None)
        if callable(connect_result):
            connect_result(self._pawnioRepairFinished)
        cfg = self.ctx['cfg']
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        # 实时概览
        ov, _, ovv = _card('实时概览')
        grid = QGridLayout()
        grid.setSpacing(14)

        temp_card = QFrame()
        temp_card.setObjectName('StatTile')
        tv = QVBoxLayout(temp_card)
        tv.setContentsMargins(16, 12, 16, 12)
        tv.setSpacing(10)

        def _cpu_gpu_row(glyph, name, model_lbl):
            r = QHBoxLayout()
            r.setSpacing(10)
            r.addWidget(_icon_box(glyph), 0, Qt.AlignVCenter)
            t = QLabel(name)
            t.setObjectName('RowTitle')
            r.addWidget(t)
            r.addStretch(1)
            model_lbl.setStyleSheet(
                'font-size:11px; color:#98a2b3; background:rgba(127,127,127,0.08);'
                'border-radius:10px; padding:3px 10px;')
            r.addWidget(model_lbl, 0, Qt.AlignVCenter)
            tv.addLayout(r)
            vr = QHBoxLayout()
            vr.setSpacing(24)
            vr.addSpacing(50)
            vlbl = QLabel('🌡 温度')
            vlbl.setObjectName('StatCap')
            vr.addWidget(vlbl)
            val_lbl = QLabel('--°C')
            val_lbl.setObjectName('StatVal')
            vr.addWidget(val_lbl)
            plbl = QLabel('⚡ 功耗')
            plbl.setObjectName('StatCap')
            vr.addWidget(plbl)
            pow_lbl = QLabel('- W')
            pow_lbl.setObjectName('StatVal')
            vr.addWidget(pow_lbl)
            vr.addStretch(1)
            tv.addLayout(vr)
            return val_lbl, pow_lbl

        self.lbl_cpu_model = QLabel('未识别')
        self.lbl_gpu_model = QLabel('未识别')
        self.lbl_cpu_val, self.lbl_cpu_pow = _cpu_gpu_row('cpu', 'CPU', self.lbl_cpu_model)
        self.lbl_gpu_val, self.lbl_gpu_pow = _cpu_gpu_row('gpu', 'GPU', self.lbl_gpu_model)
        grid.addWidget(temp_card, 0, 0)

        dev_card = QFrame()
        dev_card.setObjectName('StatTile')
        dv = QVBoxLayout(dev_card)
        dv.setContentsMargins(16, 12, 16, 12)
        dv.setSpacing(10)
        self.lbl_dev_name = QLabel('未识别散热器')
        self.lbl_dev_name.setObjectName('RowTitle')
        self.lbl_dev_state = _pill('未连接', '#98a2b3')
        dev_head = QHBoxLayout()
        dev_head.setSpacing(10)
        dev_head.addWidget(_icon_box('fan'), 0, Qt.AlignVCenter)
        dev_head.addWidget(self.lbl_dev_name)
        dev_head.addWidget(self.lbl_dev_state)
        dev_head.addStretch(1)
        dv.addLayout(dev_head)
        dev_grid = QGridLayout()
        dev_grid.setHorizontalSpacing(20)
        s1 = QLabel('实时速度')
        s1.setObjectName('StatCap')
        self.lbl_speed = QLabel('-- RPM')
        self.lbl_speed.setObjectName('StatVal')
        s2 = QLabel('控制模式')
        s2.setObjectName('StatCap')
        self.lbl_mode2 = QLabel('手动')
        self.lbl_mode2.setObjectName('StatVal')
        dev_grid.addWidget(s1, 0, 0)
        dev_grid.addWidget(self.lbl_speed, 1, 0)
        dev_grid.addWidget(s2, 0, 1)
        dev_grid.addWidget(self.lbl_mode2, 1, 1)
        dv.addLayout(dev_grid)
        grid.addWidget(dev_card, 0, 1)
        ovv.addLayout(grid)
        # CPU 温度读不到时的可见横幅 (2026-10-22 用户反馈): 之前只有 tooltip,
        # 用户只看到 "--°C" 不知道是权限/驱动问题, 这里直接摆出来并可一键处理。
        self.banner_cpu = _ClickLabel('')
        self.banner_cpu.setObjectName('WarnBanner')
        self.banner_cpu.setWordWrap(True)
        self.banner_cpu.setCursor(Qt.PointingHandCursor)
        self.banner_cpu.setVisible(False)
        self.banner_cpu.clicked.connect(self._fix_cpu_sensor)
        v.addWidget(self.banner_cpu)
        v.addWidget(ov)

        # 分段页签
        segbar = QWidget()
        segbar.setObjectName('SegmentBar')
        segbar.setAttribute(Qt.WA_StyledBackground, True)
        sh = QHBoxLayout(segbar)
        sh.setContentsMargins(6, 6, 6, 6)
        sh.setSpacing(4)
        self.seg_group = QButtonGroup(self)
        self.seg_group.setExclusive(True)
        tabs = QWidget()
        self.stack = _SettingsStack(tabs)
        self._init_extension_services(cfg)
        for i, (name, w) in enumerate(self._make_tabs()):
            b = QPushButton(name)
            b.setObjectName('Segment')
            b.setStyleSheet('QPushButton#Segment:checked { background: transparent; }')
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            self.seg_group.addButton(b, i)
            b.clicked.connect(lambda _, idx=i: self.stack.setCurrentIndex(idx))
            sh.addWidget(b, 1)
            self.stack.addWidget(w)
        self.seg_group.button(0).setChecked(True)
        self.seg_slide = motion.attach_selection_slide(
            segbar, self.seg_group, radius=13, pill=True, behind=True, border_width=0,
        )
        self.seg_slide.set_dark(ctx.get('dark', False), getattr(cfg, 'appearance_accent', None))
        self.stack.currentChanged.connect(self.stack.invalidate)
        v.addWidget(segbar)
        v.addWidget(tabs, 1)

    def _make_tabs(self):
        cfg = self.ctx['cfg']
        # --- 设备设置 ---
        dev = QWidget()
        dv = QVBoxLayout(dev)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(10)
        card1, _, cv1 = _card('设备设置')
        self.cmb_model = QComboBox()
        for label, identifier in [('自动识别风神 / 风神Pro', 'auto'), ('黑鲨风神Pro（BRB02）', 'BRB02'), ('黑鲨风神（BRB03）', 'BRB03')]:
            self.cmb_model.addItem(label, identifier)
        self.cmb_model.setCurrentIndex(max(0, self.cmb_model.findData(getattr(cfg, 'device_model', 'auto'))))
        self.cmb_model.currentIndexChanged.connect(self._model_changed)
        cv1.addWidget(_setting_row('设备型号', '默认自动识别；同时连接多台时可指定机型', '🏷️', self.cmb_model))
        self.cmb_conn = QComboBox()
        self.cmb_conn.addItems(['USB', '蓝牙 BLE'])
        self.cmb_conn.setCurrentIndex(1 if cfg.conn_type == 'ble' else 0)
        self.cmb_conn.currentIndexChanged.connect(self._conn_changed)
        cv1.addWidget(_setting_row('连接方式', '蓝牙：BRB03 开机自动进入配对模式；换电脑先断开原电脑蓝牙', '🔌', self.cmb_conn))
        b = QPushButton('扫描设备')
        b.setObjectName('Primary')
        b.clicked.connect(lambda: self.ctx['worker'].request_reconnect(cfg.conn_type))
        cv1.addWidget(_setting_row('设备连接', '扫描并连接当前连接方式下的散热器', '📡', b))
        dv.addWidget(card1)

        # --- 设备信息 (0.1.8, 官方"设备信息"卡同款: 智能启停 + 通电自启) ---
        info_card, _, iv = _card(
            '设备信息',
            'BRB02 笔记本散热器 · 固件随设备读写。两路开关为设备端行为, '
            '每次连接成功后自动下发 (0x02/0x03 回读确认)。')
        self.lbl_device_hint = iv.itemAt(1).widget()
        self.lbl_device_identity = QLabel('未识别散热器')
        iv.addWidget(_setting_row('设备名称', '', '🏷️', self.lbl_device_identity))
        self.tgl_dev_smart = Toggle(cfg.device_smart_startstop)
        self.tgl_dev_smart.toggled = self._dev_smart_toggled
        iv.addWidget(_setting_row(
            '智能启停', '散热器风扇随电脑开关机 (设备端行为)', '⏻', self.tgl_dev_smart))
        self.tgl_dev_power = Toggle(cfg.device_power_on)
        self.tgl_dev_power.toggled = self._dev_power_toggled
        iv.addWidget(_setting_row(
            '通电自启', '散热器接入电源自动开机 (设备端行为)', '🔌', self.tgl_dev_power))
        self.lbl_fw = QLabel(getattr(self.ctx['worker'], 'firmware_version', '') or '--')
        self.lbl_fw.setObjectName('StatVal')
        iv.addWidget(_setting_row('固件版本', '', '🧬', self.lbl_fw))
        self.device_info_card = info_card
        dv.addWidget(info_card)

        # 调试面板 (高级)
        dbg, _, dgv = _card('调试面板', '发送原始协议命令 · 仅在确认命令含义后使用, 错误命令可能导致设备异常')
        self.edit_dbg = QLineEdit()
        self.edit_dbg.setPlaceholderText('A5 03 01 A9')
        self.edit_dbg.setClearButtonEnabled(True)
        b_send = QPushButton('发送')
        b_send.setObjectName('Primary')
        b_send.clicked.connect(self._dbg_send)
        drow = QHBoxLayout()
        drow.setSpacing(10)
        drow.addWidget(self.edit_dbg, 1)
        drow.addWidget(b_send)
        dgv.addLayout(drow)
        self.lbl_dbg = QLabel('命令结果会显示在这里')
        self.lbl_dbg.setObjectName('CardHint')
        self.lbl_dbg.setWordWrap(True)
        self.lbl_dbg.setTextInteractionFlags(Qt.TextSelectableByMouse)
        dgv.addWidget(self.lbl_dbg)
        self.raw_debug_card = dbg
        dv.addWidget(dbg)
        self.brb03_panel = Brb03Page(self.ctx, shared_worker=self.ctx['worker'])
        if self.ctx.get('simulated'):
            self.brb03_panel.capture_button.setEnabled(False)
        self.brb03_panel.hide()
        dv.addWidget(self.brb03_panel)
        dv.addStretch(1)

        # --- 风扇控制 ---
        fan = QWidget()
        fv = QVBoxLayout(fan)
        fv.setContentsMargins(0, 0, 0, 0)
        fv.setSpacing(10)
        self.onboard_card, _, onboard_layout = _card(None)
        self.onboard_status = QLabel()
        self.onboard_link = QPushButton('前往风扇曲线编辑')
        self.onboard_link.clicked.connect(self._open_onboard)
        line = QHBoxLayout()
        line.addWidget(self.onboard_status, 1)
        line.addWidget(self.onboard_link)
        onboard_layout.addLayout(line)
        self.onboard_card.setVisible(getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02')
        fv.addWidget(self.onboard_card)
        card2, _, cv2 = _card('风扇控制')
        self.tgl_curve = Toggle(cfg.curve_enabled)
        self.tgl_curve.toggled = self._curve_toggled
        self.row_curve = _setting_row('自动温度控制', '根据温度曲线自动调节风扇速度', '🎚️', self.tgl_curve)
        cv2.addWidget(self.row_curve)
        # 档位自动切换 (官方档名: 低噪/平衡/强效/超频; 设备为纯风冷, 无制冷片)
        self.tgl_tec = Toggle(cfg.tec_auto_enabled)
        self.tgl_tec.toggled = self._tec_toggled
        self.row_tec = _setting_row('档位自动切换', '风扇档位随温度自动升/降 (低噪→平衡→强效→超频)', '🌀', self.tgl_tec)
        cv2.addWidget(self.row_tec)
        thr_w = QWidget()
        th = QHBoxLayout(thr_w)
        th.setContentsMargins(0, 0, 0, 0)
        th.setSpacing(6)
        self.tec_spins = []
        for lbl in ('L2 ≥', 'L3 ≥', 'L4 ≥'):
            cap = QLabel(lbl)
            cap.setObjectName('StatVal')
            th.addWidget(cap)
            sp = QSpinBox()
            sp.setRange(30, 100)
            sp.setSuffix('°C')
            sp.setFixedWidth(66)
            sp.setAlignment(Qt.AlignCenter)
            self.tec_spins.append(sp)
            th.addWidget(sp)
        for sp, v in zip(self.tec_spins, (cfg.tec_thresholds or [55, 65, 75])):
            sp.setValue(v)
        for sp in self.tec_spins:
            sp.valueChanged.connect(self._tec_thr_changed)
        thr_w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.row_tec_thr = _setting_row('升档阈值', '达到温度升档, 回落 2°C 降档', '📐', thr_w)
        cv2.addWidget(self.row_tec_thr)
        self.cmb_smooth = QComboBox()
        self.cmb_smooth.addItems(['1 · 即时跟随', '2 · 弱平滑', '3 · 默认', '5 · 较强平滑', '10 · 强平滑'])
        self.cmb_smooth.setCurrentIndex({1: 0, 2: 1, 3: 2, 5: 3, 10: 4}.get(cfg.temp_smoothing, 2))
        self.cmb_smooth.currentIndexChanged.connect(self._smooth_changed)
        self.row_smooth = _setting_row('温度平滑度', 'EMA 指数加权: 越大越稳, 越小越跟手'
                                                     '（仅作用于风扇控制; 界面显示的始终是真实温度）',
                                       '🌊', self.cmb_smooth)
        cv2.addWidget(self.row_smooth)
        self.tgl_spike = Toggle(cfg.spike_filter)
        self.tgl_spike.toggled = self._spike_changed
        self.row_spike = _setting_row('温度尖峰过滤', '忽略单次异常跳温, 避免误触发控制', '🛡️', self.tgl_spike)
        cv2.addWidget(self.row_spike)
        # 温度墙 (0.1.9): 过热保护, 优先级高于一切控制
        self.tgl_wall = Toggle(cfg.temp_wall_enabled)
        self.tgl_wall.toggled = self._wall_toggled
        wall_w = QWidget()
        wh = QHBoxLayout(wall_w)
        wh.setContentsMargins(0, 0, 0, 0)
        wh.setSpacing(6)
        self.spin_wall = QSpinBox()
        self.spin_wall.setRange(70, 100)
        self.spin_wall.setKeyboardTracking(False)
        self.spin_wall.setSuffix('°C')
        self.spin_wall.setFixedWidth(76)
        self.spin_wall.setAlignment(Qt.AlignCenter)
        self.spin_wall.setValue(int(cfg.temp_wall_temp))
        self.spin_wall.valueChanged.connect(self._wall_temp_changed)
        wh.addWidget(self.tgl_wall)          # ⚠️ 开关必须加入容器 (修复: 构造了但没 add, Toggle 不显示)
        wh.addWidget(self.spin_wall)
        wall_w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.row_wall = _setting_row('温度墙保护', '过热时按当前温控源强制拉满，降温 3°C 解除（默认关闭）', '🧱', wall_w)
        cv2.addWidget(self.row_wall)
        self._sync_setting_deps()
        # 转速校准 (2026-10-22): 设备实测比目标高 (低速 +300 / 高速 -100), 是压缩映射,
        # 所以"固定偏移"只适合临时试, 长期用"自动校准"(用 0x06 实测闭环)。
        self.cmb_trim = QComboBox()
        self.cmb_trim.addItems(['关闭 (原始下发)', '固定偏移 -200', '自动校准 (闭环)'])
        self.cmb_trim.setCurrentIndex(
            {'off': 0, 'fixed': 1, 'loop': 2}.get(
                getattr(self.ctx.get('cfg'), 'rpm_trim_mode', 'off'), 0))
        self.cmb_trim.currentIndexChanged.connect(self._trim_mode_changed)
        cv2.addWidget(_setting_row('转速校准', '实测比目标偏高时开启; 自动校准约 30 秒收敛', '🎯', self.cmb_trim))
        self.tgl_gearlight = Toggle(cfg.gear_light)
        self.tgl_gearlight.toggled = self._gearlight_changed
        cv2.addWidget(_setting_row('挡位灯联动', '切挡位时同步灯色 (静音绿/标准蓝/强劲紫/超频橙)', '🎨', self.tgl_gearlight))
        self.tgl_autoswitch = Toggle(cfg.auto_switch)
        self.tgl_autoswitch.toggled = self._autoswitch_changed
        cv2.addWidget(_setting_row('USB / 蓝牙自动切换', '拔线自动切蓝牙, 插线自动切回 USB', '🔀', self.tgl_autoswitch))
        fv.addWidget(card2)

        # --- 情景配置 (0.1.9, 官方"情景"同款+曲线维度) ---
        card_s, _, cvs = _card(
            '情景配置',
            '前台进程命中进程子串时自动应用该配置 (转速 / 曲线方案 / 灯效模式), '
            '离开后自动恢复。留空或填 0 表示"该项不变"。')
        self.tgl_scene = Toggle(cfg.scene_enabled)
        self.tgl_scene.toggled = self._scene_toggled
        cvs.addWidget(_setting_row('启用情景联动', '按前台进程自动切换风扇/灯效配置', '🎯', self.tgl_scene))
        self.scene_edits = []
        from ..protocol import (RGB_MODE_FLOW, RGB_MODE_CYCLE, RGB_MODE_BREATH,
                                RGB_MODE_STEADY, RGB_MODE_BLINK, RGB_MODE_REACTIVE,
                                RGB_MODE_REFRESH)
        light_opts = [('(灯效不变)', -1), ('流动', RGB_MODE_FLOW), ('彩色循环', RGB_MODE_CYCLE),
                      ('呼吸', RGB_MODE_BREATH), ('常亮', RGB_MODE_STEADY), ('闪烁', RGB_MODE_BLINK),
                      ('响应', RGB_MODE_REACTIVE), ('刷新', RGB_MODE_REFRESH)]
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        headers = ['配置', '启用', '进程子串 (逗号分隔)', '固定转速', '曲线方案', '灯效模式']
        for col, h in enumerate(headers):
            cap = QLabel(h)
            cap.setObjectName('StatVal')
            grid.addWidget(cap, 0, col)
        for row_i, prof in enumerate(cfg.scene_profiles or []):
            lab = QLabel(prof.get('name', f'配置{chr(65 + row_i)}'))
            grid.addWidget(lab, row_i + 1, 0)
            tg = Toggle(prof.get('enabled', False))
            tg.toggled = (lambda on, i=row_i: self._scene_prof_changed(i, 'enabled', on))
            wrap = QWidget(); wl = QHBoxLayout(wrap); wl.setContentsMargins(0, 0, 0, 0)
            wl.addWidget(tg); wrap.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            grid.addWidget(wrap, row_i + 1, 1)
            procs = QLineEdit(', '.join(prof.get('processes') or []))
            procs.setPlaceholderText('如: cyberpunk, steam')
            procs.setMinimumWidth(150)
            procs.textChanged.connect(lambda txt, i=row_i: self._scene_prof_changed(
                i, 'processes', [s.strip() for s in txt.split(',') if s.strip()]))
            grid.addWidget(procs, row_i + 1, 2)
            sp = QSpinBox()
            sp.setRange(0, 4800)
            sp.setSpecialValueText('不变')
            sp.setFixedWidth(74)
            sp.setAlignment(Qt.AlignCenter)
            sp.setValue(int(prof.get('rpm', 0) or 0))
            sp.valueChanged.connect(lambda v, i=row_i: self._scene_prof_changed(i, 'rpm', int(v)))
            grid.addWidget(sp, row_i + 1, 3)
            cb_scheme = QComboBox()
            cb_scheme.addItem('(方案不变)', '')
            for nm in (cfg.curve_profiles or {}):
                cb_scheme.addItem(nm, nm)
            cb_scheme.setCurrentIndex(max(0, cb_scheme.findData(prof.get('scheme', ''))))
            cb_scheme.currentIndexChanged.connect(
                lambda idx, c=cb_scheme, i=row_i: self._scene_prof_changed(i, 'scheme', c.itemData(idx)))
            grid.addWidget(cb_scheme, row_i + 1, 4)
            cb_light = QComboBox()
            for txt, val in light_opts:
                cb_light.addItem(txt, int(val))
            cb_light.setCurrentIndex(max(0, cb_light.findData(int(prof.get('light_mode', -1)))))
            cb_light.currentIndexChanged.connect(
                lambda idx, c=cb_light, i=row_i: self._scene_prof_changed(i, 'light_mode', int(c.itemData(idx))))
            grid.addWidget(cb_light, row_i + 1, 5)
            self.scene_edits.append((tg, procs, sp, cb_scheme, cb_light))
        cvs.addLayout(grid)
        fv.addWidget(card_s)
        fv.addStretch(1)

        # --- 灯效 ---
        self.pro_light_section, _, cv4 = _card('灯效设置', '灯效模式、颜色、亮度与速度')
        self.pro_light_section.setParent(self)
        self.pro_light_section.hide()
        from .light_preview import ProLightPreviewWidget
        self.light_preview = ProLightPreviewWidget()
        cv4.addWidget(self.light_preview)
        self.lbl_light_connection = QLabel('连接风神 Pro 后可应用设备灯效。')
        self.lbl_light_connection.setObjectName('RowDesc')
        cv4.addWidget(self.lbl_light_connection)
        self.tgl_light_on = Toggle(True)
        self.tgl_light_on.toggled = self._light_switch_changed
        cv4.addWidget(_setting_row('灯光开关', '关闭后灯环熄灭; 挡位灯联动开启时会自动开灯', '🔆', self.tgl_light_on))
        self._light_modes = [
            ('彩色流动', protocol.RGB_MODE_FLOW), ('彩色循环', protocol.RGB_MODE_CYCLE),
            ('呼吸', protocol.RGB_MODE_BREATH), ('常亮', protocol.RGB_MODE_STEADY),
            ('闪烁', protocol.RGB_MODE_BLINK), ('响应', protocol.RGB_MODE_REACTIVE),
            ('音频同步', protocol.RGB_MODE_AUDIO), ('刷新', protocol.RGB_MODE_REFRESH)]
        self.cmb_light_mode = QComboBox()
        self.cmb_light_mode.addItems([n for n, _ in self._light_modes])
        self.cmb_light_mode.currentIndexChanged.connect(self._light_apply)
        cv4.addWidget(_setting_row('灯效模式', '与官方全量一致; 音频同步=跟随系统声音, 响应=跟随按键', '✨', self.cmb_light_mode))
        # 音频灵敏度 (2026-10-21): 设备只认 0~3 四档, 阈值决定"多响才升档"。
        # 官方分档比值 1:12.5:200 比我们的陡得多, 所以给个旋钮让用户自己调。
        self.cmb_audio_sens = QComboBox()
        self.cmb_audio_sens.addItems(['高 (小声也亮)', '中 (默认)', '低 (更陡)'])
        self.cmb_audio_sens.setCurrentIndex(
            {'high': 0, 'medium': 1, 'low': 2}.get(
                getattr(self.ctx.get('cfg'), 'audio_sens', 'medium'), 1))
        self.cmb_audio_sens.currentIndexChanged.connect(self._audio_sens_changed)
        self.light_audio_sens_row = _setting_row('音频灵敏度', '音频同步模式的分档阈值; 觉得"总是满档"就往下调', '🔉', self.cmb_audio_sens)
        cv4.addWidget(self.light_audio_sens_row)
        self.cmb_light_cm = QComboBox()
        self.cmb_light_cm.addItems(['单色', '彩色'])
        self.cmb_light_cm.currentIndexChanged.connect(self._light_apply)
        self.light_cm_row = _setting_row('颜色模式', '彩色=循环变色 (色调忽略), 单色=使用下方色调', '🎚️', self.cmb_light_cm)
        cv4.addWidget(self.light_cm_row)

        def _light_slider_row(title, hint, icon, rng, init, lbl):
            # 滑条行: 滑条撑满 + 右侧定宽标签。_setting_row 会把控件设成 Fixed,
            # 需在之后改回 Expanding, 否则滑条被压窄、手柄在右端被裁切。
            s = QSlider(Qt.Horizontal)
            s.setRange(*rng)
            s.setValue(init)
            s.setMinimumWidth(140)
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(10)
            h.addWidget(s, 1)
            lbl.setMinimumWidth(40)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            h.addWidget(lbl)
            row = _setting_row(title, hint, icon, w)
            w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            s.setTracking(False)
            s.sliderMoved.connect(self._light_preview)
            s.valueChanged.connect(self._light_apply)
            return row, s

        self.lbl_swatch = QLabel()
        self.lbl_swatch.setFixedSize(36, 18)
        self.lbl_swatch.setStyleSheet('border-radius: 4px;')
        hue_row, self.sld_hue = _light_slider_row(
            '色调', '松手生效; 挡位灯联动会临时覆盖颜色', '🎨', (0, 359), 255, self.lbl_swatch)
        self.light_hue_row = hue_row
        self.sld_hue.setStyleSheet('''
            QSlider::groove:horizontal { height: 7px; border-radius: 3px;
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #ff3535,
                stop:0.167 yellow,stop:0.333 lime,stop:0.5 cyan,stop:0.667 blue,
                stop:0.833 magenta,stop:1 #ff3535); }
            QSlider::sub-page:horizontal, QSlider::add-page:horizontal { background: transparent; }
            QSlider::handle:horizontal { width: 14px; margin: -5px 0;
                border-radius: 8px; border: 1px solid #76849c; background: white; }
        ''')
        cv4.addWidget(hue_row)
        self._exact_rgb = None
        self.light_colors_row = QWidget()
        chips = QHBoxLayout(self.light_colors_row)
        chips.setContentsMargins(0, 0, 0, 4)
        chips.addStretch()
        self.light_chips = []
        for name, value in [('冰蓝', '#2F6DF6'), ('赛博青', '#00D4FF'), ('薄荷绿', '#10B981'),
                            ('琥珀黄', '#F59E0B'), ('炽焰红', '#EF4444'), ('霓虹紫', '#A855F7'),
                            ('柔白', '#E2F1FF')]:
            chip = QPushButton()
            chip.setFixedSize(26, 26)
            chip.setAccessibleName(name)
            chip.setToolTip(f'{name}  {value}')
            chip.setStyleSheet(f'QPushButton {{background: {value}; border-radius: 13px; '
                               'border: 1px solid #708090; padding: 0;} '
                               'QPushButton:hover, QPushButton:focus { border: 3px solid white; }')
            chip.clicked.connect(lambda checked=False, c=value: self._quick_color(c))
            chips.addWidget(chip)
            self.light_chips.append(chip)
        cv4.addWidget(self.light_colors_row)
        self.lbl_bri = QLabel('80')
        self.lbl_bri.setObjectName('StatVal')
        bri_row, self.sld_bri = _light_slider_row('亮度', '10-100 (设备量程)', '💡', (10, 100), 80, self.lbl_bri)
        cv4.addWidget(bri_row)
        self.lbl_spd = QLabel('3.0s')
        self.lbl_spd.setObjectName('StatVal')
        spd_row, self.sld_spd = _light_slider_row('速度', '左慢右快', '⚡', (0, 100), 50, self.lbl_spd)
        self.light_speed_row = spd_row
        cv4.addWidget(spd_row)
        self.cmb_color_opt = QComboBox()
        for txt, val in [('配色 0 · 彩虹', 0), ('配色 1 · 蓝紫追逐', 1), ('配色 2 · 黄绿', 2),
                         ('配色 3 · 红蓝', 3), ('配色 4 · 橙紫', 4)]:
            self.cmb_color_opt.addItem(txt, val)
        self.cmb_color_opt.setToolTip('在彩色流动模式下选择配色')
        self.cmb_color_opt.currentIndexChanged.connect(self._light_apply)
        self.light_color_opt_row = _setting_row('配色选项', '彩色流动模式可用', '🌈', self.cmb_color_opt)
        cv4.addWidget(self.light_color_opt_row)
        self.btn_light_apply = QPushButton('应用到设备')
        self.btn_light_apply.setObjectName('Primary')
        self.btn_light_apply.clicked.connect(self._light_apply)
        cv4.addWidget(self.btn_light_apply)
        self._light_preview()
        self._sync_light_controls()
        QTimer.singleShot(400, self._light_refresh_safe)

        # --- 系统设置 ---
        sysw = QWidget()
        sv = QVBoxLayout(sysw)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(10)
        card3, _, cv3 = _card('系统设置')
        self.tgl_official = Toggle(getattr(cfg,'close_official_on_start',True))
        def official_changed(on):
            cfg.close_official_on_start=bool(on);cfg.save()
        self.tgl_official.toggled=official_changed
        cv3.addWidget(_setting_row('启动时关闭官方后台','关闭黑鲨装备箱及BRB02/BRB03后台，释放设备连接；下次启动生效','🛡',self.tgl_official))
        self.tgl_tray_close_notice = Toggle(getattr(cfg, 'tray_close_notice', False))
        self.tgl_tray_close_notice.toggled = lambda on: self._save_display_option('tray_close_notice', on)
        cv3.addWidget(_setting_row('关闭窗口时提示', '缩到托盘后提示一次，散热控制继续运行', '🔔',
                                  self.tgl_tray_close_notice))
        self.tgl_smooth_temperature = Toggle(getattr(cfg, 'smooth_temperature_display', True))
        self.tgl_smooth_temperature.toggled = lambda on: self._save_display_option('smooth_temperature_display', on)
        cv3.addWidget(_setting_row('温度显示平滑', '减小读数跳动，90°C及以上即时显示', '🌡',
                                  self.tgl_smooth_temperature))
        self.cmb_btn_style = QComboBox()
        self.cmb_btn_style.addItems(['细档', '正常档'])
        self.cmb_btn_style.setCurrentIndex(
            1 if getattr(cfg, 'titlebar_btn', 'thin') == 'normal' else 0)
        self.cmb_btn_style.currentIndexChanged.connect(self._btn_style_changed)
        cv3.addWidget(_setting_row('标题栏按钮', '右上角窗口按钮的粗细档位', '➖', self.cmb_btn_style))
        self.tgl_fast_motion = Toggle(cfg.motion_fast_mode)
        self.tgl_fast_motion.toggled = lambda on: self.ctx['main']._set_fast_mode(on)
        cv3.addWidget(_setting_row('流畅优先', '关闭切页、仪表追赶等动态效果；设备控制继续运行', '⚡', self.tgl_fast_motion))
        self.tgl_page_motion = Toggle(cfg.page_motion_preview)
        self.tgl_page_motion.toggled = lambda on: self.ctx['main']._set_page_preview(on)
        cv3.addWidget(_setting_row('丝滑切页（实验）', '新页面立即显示，淡入时可操作。流畅优先开启时暂停。', '✨', self.tgl_page_motion))
        self.lbl_motion_state = QLabel()
        self.lbl_motion_state.setObjectName('RowDesc')
        self.lbl_motion_state.setWordWrap(True)
        cv3.addWidget(self.lbl_motion_state)
        self.sync_motion_preferences()
        self.tgl_hotkey = Toggle(cfg.hotkeys_enabled)
        self.tgl_hotkey.toggled = self._hotkey_toggled
        if self.ctx.get('simulated'):
            self.tgl_hotkey.setEnabled(False)
        hotkey_hint = 'BRB02：Ctrl+Alt+F1 循环挡位 · Ctrl+Alt+F2 智能变频'
        if self._overlay_obj() is not None:
            hotkey_hint += ' · Ctrl+Alt+F3 性能浮窗（两机型）'
        cv3.addWidget(_setting_row('全局快捷键', hotkey_hint, '⌨️', self.tgl_hotkey))
        autostart_on = self._get_autostart()
        self.tgl_autostart = Toggle(autostart_on is True)
        self.tgl_autostart.toggled = self._autostart_toggled
        cv3.addWidget(_setting_row('开机自启动', '任务计划最高权限开机静默启动 (免 UAC 弹窗, CPU 温度可用)', '🚀', self.tgl_autostart))
        self.row_autostart_status = QWidget()
        status_layout = QHBoxLayout(self.row_autostart_status)
        status_layout.setContentsMargins(0, 0, 0, 0)
        self.lbl_autostart_status = QLabel()
        self.lbl_autostart_status.setObjectName('RowDesc')
        self.lbl_autostart_status.setWordWrap(True)
        status_layout.addWidget(self.lbl_autostart_status, 1)
        self.btn_autostart_refresh = QPushButton('重新读取')
        self.btn_autostart_refresh.clicked.connect(self._refresh_autostart)
        status_layout.addWidget(self.btn_autostart_refresh)
        cv3.addWidget(self.row_autostart_status)
        self.tgl_autostart_min = Toggle(getattr(cfg, 'autostart_minimized', False))
        self.tgl_autostart_min.toggled = self._autostart_min_toggled
        self.row_autostart_min = _setting_row('启动后最小化到托盘', '开机自启动时不弹主窗口, 静默驻留后台温控', '🛸', self.tgl_autostart_min)
        cv3.addWidget(self.row_autostart_min)
        self._sync_autostart_min_dim()

        self.tgl_sleep_quiet = Toggle(bool(getattr(cfg, 'sleep_quiet_enabled', True)))
        self.tgl_sleep_quiet.toggled = self._sleep_quiet_toggled
        cv3.addWidget(_setting_row(
            '系统睡眠/休眠自动静音与断开',
            'Windows 睡眠/休眠前自动释放设备连接（Pro 同步降速），唤醒后自动重连恢复',
            '🌙',
            self.tgl_sleep_quiet,
        ))
        self.tgl_sleep_rgb_off = Toggle(bool(getattr(cfg, 'sleep_rgb_off', True)))
        self.tgl_sleep_rgb_off.toggled = self._sleep_rgb_toggled
        self.tgl_sleep_rgb_off.setEnabled(bool(getattr(cfg, 'sleep_quiet_enabled', True)))
        cv3.addWidget(_setting_row(
            '睡眠前自动关闭灯效（Pro）',
            '仅黑鲨风神 Pro 生效；若睡前灯效开启，唤醒重连后自动恢复亮灯',
            '💡',
            self.tgl_sleep_rgb_off,
        ))

        self.cmb_github_mirror = QComboBox()
        for mode, label, _prefix in MIRROR_OPTIONS:
            self.cmb_github_mirror.addItem(label, mode)
        cur_mirror = str(getattr(cfg, 'github_mirror', 'direct') or 'direct')
        m_idx = max(0, self.cmb_github_mirror.findData(cur_mirror))
        self.cmb_github_mirror.setCurrentIndex(m_idx)
        self.cmb_github_mirror.currentIndexChanged.connect(self._github_mirror_changed)
        cv3.addWidget(_setting_row(
            'GitHub 下载与扩展加速源',
            '用于检查更新、下载安装包与打开扩展仓库（镜像异常时自动回退 GitHub 直连）',
            '🌐',
            self.cmb_github_mirror,
        ))

        self.row_github_mirror_custom = QWidget()
        gm_lay = QVBoxLayout(self.row_github_mirror_custom)
        gm_lay.setContentsMargins(0, 0, 0, 0)
        gm_lay.setSpacing(4)
        gm_row = QHBoxLayout()
        gm_row.setContentsMargins(0, 0, 0, 0)
        gm_row.setSpacing(8)
        self.ed_github_mirror_custom = QLineEdit(str(getattr(cfg, 'github_mirror_custom', '') or ''))
        self.ed_github_mirror_custom.setPlaceholderText('例如 https://ghfast.top/ 或 https://mirror.example.com/')
        self.ed_github_mirror_custom.editingFinished.connect(self._github_mirror_custom_committed)
        self.btn_github_mirror_apply = QPushButton('应用')
        self.btn_github_mirror_apply.clicked.connect(self._github_mirror_custom_committed)
        gm_row.addWidget(QLabel('自定义镜像前缀'))
        gm_row.addWidget(self.ed_github_mirror_custom, 1)
        gm_row.addWidget(self.btn_github_mirror_apply)
        self.lbl_github_mirror_hint = QLabel('仅支持 https:// 开头的镜像前缀，禁止包含用户名或查询参数。')
        self.lbl_github_mirror_hint.setObjectName('RowDesc')
        self.lbl_github_mirror_hint.setWordWrap(True)
        gm_lay.addLayout(gm_row)
        gm_lay.addWidget(self.lbl_github_mirror_hint)
        self.row_github_mirror_custom.setVisible(cur_mirror == 'custom')
        cv3.addWidget(self.row_github_mirror_custom)
        sv.addWidget(card3)
        sv.addStretch(1)

        if hasattr(getattr(self.ctx['worker'], 'deviceSwitchesChanged', None), 'connect'):
            self.ctx['worker'].deviceSwitchesChanged.connect(self._on_device_switches)

        return [('设备设置', dev), ('风扇控制', fan), ('主题', self._build_theme_tab(cfg)),
                ('扩展', self._build_extensions_tab(cfg)), ('系统设置', sysw)]

    def _open_onboard(self):
        main = self.ctx['main']
        main.switch_page('curve')
        main.pages['curve'].engine_combo.setCurrentIndex(0)

    def _model_changed(self, *_):
        self.ctx['cfg'].device_model = self.cmb_model.currentData()
        self.ctx['cfg'].save()
        self.ctx['worker'].request_reconnect(self.ctx['cfg'].conn_type)

    # ---- 槽 ----
    def sync_smart(self, on):
        self.tgl_curve.blockSignals(True)
        self.tgl_curve.setChecked(on)
        self.tgl_curve.blockSignals(False)
        # 防御式: 同步依附开关的置灰态 (平滑度/尖峰过滤依附自动温度控制)
        if hasattr(self, '_sync_setting_deps'):
            self._sync_setting_deps()

    def _tec_toggled(self, on):
        cfg = self.ctx['cfg']
        if on:
            self.ctx['main'].set_exclusive_mode('tec')     # 互斥: 自动关掉按键控制/智能变频
        else:
            cfg.tec_auto_enabled = False
            cfg.save()
            self.ctx['main'].sync_mode_exclusivity()
        self._sync_setting_deps()

    def sync_mode_state(self):
        """控制方式互斥 (2026-10-11 用户要求): 按配置**回填两个开关** + 被顶掉时置灰说明。

        ⚠️ 旧版只做置灰, 没回填开关 ⇒ 从托盘改配置后页面开关不动 (用户反馈"档位自动切换
        也是一个问题")。互斥同步必须双向: 配置 → 控件。
        """
        cfg = self.ctx['cfg']
        pro = getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02'
        self.onboard_card.setVisible(pro)
        onboard = pro and cfg.brb02_onboard_curve_enabled
        self.onboard_status.setText(
            f'板载四点曲线 · {cfg.brb02_onboard_curve_source.upper()} · L{cfg.brb02_onboard_curve_level}'
            if onboard else '板载四点曲线 · 未启用')
        for tgl, val in ((self.tgl_curve, cfg.curve_enabled),
                         (self.tgl_tec, cfg.tec_auto_enabled)):
            tgl.blockSignals(True)
            tgl.setChecked(bool(val))
            tgl.blockSignals(False)
        follow = bool(getattr(cfg, 'button_follow_enabled', False))
        why = ('已开启「物理按键控制」—— 档位由设备物理按键决定，此处自动档位已停用'
               if follow else '')
        if onboard:
            why = '板载四点曲线已启用，请先关闭板载模式'
        _dim_widget(self.row_curve, follow or onboard, why)
        _dim_widget(self.row_tec, follow or onboard, why)
        if getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02':
            self.lbl_mode2.setText(brb02_mode_text(cfg))
        self._sync_setting_deps()

    def _sync_setting_deps(self):
        """设置项连带禁用 (用户原则: 子设置依附主开关):
        温度平滑度/尖峰过滤 依附 自动温度控制; 升档阈值 依附 档位自动切换。"""
        cfg = self.ctx['cfg']
        curve_on = bool(cfg.curve_enabled)
        tec_on = bool(cfg.tec_auto_enabled)
        _dim_widget(self.row_smooth, not curve_on, '开启「自动温度控制」后可调')
        _dim_widget(self.row_spike, not curve_on, '开启「自动温度控制」后可调')
        _dim_widget(self.row_tec_thr, not tec_on, '开启「档位自动切换」后可调')
        for sp in self.tec_spins:
            sp.setEnabled(tec_on)

    def _tec_thr_changed(self, *_):
        cfg = self.ctx['cfg']
        thr = sorted(sp.value() for sp in self.tec_spins)
        cfg.tec_thresholds = thr
        cfg.save()
        # 排序后回填三个 spinbox (如 65/55/75 → 55/65/75), 否则界面显示与实际不符
        for sp, v in zip(self.tec_spins, thr):
            sp.blockSignals(True)
            sp.setValue(v)
            sp.blockSignals(False)

    def on_status(self, st: dict):
        """**每 tick (~1s)** 刷新实时转速 —— 与状态页同源。

        ⚠️ 2026-10-08 修复: 旧版只在 `on_info` 里刷, 而 `on_info` 由 `emit_info()` 驱动,
        每 **15 秒**才发一次 ⇒ 控制页的「实时速度」明显滞后 (用户截图: 实际 ~1980 却显示 4260)。
        同时修掉值里重复的 "实时速度  " 前缀 (卡片上方已有同名标题)。
        """
        rpm = None if st.get('pending') else st.get('rpm')
        measured = rpm is not None and (rpm != 0 or getattr(self.ctx['main'], 'is_connected', False))
        self.lbl_speed.setText(f'{rpm} RPM' if measured else '-- RPM')
        self._update_trim_info(rpm or 0)

    def _trim_label(self):
        """转速校准信息行挂在 **CurvePage** 的「手动挡位」卡里 (2026-10-22 加的功能),
        而刷新逻辑留在了 ControlPage —— 于是 `getattr(self, 'lbl_trim_info', None)`
        在 ControlPage 上永远拿到 None, 直接 return, **该标签自创建起从未点亮过**
        (第二任动效开发在交接回执 §5 里报出来的存量 bug)。
        这里跨页取一次: 先看自己, 再问主窗口的 pages['curve']。
        """
        lbl = getattr(self, 'lbl_trim_info', None)
        if lbl is not None:
            return lbl
        main = self.ctx.get('main')
        curve = (getattr(main, 'pages', None) or {}).get('curve')
        return getattr(curve, 'lbl_trim_info', None)

    def _update_trim_info(self, rpm: int):
        """开了转速校准才显示: 目标 / 下发 / 实测 / 补偿量。"""
        lbl = self._trim_label()
        if lbl is None:
            return
        cfg = self.ctx.get('cfg')
        mode = getattr(cfg, 'rpm_trim_mode', 'off')
        if mode == 'off' or not rpm:
            motion.reveal_block(lbl, False)
            return
        w = self.ctx.get('worker')
        target = getattr(w, '_last_sent_rpm', None)
        cmd = getattr(w, '_last_cmd_rpm', None)
        trim = (cmd - target) if (cmd and target) else 0
        lbl.setText(f'转速校准 ({mode}): 目标 {target or "--"} · 下发 {cmd or "--"} · '
                    f'实测 {rpm} · 补偿 {trim:+d} RPM')
        motion.reveal_block(lbl, True)

    def on_info(self, info: dict):
        worker = self.ctx['worker']
        identity = model_info(worker.device)
        standard = identity['model'] == 'BRB03'
        if getattr(self, '_display_model', None) != identity['model']:
            self.lbl_fw.setText('--')
            self._light_synced = False
            self._light_ui_gen += 1
        self._display_model = identity['model']
        label = identity['device_name'] + (f' ({identity["model"]})' if identity['model'] else '')
        self.lbl_dev_name.setText(label)
        self.lbl_device_identity.setText(label)
        self.lbl_device_hint.setText('黑鲨风神标准版 · 三颗档位指示灯与独立LOGO灯，无屏幕；在左侧打开风扇控制或灯效。' if standard
                                     else '黑鲨风神Pro · 设备端智能启停与通电自启在连接后下发并回读确认。')
        self.onboard_card.setVisible(identity['model'] == 'BRB02')
        self.brb03_panel.setVisible(standard)
        self.brb03_panel.set_shared_state(standard and self.ctx['main'].is_connected)
        self.raw_debug_card.setVisible(not standard)
        for control in (self.tgl_dev_smart, self.tgl_dev_power):
            control.setEnabled(not standard);control.parentWidget().setVisible(not standard)
        fan = self.seg_group.button(1)
        changed = fan.isHidden() != standard
        fan.setVisible(not standard)
        fan.setEnabled(not standard)
        if standard and self.stack.currentIndex() == 1:
            self.stack.setCurrentIndex(0)
            self.seg_group.button(0).setChecked(True)
        if changed:
            fan.parentWidget().layout().activate()
            self.seg_slide.refresh_selection()
        """连接态 / 配置派生字段 (15s 周期 + 连接变化时立即触发)。实时转速见 on_status。"""
        from brb02.brb03_cooling import mode_text
        self.lbl_mode2.setText(mode_text(getattr(self.ctx['worker'].device, 'last_cooling', None)) if standard else brb02_mode_text(self.ctx['cfg']))
        conn = self.ctx['main'].is_connected
        self.lbl_dev_state.setText('已连接' if conn else '未连接')
        if not conn:
            self.lbl_speed.setText('-- RPM')       # 断线: 转速数据源失效
        rgb_on = None
        if info:
            fw = info.get('firmware')
            if fw and fw != '?':
                self.lbl_fw.setText(str(fw))
            rgb_on = info.get('rgb_on')
        switch_changed = rgb_on is not None and bool(rgb_on) != self.tgl_light_on.isChecked()
        if conn and not standard:
            lighting = (info or {}).get('lighting', getattr(worker.device, 'lighting', None))
            if not lighting and info and 'lighting' in info:
                self._light_synced = False
            synced = getattr(self, '_light_synced', False)
            if lighting and (not synced or lighting != self._last_synced_lighting):
                self._apply_light_ui(rgb_on, lighting)
            elif switch_changed:
                self._apply_light_ui(rgb_on, None)
            if not lighting and not synced and not getattr(self, '_light_sync_scheduled', False):
                self._light_sync_scheduled = True
                QTimer.singleShot(400, self._light_refresh_safe)
        else:
            if switch_changed:
                self._apply_light_ui(rgb_on, None)
            if not conn:
                self._light_ui_gen += 1
                self._light_synced = False
                self._light_sync_scheduled = False
                self._light_refresh_pending = False
        self._sync_light_controls()
        self._sync_setting_deps()

    def on_temps(self, cpu, gpu):
        self.lbl_cpu_val.setText(f'{cpu:.0f}°C' if cpu else '--°C')
        self.lbl_gpu_val.setText(f'{gpu:.0f}°C' if gpu else '--°C')
        t = self.ctx['worker'].temps
        # CPU 温度读不到时的提示 (2026-10-22 二次反馈): 之前只写"非管理员或驱动未就绪",
        # 用户明明用管理员运行、也装了 PawnIO 仍然 "--°C" —— 真因是 LHM 0.9.4 用的
        # WinRing0 被系统黑名单拦截。现在按 temps.cpu_reason 给出确定原因。
        ok = getattr(t, 'cpu_ok', True)
        reason = getattr(t, 'cpu_reason', None)
        # init = 首轮扫描未完成, 此时报任何原因都是猜的 (v0.1.16 曾误报 no_admin)
        if not ok and reason != REASON_INIT:
            # 温控源=CPU 且 CPU 温度读不到 ⇒ 控制引擎直接 return, 风扇会静默僵在最后转速。
            # 这比"显示 --°C"更严重 (用户以为还在自动调节), 必须单独说清楚。
            src_cpu = getattr(self.ctx['cfg'], 'curve_source', 'auto') == 'cpu'
            text = _cpu_reason_text(reason, getattr(t, 'lhm_error', ''))
            gpu_ok = reason != REASON_LHM and _gpu_temp_available(getattr(t, 'gpu_temp_source', None), gpu, self.ctx['cfg'])
            hint_key = (text, src_cpu, gpu_ok)
            if not getattr(self, '_cpu_hint_shown', False) or hint_key != getattr(self, '_cpu_reason', None):
                self._cpu_hint_shown = True
                self._cpu_reason = hint_key
                self.lbl_cpu_val.setToolTip(
                    'CPU 温度读不到: ' + text.replace(' —— 点此', '') + '\n'
                    + ('当前温控源是 CPU —— 风扇不会自动调节, 会停在最后一次转速。\n'
                       if src_cpu and gpu_ok else health.cpu_control_hint(reason == REASON_LHM, gpu_ok)))
                self.banner_cpu.setText(
                    '⚠ CPU 温度读不到，且温控源是 CPU —— 风扇不会自动调节，点此处理'
                    if src_cpu and text != health.motw_banner_text() else
                    ('⚠ 风扇不会自动调节，请先用固定转速。' if src_cpu else '⚠ ') + text)
                motion.reveal_block(self.banner_cpu, True)
                read_info = getattr(t, 'driver_info', None)
                info = read_info() if callable(read_info) else _cached_driver_info(t)
                admin = info.get('isAdmin')
                service = info.get('pawnioService')
                LOGBUF.write(
                    f'[温度] CPU 温度不可用: 原因={reason} | 温控源={"cpu" if src_cpu else "其他"} '
                    f'| 管理员={admin if admin is not None else "未知"} '
                    f'| PawnIO={info.get("pawnioVersion") or "未知"} | LHM={info.get("lhmVersion") or "未知"}'
                    + (f' | PawnIO服务={_format_pawnio_service(service)}' if service else '')
                    + (f' | 错误={info.get("lhmError")}' if info.get('lhmError') else ''))
        elif getattr(t, 'cpu_ok', False):
            if getattr(self, '_cpu_hint_shown', False):
                self._cpu_hint_shown = False
                self._cpu_reason = None
                self.lbl_cpu_val.setToolTip('')
                motion.reveal_block(self.banner_cpu, False)
        cp, gp = t.cpu_power, t.gpu_power
        self.lbl_cpu_pow.setText(f'{cp:.0f} W' if cp and cp > 0 else '- W')
        self.lbl_gpu_pow.setText(f'{gp:.0f} W' if gp and gp > 0 else '- W')
        gpu_source = getattr(t, 'gpu_temp_source', None)
        self.lbl_gpu_val.setToolTip(_gpu_source_hint(gpu_source, self.ctx['cfg']))
        disabled = _gpu_read_disabled(gpu_source, self.ctx['cfg'])
        if disabled:
            self.lbl_gpu_val.setText('已关闭')
            self.lbl_gpu_pow.setText('已关闭')
        gpu_pow_sleep = (not (gp and gp > 0) and not gpu and gpu_source == GPU_STATE_NOT_POLLED)
        self.lbl_gpu_pow.setToolTip(_gpu_source_hint(gpu_source, self.ctx['cfg']) if disabled or gpu_pow_sleep else '')
        if t.cpu_name:
            self.lbl_cpu_model.setText(t.cpu_name)
        gpu_label, gpu_tip = _gpu_model_display(t.gpu_name, gpu_source, self.ctx['cfg'])
        self.lbl_gpu_model.setText(gpu_label)
        self.lbl_gpu_model.setToolTip(gpu_tip)

    def _fix_cpu_sensor(self):
        """Show the remedy for the current CPU temperature failure."""
        worker = self.ctx['worker']
        t = worker.temps
        reason = getattr(t, 'cpu_reason', None)
        if reason in (REASON_DRIVER, REASON_NO_PAWNIO) and (
            _PAWNIO_REPAIR_LOCK.locked() or getattr(worker, 'pawnio_busy', False) is True
        ):
            QMessageBox.information(self, 'PawnIO 操作进行中', _PAWNIO_REPAIR_BUSY)
            return
        cfg = self.ctx['cfg']
        gpu_ok = reason != REASON_LHM and _gpu_temp_available(
            getattr(t, 'gpu_temp_source', None), getattr(t, 'gpu', 0), cfg)
        tail = (health.cpu_control_hint(reason == REASON_LHM, gpu_ok, dialog=True)
                if getattr(cfg, 'curve_source', 'auto') == 'cpu' else '')
        if reason == REASON_NO_ADMIN:
            QMessageBox.information(
                self, 'CPU 温度需要管理员权限',
                '请关闭工具箱, 右键「Alp工具箱.exe」→ 以管理员身份运行。\n\n'
                '用安装包安装的版本会自动申请权限, 直接双击即可。' + tail)
            return
        if reason == REASON_NO_PAWNIO:
            exe = _pawnio_setup_path()
            if not exe:
                QMessageBox.warning(
                    self, '缺少 PawnIO 驱动',
                    '未找到随包的 PawnIO 安装器。\n'
                    '请重新运行 Alp 工具箱安装包（会自动安装驱动）, '
                    '或到 https://pawnio.eu 下载安装后重启工具箱。' + tail)
                return
            self._start_pawnio_action('install', exe)
            return
        if reason == REASON_DRIVER:
            self._show_pawnio_diagnosis(t, tail)
            return
        error = (getattr(t, 'lhm_error', '') or '') if reason == REASON_LHM else ''
        if health.is_motw_load_error(error):
            box = QMessageBox(self, windowTitle='便携版监控 DLL 下载锁定',
                              textFormat=Qt.TextFormat.PlainText, text=health.motw_remedy_text(error) + tail)
            copy = box.addButton('复制解除命令', QMessageBox.ButtonRole.ActionRole)
            box.setDefaultButton(box.addButton('我知道了', QMessageBox.ButtonRole.RejectRole))
            copy.clicked.connect(lambda: QApplication.clipboard().setText(health.motw_unblock_command()))
            box.exec()
            return
        QMessageBox.information(
            self, '温度模块异常',
            '温度读取模块加载失败。请到「关于」页查看日志, 或导出诊断包反馈。' + ('\n' + error[:240] if error else '') + tail)

    def _show_pawnio_diagnosis(self, temps, tail: str):
        exe = _pawnio_setup_path()
        service = getattr(temps, 'pawnio_service', None) or {}
        version = getattr(temps, 'pawnio_version', None) or '未知'
        details = f'PawnIO 版本 {version}\n服务状态 {_format_pawnio_service(service)}'
        if service.get('driverExists') is True:
            details += '\n驱动文件 PawnIO.sys 存在'
        elif service.get('driverExists') is None:
            details += '\n驱动文件状态未知'
        if service.get('error'):
            details += f'\n检测错误 {service["error"]}'
        details += ('\n\n常见原因包括杀毒软件或 Windows 安全中心隔离了 PawnIO.sys、'
                    'ACE、Vanguard 或 FACEIT 等内核反作弊停用了服务，或服务状态异常。')
        if not exe:
            details += ('\n\n请先在 Windows「已安装的应用」中卸载 PawnIO，再到 https://pawnio.eu 下载安装。'
                        '安装完成后，请完全退出工具箱再重开。')

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle('PawnIO 驱动诊断')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(details + tail)
        repair_button = box.addButton('一键重装修复 PawnIO', QMessageBox.ButtonRole.ActionRole) if exe else None
        close_button = box.addButton('我知道了', QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(close_button)
        box.setEscapeButton(close_button)
        box.exec()
        if not _qt_valid(box):
            return
        repair_requested = repair_button is not None and box.clickedButton() is repair_button
        box.deleteLater()
        if repair_requested and _qt_valid(self):
            self._start_pawnio_repair(exe)

    def _start_pawnio_repair(self, exe: str):
        self._start_pawnio_action('repair', exe)

    def _start_pawnio_action(self, action: str, exe: str):
        request = getattr(self.ctx.get('worker'), 'request_pawnio_action', None)
        if callable(request):
            ok, message = request(action)
            if not ok and _qt_valid(self):
                if not message or message in ('offline', 'send failed', 'timeout'):
                    message = '无法确认后台已收到 PawnIO 请求，请查看工具箱日志。'
                self._pawnioRepairFinished.emit(False, message)
            return

        page_ref = weakref.ref(self)

        def run():
            result = _repair_pawnio_driver(exe, action=action)
            page = page_ref()
            if page is not None and _qt_valid(page):
                try:
                    page._pawnioRepairFinished.emit(*result)
                except RuntimeError:
                    # The window may have been destroyed since the validity check.
                    pass

        threading.Thread(target=run, name='PawnIO action', daemon=False).start()

    @Slot(bool, str)
    def _show_pawnio_repair_result(self, ok: bool, message: str):
        window = self.window()
        if window is not self and (not window.isVisible() or getattr(window, '_force_exit', False)):
            return
        if ok:
            QMessageBox.information(self, 'PawnIO 操作完成', message)
        else:
            QMessageBox.warning(self, 'PawnIO 操作未完成', message)

    def _dbg_send(self):
        result = self.ctx['worker'].debug_send(self.edit_dbg.text().strip())
        self.lbl_dbg.setText(result)

    def _conn_changed(self, idx):
        self.ctx['cfg'].conn_type = 'ble' if idx == 1 else 'usb'
        self.ctx['cfg'].save()
        self.ctx['worker'].request_reconnect(self.ctx['cfg'].conn_type)

    def _curve_toggled(self, on):
        if on:
            self.ctx['main'].set_exclusive_mode('curve')   # 互斥: 自动关掉按键控制/档位自动
        else:
            self.ctx['cfg'].curve_enabled = False
            self.ctx['cfg'].save()
            self.ctx['main'].sync_mode_exclusivity()
        self.ctx['main'].sync_curve_toggle(on)
        self._sync_setting_deps()

    def _smooth_changed(self, idx):
        self.ctx['cfg'].temp_smoothing = [1, 2, 3, 5, 10][idx]
        self.ctx['cfg'].save()

    def _spike_changed(self, on):
        self.ctx['cfg'].spike_filter = on
        self.ctx['cfg'].save()

    def _dev_smart_toggled(self, on):
        self.ctx['cfg'].device_smart_startstop = bool(on)
        self.ctx['cfg'].save()
        self._push_device_switches_safe()

    def _dev_power_toggled(self, on):
        self.ctx['cfg'].device_power_on = bool(on)
        self.ctx['cfg'].save()
        self._push_device_switches_safe()

    def _push_device_switches_safe(self):
        try:
            self.ctx['worker'].set_device_switches(
                self.ctx['cfg'].device_smart_startstop,
                self.ctx['cfg'].device_power_on)
        except Exception:
            pass

    def _on_device_switches(self, res: dict):
        """连接后回读确认 → 同步开关显示 (设备真实状态优先于本地缓存)。"""
        try:
            for tg, key in ((self.tgl_dev_smart, 'smart_startstop'),
                            (self.tgl_dev_power, 'power_on')):
                tg.blockSignals(True)
                tg.setChecked(bool(res.get(key)))
                tg.blockSignals(False)
            # 固件版本查询必须走后台线程: 在 GUI 主线程直接调 get_firmware_version()
            # 会争夺 device._lock 并阻塞事件循环 ~0.5-1.3s
            import threading
            def _fetch_fw():
                try:
                    fw = self.ctx['worker'].device.get_firmware_version()
                    if fw and fw != '?':
                        self._fwFetched.emit(str(fw))
                except Exception:
                    pass
            threading.Thread(target=_fetch_fw, daemon=True).start()
        except Exception:
            pass

    def sync_scene_curve_choices(self):
        cfg = self.ctx['cfg']
        for profile, controls in zip(cfg.scene_profiles, self.scene_edits):
            combo = controls[3]
            blocked = combo.blockSignals(True)
            combo.clear()
            combo.addItem('(方案不变)', '')
            for name in cfg.curve_profiles:
                combo.addItem(name, name)
            combo.setCurrentIndex(max(0, combo.findData(profile.get('scheme', ''))))
            combo.blockSignals(blocked)

    def _scene_toggled(self, on):
        self.ctx['cfg'].scene_enabled = bool(on)
        self.ctx['cfg'].save()

    def _scene_prof_changed(self, i: int, field: str, val):
        cfg = self.ctx['cfg']
        try:
            profs = cfg.scene_profiles
            if 0 <= i < len(profs) and isinstance(profs[i], dict):
                profs[i][field] = val
                cfg.save()
                if field == 'enabled':
                    LOGBUF.write(f'[情景] 配置{chr(65 + i)} 已{"启用" if val else "停用"}')
        except Exception as e:
            LOGBUF.write(f'[情景] 配置保存失败: {e!r}')



    def _wall_toggled(self, on):
        self.ctx['cfg'].temp_wall_enabled = bool(on)
        self.ctx['cfg'].save()

    def _wall_temp_changed(self, v):
        self.ctx['cfg'].temp_wall_temp = float(v)
        self.ctx['cfg'].save()

    def _gearlight_changed(self, on):
        self.ctx['cfg'].gear_light = on
        self.ctx['cfg'].save()
        if on:
            self.ctx['worker'].set_rgb(True)   # 先把灯打开, 联动才可见

    def _quick_color(self, value):
        color = QColor(value)
        self._exact_rgb = color.getRgb()[:3]
        with QSignalBlocker(self.sld_hue), QSignalBlocker(self.cmb_light_cm):
            self.cmb_light_cm.setCurrentIndex(0)
            self.sld_hue.setValue(color.hue())
        self._light_apply()

    def _light_switch_changed(self, on):
        self._light_preview()
        if not self._sync_light_controls():
            return
        self._light_ui_gen += 1
        self.ctx['worker'].set_rgb(on)

    # ---- 灯效面板 ----
    def _light_ui_values(self, *, preview=False):
        mode = self._light_modes[max(0, self.cmb_light_mode.currentIndex())][1]
        spec = strip_spec(mode)
        color_mode = (protocol.RGB_COLOR_SINGLE if (spec['force_single_color'] or self.cmb_light_cm.currentIndex() == 0)
                      else protocol.RGB_COLOR_MULTI)

        def slider_value(slider):
            return slider.sliderPosition() if preview else slider.value()

        hue = slider_value(self.sld_hue)
        rgb = tuple(int(value * 255) for value in colorsys.hsv_to_rgb(hue / 360.0, 1, 1))
        if self._exact_rgb is not None and hue == max(0, QColor(*self._exact_rgb).hue()):
            rgb = self._exact_rgb
        speed = slider_to_period(slider_value(self.sld_spd), spec['period_range'], default=3000)
        palette = self.cmb_color_opt.currentData() if mode == protocol.RGB_MODE_FLOW else None
        return mode, speed, slider_value(self.sld_bri), color_mode, rgb, palette

    def _light_preview(self, *_):
        values = self._light_ui_values(preview=True)
        self.light_preview.set_effect(*values, self.tgl_light_on.isChecked(), self.cmb_audio_sens.currentIndex())
        _, speed, brightness, _, (red, green, blue), _ = values
        self.lbl_swatch.setStyleSheet(f'background: rgb({red},{green},{blue}); border-radius: 4px;')
        self.lbl_bri.setText(str(brightness))
        self.lbl_spd.setText(f'{speed / 1000:.1f}s')

    def _sync_light_controls(self):
        connected = getattr(self.ctx.get('main'), 'is_connected', False)
        worker = self.ctx.get('worker')
        awaiting_initial = (
            not getattr(self, '_light_synced', False)
            and bool(getattr(self, '_light_refresh_pending', False) or getattr(self, '_light_refreshing', False))
        )
        ready = bool(
            connected
            and worker is not None
            and model_info(worker.device)['model'] == 'BRB02'
            and not awaiting_initial
        )
        mode = self._light_modes[max(0, self.cmb_light_mode.currentIndex())][1]
        spec = strip_spec(mode)
        editable = ready or not connected
        self.btn_light_apply.setEnabled(ready)
        for control in (self.tgl_light_on, self.cmb_light_mode, self.sld_bri):
            control.setEnabled(editable)
        self.cmb_light_cm.setEnabled(editable and spec['supports_color_mode'])
        self.sld_spd.setEnabled(editable and spec['period_range'] is not None)
        self.cmb_color_opt.setEnabled(editable and mode == protocol.RGB_MODE_FLOW)
        self.sld_hue.setEnabled(
            editable and spec['supports_rgb'] and (spec['force_single_color'] or self.cmb_light_cm.currentIndex() == 0)
        )
        self.light_colors_row.setVisible(spec['supports_rgb'])
        self.light_colors_row.setEnabled(editable)
        self.cmb_audio_sens.setEnabled(editable and mode == protocol.RGB_MODE_AUDIO)
        if hasattr(self, 'light_color_opt_row'):
            self.light_color_opt_row.setVisible(mode == protocol.RGB_MODE_FLOW)
        if hasattr(self, 'light_audio_sens_row'):
            self.light_audio_sens_row.setVisible(mode == protocol.RGB_MODE_AUDIO)
        if hasattr(self, 'light_cm_row'):
            self.light_cm_row.setVisible(spec['supports_color_mode'])
        if hasattr(self, 'light_hue_row'):
            self.light_hue_row.setVisible(spec['supports_rgb'])
        if hasattr(self, 'light_speed_row'):
            self.light_speed_row.setVisible(spec['period_range'] is not None)
        self.lbl_light_connection.setVisible(not ready)
        return ready

    def request_pro_light_refresh(self):
        """页面级重读 (2026-10-21): 官方 29 个 mission 没有任何串联, 靠"页面打开时再查" ——
        我们照此实现, 不做连接后的全量重放。节流 5s, 避免频繁切页把设备问爆。"""
        worker = self.ctx.get('worker')
        if worker is None or getattr(getattr(worker, 'device', None), 'model_id', '') == 'BRB03':
            return
        now = time.time()
        if now - getattr(self, '_last_show_refresh', 0.0) < 5.0:
            return
        if getattr(self.ctx.get('main'), 'is_connected', False):
            self._last_show_refresh = now
            self._light_refresh_pending = True
            self._sync_light_controls()
            QTimer.singleShot(200, self._light_refresh_safe)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.request_pro_light_refresh()

    def _trim_mode_changed(self, idx: int):
        """转速校准模式切换: 落配置 + 清补偿量并触发重发。"""
        name = ('off', 'fixed', 'loop')[max(0, min(2, int(idx)))]
        cfg = self.ctx.get('cfg')
        if cfg is not None:
            cfg.rpm_trim_mode = name
            cfg.save()
        w = self.ctx.get('worker')
        if w is not None:
            w._rpm_trim = 0
            w._last_sent_rpm = None      # 让引擎按新模式立刻重发一次

    def _audio_sens_changed(self, idx: int):
        """音频灵敏度切换 (2026-10-21): 落配置 + 运行中的 0x15 推送器立即生效。"""
        self._light_preview()
        name = ('high', 'medium', 'low')[max(0, min(2, int(idx)))]
        w = self.ctx.get('worker')
        try:
            if w is not None:
                w.set_audio_sensitivity(name)
            else:
                cfg = self.ctx.get('cfg')
                if cfg is not None:
                    cfg.audio_sens = name
                    cfg.save()
        except Exception:
            pass

    def _light_apply(self, *_):
        self._light_preview()
        if not self._sync_light_controls():
            return
        self._light_ui_gen += 1
        self.ctx['worker'].set_lighting(*self._light_ui_values())

    def _apply_light_ui(self, sw, eff):
        """在 GUI 主线程将后台读取的灯效状态回填到控件。"""
        self._light_ui_gen += 1
        if sw is not None:
            with QSignalBlocker(self.tgl_light_on):
                self.tgl_light_on.setChecked(bool(sw))
        if not eff:
            self._light_preview()
            self._sync_light_controls()
            return
        ctrls = [self.cmb_light_mode, self.cmb_light_cm, self.cmb_color_opt,
                 self.sld_hue, self.sld_bri, self.sld_spd]
        blocked = [c.blockSignals(True) for c in ctrls]
        try:
            mode_raw = eff['mode']
            # 回读按**槽位** (低 nibble) 匹配: 设备回读的是当前槽位 byte0 =
            # (颜色选项<<4)|槽位(1..8), 高 nibble 是配色选项, 不参与模式判定。
            known = {(mode & 0x0F): i for i, (_, mode) in enumerate(self._light_modes)}
            idx = known.get(mode_raw & 0x0F, 2)
            self.cmb_light_mode.setCurrentIndex(idx)
            if getattr(self, 'cmb_color_opt', None) is not None:
                co = self.cmb_color_opt.findData((mode_raw >> 4) & 0x0F)
                if co >= 0:
                    self.cmb_color_opt.setCurrentIndex(co)   # 回读带出当前配色
            self.cmb_light_cm.setCurrentIndex(0 if eff['color_mode'] == protocol.RGB_COLOR_SINGLE else 1)
            r, g, b = eff['rgb']
            self._exact_rgb = (r, g, b)
            hue = QColor(r, g, b).hue()
            self.sld_hue.setValue(max(0, min(359, hue)))
            self.sld_bri.setValue(max(0, min(100, eff['brightness'])))
            self.sld_spd.setValue(period_to_slider(eff['speed'], strip_spec(mode_raw)['period_range']))
        finally:
            for c, was_blocked in zip(ctrls, blocked):
                c.blockSignals(was_blocked)
        self._last_synced_lighting = dict(eff)
        self._light_synced = True
        self._light_preview()
        self._sync_light_controls()

    def _light_refresh(self):
        sw = self.ctx['worker'].get_rgb_switch()
        eff = self.ctx['worker'].get_lighting()
        self._apply_light_ui(sw, eff)

    def _on_light_fetched(self, generation, sw, eff):
        self._light_refresh_pending = False
        self._light_refreshing = False
        dev = self.ctx['worker'].device
        if (generation != self._light_ui_gen or not self.ctx['main'].is_connected
                or getattr(dev, 'model_id', '') == 'BRB03'):
            self._sync_light_controls()
            return
        # 回填事件排队期间可能已经收到更新的引擎快照。
        self._apply_light_ui(getattr(dev, 'rgb_on', sw), getattr(dev, 'lighting', eff))

    def _light_refresh_safe(self, *_):
        """异步刷新灯效状态: USB 查询在后台线程执行 (get_rgb_switch + get_lighting 各需 ~0.45s
        且需等 device._lock —— 旧版在 GUI 主线程同步调用导致切入设置页 200ms 时整窗冻结 ~2.0s)。"""
        worker = self.ctx.get('worker')
        if worker is None or getattr(getattr(worker, 'device', None), 'model_id', '') == 'BRB03':
            self._light_refresh_pending = False
            self._sync_light_controls()
            return
        if getattr(self, '_light_refreshing', False):
            return
        if not getattr(self.ctx.get('main'), 'is_connected', False):
            self._light_refresh_pending = False
            self._sync_light_controls()
            return
        self._light_refreshing = True
        self._light_refresh_pending = True
        self._sync_light_controls()
        generation = self._light_ui_gen
        import threading

        def _bg():
            sw = None
            eff = None
            try:
                sw = self.ctx['worker'].get_rgb_switch()
                eff = self.ctx['worker'].get_lighting()
            except Exception as e:
                LOGBUF.write(f'[灯效] 状态刷新失败: {e!r}')
            finally:
                self._lightFetched.emit(generation, sw, eff)

        threading.Thread(target=_bg, daemon=True).start()

    def _autoswitch_changed(self, on):
        self.ctx['cfg'].auto_switch = on
        self.ctx['cfg'].save()

    def sync_motion_preferences(self):
        """Toggle.setChecked only fills UI; it does not call its toggled callback."""
        cfg = self.ctx['cfg']
        self.tgl_fast_motion.setChecked(cfg.motion_fast_mode)
        self.tgl_page_motion.setChecked(cfg.page_motion_preview)
        if cfg.motion_fast_mode:
            text = '当前：流畅优先，切页与装饰动效已暂停。'
        elif motion.reduced_motion():
            text = '当前：已遵循系统或启动时的减少动态效果设置。'
        elif cfg.page_motion_preview:
            shell = getattr(self.ctx.get('main'), 'centralWidget', lambda: None)()
            text = ('当前：原版 Lens 使用即时切页，保留实时折射。'
                    if getattr(shell, 'lens_active', False)
                    else '当前：新页面立即显示，并带有短暂淡入。')
        else:
            text = '当前：使用轻量切页。'
        self.lbl_motion_state.setText(text)

    def _save_display_option(self, name, enabled):
        cfg = self.ctx['cfg']
        setattr(cfg, name, bool(enabled))
        cfg.save()

    def _theme_changed(self, idx):
        cfg = self.ctx['cfg']
        cfg.appearance_theme_id = ''
        cfg.dark = (idx == 1)
        cfg.save()
        self.ctx['main'].apply_theme(cfg.dark)

    def _btn_style_changed(self, idx):
        cfg = self.ctx['cfg']
        cfg.titlebar_btn = 'normal' if idx == 1 else 'thin'
        cfg.save()
        self.ctx['main'].titlebar.set_btn_style(cfg.titlebar_btn)

    def _hotkey_toggled(self, on):
        self.ctx['cfg'].hotkeys_enabled = on
        self.ctx['cfg'].save()
        self.ctx['main'].apply_hotkey_setting(on)

    def _sleep_quiet_toggled(self, on):
        cfg = self.ctx['cfg']
        cfg.sleep_quiet_enabled = bool(on)
        cfg.save()
        self.tgl_sleep_rgb_off.setEnabled(bool(on))

    def _sleep_rgb_toggled(self, on):
        cfg = self.ctx['cfg']
        cfg.sleep_rgb_off = bool(on)
        cfg.save()

    def _github_mirror_changed(self):
        cfg = self.ctx['cfg']
        mode = str(self.cmb_github_mirror.currentData() or 'direct')
        cfg.github_mirror = mode
        if hasattr(cfg, '_normalize'):
            cfg._normalize()
        cfg.save()
        self.row_github_mirror_custom.setVisible(cfg.github_mirror == 'custom')

    def _github_mirror_custom_committed(self):
        cfg = self.ctx['cfg']
        raw = self.ed_github_mirror_custom.text().strip()
        if not raw:
            cfg.github_mirror_custom = ''
            cfg.save()
            self.lbl_github_mirror_hint.setText('已清空自定义前缀，将暂不重写域名。')
            return
        cleaned = validate_mirror_prefix(raw)
        if not cleaned:
            self.ed_github_mirror_custom.setText(str(getattr(cfg, 'github_mirror_custom', '') or ''))
            self.lbl_github_mirror_hint.setText('前缀无效：须以 https:// 开头且不能含空格、@ 或 ?/#，已保留上次有效值。')
            return
        cfg.github_mirror_custom = cleaned
        cfg.save()
        self.ed_github_mirror_custom.setText(cleaned)
        self.lbl_github_mirror_hint.setText(f'已保存自定义镜像前缀：{cleaned}')

    _AUTOSTART_TASK = 'AlpToolbox'   # 任务计划名 (ASCII, 规避 schtasks/控制台编码坑)

    def _autostart_exe(self) -> str:
        """要注册的自启动目标: 冻结 exe 直启; 源码模式 = python + main.py。"""
        if getattr(sys, 'frozen', False):
            from brb02.runtime import main_executable
            return subprocess.list2cmdline([main_executable()])
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return subprocess.list2cmdline([sys.executable, os.path.join(root, 'main.py')])

    def _get_autostart(self, force: bool = False) -> bool | None:
        """Read effective startup state. None means the OS state could not be read."""
        if self.ctx.get('simulated'):
            return False
        if not force and hasattr(self, '_autostart_cache'):
            return self._autostart_cache
        legacy = False
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
                command, _kind = winreg.QueryValueEx(key, 'Brb02Toolbox')
            legacy = isinstance(command, str) and bool(command.strip())
        except FileNotFoundError:
            pass
        except OSError as error:
            legacy = None
            LOGBUF.write(f'[自启动] 旧启动项查询失败: {error!r}')

        if legacy is True:
            self._autostart_cache = True
            return True

        from brb02.autostart import decode_task_output, logon_task_enabled, task_missing
        try:
            result = subprocess.run(['schtasks', '/Query', '/TN', self._AUTOSTART_TASK, '/XML', '/HRESULT'],
                                    capture_output=True, creationflags=0x08000000, timeout=8)
            if result.returncode == 0:
                enabled = logon_task_enabled(result.stdout)
            elif task_missing(result.returncode):
                enabled = False
            else:
                detail = decode_task_output(result.stderr or result.stdout).strip()
                raise RuntimeError(f'HRESULT=0x{result.returncode & 0xffffffff:08X} {detail}')
            self._autostart_cache = True if enabled else legacy
        except Exception as error:
            self._autostart_cache = None
            LOGBUF.write(f'[自启动] 查询失败: {error!r}')
        return self._autostart_cache

    def _autostart_legacy_run_clear(self):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'Software\Microsoft\Windows\CurrentVersion\Run',
                                0, winreg.KEY_SET_VALUE) as key:
                try:
                    winreg.DeleteValue(key, 'Brb02Toolbox')
                except FileNotFoundError:
                    pass
            return True
        except FileNotFoundError:
            return True
        except Exception as e:
            LOGBUF.write(f'[自启动] 清理旧 Run 键失败: {e!r}')
            return False

    def _autostart_toggled(self, on, *, minimized: bool | None = None) -> bool:
        if self.ctx.get('simulated'):
            self._sync_autostart_min_dim()
            return False
        from brb02.autostart import decode_task_output, task_missing

        self._autostart_message = ''
        try:
            if on:
                if minimized is None:
                    minimized = self.ctx['cfg'].autostart_minimized
                target = self._autostart_exe() + (' --tray' if minimized else '')
                # /TR contains a quoted command line as one subprocess argument.
                cmd = ['schtasks', '/Create', '/F', '/TN', self._AUTOSTART_TASK,
                       '/SC', 'ONLOGON', '/RL', 'HIGHEST', '/TR', target]
            else:
                legacy_cleared = self._autostart_legacy_run_clear()
                cmd = ['schtasks', '/Delete', '/F', '/TN', self._AUTOSTART_TASK, '/HRESULT']

            result = subprocess.run(cmd, capture_output=True, creationflags=0x08000000, timeout=10)
            if on and result.returncode == 0:
                self._autostart_cache = True
                self._autostart_legacy_run_clear()
                LOGBUF.write('[自启动] 已开启 (任务计划: 登录时管理员身份静默运行)')
                self._sync_autostart_min_dim()
                return True
            if not on and legacy_cleared and (result.returncode == 0 or task_missing(result.returncode)):
                self._autostart_cache = False
                LOGBUF.write('[自启动] 已关闭（任务计划及旧启动入口均未启用）')
                self._sync_autostart_min_dim()
                return True

            detail = decode_task_output(result.stderr or result.stdout).strip()
            LOGBUF.write(f'[自启动] 更新失败: {detail or f"exit={result.returncode}"}')
        except Exception as error:
            LOGBUF.write(f'[自启动] 操作异常: {error!r}')

        self._get_autostart(force=True)
        self._autostart_message = '自启动设置更新失败，详情见运行日志。'
        self._sync_autostart_min_dim()
        return False

    def _autostart_min_toggled(self, on):
        cfg = self.ctx['cfg']
        if self._get_autostart() is True and self._autostart_toggled(True, minimized=on):
            cfg.autostart_minimized = bool(on)
            cfg.save()
        else:
            self.tgl_autostart_min.setChecked(cfg.autostart_minimized)

    def _refresh_autostart(self):
        self._autostart_message = ''
        self._get_autostart(force=True)
        self._sync_autostart_min_dim()

    def _sync_autostart_min_dim(self):
        state = self._get_autostart()
        if state is not None:
            self.tgl_autostart.setChecked(state)
        simulated = self.ctx.get('simulated', False)
        self.tgl_autostart.setEnabled(state is not None and not simulated)
        message = '开发者模式不操作系统启动项。' if simulated else getattr(self, '_autostart_message', '')
        if state is None:
            message = '暂时无法读取开机自启动状态，请重新读取。'
        self.lbl_autostart_status.setText(message)
        self.btn_autostart_refresh.setVisible(state is None)
        self.row_autostart_status.setVisible(bool(message))
        tip = '先读取自启动状态' if state is None else '先开启「开机自启动」'
        _dim_widget(self.row_autostart_min, state is not True, tip)

    def _init_extension_services(self, cfg):
        from brb02.gui.extension_installer import PluginCatalogFetcher
        from brb02.update_check import AssetDownloader
        from .theme_dialog import ThemeLibrary
        from .theme_store import ThemeStore

        self._ext_remote_meta = None
        self._ext_active_download_meta = None
        self._ext_update_available = False
        self._ext_restart_pending = False
        self._ext_busy = False
        self._ext_install_proc = None
        self._ext_install_started_at = 0.0
        self._ext_install_timer = QTimer(self)
        self._ext_install_timer.setInterval(400)
        self._ext_install_timer.timeout.connect(self._ext_poll_installer)
        self._ext_uninstall_proc = None
        self._ext_uninstall_started_at = 0.0
        self._ext_uninstall_timer = QTimer(self)
        self._ext_uninstall_timer.setInterval(400)
        self._ext_uninstall_timer.timeout.connect(self._ext_poll_uninstaller)
        self._ext_catalog_fetcher = PluginCatalogFetcher(self)
        self._ext_catalog_for_plugins = False
        self._ext_catalog_fetcher.done.connect(self._deliver_plugin_catalog)
        self._ext_catalog_fetcher.fail.connect(self._deliver_plugin_catalog_failure)
        main = self.ctx['main']
        self.theme_library = ThemeLibrary(cfg, getattr(main, 'theme_store', None) or ThemeStore(),
                                          self._ext_catalog_fetcher, lambda: main.apply_theme(cfg.dark),
                                          simulated=bool(self.ctx.get('simulated')), parent=self)
        self._ext_downloader = AssetDownloader(self)
        self._ext_downloader.progress.connect(self._on_ext_dl_progress)
        self._ext_downloader.done.connect(self._on_ext_dl_done)
        self._ext_downloader.fail.connect(self._on_ext_dl_fail)
        self.destroyed.connect(lambda: self._ext_cleanup())

    def _build_theme_tab(self, cfg):
        from .theme_dialog import ThemeManagerPanel

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        card, _, appearance = _card('外观设置')
        self.cmb_theme = QComboBox()
        self.cmb_theme.addItems(['浅色', '深色'])
        self.cmb_theme.setCurrentIndex(int(cfg.dark))
        self.cmb_theme.currentIndexChanged.connect(self._theme_changed)
        self.cmb_theme.activated.connect(lambda idx: self._theme_changed(idx) if cfg.appearance_theme_id else None)
        appearance.addWidget(_setting_row('界面主题', '默认浅色, 可切换深色', '🌓', self.cmb_theme))
        main = self.ctx['main']
        self.appearance_settings = AppearanceSettings(
            cfg, lambda: main.apply_theme(cfg.dark),
            lambda **kwargs: main.apply_wallpaper(**kwargs), lambda: main.apply_surface_opacity())
        self.appearance_settings.manage_requested.connect(self._open_theme_manager)
        appearance.addWidget(self.appearance_settings)
        layout.addWidget(card)

        manager_card, _, manager_layout = _card()
        self.theme_manager = ThemeManagerPanel(self.theme_library)
        self.theme_online = self.theme_manager.online
        manager_layout.addWidget(self.theme_manager)
        layout.addWidget(manager_card)
        layout.addStretch()
        return page

    def _build_extensions_tab(self, cfg):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        self.extensions_panel = ExtensionsPanel()
        simulated = bool(self.ctx.get('simulated'))
        self.extensions_panel.btn_refresh.setEnabled(not simulated)
        self.extensions_panel.btn_refresh.clicked.connect(self._ext_refresh_extensions)
        self.extensions_panel.btn_check_updates.setEnabled(not simulated)
        self.extensions_panel.btn_check_updates.clicked.connect(self._ext_check_updates)

        self._populate_extensions_cards()
        layout.addWidget(self.extensions_panel, 1)
        return page

    def _open_theme_manager(self):
        from .theme_dialog import ThemeManagerDialog

        dialog = getattr(self, '_theme_dialog', None)
        if dialog is not None:
            dialog.raise_()
            return
        self.theme_library.apply()
        self._theme_dialog = ThemeManagerDialog(self.theme_library, self.appearance_settings._reset, self.window())
        self._theme_dialog.finished.connect(self._theme_manager_closed)
        self._theme_dialog.open()

    def _theme_manager_closed(self, _result):
        self._theme_dialog = None

    def _populate_extensions_cards(self, status_msg: str = '') -> None:
        cfg = self.ctx['cfg']
        self.extensions_panel.clear_cards()
        for stale_attr in ('tgl_overlay', 'tgl_ov_drag', 'btn_fps_selftest'):
            if hasattr(self, stale_attr):
                delattr(self, stale_attr)
        ov_obj = self._overlay_obj()
        installed = ov_obj is not None
        binary_path = getattr(getattr(ov_obj, 'fps_monitor', None), 'binary_path', None) if installed else None
        info = overlay_extension_info(binary=binary_path, installed=installed)
        theme_tokens = self.ctx.get('theme')
        dark = self.ctx.get('dark', cfg.dark)
        accent = getattr(theme_tokens, 'primary', '#ff4b26' if dark else '#2f6df6')
        simulated = bool(self.ctx.get('simulated'))
        if installed:
            self.tgl_overlay = Toggle(bool(getattr(cfg, 'overlay_enabled', False)))
            self.tgl_overlay.toggled = self._ov_enabled_toggled
            toggle_widget = self.tgl_overlay
            status = 'running' if (not simulated and bool(getattr(cfg, 'overlay_enabled', False))) else 'ready'
            card = ExtensionCard(
                ext_id=info['id'],
                name=info['name'],
                version=info.get('installed_version') or info['version'],
                mode_label=info['mode_label'],
                description=info['description'],
                status=status,
                toggle_widget=toggle_widget,
                installed=True,
                icon_kind='overlay',
                accent_color=accent,
                primary_label='检查更新',
                on_primary=self._ext_primary_installed_clicked,
                primary_enabled=not simulated,
                secondary_label='卸载',
                on_secondary=lambda _=False, meta=info: self._ext_uninstall_overlay(meta),
                secondary_enabled=not simulated,
                expanded=True,
                keywords=info['keywords'],
            )
            self._build_overlay_settings(cfg, card.drawer_layout, include_enable_toggle=False, as_subcards=True)
        else:
            inert_toggle = Toggle(False)
            inert_toggle.setEnabled(False)
            inert_toggle.setToolTip(f'请先安装 {INSTALLER_NAME}')
            card = ExtensionCard(
                ext_id=info['id'],
                name=info['name'],
                version=info['version'],
                mode_label=info['mode_label'],
                description=info['description'],
                status='absent',
                toggle_widget=inert_toggle,
                installed=False,
                icon_kind='overlay',
                accent_color=accent,
                primary_label='一键安装',
                on_primary=self._ext_start_install_overlay,
                primary_enabled=not simulated,
                secondary_label='获取扩展',
                on_secondary=lambda _=False, url=info['plugins_url']: self._ext_open_url(url),
                secondary_enabled=not simulated,
                expanded=True,
                keywords=info['keywords'],
            )
            if card.btn_primary is not None:
                card.btn_primary.setToolTip('自动下载官方安装器、校验 SHA-256 并运行安装（安装后立即热加载）')
            if card.btn_secondary is not None:
                card.btn_secondary.setToolTip('打开官方插件仓库（starsinking07/alp-toolbox-plugins）')
            notice = QFrame()
            notice.setObjectName('ExtNoticeBox')
            nh = QHBoxLayout(notice)
            nh.setContentsMargins(14, 12, 14, 12)
            nh.setSpacing(12)
            nc = QVBoxLayout()
            nc.setSpacing(3)
            self.lbl_ext_notice_title = QLabel('未检测到官方性能浮窗扩展')
            self.lbl_ext_notice_title.setObjectName('RowTitle')
            self.lbl_ext_notice_desc = QLabel(
                f'点击右上角「一键安装」自动下载并校验安装 {INSTALLER_NAME}，'
                f'安装或手动安装后点击「⟳ 刷新扩展」即可直接热加载，无需重启工具箱。\n'
                f'校验目录：{info["install_dir_hint"]}'
            )
            self.lbl_ext_notice_desc.setObjectName('RowDesc')
            self.lbl_ext_notice_desc.setWordWrap(True)
            nc.addWidget(self.lbl_ext_notice_title)
            nc.addWidget(self.lbl_ext_notice_desc)
            nh.addLayout(nc, 1)
            self.btn_ext_rescan = QPushButton('⟳ 刷新扩展')
            self.btn_ext_rescan.setObjectName('ExtActionBtn')
            self.btn_ext_rescan.setMinimumHeight(32)
            self.btn_ext_rescan.setCursor(Qt.PointingHandCursor)
            self.btn_ext_rescan.setEnabled(not simulated)
            self.btn_ext_rescan.clicked.connect(self._ext_rescan_overlay)
            nh.addWidget(self.btn_ext_rescan, 0, Qt.AlignVCenter)
            card.drawer_layout.addWidget(notice)

        self.overlay_ext_card = card
        self.extensions_panel.add_card(card)
        for toggle in card.findChildren(Toggle):
            try:
                toggle.set_dark(dark, accent)
            except Exception:
                pass
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'appearance_accent'):
            colors = appearance_colors(dark, main.appearance_accent(),
                                       liquid=getattr(cfg, 'appearance_card_style', 'solid') == 'liquid')
            for combo in card.findChildren(QComboBox):
                style_combo_popup(combo, colors)
        if status_msg:
            card.set_progress(status_msg, None)
        from brb02.ai_assistant.host import mount_ai_extension_card
        mount_ai_extension_card(self, accent, dark)

    def rebuild_extensions_tab(self, status_msg: str = '') -> None:
        if not hasattr(self, 'extensions_panel'):
            return
        self._ext_restart_pending = False
        if not getattr(self, '_ext_busy', False):
            self._ext_set_busy(False)
        self._populate_extensions_cards(status_msg=status_msg)

    def _ext_cleanup(self) -> None:
        for timer_name in ('_ext_install_timer', '_ext_uninstall_timer'):
            try:
                getattr(self, timer_name).stop()
            except Exception:
                pass
        for proc_name in ('_ext_install_proc', '_ext_uninstall_proc'):
            proc = getattr(self, proc_name, None)
            setattr(self, proc_name, None)
            if proc is not None and hasattr(proc, 'close'):
                try:
                    proc.close()
                except Exception:
                    pass
        try:
            self.theme_library.abort()
        except Exception:
            pass
        try:
            self._ext_downloader.abort()
        except Exception:
            pass
        self._ext_active_download_meta = None

    def _ext_primary_label(self, card) -> str:
        if card.installed:
            if getattr(self, '_ext_update_available', False):
                ver = str((self._ext_remote_meta or {}).get('version') or '').strip()
                return f'一键更新 v{ver}' if ver else '一键更新'
            return '检查更新'
        return '一键安装'

    def _ext_mirror_settings(self) -> tuple[str, str]:
        cfg = self.ctx.get('cfg')
        mirror = str(getattr(cfg, 'github_mirror', 'direct') or 'direct')
        custom = str(getattr(cfg, 'github_mirror_custom', '') or '')
        return mirror, custom

    def _ext_set_busy(self, busy: bool) -> None:
        self._ext_busy = bool(busy)
        simulated = bool(self.ctx.get('simulated'))
        card = getattr(self, 'overlay_ext_card', None)
        if hasattr(self, 'extensions_panel'):
            self.extensions_panel.btn_refresh.setEnabled(not busy and not simulated)
            self.extensions_panel.btn_check_updates.setEnabled(not busy and not simulated)
        if card is not None and card.btn_primary is not None:
            card.btn_primary.setEnabled(not busy and not simulated)

    def _ext_check_updates(self) -> None:
        if self.ctx.get('simulated') or self._ext_busy or getattr(self, '_ext_restart_pending', False):
            return
        card = self.overlay_ext_card
        self._ext_set_busy(True)
        card.set_progress('正在获取官方扩展目录…', -1)
        self._ext_catalog_for_plugins = True
        self.theme_library.refresh_catalog()

    def _deliver_plugin_catalog(self, plugins):
        if self._ext_catalog_for_plugins:
            self._ext_catalog_for_plugins = False
            self._on_ext_catalog_done(plugins)

    def _deliver_plugin_catalog_failure(self, reason):
        if self._ext_catalog_for_plugins:
            self._ext_catalog_for_plugins = False
            self._on_ext_catalog_fail(reason)

    def _on_ext_catalog_done(self, plugins: list) -> None:
        from brb02.update_check import is_newer
        self._ext_set_busy(False)
        if getattr(self, '_ext_restart_pending', False):
            return
        card = self.overlay_ext_card
        entry = overlay_extension.select_catalog_plugin(plugins, overlay_extension.EXTENSION_ID)
        if not entry:
            card.set_progress('目录中未找到性能浮窗扩展条目，可点击「获取扩展」前往仓库查看', None)
            return
        entry = dict(entry)
        entry['_official_direct'] = bool(
            getattr(self._ext_catalog_fetcher, 'last_source_is_official_direct', False)
        )
        self._ext_remote_meta = entry
        remote_ver = str(entry.get('version') or overlay_extension.EXTENSION_VERSION)
        if card.installed:
            local_ver = (
                overlay_extension.installed_overlay_version()
                or overlay_extension.EXTENSION_VERSION
            )
            if is_newer(remote_ver, local_ver):
                self._ext_update_available = True
                if card.btn_primary is not None:
                    card.btn_primary.setText(f'一键更新 v{remote_ver}')
                card.set_progress(
                    f'发现新版官方性能浮窗扩展 v{remote_ver}（当前 v{local_ver}），点击「一键更新 v{remote_ver}」即可下载安装',
                    None,
                )
            else:
                self._ext_update_available = False
                if card.btn_primary is not None:
                    card.btn_primary.setText('检查更新')
                card.set_progress(f'当前性能浮窗扩展已是最新版本（v{local_ver}）', None)
        else:
            if card.btn_primary is not None:
                card.btn_primary.setText('一键安装')
            card.set_progress(f'检测到可安装的官方性能浮窗 v{remote_ver}（附 SHA-256 校验），点击「一键安装」开始', None)

    def _on_ext_catalog_fail(self, reason: str) -> None:
        self._ext_set_busy(False)
        self.overlay_ext_card.set_progress(f'检查扩展目录失败：{reason}（可直接点击「一键安装」使用内置直链，或「获取扩展」手动下载）', None)

    def _ext_primary_installed_clicked(self) -> None:
        if getattr(self, '_ext_update_available', False):
            self._ext_start_install_overlay()
        else:
            self._ext_check_updates()

    def _ext_effective_meta(self) -> dict:
        fallback = overlay_extension.overlay_extension_info()
        meta = dict(self._ext_remote_meta or {})
        raw_size = meta.get('size')
        valid_size = type(raw_size) is int and raw_size > 0
        raw_sha = str(meta.get('sha256') or '').strip().lower()
        raw_url = str(meta.get('downloadUrl') or '').strip()
        official_direct = meta.get('_official_direct') is True
        # Executable extension metadata from a third-party mirror/CDN must never replace the
        # client's built-in official SHA-256/URL; only entries stamped official_direct at fetch
        # time (with strict positive size, 64-hex SHA-256 and official repo URL) may override them.
        if (official_direct and valid_size and overlay_extension.is_valid_sha256(raw_sha)
                and overlay_extension.is_trusted_plugin_download_url(raw_url)):
            return {
                'version': str(meta.get('version') or fallback['version']),
                'installerName': str(meta.get('installerName') or fallback['installer_name']),
                'downloadUrl': raw_url,
                'sha256': raw_sha,
                'size': raw_size,
            }
        return {
            'version': str(fallback['version']),
            'installerName': str(fallback['installer_name']),
            'downloadUrl': str(fallback['download_url']),
            'sha256': str(fallback['installer_sha256']),
            'size': int(fallback['installer_size'] or 0),
        }

    def _ext_start_install_overlay(self) -> None:
        if self.ctx.get('simulated') or self._ext_busy:
            return
        meta = dict(self._ext_effective_meta())
        self._ext_active_download_meta = meta
        name = Path(meta['installerName']).name or overlay_extension.INSTALLER_NAME
        dest = Path(tempfile.gettempdir()) / name
        self._ext_set_busy(True)
        card = self.overlay_ext_card
        if card.btn_primary is not None:
            card.btn_primary.setText('下载中…')
        card.set_progress(f'正在下载 {name} (0%)…', 0)
        mirror, custom = self._ext_mirror_settings()
        LOGBUF.write(f'[扩展] 开始下载性能浮窗扩展 v{meta["version"]}…')
        can_accelerate = (
            overlay_extension.is_valid_sha256(meta.get('sha256', ''))
            and type(meta.get('size')) is int
            and meta['size'] > 0
            and overlay_extension.is_trusted_plugin_download_url(meta.get('downloadUrl', ''))
        )
        self._ext_downloader.download(
            meta['downloadUrl'],
            str(dest),
            expect_size=meta['size'],
            mirror=mirror,
            mirror_custom=custom,
            allow_third_party_fallback=can_accelerate,
        )

    def _on_ext_dl_progress(self, received: int, total: int) -> None:
        if total > 0:
            pct = max(0, min(100, received * 100 // total))
            self.overlay_ext_card.set_progress(f'正在下载扩展安装包 ({pct}%)…', pct)
        else:
            self.overlay_ext_card.set_progress(f'正在下载扩展安装包 ({received // 1024} KB)…', -1)

    def _on_ext_dl_fail(self, reason: str) -> None:
        self._ext_active_download_meta = None
        self._ext_set_busy(False)
        card = self.overlay_ext_card
        if card.btn_primary is not None:
            card.btn_primary.setText(self._ext_primary_label(card))
        card.set_progress(f'下载扩展失败：{reason}，可重试或点击「获取扩展」手动下载', None)
        LOGBUF.write(f'[扩展] 下载失败: {reason}')

    def _on_ext_dl_done(self, path: str) -> None:
        pinned = getattr(self, '_ext_active_download_meta', None)
        self._ext_active_download_meta = None
        card = self.overlay_ext_card
        if not isinstance(pinned, dict):
            try:
                os.remove(path)
            except OSError:
                pass
            self._ext_set_busy(False)
            if card.btn_primary is not None:
                card.btn_primary.setText(self._ext_primary_label(card))
            card.set_progress('安装包校验失败：缺少下载启动时固定的校验信息，已删除并取消安装', None)
            LOGBUF.write('[扩展] 安装包校验失败: 缺少下载启动时固定的校验信息')
            return
        meta = pinned
        ok, info = overlay_extension.verify_installer_file(
            path,
            expected_sha256=meta['sha256'],
            expected_size=meta['size'],
        )
        if not ok:
            try:
                os.remove(path)
            except OSError:
                pass
            self._ext_set_busy(False)
            if card.btn_primary is not None:
                card.btn_primary.setText(self._ext_primary_label(card))
            card.set_progress(f'安装包校验失败：{info}，已删除并取消安装', None)
            LOGBUF.write(f'[扩展] 安装包校验失败: {info}')
            return

        from brb02.gui.extension_installer import launch_overlay_installer
        card.set_progress('SHA-256 校验通过，正在运行安装器…', -1)
        proc, err = launch_overlay_installer(path)
        if err or proc is None:
            self._ext_set_busy(False)
            if card.btn_primary is not None:
                card.btn_primary.setText(self._ext_primary_label(card))
            err_text = err or '未知错误'
            card.set_progress(f'启动安装器失败：{err_text}', None)
            LOGBUF.write(f'[扩展] 启动安装器失败: {err_text}')
            return
        self._ext_install_proc = proc
        self._ext_install_started_at = time.monotonic()
        self._ext_install_timer.start()

    def _ext_poll_installer(self) -> None:
        proc = self._ext_install_proc
        if proc is None:
            self._ext_install_timer.stop()
            return
        elapsed = time.monotonic() - self._ext_install_started_at
        rc = proc.poll()
        if rc is None:
            if elapsed > 90.0:
                self._ext_finish_install(False, '安装等待超时，请确认系统提示或点「⟳ 重新检测」')
            return
        self._ext_install_timer.stop()
        if rc != 0:
            self._ext_finish_install(False, f'安装器退出码异常 ({rc})，请确认已关闭占用程序后重试')
        else:
            self._ext_finish_install(True, '')

    def _ext_finish_install(self, completed: bool, custom_msg: str) -> None:
        self._ext_install_timer.stop()
        proc, self._ext_install_proc = self._ext_install_proc, None
        if proc is not None and hasattr(proc, 'close'):
            try:
                proc.close()
            except Exception:
                pass
        self._ext_set_busy(False)
        card = self.overlay_ext_card
        binary = overlay_extension.overlay_extension_binary()
        if completed and binary:
            self._ext_update_available = False
            LOGBUF.write(f'[扩展] 性能浮窗扩展安装校验成功: {binary}')
            main = self.ctx.get('main')
            if main is not None and hasattr(main, 'reload_extensions'):
                main.reload_extensions(notify_engine=True)
                self.rebuild_extensions_tab('安装并校验完成，已自动热加载性能浮窗扩展，现在即可直接开启！')
                return
            self._ext_restart_pending = True
            if hasattr(self, 'extensions_panel'):
                self.extensions_panel.btn_check_updates.setEnabled(False)
            if hasattr(self, 'lbl_ext_notice_title'):
                self.lbl_ext_notice_title.setText('已安装并校验官方性能浮窗扩展')
            if hasattr(self, 'lbl_ext_notice_desc'):
                self.lbl_ext_notice_desc.setText(
                    f'已校验扩展程序：{binary}\n点击「⟳ 刷新扩展」或重开工具箱后即可启用性能浮窗。'
                )
            if card.btn_primary is not None:
                if getattr(sys, 'frozen', False) and hasattr(self.ctx.get('worker'), 'request_app_restart'):
                    card.btn_primary.setText('立即重启启用')
                    try:
                        card.btn_primary.clicked.disconnect()
                    except Exception:
                        pass
                    card.btn_primary.clicked.connect(self._ext_restart_toolbox)
                else:
                    card.btn_primary.setText('已安装（点刷新启用）')
                    card.btn_primary.setEnabled(False)
            card.set_progress('安装完成并已通过 PresentMon SHA-256 校验！', None)
            return
        if card.btn_primary is not None:
            card.btn_primary.setText(self._ext_primary_label(card))
        msg = custom_msg or '安装器已退出，但未检测到已校验的扩展程序；可重试或点「⟳ 刷新扩展」'
        card.set_progress(msg, None)
        LOGBUF.write(f'[扩展] {msg}')

    def _ext_restart_toolbox(self) -> None:
        worker = self.ctx.get('worker')
        if worker is not None and hasattr(worker, 'request_app_restart'):
            worker.request_app_restart()

    def _ext_open_url(self, url: str):
        if self.ctx.get('simulated'):
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        cfg = self.ctx.get('cfg')
        target = str(url)
        if target.startswith('https://'):
            target = overlay_extension.resolve_plugins_url(
                target,
                mirror=str(getattr(cfg, 'github_mirror', 'direct') or 'direct'),
                mirror_custom=str(getattr(cfg, 'github_mirror_custom', '') or ''),
            )
        QDesktopServices.openUrl(QUrl(target))

    def _ext_refresh_extensions(self) -> None:
        if self.ctx.get('simulated') or getattr(self, '_ext_busy', False):
            return
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'reload_extensions'):
            loaded = bool(main.reload_extensions(notify_engine=True))
        else:
            self.rebuild_extensions_tab()
            loaded = self._overlay_obj() is not None
        msg = (
            '已热加载性能浮窗扩展，可直接开启使用，无需重启工具箱'
            if loaded
            else '已刷新扩展状态：当前未安装性能浮窗扩展'
        )
        card = getattr(self, 'overlay_ext_card', None)
        if card is not None and hasattr(card, 'set_progress'):
            card.set_progress(msg, None)
        LOGBUF.write(f'[扩展] {msg}')

    def _ext_rescan_overlay(self):
        self._ext_refresh_extensions()

    def _ext_poll_uninstaller(self) -> None:
        proc = getattr(self, '_ext_uninstall_proc', None)
        if proc is None:
            self._ext_uninstall_timer.stop()
            return
        elapsed = time.monotonic() - getattr(self, '_ext_uninstall_started_at', 0.0)
        rc = proc.poll()
        if rc is None:
            if elapsed > 120.0:
                self._ext_finish_uninstall(timed_out=True)
            return
        self._ext_finish_uninstall(timed_out=False)

    def _ext_finish_uninstall(self, *, timed_out: bool = False) -> None:
        self._ext_uninstall_timer.stop()
        proc, self._ext_uninstall_proc = getattr(self, '_ext_uninstall_proc', None), None
        if proc is not None and hasattr(proc, 'close'):
            try:
                proc.close()
            except Exception:
                pass
        self._ext_set_busy(False)
        self._ext_refresh_extensions()
        if timed_out:
            card = getattr(self, 'overlay_ext_card', None)
            if card is not None:
                card.set_progress('卸载等待超时；如已完成卸载，请点击右上角「⟳ 刷新扩展」更新状态', None)

    def _ext_uninstall_overlay(self, info: dict):
        if self.ctx.get('simulated'):
            return
        from PySide6.QtWidgets import QMessageBox
        ans = QMessageBox.question(
            self,
            '卸载性能浮窗扩展',
            '卸载前将自动停止并热卸载性能浮窗（无需退出工具箱），随后移除独立采集器 PresentMon 扩展。\n是否立即卸载？',
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if ans != QMessageBox.Yes:
            return
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'unload_overlay'):
            main.unload_overlay(persist=True)
        uninstaller = info.get('uninstaller')
        if uninstaller and os.path.isfile(uninstaller):
            from brb02.gui.extension_installer import launch_overlay_installer
            self._ext_set_busy(True)
            card = getattr(self, 'overlay_ext_card', None)
            if card is not None:
                card.set_progress('已停止性能浮窗，正在卸载扩展…', -1)
            proc, err = launch_overlay_installer(uninstaller, parameters='/S')
            if proc is not None and not err:
                self._ext_uninstall_proc = proc
                self._ext_uninstall_started_at = time.monotonic()
                self._ext_uninstall_timer.start()
                return
            self._ext_set_busy(False)
            self._ext_refresh_extensions()
            if card is not None and err:
                card.set_progress(f'启动卸载程序失败：{err}', None)
                return
        self._ext_open_url('ms-settings:appsfeatures')

    def _build_overlay_settings(self, cfg, ov_lay, *, include_enable_toggle: bool = True, as_subcards: bool = False):
        from brb02.overlay import OVERLAY_ITEM_DEFS, PRESET_COORDS
        section_factory = make_extension_subcard if as_subcards else _card

        # 卡片 0: FPS 采集诊断 (PresentMon 需要管理员权限创建 ETW 会话;
        # 不显示 FPS 时必须能一眼看出卡在哪一步, 而不是对着 -- 猜)
        card_fps, _, c_fps = section_factory(
            'FPS 采集 (PresentMon)',
            'FPS 由 Intel PresentMon 通过 ETW 事件流采集（零进程注入，需管理员权限）。'
            '点击「自检」会限时采集 3 秒并显示真实结果。')
        self.lbl_fps_status = QLabel('未启动')
        self.lbl_fps_status.setObjectName('StatVal')
        fps_row_wrap = QWidget()
        fr_h = QHBoxLayout(fps_row_wrap)
        fr_h.setContentsMargins(0, 0, 0, 0)
        fr_h.setSpacing(10)
        self.btn_fps_selftest = QPushButton('自检')
        self.btn_fps_selftest.setCursor(Qt.PointingHandCursor)
        self.btn_fps_selftest.setMinimumWidth(72)
        self.btn_fps_selftest.clicked.connect(self._fps_run_selftest)
        fr_h.addWidget(self.lbl_fps_status, 1)
        fr_h.addWidget(self.btn_fps_selftest)
        self.row_fps_status = _setting_row(
            '采集器状态', '未启动 / 运行中 / 权限不足 / 采集异常', '📡', fps_row_wrap)
        c_fps.addWidget(self.row_fps_status)

        self.lbl_fps_test = QLabel('')
        self.lbl_fps_test.setObjectName('CardHint')
        self.lbl_fps_test.setWordWrap(True)
        self.lbl_fps_test.setVisible(False)
        c_fps.addWidget(self.lbl_fps_test)

        # 全屏兼容性修复: 很多游戏勾了「全屏优化」后会走 MPO/独立翻转,
        # DWM 合成层被绕过 → 任何置顶浮窗 (含 NVIDIA/网易云歌词) 都会消失。
        # 给游戏 exe 打上 DISABLEDXMAXIMIZEDWINDOWEDMODE 兼容标记即可恢复。
        btn_fsfix = QPushButton('检查/恢复全屏优化…')
        btn_fsfix.setCursor(Qt.PointingHandCursor)
        btn_fsfix.setToolTip('检查是否有程序被关闭了「全屏优化」。'
                             '被关闭 = 真独占全屏 = 任何置顶浮窗都画不上去。')
        btn_fsfix.clicked.connect(self._ov_fix_fullscreen_compat)
        c_fps.addWidget(_setting_row(
            '全屏看不到浮窗? 先查这一项',
            '被关闭「全屏优化」的游戏会走真独占全屏，浮窗必然消失；'
            '点这里检查并一键恢复。恢复后需完全退出游戏再启动',
            '🖥️', btn_fsfix))

        btn_mpo = QPushButton('禁用系统 MPO…')
        btn_mpo.setCursor(Qt.PointingHandCursor)
        btn_mpo.setToolTip('关闭 Windows 多平面覆盖 (MPO)。全屏游戏占用独立硬件平面盖住'
                           '所有置顶窗口时，这是唯一无需进程注入的解法。需重启生效。')
        btn_mpo.clicked.connect(self._ov_fix_mpo)
        c_fps.addWidget(_setting_row(
            '仍然看不到？（进阶）',
            '关闭 Windows「多平面覆盖 MPO」：游戏会占用独立硬件平面盖住所有置顶窗口，'
            '关掉后游戏回落到 DWM 合成。需重启生效，可一键撤销',
            '🧩', btn_mpo))

        btn_etw = QPushButton('清理 ETW 冲突…')
        btn_etw.setCursor(Qt.PointingHandCursor)
        btn_etw.setToolTip('检查并一键停止挤占系统 ETW 缓冲的第三方跟踪会话 (如 N 卡性能监控、seraph 等)。')
        btn_etw.clicked.connect(self._ov_clean_etw_sessions)
        c_fps.addWidget(_setting_row(
            'ETW 事件丢弃/会话拥塞？',
            '停止挤占系统 ETW 缓冲的第三方跟踪会话 (NVIDIA NVTOPPS / seraph 等)，释放缓冲',
            '🧹', btn_etw))

        # 排障取证: 在「看不到浮窗」的那一刻点一下, 把当时的窗口/合成/截图全录下来。
        # 没有这个, 只能靠用户口述"全屏看不到", 而实测截图证明某些场景其实是显示的。
        btn_probe = QPushButton('全屏排障快照')
        btn_probe.setCursor(Qt.PointingHandCursor)
        btn_probe.setToolTip('在看不到浮窗的那一刻点击：记录前台窗口、Z 序、合成状态，'
                             '并抓一张全屏截图，用于判定是真独占全屏还是别的原因。')
        btn_probe.clicked.connect(self._ov_fullscreen_probe)
        c_fps.addWidget(_setting_row(
            '看不到的时候点一下',
            '把当时的窗口状态 + 全屏截图写成一份证据。真独占全屏会记录为 '
            '「游戏 band=1 但截不到浮窗」',
            '📷', btn_probe))
        if self.ctx.get('simulated'):
            card_fps.setEnabled(False)
        ov_lay.addWidget(card_fps)

        # 卡片 1: 浮窗总控 + 拖动解锁 + 样式预设 + 全屏独占边界说明
        card_main, _, c_main = section_factory(
            '浮窗显示与行为' if as_subcards else '性能浮窗',
            '在桌面与「无边框窗口化」游戏上显示实时帧率 / 温度 / 占用 / 散热器转速，'
            '支持 Ctrl+Alt+F3 全局快捷键与托盘菜单一键开关。')
        if include_enable_toggle:
            self.tgl_overlay = Toggle(bool(getattr(cfg, 'overlay_enabled', False)))
            self.tgl_overlay.toggled = self._ov_enabled_toggled
            c_main.addWidget(_setting_row(
                '启用性能浮窗',
                '开启后常驻置顶显示 (快捷键 Ctrl+Alt+F3 · 托盘菜单可随时开关)',
                '📊', self.tgl_overlay))

        self.tgl_ov_drag = Toggle(False)
        self.tgl_ov_drag.toggled = self._ov_drag_toggled
        c_main.addWidget(_setting_row(
            '允许鼠标拖动浮窗',
            '默认开启鼠标穿透 (不挡游戏点击、不抢焦点); 开启此项后可直接用鼠标拖拽浮窗位置',
            '✥', self.tgl_ov_drag))

        self.tgl_ov_game_only = Toggle(bool(getattr(cfg, 'overlay_game_only', False)))
        self.tgl_ov_game_only.toggled = self._ov_game_only_toggled
        c_main.addWidget(_setting_row(
            '仅在游戏运行时显示浮窗',
            '开启后整个浮窗仅在所选程序有呈现帧时显示',
            '🎮', self.tgl_ov_game_only))
        self.btn_ov_game_processes = QPushButton('选择程序…')
        self.btn_ov_game_processes.clicked.connect(
            lambda: self._choose_overlay_processes('overlay'))
        self.lbl_ov_game_processes = QLabel(self._process_summary(
            getattr(cfg, 'overlay_game_processes', [])))
        process_row = QWidget()
        process_layout = QHBoxLayout(process_row)
        process_layout.setContentsMargins(0, 0, 0, 0)
        process_layout.addWidget(self.lbl_ov_game_processes, 1)
        process_layout.addWidget(self.btn_ov_game_processes)
        self.btn_clear_ov_game_processes = QPushButton('清除')
        self.btn_clear_ov_game_processes.setToolTip('清除已选的浮窗目标程序')
        self.btn_clear_ov_game_processes.clicked.connect(
            lambda: self._clear_overlay_processes('overlay'))
        process_layout.addWidget(self.btn_clear_ov_game_processes)
        c_main.addWidget(_setting_row('浮窗目标程序', '多选进程；清空后按任意活跃 3D 程序判断', '⌕', process_row))
        self.btn_ov_game_processes.setEnabled(bool(getattr(cfg, 'overlay_game_only', False)))
        self.btn_clear_ov_game_processes.setEnabled(bool(getattr(cfg, 'overlay_game_only', False)))

        self.tgl_fps_game_only = Toggle(bool(getattr(cfg, 'fps_game_only', False)))
        self.tgl_fps_game_only.toggled = self._fps_game_only_toggled
        c_main.addWidget(_setting_row(
            '仅在游戏运行时显示 FPS 数值',
            '开启后桌面状态隐藏 FPS 数值，其他浮窗指标不受影响',
            '▣', self.tgl_fps_game_only))
        self.btn_fps_game_processes = QPushButton('选择程序…')
        self.btn_fps_game_processes.clicked.connect(
            lambda: self._choose_overlay_processes('fps'))
        self.lbl_fps_game_processes = QLabel(self._process_summary(
            getattr(cfg, 'fps_game_processes', [])))
        fps_process_row = QWidget()
        fps_process_layout = QHBoxLayout(fps_process_row)
        fps_process_layout.setContentsMargins(0, 0, 0, 0)
        fps_process_layout.addWidget(self.lbl_fps_game_processes, 1)
        fps_process_layout.addWidget(self.btn_fps_game_processes)
        self.btn_clear_fps_game_processes = QPushButton('清除')
        self.btn_clear_fps_game_processes.setToolTip('清除已选的 FPS 数值目标程序')
        self.btn_clear_fps_game_processes.clicked.connect(
            lambda: self._clear_overlay_processes('fps'))
        fps_process_layout.addWidget(self.btn_clear_fps_game_processes)
        c_main.addWidget(_setting_row('FPS 数值目标程序', '多选进程；清空后按任意活跃 3D 程序判断', '⌕', fps_process_row))
        self.btn_fps_game_processes.setEnabled(bool(getattr(cfg, 'fps_game_only', False)))
        self.btn_clear_fps_game_processes.setEnabled(bool(getattr(cfg, 'fps_game_only', False)))

        preset_bar = QWidget()
        pb_h = QHBoxLayout(preset_bar)
        pb_h.setContentsMargins(0, 0, 0, 0)
        pb_h.setSpacing(8)
        for btn_txt, style_cfg in (
            ('N卡经典半透', {'preset': 'top_right', 'layout': 'linear', 'opacity': 55, 'color': 'green', 'size': 'normal'}),
            ('纯净透明描边', {'preset': 'top_right', 'layout': 'linear', 'opacity': 0, 'color': 'white', 'size': 'normal'}),
            ('紧凑双列仪表', {'preset': 'top_left', 'layout': 'dual', 'opacity': 65, 'color': 'white', 'size': 'normal'}),
        ):
            b_st = QPushButton(btn_txt)
            b_st.setCursor(Qt.PointingHandCursor)
            b_st.clicked.connect(lambda _=False, sc=style_cfg: self._apply_ov_style_preset(sc))
            pb_h.addWidget(b_st)
        c_main.addWidget(_setting_row('一键样式预设', '快速套用经典浮窗风格，下方可继续微调', '🎨', preset_bar))

        ov_note = QLabel(
            '💡 覆盖边界说明：本浮窗采用系统级透明置顶穿透层（零进程注入、不触发反作弊封号），'
            '完美覆盖桌面与「无边框窗口化」游戏；若游戏处于「全屏独占 (Exclusive Fullscreen)」模式看不到浮窗，'
            '请在游戏画面设置中切换为「无边框窗口」。FPS 采集基于 Intel PresentMon (ETW 事件，需管理员权限，'
            '部分带强反作弊的游戏可能拦截 ETW)。')
        ov_note.setObjectName('CardHint')
        ov_note.setWordWrap(True)
        c_main.addWidget(ov_note)
        if self.ctx.get('simulated'):
            for control in (self.tgl_overlay, self.tgl_ov_drag, self.btn_ov_game_processes,
                            self.btn_fps_game_processes, self.tgl_ov_game_only, self.tgl_fps_game_only):
                control.setEnabled(False)
        ov_lay.addWidget(card_main)

        # 卡片 2: 浮窗信息设置 (严格对齐 N 卡截图 7 项)
        card_cfg, _, c_cfg = section_factory('浮窗信息设置', '对齐 NVIDIA 统计数据浮窗设置：位置 / 布局 / 背景不透明度 / 字体')

        self._ov_presets = [
            ('左上', 'top_left'),
            ('右上', 'top_right'),
            ('左下', 'bottom_left'),
            ('右下', 'bottom_right'),
            ('自定义', 'custom'),
        ]
        self.cmb_ov_preset = QComboBox()
        for txt, val in self._ov_presets:
            self.cmb_ov_preset.addItem(txt, val)
        cur_preset = getattr(cfg, 'overlay_preset', 'top_right')
        self.cmb_ov_preset.setCurrentIndex(max(0, self.cmb_ov_preset.findData(cur_preset)))
        self.cmb_ov_preset.currentIndexChanged.connect(self._ov_preset_changed)
        c_cfg.addWidget(_setting_row('统计数据浮窗', '四角快捷定位或自定义坐标', '📌', self.cmb_ov_preset))

        def _ov_slider_row(title, hint, icon, init_val, on_change):
            s = QSlider(Qt.Horizontal)
            s.setRange(0, 100)
            s.setValue(int(init_val))
            s.setMinimumWidth(150)
            lbl = QLabel(str(int(init_val)))
            lbl.setObjectName('StatVal')
            lbl.setMinimumWidth(36)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(10)
            h.addWidget(s, 1)
            h.addWidget(lbl)
            row = _setting_row(title, hint, icon, w)
            w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            s.valueChanged.connect(lambda v: on_change(v, lbl))
            return row, s, lbl

        row_x, self.sld_ov_x, self.lbl_ov_x = _ov_slider_row(
            '横向位置', '0–100 (映射到屏幕左→右边缘)', '↔️',
            getattr(cfg, 'overlay_x_pct', 100), self._ov_x_changed)
        c_cfg.addWidget(row_x)

        row_y, self.sld_ov_y, self.lbl_ov_y = _ov_slider_row(
            '纵向位置', '0–100 (映射到屏幕上→下边缘)', '↕️',
            getattr(cfg, 'overlay_y_pct', 0), self._ov_y_changed)
        c_cfg.addWidget(row_y)

        self._ov_layouts = [('线性', 'linear'), ('双列', 'dual'), ('横向条', 'compact')]
        self.cmb_ov_layout = QComboBox()
        for txt, val in self._ov_layouts:
            self.cmb_ov_layout.addItem(txt, val)
        self.cmb_ov_layout.setCurrentIndex(
            max(0, self.cmb_ov_layout.findData(getattr(cfg, 'overlay_layout', 'linear'))))
        self.cmb_ov_layout.currentIndexChanged.connect(self._ov_appearance_changed)
        c_cfg.addWidget(_setting_row('布局', '线性 (单列上下对齐) / 双列网格 / 横向紧凑条', '📐', self.cmb_ov_layout))

        row_op, self.sld_ov_opacity, self.lbl_ov_opacity = _ov_slider_row(
            '背景不透明度', '0–100 (0 = 全透明仅文字+深色描边，绝不模糊文字)', '🌗',
            getattr(cfg, 'overlay_bg_opacity', 50), self._ov_opacity_changed)
        c_cfg.addWidget(row_op)

        self._ov_sizes = [('小', 'small'), ('标准', 'normal'), ('大', 'large')]
        self.cmb_ov_size = QComboBox()
        for txt, val in self._ov_sizes:
            self.cmb_ov_size.addItem(txt, val)
        self.cmb_ov_size.setCurrentIndex(
            max(0, self.cmb_ov_size.findData(getattr(cfg, 'overlay_font_size', 'normal'))))
        self.cmb_ov_size.currentIndexChanged.connect(self._ov_appearance_changed)
        c_cfg.addWidget(_setting_row('字体大小', '等宽数字 (tabular-nums) 防跳动', '🔤', self.cmb_ov_size))

        self._ov_colors = [
            ('白色', 'white'),
            ('浅灰', 'lightgray'),
            ('N卡绿', 'green'),
            ('冰川蓝', 'blue'),
            ('琥珀橙', 'orange'),
            ('自定义', 'custom'),
        ]
        color_wrap = QWidget()
        cw_h = QHBoxLayout(color_wrap)
        cw_h.setContentsMargins(0, 0, 0, 0)
        cw_h.setSpacing(8)
        self.cmb_ov_color = QComboBox()
        for txt, val in self._ov_colors:
            self.cmb_ov_color.addItem(txt, val)
        self.cmb_ov_color.setCurrentIndex(
            max(0, self.cmb_ov_color.findData(getattr(cfg, 'overlay_font_color', 'white'))))
        self.cmb_ov_color.currentIndexChanged.connect(self._ov_color_changed)
        self.btn_ov_custom_color = QPushButton('选色…')
        self.btn_ov_custom_color.setCursor(Qt.PointingHandCursor)
        self.btn_ov_custom_color.setVisible(getattr(cfg, 'overlay_font_color', 'white') == 'custom')
        self.btn_ov_custom_color.clicked.connect(self._ov_pick_custom_color)
        cw_h.addWidget(self.cmb_ov_color)
        cw_h.addWidget(self.btn_ov_custom_color)
        c_cfg.addWidget(_setting_row('字体颜色', '自带 1px 深色轮廓与阴影，浅色画面下同样清晰', '🎨', color_wrap))
        ov_lay.addWidget(card_cfg)

        # 卡片 3: 显示项自选 (10 项独立开关)
        card_items, _, c_items = section_factory('显示项自选', '勾选要在性能浮窗中展示的实时指标 (1 Hz 低频刷新，CPU 占用 < 1%)')
        grid_it = QGridLayout()
        grid_it.setHorizontalSpacing(18)
        grid_it.setVerticalSpacing(10)
        self.chk_ov_items: dict[str, QCheckBox] = {}
        active_items = set(getattr(cfg, 'overlay_items', None) or [])
        for idx, (key, _short, full_name, unit_desc) in enumerate(OVERLAY_ITEM_DEFS):
            chk = QCheckBox(f'{full_name}  ({unit_desc})')
            chk.setChecked(key in active_items)
            chk.toggled.connect(lambda _on, k=key: self._ov_item_toggled(k))
            self.chk_ov_items[key] = chk
            grid_it.addWidget(chk, idx // 2, idx % 2)
        c_items.addLayout(grid_it)

        btn_reset_items = QPushButton('恢复默认显示项 (FPS / CPU / GPU / 风扇转速)')
        btn_reset_items.setCursor(Qt.PointingHandCursor)
        btn_reset_items.clicked.connect(self._ov_reset_default_items)
        c_items.addWidget(btn_reset_items)
        ov_lay.addWidget(card_items)
        if not as_subcards:
            ov_lay.addStretch(1)

        ov = self.ctx.get('overlay')
        if ov is not None:
            try:
                ov.positionChanged.connect(self._on_ov_dragged_pos)
            except Exception:
                pass
            try:
                ov.metricsUpdated.connect(self._fps_on_metrics)
            except Exception:
                pass
    # ---- FPS 采集诊断 ----
    def _fps_on_metrics(self, metrics: dict):
        """使用浮窗快照更新 FPS 状态行。"""
        lbl = getattr(self, 'lbl_fps_status', None)
        if lbl is None:
            return
        status = metrics['fps_status']
        fps = metrics['fps']
        from brb02.fps_monitor import STATUS_TEXT
        txt = STATUS_TEXT.get(status, status)
        if fps:
            txt = f'{txt} · 当前 {fps} FPS'
            if metrics['fps1low']:
                txt += f' · 1% 低 {metrics["fps1low"]}'
            if metrics['app']:
                txt += f' · {metrics["app"]}'
        elif status == 'running':
            frames = metrics['fps_diagnostics'].get('frame_rows', 0)
            txt = f'{txt} · 等待呈现事件 ({frames} 帧)'
        if lbl.text() != txt:
            lbl.setText(txt)

    def _fps_run_selftest(self):
        """后台线程跑 PresentMon 限时采集 (GUI 主线程零阻塞), 结果经信号回填。"""
        if getattr(self, '_fps_testing', False):
            return
        ov = self._overlay_obj()
        if ov is None:
            return
        self._fps_testing = True
        self.btn_fps_selftest.setEnabled(False)
        self.btn_fps_selftest.setText('采集中…')
        self.lbl_fps_test.setVisible(True)
        self.lbl_fps_test.setText('正在以管理员权限尝试创建 ETW 会话并采集 3 秒…')
        mon = ov.fps_monitor
        import threading

        def _bg():
            try:
                res = mon.run_self_test(6.0)
            except Exception as e:
                res = {'ok': False, 'title': '自检异常', 'detail': repr(e), 'stage': 'exception'}
            self._fpsSelfTestDone.emit(res)

        threading.Thread(target=_bg, daemon=True).start()

    def _fps_on_selftest_done(self, res: dict):
        self._fps_testing = False
        btn = getattr(self, 'btn_fps_selftest', None)
        if btn is not None:
            btn.setEnabled(True)
            btn.setText('自检')
        lbl = getattr(self, 'lbl_fps_test', None)
        if lbl is None:
            return
        mark = '✅' if res.get('ok') else '⚠️'
        lines = [f'{mark} {res.get("title") or "自检结束"}']
        if res.get('detail'):
            lines.append(str(res['detail']))
        if res.get('stage') == 'no_frames':
            lines.append('💡 提示：测试时桌面未产生 Present 呈现帧（桌面空闲时属正常）。请在 3D 游戏画面正在渲染时点击「自检」。')
        elif res.get('stage') == 'events_lost':
            lines.append('💡 提示：系统 ETW 缓冲溢出。可点击下方的「清理 ETW 冲突…」释放第三方跟踪会话，或关闭 N 卡游戏内覆盖/性能监控。')
        if res.get('raw'):
            lines.append('PresentMon 原始输出: ' + str(res['raw']).replace('\n', ' ⏎ ')[:400])
        lbl.setText('\n'.join(lines))
        lbl.setVisible(True)

    # ---- 全屏兼容性修复 (关闭游戏「全屏优化」) ----
    # ---- 关闭系统 MPO (多平面覆盖) ----
    def _ov_fullscreen_probe(self, quiet: bool = False):
        """记录「浮窗看不到」那一刻的全部现场, 并抓全屏截图。

        判据设计 (这三条能唯一区分病因):
        - 截图里**有**浮窗 → 其实显示了, 用户看的不是这一屏
        - 截图里**没有**浮窗, 但我们的窗口 isVisible 且 Z 序在游戏之上
          → 游戏在走**独占全屏/独立翻转**, 置顶窗口被合成层绕过 (只能改无边框)
        - 截图里**没有**浮窗, 且我们的窗口不可见/不在屏内
          → 浮窗被隐藏或定位跑出屏幕, 是我们的 bug

        `quiet=True` 用于全局热键调用: 不弹模态框 (弹框会把全屏游戏踢出全屏,
        取证当场失效), 只写日志 + 托盘提示。
        """
        import ctypes
        from ctypes import wintypes
        from PySide6.QtWidgets import QMessageBox
        out_dir = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'),
                               'Brb02Toolbox')
        os.makedirs(out_dir, exist_ok=True)
        lines = [f'时间: {time.strftime("%Y-%m-%d %H:%M:%S")}']
        try:
            u32 = ctypes.windll.user32
            ov = self._overlay_obj()
            ov_hwnd = int(ov.winId()) if ov is not None else 0
            fg = u32.GetForegroundWindow()
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(fg, ctypes.byref(pid))

            def _desc(tag, h):
                if not h:
                    return
                cls = ctypes.create_unicode_buffer(128)
                u32.GetClassNameW(h, cls, 128)
                ttl = ctypes.create_unicode_buffer(128)
                u32.GetWindowTextW(h, ttl, 128)
                r = wintypes.RECT()
                u32.GetWindowRect(h, ctypes.byref(r))
                band = wintypes.DWORD(0)
                u32.GetWindowBand(h, ctypes.byref(band))
                lines.append(
                    f'{tag}: hwnd={h:#x} cls={cls.value} title={ttl.value[:40]!r} '
                    f'rect=({r.left},{r.top})-({r.right},{r.bottom}) '
                    f'visible={bool(u32.IsWindowVisible(h))} '
                    f'band={band.value} '
                    f'style={u32.GetWindowLongW(h, -16) & 0xffffffff:#x} '
                    f'exstyle={u32.GetWindowLongW(h, -20) & 0xffffffff:#x}')

            _desc('前台窗口', fg)
            _desc('浮窗窗口', ov_hwnd)
            # Z 序里浮窗是不是在游戏之上
            order, cur, guard = [], u32.GetTopWindow(None), 0
            while cur and guard < 400:
                guard += 1
                if cur in (ov_hwnd, fg):
                    order.append(hex(cur))
                cur = u32.GetWindow(cur, 2)      # GW_HWNDNEXT
            lines.append(f'Z 序(上→下, 仅这两者): {order}')
            # 屏幕与浮窗几何
            if ov is not None:
                g = ov.frameGeometry()
                scr = ov.screen().geometry() if ov.screen() else None
                lines.append(f'浮窗几何={g.getRect()} 屏幕={scr.getRect() if scr else None} '
                             f'onScreen={bool(scr and scr.intersects(g))}')
                lines.append(f'放行点击={ov._draggable} 遮挡={getattr(ov, "_occluded", None)} '
                             f'被谁={getattr(ov, "_occluded_by", "")}')
                if hasattr(ov, '_query_display_mode'):
                    dw, dh, df = ov._query_display_mode()
                    lines.append(f'显示模式={dw}x{dh}@{df}Hz')
                if hasattr(ov, '_detect_exclusive_fullscreen'):
                    is_excl, excl_desc = ov._detect_exclusive_fullscreen()
                    lines.append(f'独占全屏判定={is_excl} 详情={excl_desc}')
            # 抓屏 (这是最关键的一条证据)
            try:
                pm = QApplication.primaryScreen().grabWindow(0)
                png = os.path.join(out_dir, 'fullscreen_probe.png')
                pm.save(png)
                lines.append(f'截图: {png} ({pm.width()}x{pm.height()})')
            except Exception as e:
                lines.append(f'截图失败: {e!r}')
        except Exception as e:
            lines.append(f'采集异常: {e!r}')
        path = os.path.join(out_dir, 'fullscreen_probe.txt')
        try:
            with open(path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(lines) + '\n')
        except Exception:
            pass
        for ln in lines:
            LOGBUF.write(f'[全屏排障] {ln}')
        try:
            QApplication.clipboard().setText('\n'.join(lines))
            tip = '已复制到剪贴板'
        except Exception:
            tip = ''
        if not quiet:
            QMessageBox.information(
                self, '全屏排障快照',
                f'已保存：\n{path}\n（截图同目录 fullscreen_probe.png）\n{tip}\n\n'
                '请把这两个文件发回，就能判定是真独占全屏还是别的原因。')
        return path

    def _ov_clean_etw_sessions(self):
        """检查并一键停止挤占 ETW 缓冲的第三方跟踪会话 (需管理员权限)。"""
        from PySide6.QtWidgets import QMessageBox
        from brb02.fps_monitor import _heavy_sessions, stop_interfering_sessions
        heavy = _heavy_sessions()
        if not heavy:
            QMessageBox.information(
                self, 'ETW 环境正常',
                '未发现挤占 ETW 缓冲的第三方跟踪会话。\n\n'
                '当前 ETW 会话环境干净，PresentMon 可正常使用。')
            return
        names_str = '\n'.join(f'· {s}' for s in heavy)
        ans = QMessageBox.question(
            self, '发现第三方 ETW 跟踪会话',
            f'以下会话正在持续捕获系统事件并挤占 ETW 缓冲：\n{names_str}\n\n'
            '这会导致 PresentMon 发生事件丢弃（0 帧）。\n\n'
            '是否尝试立即停止这些跟踪会话以释放缓冲？',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if ans != QMessageBox.Yes:
            return
        stopped = stop_interfering_sessions()
        if stopped:
            QMessageBox.information(
                self, '清理完成',
                f'已成功停止以下 ETW 会话：\n' + '\n'.join(f'· {s}' for s in stopped) +
                '\n\nETW 缓冲已释放，请进入游戏测试或点击「自检」。')
        else:
            QMessageBox.warning(
                self, '清理未生效',
                '未能停止目标会话。这通常是因为权限不足（需要管理员权限），'
                '或者对应软件的服务正在自动重建会话。\n'
                '建议在 NVIDIA App 设置中关闭「性能监控/游戏内覆盖」，或手动关闭对应软件。')

    def _ov_fix_mpo(self):
        """开关 HKLM\\SOFTWARE\\Microsoft\\Windows\\Dwm\\OverlayTestMode。

        值 5 = 关闭 MPO。全屏游戏会拿到一块**独立硬件平面**直接扫描输出,
        它位于 DWM 合成层**之上**, 因此任何 WS_EX_TOPMOST + LAYERED 的浮窗
        (我们的、NVIDIA 的、网易云的歌词) 都会被硬件平面盖掉 —— 而 Z 序 API
        仍报告"你在最顶层", 这正是日志里一直显示"遮挡解除"却看不见的原因。
        关掉 MPO 后游戏回落到 DWM 合成, 浮窗即可稳定显示。需重启/注销生效。
        """
        from PySide6.QtWidgets import QMessageBox
        try:
            import winreg
            key_path = r'SOFTWARE\Microsoft\Windows\Dwm'
            cur = None
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0,
                                    winreg.KEY_READ) as k:
                    cur = winreg.QueryValueEx(k, 'OverlayTestMode')[0]
            except FileNotFoundError:
                cur = None
            except OSError:
                cur = None
            enabled = (cur == 5)
            if enabled:
                ans = QMessageBox.question(
                    self, 'MPO 已禁用',
                    '当前系统已关闭「多平面覆盖 (MPO)」。\n\n'
                    '是否恢复启用（撤销本次修改）？\n恢复后重启/注销才生效。',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if ans != QMessageBox.Yes:
                    return
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path, 0,
                                    winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, 'OverlayTestMode')
                LOGBUF.write('[浮窗] 已恢复系统 MPO (删除 OverlayTestMode)')
                QMessageBox.information(self, '已恢复', '已恢复 MPO。重启或注销后生效。')
                return
            ans = QMessageBox.question(
                self, '关闭系统 MPO',
                '将写入 HKLM\\SOFTWARE\\Microsoft\\Windows\\Dwm\\OverlayTestMode = 5，'
                '关闭 Windows 多平面覆盖 (MPO)。\n\n'
                '· 目的：让全屏游戏回落到 DWM 合成，置顶浮窗才能压在上面\n'
                '· 代价：部分场景可能有轻微性能/功耗变化\n'
                '· 需要**重启或注销**后生效，可随时点此按钮撤销\n\n继续？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
            with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, key_path, 0,
                                    winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, 'OverlayTestMode', 0, winreg.REG_DWORD, 5)
            LOGBUF.write('[浮窗] 已关闭系统 MPO (OverlayTestMode=5), 需重启生效')
            QMessageBox.information(
                self, '已关闭 MPO',
                '已关闭多平面覆盖。请**重启电脑或注销重登**后再进游戏测试。\n\n'
                '若浮窗恢复显示，就说明之前是被硬件覆盖平面挡住的。')
        except PermissionError:
            QMessageBox.warning(self, '需要管理员权限',
                                '写入 HKLM 需要管理员权限，请以「管理员身份运行」后重试。')
        except Exception as e:
            LOGBUF.write(f'[浮窗] MPO 设置失败: {e!r}')
            QMessageBox.warning(self, '操作失败', f'{e}')

    def _ov_fix_fullscreen_compat(self):
        """检查/恢复游戏的「全屏优化」标记 (DISABLEDXMAXIMIZEDWINDOWEDMODE)。

        ⚠️ **方向更正 (2026-10-26 真机推翻了我原来的说法)**:
        这个按钮最初是给游戏**关闭**全屏优化的。但关掉 FSO 会让游戏拿到
        **真独占全屏** —— DWM 合成被整体绕过, 任何置顶浮窗 (我们的 / NVIDIA 的 /
        网易云歌词) 都画不上去。也就是说: **关 FSO 与"让浮窗在全屏可见"是反的**。

        正确方向是**开启全屏优化**: Windows 会把游戏的"全屏"请求转成
        **无边框翻转合成**, DWM 继续合成, 浮窗才有机会压在上面。
        实现上就是**删掉**该标记。

        真机已经踩到: 本机两个 DeltaForce exe 上都被写上了这个标记 —— 于是
        「全屏」是真独占, 关掉 MPO 也没用。这正是"MPO 关了还是看不到"的原因。
        """
        from PySide6.QtWidgets import QMessageBox
        key_path = r'Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
        token = 'DISABLEDXMAXIMIZEDWINDOWEDMODE'
        try:
            import winreg
        except Exception as e:
            QMessageBox.warning(self, '不可用', f'{e}')
            return
        hits = []
        global_off = None
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'System\GameConfigStore',
                                0, winreg.KEY_READ) as gk:
                try:
                    global_off = int(winreg.QueryValueEx(gk, 'GameDVR_FSEBehavior')[0])
                except OSError:
                    global_off = None
        except Exception:
            global_off = None
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0,
                                    winreg.KEY_READ | winreg.KEY_WRITE) as k:
                i = 0
                while True:
                    try:
                        name, val, _typ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    i += 1
                    if token in str(val or ''):
                        hits.append((name, str(val)))
        except Exception as e:
            LOGBUF.write(f'[浮窗] 读取兼容性标记失败: {e!r}')
            QMessageBox.warning(self, '读取失败', f'{e}')
            return

        if not hits and global_off != 2:
            QMessageBox.information(
                self, '全屏优化：已开启',
                '当前的"全屏优化"设置对浮窗是有利的：\n\n'
                f'· 全局开关 GameDVR_FSEBehavior = {global_off}（0=允许，2=强制独占）\n'
                '· 没有任何程序被单独关闭全屏优化\n\n'
                '游戏报"全屏"时 Windows 会把它转成无边框翻转合成，浮窗才有机会显示。\n\n'
                '如果此时全屏仍看不到浮窗，请用 Ctrl+Alt+F4 在游戏里取证。')
            return

        # 全局开关 = 2 是更硬的拦路虎: 它对**所有**游戏强制真独占全屏,
        # 单独清 per-exe 标记也没用。这是本机"清了标记仍然看不到"的真因。
        if global_off == 2:
            ans_g = QMessageBox.question(
                self, '全局「强制独占全屏」已开启',
                'HKCU\\System\\GameConfigStore\\GameDVR_FSEBehavior = 2，'
                '这会让**所有**游戏都进入真独占全屏，任何置顶浮窗都无法显示。\n\n'
                '是否改为 0（允许全屏优化）？\n改完需**完全退出游戏再启动**。',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans_g == QMessageBox.Yes:
                try:
                    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,
                                            r'System\GameConfigStore', 0,
                                            winreg.KEY_SET_VALUE) as gk:
                        winreg.SetValueEx(gk, 'GameDVR_FSEBehavior', 0, winreg.REG_DWORD, 0)
                    LOGBUF.write('[浮窗] 已把 GameDVR_FSEBehavior 改为 0（允许全屏优化）')
                except Exception as e:
                    LOGBUF.write(f'[浮窗] 改写全局 FSE 开关失败: {e!r}')
                    QMessageBox.warning(self, '改写失败', f'{e}')
                    return

        if not hits:
            QMessageBox.information(
                self, '已处理',
                '全局开关已恢复为 0。没有仍需清理的 per-exe 标记。\n\n'
                '请**完全退出游戏再重新启动**，然后进全屏看浮窗。')
            return
        lines = '\n'.join(f'· {n}' for n, _v in hits[:8])
        ans = QMessageBox.question(
            self, '发现「全屏优化」被关闭',
            f'以下程序被关闭了「全屏优化」（会让它们进入真独占全屏）：\n{lines}\n\n'
            '这会让任何置顶浮窗在全屏时**消失**。\n\n'
            '是否**恢复**（删除该标记，重新开启全屏优化）？\n'
            '恢复后需**完全退出游戏再启动**。',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if ans != QMessageBox.Yes:
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                                winreg.KEY_READ | winreg.KEY_WRITE) as k:
                for name, val in hits:
                    tokens = [t for t in val.split() if t and t != '~' and t != token]
                    if tokens:
                        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, '~ ' + ' '.join(tokens))
                    else:
                        try:
                            winreg.DeleteValue(k, name)
                        except OSError:
                            pass
            LOGBUF.write(f'[浮窗] 已恢复全屏优化: {[n for n, _ in hits]}')
            QMessageBox.information(
                self, '已恢复',
                '已删除「关闭全屏优化」标记。\n\n'
                '请**完全退出游戏再重新启动**，然后进游戏看浮窗。\n'
                '若游戏内仍有「显示模式」选项，选「全屏窗口化 / 无边框」最稳。')
        except Exception as e:
            LOGBUF.write(f'[浮窗] 恢复全屏优化失败: {e!r}')
            QMessageBox.warning(self, '恢复失败', f'{e}')

    def _overlay_obj(self):
        ov = self.ctx.get('overlay')
        if ov is not None:
            return ov
        main = self.ctx.get('main')
        return getattr(main, 'overlay', None)

    def _sync_overlay_extension_card(self, on: bool):
        card = getattr(self, 'overlay_ext_card', None)
        if card is not None and card.installed:
            card.set_status('running' if (on and not self.ctx.get('simulated')) else 'ready')
        panel = getattr(self, 'extensions_panel', None)
        if panel is not None:
            panel.apply_filters()

    def sync_overlay_state(self, on: bool):
        """托盘或快捷键切换浮窗时，同步设置页开关状态。"""
        tgl = getattr(self, 'tgl_overlay', None)
        if tgl is not None and _qt_valid(tgl):
            tgl.blockSignals(True)
            tgl.setChecked(bool(on))
            tgl.blockSignals(False)
        drag = getattr(self, 'tgl_ov_drag', None)
        if not on and drag is not None and _qt_valid(drag) and drag.isChecked():
            drag.blockSignals(True)
            drag.setChecked(False)
            drag.blockSignals(False)
        self._sync_overlay_extension_card(bool(on))

    def _ov_enabled_toggled(self, on: bool):
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'toggle_overlay'):
            main.toggle_overlay(bool(on))
        else:
            cfg = self.ctx['cfg']
            cfg.overlay_enabled = bool(on)
            cfg.save()
            ov = self._overlay_obj()
            if ov is not None:
                ov.set_overlay_enabled(bool(on))
            self._sync_overlay_extension_card(bool(on))

    def _ov_drag_toggled(self, on: bool):
        ov = self._overlay_obj()
        tgl = getattr(self, 'tgl_overlay', None)
        if on and not self.ctx['cfg'].overlay_enabled and tgl is not None and _qt_valid(tgl):
            tgl.setChecked(True)
            self._ov_enabled_toggled(True)
        if ov is not None:
            ov.set_draggable(bool(on))

    @staticmethod
    def _process_summary(names):
        names = list(names or [])
        if not names:
            return '自动识别所有 3D 程序'
        if len(names) <= 2:
            return ', '.join(names)
        return f'{names[0]}, {names[1]} 等 {len(names)} 个程序'

    def _choose_overlay_processes(self, kind: str):
        if self.ctx.get('simulated'):
            return
        import ctypes
        import os
        import subprocess
        cfg = self.ctx['cfg']
        attr = 'overlay_game_processes' if kind == 'overlay' else 'fps_game_processes'
        title = '选择浮窗目标程序' if kind == 'overlay' else '选择 FPS 数值目标程序'
        current = set(getattr(cfg, attr, []) or [])
        discovered = {}
        try:
            import psutil
            for proc in psutil.process_iter(['name', 'pid']):
                try:
                    name = (proc.info.get('name') or '').strip()
                    if name and not name.lower() in ('system', 'idle'):
                        discovered[name.lower()] = name
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except ImportError:
            try:
                result = subprocess.run(
                    ['tasklist', '/FO', 'CSV', '/NH'], capture_output=True,
                    text=True, encoding='mbcs', errors='replace', timeout=8,
                    creationflags=0x08000000)
                import csv
                for row in csv.reader(result.stdout.splitlines()):
                    if row and row[0].lower().endswith('.exe'):
                        discovered[row[0].lower()] = row[0]
            except Exception:
                pass
        for name in current:
            discovered.setdefault(name.lower(), name)
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(440, 520)
        layout = QVBoxLayout(dlg)
        hint = QLabel('勾选一个或多个程序；已选但当前未运行的程序也会保留。')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        listing = QListWidget()
        for key, display in sorted(discovered.items(), key=lambda kv: kv[1].lower()):
            item = QListWidgetItem(display)
            item.setData(Qt.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if key in current else Qt.Unchecked)
            listing.addItem(item)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        fader = motion.dialog_fade(dlg)
        buttons.accepted.connect(lambda: fader.close(QDialog.Accepted))
        buttons.rejected.connect(lambda: fader.close(QDialog.Rejected))
        layout.addWidget(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        selected = [listing.item(i).data(Qt.UserRole) for i in range(listing.count())
                    if listing.item(i).checkState() == Qt.Checked]
        setattr(cfg, attr, selected)
        cfg.save()
        if kind == 'overlay':
            self.lbl_ov_game_processes.setText(self._process_summary(selected))
        else:
            self.lbl_fps_game_processes.setText(self._process_summary(selected))
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _clear_overlay_processes(self, kind: str):
        cfg = self.ctx['cfg']
        attr = 'overlay_game_processes' if kind == 'overlay' else 'fps_game_processes'
        setattr(cfg, attr, [])
        cfg.save()
        if kind == 'overlay':
            self.lbl_ov_game_processes.setText(self._process_summary([]))
        else:
            self.lbl_fps_game_processes.setText(self._process_summary([]))
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_game_processes_changed(self):
        return

    def _ov_game_only_toggled(self, on: bool):
        cfg = self.ctx['cfg']
        cfg.overlay_game_only = bool(on)
        self.btn_ov_game_processes.setEnabled(bool(on))
        self.btn_clear_ov_game_processes.setEnabled(bool(on))
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _fps_game_only_toggled(self, on: bool):
        cfg = self.ctx['cfg']
        cfg.fps_game_only = bool(on)
        self.btn_fps_game_processes.setEnabled(bool(on))
        self.btn_clear_fps_game_processes.setEnabled(bool(on))
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_preset_changed(self, idx: int):
        from brb02.overlay import PRESET_COORDS
        cfg = self.ctx['cfg']
        val = self.cmb_ov_preset.itemData(idx) or 'top_right'
        cfg.overlay_preset = val
        if val in PRESET_COORDS:
            x_pct, y_pct = PRESET_COORDS[val]
            cfg.overlay_x_pct = x_pct
            cfg.overlay_y_pct = y_pct
            self.sld_ov_x.blockSignals(True)
            self.sld_ov_y.blockSignals(True)
            self.sld_ov_x.setValue(x_pct)
            self.sld_ov_y.setValue(y_pct)
            self.lbl_ov_x.setText(str(x_pct))
            self.lbl_ov_y.setText(str(y_pct))
            self.sld_ov_x.blockSignals(False)
            self.sld_ov_y.blockSignals(False)
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_x_changed(self, val: int, lbl: QLabel):
        lbl.setText(str(int(val)))
        cfg = self.ctx['cfg']
        cfg.overlay_x_pct = int(val)
        cfg.overlay_preset = 'custom'
        idx = self.cmb_ov_preset.findData('custom')
        if idx >= 0 and self.cmb_ov_preset.currentIndex() != idx:
            self.cmb_ov_preset.blockSignals(True)
            self.cmb_ov_preset.setCurrentIndex(idx)
            self.cmb_ov_preset.blockSignals(False)
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.apply_position()

    def _ov_y_changed(self, val: int, lbl: QLabel):
        lbl.setText(str(int(val)))
        cfg = self.ctx['cfg']
        cfg.overlay_y_pct = int(val)
        cfg.overlay_preset = 'custom'
        idx = self.cmb_ov_preset.findData('custom')
        if idx >= 0 and self.cmb_ov_preset.currentIndex() != idx:
            self.cmb_ov_preset.blockSignals(True)
            self.cmb_ov_preset.setCurrentIndex(idx)
            self.cmb_ov_preset.blockSignals(False)
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.apply_position()

    def _on_ov_dragged_pos(self, x_pct: int, y_pct: int, preset: str):
        self.sld_ov_x.blockSignals(True)
        self.sld_ov_y.blockSignals(True)
        self.sld_ov_x.setValue(int(x_pct))
        self.sld_ov_y.setValue(int(y_pct))
        self.lbl_ov_x.setText(str(int(x_pct)))
        self.lbl_ov_y.setText(str(int(y_pct)))
        self.sld_ov_x.blockSignals(False)
        self.sld_ov_y.blockSignals(False)
        idx = self.cmb_ov_preset.findData(preset)
        if idx >= 0:
            self.cmb_ov_preset.blockSignals(True)
            self.cmb_ov_preset.setCurrentIndex(idx)
            self.cmb_ov_preset.blockSignals(False)

    def _ov_opacity_changed(self, val: int, lbl: QLabel):
        lbl.setText(str(int(val)))
        cfg = self.ctx['cfg']
        cfg.overlay_bg_opacity = int(val)
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.update()

    def _ov_appearance_changed(self, *_):
        cfg = self.ctx['cfg']
        cfg.overlay_layout = self.cmb_ov_layout.currentData() or 'linear'
        cfg.overlay_font_size = self.cmb_ov_size.currentData() or 'normal'
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_color_changed(self, *_):
        cfg = self.ctx['cfg']
        c_val = self.cmb_ov_color.currentData() or 'white'
        cfg.overlay_font_color = c_val
        self.btn_ov_custom_color.setVisible(c_val == 'custom')
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_pick_custom_color(self):
        from PySide6.QtWidgets import QColorDialog
        cfg = self.ctx['cfg']
        init_c = QColor(getattr(cfg, 'overlay_custom_color', '#00ffcc'))
        col = QColorDialog.getColor(init_c, self, '选择浮窗字体颜色')
        if col.isValid():
            cfg.overlay_custom_color = col.name()
            cfg.overlay_font_color = 'custom'
            cfg.save()
            ov = self._overlay_obj()
            if ov is not None:
                ov.reload_from_config()

    def _apply_ov_style_preset(self, sc: dict):
        from brb02.overlay import PRESET_COORDS
        cfg = self.ctx['cfg']
        preset = sc.get('preset', 'top_right')
        cfg.overlay_preset = preset
        if preset in PRESET_COORDS:
            cfg.overlay_x_pct, cfg.overlay_y_pct = PRESET_COORDS[preset]
        cfg.overlay_layout = sc.get('layout', 'linear')
        cfg.overlay_bg_opacity = int(sc.get('opacity', 50))
        cfg.overlay_font_color = sc.get('color', 'white')
        cfg.overlay_font_size = sc.get('size', 'normal')
        cfg.save()

        # 回填 UI 控件
        for cmb, val in (
            (self.cmb_ov_preset, cfg.overlay_preset),
            (self.cmb_ov_layout, cfg.overlay_layout),
            (self.cmb_ov_size, cfg.overlay_font_size),
            (self.cmb_ov_color, cfg.overlay_font_color),
        ):
            idx = cmb.findData(val)
            if idx >= 0:
                cmb.blockSignals(True)
                cmb.setCurrentIndex(idx)
                cmb.blockSignals(False)
        self.btn_ov_custom_color.setVisible(cfg.overlay_font_color == 'custom')
        for sld, lbl, v in (
            (self.sld_ov_x, self.lbl_ov_x, cfg.overlay_x_pct),
            (self.sld_ov_y, self.lbl_ov_y, cfg.overlay_y_pct),
            (self.sld_ov_opacity, self.lbl_ov_opacity, cfg.overlay_bg_opacity),
        ):
            sld.blockSignals(True)
            sld.setValue(int(v))
            lbl.setText(str(int(v)))
            sld.blockSignals(False)
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_item_toggled(self, _key: str):
        from brb02.config import ALL_OVERLAY_ITEMS
        cfg = self.ctx['cfg']
        selected = [k for k in ALL_OVERLAY_ITEMS if k in self.chk_ov_items and self.chk_ov_items[k].isChecked()]
        cfg.overlay_items = selected
        cfg.save()
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()

    def _ov_reset_default_items(self):
        from brb02.config import DEFAULT_OVERLAY_ITEMS
        cfg = self.ctx['cfg']
        cfg.overlay_items = list(DEFAULT_OVERLAY_ITEMS)
        cfg.save()
        for k, chk in self.chk_ov_items.items():
            chk.blockSignals(True)
            chk.setChecked(k in cfg.overlay_items)
            chk.blockSignals(False)
        ov = self._overlay_obj()
        if ov is not None:
            ov.reload_from_config()


# ================= 设备页 =================
class DevicePage(QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        head = QLabel('已支持设备')
        head.setObjectName('PageTitle')
        v.addWidget(head)

        card, _, cv = _card(None)
        row = QHBoxLayout()
        row.setSpacing(14)
        icon = _icon_box('❄')
        row.addWidget(icon, 0, Qt.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(4)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        n = QLabel('黑鲨风神Pro (BRB02)')
        n.setObjectName('RowTitle')
        name_row.addWidget(n)
        name_row.addWidget(_pill('内置设备', '#2f6df6'))
        name_row.addWidget(_pill('USB / 蓝牙 BLE', '#10b981'))
        name_row.addStretch(1)
        col.addLayout(name_row)
        d = QLabel('通道: USB (libusb 中断传输) · 蓝牙 BLE (AE41→AE04 透传)\n'
                   '能力: 转速读取 · 转速下发 · 曲线 · RGB 开关 · 固件版本')
        d.setObjectName('RowDesc')
        d.setWordWrap(True)
        col.addWidget(d)
        row.addLayout(col, 1)
        cv.addLayout(row)
        v.addWidget(card)
        experimental, _, ev = _card(None)
        row = QHBoxLayout()
        row.setSpacing(14)
        row.addWidget(_icon_box('❄'), 0, Qt.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(4)
        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        from brb02.brb03_protocol import DISPLAY_NAME
        name = QLabel(f'{DISPLAY_NAME} (BRB03)')
        name.setObjectName('RowTitle')
        name_row.addWidget(name)
        name_row.addWidget(_pill('标准版', '#2f6df6'))
        name_row.addWidget(_pill('USB / 蓝牙 BLE', '#10b981'))
        name_row.addStretch(1)
        col.addLayout(name_row)
        description = QLabel('风神 Pro 的标准版 · 无小屏幕 · 无扩展坞\n'
                             '工具箱适配进度：USB / 蓝牙实验适配；已对照补充抓包，本工具箱尚待真机验证。')
        description.setObjectName('RowDesc')
        description.setWordWrap(True)
        col.addWidget(description)
        row.addLayout(col, 1)
        ev.addLayout(row)
        hint = QLabel('与风神 Pro 共用首页连接与设置入口，默认自动识别 USB / 蓝牙机型。')
        hint.setObjectName('RowDesc')
        hint.setWordWrap(True)
        ev.addWidget(hint)
        v.addWidget(experimental)
        v.addStretch(1)

    def shutdown(self):
        pass

    def is_busy(self):
        return False


# ================= 关于页 =================
class AboutPage(QWidget):
    """关于页: 应用信息 + 检查更新 (GitHub Releases) + 项目链接 + FAQ + 运行日志 (v0.1.5)。"""

    _PILL_NEUTRAL = '#66758a'
    _PILL_NEW = '#10b981'
    _MIN_CHECK_INTERVAL = 60          # 检查防抖 (秒): 手别抖也别烧配额

    _FAQS = (
        ('为什么 CPU 温度显示 "--" 或 0°C?',
         'CPU 温度需要管理员权限 + PawnIO 驱动 (setup 版安装时已自动装好)。'
         'v0.1.16 起若驱动缺失, 页面顶部会显示橙色提示条, 点一下即可安装, '
         '装完重新打开工具箱生效 (无需重启电脑)。'
         'GPU 温度由显卡传感器或驱动提供，缺少有效读数时显示为 —。'),
        ('找不到散热器 / 连不上？',
         '先退出黑鲨装备箱。优先使用支持数据传输的 USB 线，有线与无线同时连接时优先 USB。'
         '蓝牙扫描不到时，先在 Windows「蓝牙和设备」中移除这台散热器的旧配对，再回工具箱点击连接。'),
        ('风神 Pro（BRB02）怎样重新连接蓝牙？',
         'BRB02 在可连接状态下一般会持续广播。退出官方软件并移除旧配对后，在工具箱选择蓝牙并重新扫描。'
         '如提示记忆地址与机型不符，重新扫描识别风神 Pro。'),
        ('风神（BRB03）开机后什么时候扫描蓝牙？',
         'BRB03 的新连接广播在刚通电或重启后出现。重新通电或重启散热器，看到灯效闪烁后立即在工具箱扫描。'
         '换电脑前先断开原电脑的蓝牙连接。如需清除散热器的配对记录，可按说明书长按按键 7 秒。'),
        ('图片上传按钮是灰的?',
         '图片上传仅支持 USB 连接 (蓝牙通道已禁用图传), 且需要先连接设备并选择图片。'),
        ('升级会丢失配置吗?',
         '不会。配置和上次选图保存在 %APPDATA%\\Brb02Toolbox, 升级/重装都不受影响。'
         'setup 覆盖安装时会自动关闭正在运行的旧版本。'),
        ('屏幕上的内容怎么换?',
         '连接后默认显示信息卡 (CPU/GPU 型号 + 日期); 在「屏幕」页上传任意图片即可替换, '
         '随时点「恢复信息卡」切回。'),
        ('检查更新提示 403 / 限流?',
         'GitHub 对未登录请求限制为每 IP 每小时 60 次, 挂代理时共享出口 IP 更容易用完。'
         '「正式版」通道不走该接口 (无配额); 「预发布」通道仍走 API, 遇到就等几分钟再试。'),
    )

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.dark = ctx.get('dark', False)
        from brb02 import update_check as _uc
        from brb02.update_check import AssetDownloader, UpdateChecker
        self._uc = _uc
        self._release = None            # 最近一次检查到的 release 摘要
        self._checking = False
        self._last_check_ts = 0.0

        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        # --- 行 1: 关于卡 + 项目链接卡 ---
        row1 = QHBoxLayout()
        row1.setSpacing(16)

        card, _, cv = _card('关于 Alp 工具箱')
        head = QHBoxLayout()
        icon = QLabel()
        icon.setFixedSize(72, 72)
        icon.setPixmap(self._app_icon_pixmap())
        head.addWidget(icon)
        head.addSpacing(12)
        hcol = QVBoxLayout()
        name = QLabel('Alp 工具箱')
        name.setStyleSheet('font-size:22px; font-weight:800; background:transparent;')
        hcol.addWidget(name)
        desc = QLabel('风神 Pro（BRB02）与风神（BRB03） · USB / 蓝牙 BLE')
        desc.setWordWrap(True)
        desc.setObjectName('CardHint')
        hcol.addWidget(desc)
        build_label = QLabel(BUILD_LABEL)
        build_label.setObjectName('CardHint')
        hcol.addWidget(build_label)
        head.addLayout(hcol, 1)
        cv.addLayout(head)

        chips = QHBoxLayout()
        chips.setSpacing(8)
        chips.addWidget(_pill(f'当前 v{APP_VERSION}', self._PILL_NEUTRAL))
        self.pill_latest = _pill('最新 —', self._PILL_NEUTRAL)
        chips.addWidget(self.pill_latest)
        chips.addStretch(1)
        cv.addLayout(chips)

        channel = QHBoxLayout()
        channel.addWidget(QLabel('更新通道'))
        self.cmb_channel = QComboBox()
        self.cmb_channel.addItems(['正式版', '预发布'])
        self.cmb_channel.currentIndexChanged.connect(self._on_channel_changed)
        channel.addWidget(self.cmb_channel)
        channel.addStretch(1)
        cv.addLayout(channel)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.b_install = QPushButton('下载并安装')
        self.b_install.setEnabled(False)
        self.b_install.clicked.connect(self._install_update)
        self.b_check = QPushButton('⟳ 检查更新')
        self.b_check.clicked.connect(self._check_update)
        self.b_open = QPushButton('打开发布页')
        self.b_open.clicked.connect(self._open_releases)
        if ctx.get('simulated'):
            for control in (self.b_check, self.b_open, self.cmb_channel):
                control.setEnabled(False)
        btns.addWidget(self.b_install)
        btns.addWidget(self.b_check)
        btns.addWidget(self.b_open)
        btns.addStretch(1)
        cv.addLayout(btns)

        self.lbl_update_hint = QLabel('检查更新只读取 GitHub Releases 公开信息, 不上传任何本机数据。')
        self.lbl_update_hint.setObjectName('CardHint')
        self.lbl_update_hint.setWordWrap(True)
        cv.addWidget(self.lbl_update_hint)
        row1.addWidget(card, 3)

        links, _, lv2 = _card('项目链接')
        self._add_link_row(
            lv2, '🚀', '开源仓库',
            _uc.REPO_URL)
        self._add_copy_row(lv2, '💬', 'QQ 交流群', '1071985211', '点击复制群号')
        self._add_copy_row(lv2, '👤', '作者', '苏晓沉 (StarSinking)', '点击复制')
        links_hint = QLabel('新版本发布与问题反馈都在 GitHub; 本页底部可复制运行日志 / 导出诊断包。')
        links_hint.setObjectName('CardHint')
        links_hint.setWordWrap(True)
        lv2.addWidget(links_hint)
        row1.addWidget(links, 2)
        v.addLayout(row1)

        # --- 运行架构与后台进程 (Beta v7 低内存三角色架构) ---
        proc_card, _, pv = _card(
            '运行架构与后台进程',
            '任务管理器显示三个英文角色名 · 浮窗关闭时，关窗释放控制面板内存',
        )
        self._runtime_role_labels = {}
        role_specs = (
            ('engine', 'Alp Cooler Engine', '散热器主引擎 · 独占 USB/BLE 会话、风扇曲线、灯效与原生托盘'),
            ('sensor', 'Alp Sensor Monitor', '独立硬件遥测 · 隔离 LHM/.NET CLR 与独显休眠保护'),
            ('panel', 'Alp Control Panel', '按需图形控制面板 · 使用浮窗时关窗会保留面板进程'),
        )
        for role_key, role_title, role_desc in role_specs:
            rrow = QHBoxLayout()
            rrow.setSpacing(10)
            left = QVBoxLayout()
            left.setSpacing(2)
            t_lbl = QLabel(role_title)
            t_lbl.setStyleSheet('font-size:13px; font-weight:700; background:transparent;')
            d_lbl = QLabel(role_desc)
            d_lbl.setObjectName('CardHint')
            d_lbl.setWordWrap(True)
            left.addWidget(t_lbl)
            left.addWidget(d_lbl)
            rrow.addLayout(left, 1)
            stat_lbl = _pill('单进程兼容', self._PILL_NEUTRAL)
            rrow.addWidget(stat_lbl)
            self._runtime_role_labels[role_key] = stat_lbl
            pv.addLayout(rrow)

        gpu_row = QHBoxLayout()
        gpu_row.setSpacing(10)
        gpu_row.addWidget(QLabel('独显休眠保护 (dGPU Sleep Guard)'))
        self.cmb_gpu_guard = QComboBox()
        self.cmb_gpu_guard.addItem('自动休眠保护（推荐）', 'auto')
        self.cmb_gpu_guard.addItem('始终读取独显温度', 'always')
        self.cmb_gpu_guard.addItem('不读取独显（曲线自动回退 CPU）', 'never')
        self._syncing_gpu_guard = False
        cfg_obj = ctx.get('cfg')
        cur_mode = str(getattr(cfg_obj, 'gpu_read_mode', 'auto') or 'auto')
        idx = max(0, self.cmb_gpu_guard.findData(cur_mode))
        self.cmb_gpu_guard.setCurrentIndex(idx)
        self.cmb_gpu_guard.currentIndexChanged.connect(self._on_gpu_guard_changed)
        gpu_row.addWidget(self.cmb_gpu_guard)
        self.lbl_gpu_guard_state = QLabel('策略就绪')
        self.lbl_gpu_guard_state.setObjectName('CardHint')
        gpu_row.addWidget(self.lbl_gpu_guard_state)
        gpu_row.addStretch(1)
        pv.addLayout(gpu_row)
        v.addWidget(proc_card)

        # --- 常见问题 ---
        faq, _, fv = _card('常见问题解答')
        for q, a in self._FAQS:
            ql = QLabel(q)
            ql.setStyleSheet('font-size:13px; font-weight:700; background:transparent;')
            ql.setWordWrap(True)
            fv.addWidget(ql)
            al = QLabel(a)
            al.setObjectName('CardHint')
            al.setWordWrap(True)
            fv.addWidget(al)
        v.addWidget(faq)

        # --- 运行日志 (方便反馈问题) ---
        logcard, _, lv = _card('运行日志', '程序异常与连接事件 · 反馈问题时请点击"复制全部"发给开发者')
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(240)
        self.log_view.setStyleSheet(
            'font-family: "Cascadia Mono", Consolas, monospace; font-size: 11px;'
            ' background: rgba(127,127,127,0.05); border: none; border-radius: 10px;')
        lv.addWidget(self.log_view)
        brow = QHBoxLayout()
        self.b_copy_log = CopyButton('复制全部')
        self.b_copy_log.set_dark(self.dark, getattr(ctx.get('cfg'), 'appearance_accent', None))
        self.b_copy_log.clicked.connect(self._copy_log)
        b_diag = QPushButton('导出诊断包')
        b_diag.clicked.connect(self._export_diag)
        if ctx.get('simulated'):
            b_diag.setEnabled(False)
            b_diag.setToolTip('模拟记录可通过「复制全部」复制。')
        b_clear = QPushButton('清空')
        b_clear.clicked.connect(self._clear_log)
        brow.addWidget(self.b_copy_log)
        brow.addWidget(b_diag)
        brow.addWidget(b_clear)
        brow.addStretch(1)
        lv.addLayout(brow)
        v.addWidget(logcard, 1)

        self._log_version = -1
        self.log_timer = QTimer(self)
        self.log_timer.timeout.connect(self._refresh_log)
        self.log_timer.start(1000)

        # --- 更新器 (QtNetwork 异步, 不阻塞 UI) ---
        self._checker = UpdateChecker(self)
        self._checker.done.connect(self._on_release)
        self._checker.fail.connect(self._on_check_fail)
        self._downloader = AssetDownloader(self)
        self._downloader.progress.connect(self._on_dl_progress)
        self._downloader.done.connect(self._on_dl_done)
        self._downloader.fail.connect(self._on_dl_fail)

        worker_obj = ctx.get('worker')
        if worker_obj is not None and getattr(worker_obj, 'runtime_status', None):
            self.update_runtime_status(worker_obj.runtime_status)

    def _on_gpu_guard_changed(self):
        if getattr(self, '_syncing_gpu_guard', False):
            return
        mode = self.cmb_gpu_guard.currentData() or 'auto'
        worker = self.ctx.get('worker')
        cfg = self.ctx.get('cfg')
        if cfg is not None:
            previous_source = getattr(cfg, 'curve_source', None)
            cfg.gpu_read_mode = mode
            if hasattr(cfg, '_normalize'):
                cfg._normalize()
            if hasattr(cfg, 'save'):
                cfg.save()
            sync_gpu_guard(self.ctx, previous_source)
        if worker is not None and hasattr(worker, 'set_gpu_read_mode'):
            worker.set_gpu_read_mode(mode)

    def update_runtime_status(self, status: dict):
        if not isinstance(status, dict):
            return
        metrics = status.get('process_metrics') or {}
        state_map = {
            'active': '活跃读取中',
            'not_polled': '已跳过独显轮询（保护休眠）',
            'unavailable': '未检测到独显',
        }
        for key in ('engine', 'sensor', 'panel'):
            lbl = self._runtime_role_labels.get(key)
            if lbl is None:
                continue
            info = metrics.get(key) or {}
            pid = info.get('pid') or status.get(f'{key}_pid') or 0
            mem = info.get('mem') or {}
            if pid:
                mem_text = f' · WS {mem["working_mb"]:.1f} MB' if 'working_mb' in mem else ''
                extra = ''
                if key == 'sensor' and status.get('sensor_interval_ms'):
                    extra = f' · {status["sensor_interval_ms"] / 1000:.0f}s'
                self._set_pill(lbl, f'PID {pid}{mem_text}{extra}', self._PILL_NEW)
            else:
                self._set_pill(lbl, '未启动', self._PILL_NEUTRAL)
        mode = str(status.get('gpu_read_mode', 'auto') or 'auto')
        idx = self.cmb_gpu_guard.findData(mode)
        if idx >= 0 and self.cmb_gpu_guard.currentIndex() != idx:
            self._syncing_gpu_guard = True
            try:
                self.cmb_gpu_guard.setCurrentIndex(idx)
            finally:
                self._syncing_gpu_guard = False
        g_state = str(status.get('gpu_read_state', 'active') or 'active')
        if mode == 'never':
            state_map[GPU_STATE_NOT_POLLED] = '已关闭（不读取独显）'
        self.lbl_gpu_guard_state.setText(state_map.get(g_state, g_state))

    # ---- 外观 ----
    def _app_icon_pixmap(self) -> QPixmap:
        pm = QPixmap(72, 72)
        pm.fill(Qt.transparent)
        candidates = []
        meipass = getattr(sys, '_MEIPASS', '')
        if meipass:
            candidates.append(os.path.join(meipass, 'assets', 'app.ico'))
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        candidates.append(os.path.join(root, 'assets', 'app.ico'))
        for p in candidates:
            if os.path.isfile(p):
                ico = QPixmap(p)
                if not ico.isNull():
                    return ico.scaled(72, 72, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        from .widgets import draw_icon_pixmap
        return draw_icon_pixmap('fan', 72, '#ff4b26' if self.dark else '#2f6df6')

    @staticmethod
    def _set_pill(lbl: QLabel, text: str, color: str, bg_alpha=0.12):
        lbl.setText(text)
        lbl.setStyleSheet(
            f'color:{color}; background:rgba({int(color[1:3],16)},{int(color[3:5],16)},'
            f'{int(color[5:7],16)},{bg_alpha}); border-radius:11px; padding:3px 12px;')

    @staticmethod
    def _add_link_row(lay, icon: str, title: str, url: str):
        row = QHBoxLayout()
        cap = QLabel(f'{icon}  {title}')
        row.addWidget(cap)
        row.addStretch(1)
        val = QLabel(f'<a href="{url}">打开 GitHub</a>')
        val.setOpenExternalLinks(True)
        val.setToolTip(url)
        row.addWidget(val)
        lay.addLayout(row)

    def _add_copy_row(self, lay, icon: str, title: str, value: str, tip: str = ''):
        """行: 图标 + 标题 + 右侧值按钮 (点击复制到剪贴板)。"""
        row = QHBoxLayout()
        cap = QLabel(f'{icon}  {title}')
        row.addWidget(cap)
        row.addStretch(1)
        btn = QPushButton(value)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet('border: none; background: transparent; font-weight: 600;')
        if tip:
            btn.setToolTip(tip)
        btn.clicked.connect(lambda _checked=False, v=value: self._copy_value(v))
        row.addWidget(btn)
        lay.addLayout(row)

    def _copy_value(self, value: str):
        QApplication.clipboard().setText(value)
        btn = self.sender()
        if isinstance(btn, QPushButton):
            old = btn.text()
            btn.setText('已复制 ✓')
            QTimer.singleShot(1200, lambda: btn.setText(old))
        LOGBUF.write(f'[复制] 已复制: {value}')

    # ---- 更新检查 ----
    def _on_channel_changed(self, *_):
        self._release = None
        self.b_install.setEnabled(False)
        self.b_install.setText('下载并安装')
        self._set_pill(self.pill_latest, '最新 —', self._PILL_NEUTRAL)
        self.lbl_update_hint.setText('更新通道已切换, 点击「检查更新」。')

    def _mirror_settings(self) -> tuple[str, str]:
        cfg = self.ctx.get('cfg')
        if cfg is None:
            return 'direct', ''
        return (
            str(getattr(cfg, 'github_mirror', 'direct') or 'direct'),
            str(getattr(cfg, 'github_mirror_custom', '') or ''),
        )

    def _check_update(self):
        if self._checking:
            return
        now = time.time()
        if now - self._last_check_ts < self._MIN_CHECK_INTERVAL:
            wait = int(self._MIN_CHECK_INTERVAL - (now - self._last_check_ts)) + 1
            self.lbl_update_hint.setText(
                f'检查太频繁 —— GitHub 对未登录请求有限制, 请约 {wait} 秒后再试。')
            return
        self._last_check_ts = now
        self._checking = True
        self.b_check.setEnabled(False)
        self.b_check.setText('检查中…')
        mirror, custom = self._mirror_settings()
        using_mirror = bool(resolve_mirror_prefix(mirror, custom))
        self.lbl_update_hint.setText(
            '正在通过镜像加速源从 GitHub 获取最新版本…'
            if using_mirror else '正在从 GitHub 获取最新版本…'
        )
        self._checker.check(
            'stable' if self.cmb_channel.currentIndex() == 0 else 'pre',
            mirror=mirror,
            mirror_custom=custom,
        )

    def _on_release(self, rel):
        self._checking = False
        self.b_check.setEnabled(True)
        self.b_check.setText('⟳ 检查更新')
        if not rel:
            self._set_pill(self.pill_latest, '最新 —', self._PILL_NEUTRAL)
            self.lbl_update_hint.setText('GitHub 上还没有发布版本。')
            return
        self._release = rel
        newer = self._uc.is_newer(rel['version'], APP_VERSION)
        suffix = '（预发布）' if rel['prerelease'] else ''
        self._set_pill(self.pill_latest, f"最新 v{rel['version']}{suffix}",
                       self._PILL_NEW if newer else self._PILL_NEUTRAL)
        if newer and rel.get('setup'):
            self.b_install.setEnabled(True)
            self.lbl_update_hint.setText(
                f"发现新版本 v{rel['version']} —— 点击「下载并安装」, 下载完成后自动运行安装器。")
        elif newer:
            self.b_install.setEnabled(False)
            self.lbl_update_hint.setText(
                f"发现新版本 v{rel['version']} —— 未找到安装包附件, 请点「打开发布页」手动下载。")
        else:
            self.b_install.setEnabled(False)
            self.lbl_update_hint.setText('当前已是最新版本。')

    def _on_check_fail(self, msg):
        self._checking = False
        self.b_check.setEnabled(True)
        self.b_check.setText('⟳ 检查更新')
        self._set_pill(self.pill_latest, '最新 —', self._PILL_NEUTRAL)
        self.lbl_update_hint.setText(f'检查失败: {msg} —— 请确认网络后重试, 或点「打开发布页」。')
        LOGBUF.write(f'[更新] 检查失败: {msg}')

    def _install_update(self):
        rel = self._release
        if not rel or not rel.get('setup') or self.b_install.text().startswith('下载中'):
            return
        dest = os.path.join(tempfile.gettempdir(), rel['setup']['name'])
        self.b_install.setEnabled(False)
        self.b_install.setText('准备下载…')
        mirror, custom = self._mirror_settings()
        LOGBUF.write(f"[更新] 开始下载 v{rel['version']} 安装包…")
        self._downloader.download(rel['setup']['url'], dest,
                                  expect_size=rel['setup'].get('size') or 0,
                                  mirror=mirror,
                                  mirror_custom=custom)

    def _on_dl_progress(self, received: int, total: int):
        if total > 0:
            self.b_install.setText(f'下载中 {received * 100 // total}%')
        else:
            self.b_install.setText(f'下载中 {received // 1048576}MB…')

    def _on_dl_done(self, path: str):
        self.b_install.setEnabled(True)
        self.b_install.setText('重新下载')
        LOGBUF.write(f'[更新] 安装包已下载: {path}')
        try:
            os.startfile(path)     # 安装器自带 UAC 提权, 会自动关闭运行中的旧版本
            self.lbl_update_hint.setText('安装器已启动 —— 它会自动关闭本程序并完成升级。')
            LOGBUF.write('[更新] 已启动安装器。')
        except OSError as e:
            self.lbl_update_hint.setText(f'安装包已下载, 但启动失败: {e!r} —— 请手动运行 {path}')
            LOGBUF.write(f'[更新] 启动安装器失败: {e!r}')

    def _on_dl_fail(self, msg: str):
        self.b_install.setEnabled(True)
        self.b_install.setText('下载并安装')
        self.lbl_update_hint.setText(f'下载失败: {msg} —— 可点「打开发布页」手动下载。')
        LOGBUF.write(f'[更新] 下载失败: {msg}')

    def _open_releases(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        mirror, custom = self._mirror_settings()
        target = rewrite_github_url(self._uc.RELEASES_URL, mirror, custom)
        QDesktopServices.openUrl(QUrl(target))

    # ---- 运行日志 ----
    def _refresh_log(self):
        from brb02.logbuf import LOGBUF as _LB
        if _LB.version() != self._log_version:
            self._log_version = _LB.version()
            self.log_view.setPlainText(_LB.text())
            sb = self.log_view.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _copy_log(self):
        from brb02.logbuf import LOGBUF as _LB
        QApplication.clipboard().setText(_LB.text())
        self.b_copy_log.trigger_copied()

    def _default_diag_save_path(self) -> str:
        name = f'alp-diagnostics-{time.strftime("%Y%m%d-%H%M%S")}.zip'
        for loc in (
            QStandardPaths.StandardLocation.DesktopLocation,
            QStandardPaths.StandardLocation.DownloadLocation,
        ):
            base = QStandardPaths.writableLocation(loc)
            if base:
                return str(Path(base) / name)
        return str(Path.home() / name)

    def _export_diag(self):
        from PySide6.QtWidgets import QFileDialog
        default = self._default_diag_save_path()
        path, _ = QFileDialog.getSaveFileName(self, '导出诊断包', default, '诊断包 (*.zip)')
        if not path:
            return
        if not path.lower().endswith('.zip'):
            path = f'{path}.zip'
        try:
            from brb02.diagnostics import export_diagnostics
            extra = {}
            main = self.ctx.get('main')
            control = (getattr(main, 'pages', None) or {}).get('control')
            if control is not None:
                extra['autostart'] = {
                    'enabled': getattr(control, '_autostart_cache', None),
                    'minimizedPreference': self.ctx['cfg'].autostart_minimized,
                }
            ov = getattr(main, 'overlay', None) or self.ctx.get('overlay')
            if ov is not None:
                mon = getattr(ov, 'fps_monitor', None)
                if mon is not None:
                    try:
                        d = mon.diagnose()
                        extra['fpsMonitor'] = {k: v for k, v in d.items() if k != 'command'}
                        extra['fpsMonitorCommand'] = ' '.join(d.get('command') or [])
                    except Exception as e:
                        extra['fpsMonitor'] = {'error': repr(e)}
                cfg_d = self.ctx['cfg']
                try:
                    extra['overlay'] = {
                        'enabled': bool(getattr(cfg_d, 'overlay_enabled', False)),
                        'visible': bool(ov.isVisible()),
                        'geometry': [ov.x(), ov.y(), ov.width(), ov.height()],
                        'screen': list(ov.screen().geometry().getRect()) if ov.screen() else None,
                        'dpr': ov.devicePixelRatioF(),
                        'gameOnly': bool(getattr(cfg_d, 'overlay_game_only', False)),
                        'layout': getattr(cfg_d, 'overlay_layout', ''),
                        'occluded': bool(getattr(ov, '_occluded', False)),
                        'occludedBy': getattr(ov, '_occluded_by', ''),
                        # 2026-10-28: 把浮窗**实际算出来的行和值**一起带走 ——
                        # 用户反馈"风扇转速不显示"时, 靠这个就能分清是取数错还是绘制/裁剪错。
                        'rows': list(getattr(ov, '_rows', []) or []),
                        'metrics': {k: v for k, v in (getattr(ov, '_metrics', {}) or {}).items()
                                    if k in ('fps', 'fps1low', 'cpu_load', 'cpu_temp',
                                             'gpu_load', 'gpu_temp', 'fan_rpm', 'ram_pct')},
                        'fontSize': getattr(cfg_d, 'overlay_font_size', ''),
                        'fontColor': getattr(cfg_d, 'overlay_font_color', ''),
                    }
                except Exception as e:
                    extra['overlay'] = {'error': repr(e)}
            worker_obj = self.ctx['worker']
            if hasattr(worker_obj, 'export_diagnostics') and getattr(worker_obj, '_send_fn', None) is not None:
                out = worker_obj.export_diagnostics(path, extra=extra)
            else:
                out = export_diagnostics(self.ctx['cfg'], worker_obj,
                                         LOGBUF.text(), path, extra=extra)
            LOGBUF.write(f'[诊断] 已导出: {out}')
            QMessageBox.information(self, '诊断包已导出', f'已保存到：\n{out}')
        except Exception as e:
            LOGBUF.write(f'[诊断] 导出失败: {e!r}')
            QMessageBox.warning(
                self,
                '诊断包导出失败',
                f'无法保存诊断包：{e}\n\n请改选桌面或下载目录后重试。',
            )

    def _clear_log(self):
        from brb02.logbuf import LOGBUF as _LB
        _LB.clear()
        worker_obj = self.ctx.get('worker')
        if worker_obj is not None and hasattr(worker_obj, 'clear_engine_logs'):
            worker_obj.clear_engine_logs()


# ================= 屏幕图片页 =================
# 设备方向标定 (2026-10-04 设备侧 v3.13 看屏定案: 恒等, 无翻转)。
# 同时作用于 **预览** 与 **上传画布**: 预览 = 设备实际显示效果; 上传按同向翻转 → 所见即所得。
FLIP_H = False      # 水平翻转 (左右镜像)
FLIP_V = False      # 垂直翻转 (上下镜像)
SCREEN_W, SCREEN_H = 428, 142          # 设备画布 (与 screen_upload.CANVAS_W/H 一致)
IMG_FILTER = '图片 (*.png *.jpg *.jpeg *.bmp *.webp)'
IMG_EXTS = ('.png', '.jpg', '.jpeg', '.bmp', '.webp')   # 拖入白名单 (与 IMG_FILTER 一致)

_FIT_STRETCH = '拉伸铺满 (不裁边; 比例不符会轻微形变)'
_FIT_COVER = '等比裁边 (不形变; 居中裁掉超出部分)'


# 参数选项 (0.1.8, 官方"参数选项"同款): key → (显示标签, 槽位值样式)
PARAM_LABELS = [
    ('cpu_temp', 'CPU 温度', 'CPU ℃'),
    ('gpu_temp', 'GPU 温度', 'GPU ℃'),
    ('cpu_load', 'CPU 负载', 'CPU /%'),
    ('gpu_load', 'GPU 负载', 'GPU /%'),
    ('fan_rpm',  '风扇转速', 'RPM'),
    ('disk',     '磁盘占用率', 'DSK /%'),
    ('ram',      '运行使用率', 'RAM /%'),
    ('time',     '时间', 'PM'),
]


def _cover_with_zoom_pan(img: QImage, zoom: int, pan_x: int, pan_y: int) -> QImage:
    """cover + 缩放/平移预览 (与 screen_upload.qimage_to_rgb565_be 共用 cover_crop_rect)。"""
    if img.isNull():
        return img
    from brb02.screen_upload import cover_crop_rect
    sx, sy, cw, ch = cover_crop_rect(img.width(), img.height(), SCREEN_W, SCREEN_H, zoom, pan_x, pan_y)
    return img.copy(sx, sy, cw, ch).scaled(
        SCREEN_W, SCREEN_H, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def fit_image(img: QImage, fit: str) -> QImage:
    """把任意图变成 428×142 画布预览 (与上传画布同一规则)。

    stretch = 拉伸铺满; cover = 等比放大到覆盖画布后居中裁边。
    """
    if img.isNull():
        return img
    if fit == 'cover':
        s = img.scaled(SCREEN_W, SCREEN_H, Qt.KeepAspectRatioByExpanding,
                       Qt.SmoothTransformation)
        x = max(0, (s.width() - SCREEN_W) // 2)
        y = max(0, (s.height() - SCREEN_H) // 2)
        return s.copy(x, y, SCREEN_W, SCREEN_H)
    return img.scaled(SCREEN_W, SCREEN_H, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


class ScreenPage(QWidget):
    """屏幕图片页: 选图/拖入 (PNG/JPG) → 预览 (428:142) → 上传到散热器屏幕。"""
    _lcdSwitchFetched = Signal(object)

    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.cfg = ctx['cfg']
        self._path = None
        self._img_valid = False       # 预览可解码才允许上传 (默认无效, 防坏图混入)
        self._lcd_fetch_inflight = False
        self._lcd_generation = 0
        self._lcdSwitchFetched.connect(self._lcd_fetched)
        self._busy = False
        self._restore_pending = False
        self.setAcceptDrops(True)

        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 6)
        v.setSpacing(16)

        head = QLabel('屏幕图片')
        head.setObjectName('PageTitle')
        v.addWidget(head)

        card, _, cv = _card(
            '上传图片',
            '选择或拖入 PNG / JPG → 预览 (428:142) → 上传到散热器屏幕。'
            '整程约 16 秒, 期间风扇控制暂停, 请勿拔线或操作设备。\n'
            '默认屏幕显示信息卡 (CPU/GPU 型号 + 日期, 连接时自动更新); '
            '手动上传后屏幕保持你的图片, 可随时点「恢复信息卡」切回。'
            '图片上传仅支持 USB 连接 (蓝牙通道被硬性禁用)。')

        self.preview = QLabel('将图片拖到这里, 或点击"选择图片"')
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setFixedSize(SCREEN_W, SCREEN_H)
        self.preview.setStyleSheet(
            'background: rgba(127,127,127,0.10); border: 1px dashed rgba(127,127,127,0.45);'
            ' border-radius: 12px; color: #98a2b3;')
        cv.addWidget(self.preview, 0, Qt.AlignHCenter)

        fit_row = QHBoxLayout()
        fit_row.setSpacing(10)
        fit_row.addWidget(QLabel('缩放方式'))
        self.fit_combo = QComboBox()
        self.fit_combo.addItem(_FIT_STRETCH, 'stretch')
        self.fit_combo.addItem(_FIT_COVER, 'cover')
        self.fit_combo.setMinimumWidth(330)
        self.fit_combo.setToolTip('图片比例与屏幕 (428:142) 不符时的处理方式')
        self.fit_combo.setCurrentIndex(max(0, self.fit_combo.findData(
            getattr(self.cfg, 'image_fit', 'stretch'))))
        self.fit_combo.currentIndexChanged.connect(self._on_fit_changed)
        fit_row.addWidget(self.fit_combo)
        fit_row.addStretch(1)
        cv.addLayout(fit_row)

        # 「上传稳定模式」已于 v0.1.18 移除 (2026-10-24 实机定案): 0xC6 流控模式要求每包
        # 等设备回 C6 才发下一块, 而本设备会在任意位置 (实测 333/948/953/992/1077/1376 块)
        # 突然停止回 C6 ⇒ 每次都卡在半途, 一次都没成功过; 节拍模式同机连续 3 次成功
        # (19~21s/张)。现在固定节拍, 失败只放慢节拍重传, 不再让用户选。

        # 缩放/平移 (0.1.8, cover 模式生效; PIut02 同款交互)
        zoom_card, _, zv = _card('缩放与位置', '“cover 裁边”模式下可放大 100~400% 并平移画面, 实时预览与上传同源。')
        zrow = QHBoxLayout()
        zrow.setSpacing(10)
        zrow.addWidget(QLabel('缩放'))
        self.sld_zoom = QSlider(Qt.Horizontal)
        self.sld_zoom.setRange(100, 400)
        self.sld_zoom.setValue(100)
        self.sld_zoom.valueChanged.connect(self._zoom_pan_changed)
        zrow.addWidget(self.sld_zoom, 1)
        self.lbl_zoom = QLabel('100%')
        self.lbl_zoom.setObjectName('StatVal')
        zrow.addWidget(self.lbl_zoom)
        zv.addLayout(zrow)
        prow2 = QHBoxLayout()
        prow2.setSpacing(10)
        prow2.addWidget(QLabel('水平位置'))
        self.sld_panx = QSlider(Qt.Horizontal)
        self.sld_panx.setRange(-100, 100)
        self.sld_panx.setValue(0)
        self.sld_panx.valueChanged.connect(self._zoom_pan_changed)
        prow2.addWidget(self.sld_panx, 1)
        prow2.addWidget(QLabel('垂直位置'))
        self.sld_pany = QSlider(Qt.Horizontal)
        self.sld_pany.setRange(-100, 100)
        self.sld_pany.setValue(0)
        self.sld_pany.valueChanged.connect(self._zoom_pan_changed)
        prow2.addWidget(self.sld_pany, 1)
        zv.addLayout(prow2)
        self.lbl_zoom_hint = QLabel('')
        self.lbl_zoom_hint.setObjectName('CardHint')
        self.lbl_zoom_hint.setWordWrap(True)
        zv.addWidget(self.lbl_zoom_hint)
        self._sync_zoom_enabled()            # 放在提示标签之后: 初始为 stretch 时也要出提示
        v.addWidget(zoom_card)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.btn_pick = QPushButton('选择图片')
        self.btn_pick.clicked.connect(self._pick)
        self.btn_up = QPushButton('上传到屏幕')
        self.btn_up.clicked.connect(self._upload)
        self.btn_up.setEnabled(False)
        self.btn_cancel = QPushButton('取消')
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_cancel.setEnabled(False)
        self.btn_card = QPushButton('恢复信息卡')
        self.btn_card.clicked.connect(self._restore_card)
        self.btn_card.setToolTip('切回默认信息卡 (CPU/GPU 型号 + 日期), 已连接时立即上屏')
        self.btn_read = QPushButton('备份当前屏图')
        self.btn_read.clicked.connect(self._read_screen)
        self.btn_read.setToolTip('从散热器读回当前显示的图片并存为 PNG (约几十秒, USB)')
        row.addWidget(self.btn_pick)
        row.addWidget(self.btn_up)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_card)
        row.addWidget(self.btn_read)
        row.addStretch(1)
        cv.addLayout(row)

        self.bar = QProgressBar()
        self.bar.setRange(0, 2096)
        self.bar.setValue(0)
        self.bar.setFormat('%v / %m 帧')
        cv.addWidget(self.bar)

        self.result = QLabel('')
        self.result.setObjectName('CardHint')
        self.result.setWordWrap(True)
        cv.addWidget(self.result)
        self.fit_banner = QWidget()
        banner = QVBoxLayout(self.fit_banner)
        tip = QLabel('自定义图片已上屏。当前『主机 19 点智能变频』会随温度变化反复切回参数页，'
                     '建议切换为『板载四点曲线』保持图片常驻')
        tip.setWordWrap(True)
        banner.addWidget(tip)
        actions = QHBoxLayout()
        self.fit_button = QPushButton('一键拟合为板载四点曲线并启用')
        self.fit_button.clicked.connect(self._fit_onboard)
        self.dismiss_fit = QPushButton('暂不切换')
        self.dismiss_fit.clicked.connect(self.fit_banner.hide)
        actions.addWidget(self.fit_button)
        actions.addWidget(self.dismiss_fit)
        banner.addLayout(actions)
        self.fit_banner.hide()
        cv.addWidget(self.fit_banner)
        v.addWidget(card)

        # --- 屏幕开关 (0xC0/0xC1, 0.1.9): 关屏省电; 官方启动也会 off→on 强制重绘 ---
        sw_card, _, sv = _card(
            '屏幕设置与参数页',
            '关闭后散热器屏幕熄灭, 风扇与灯效不受影响; 状态设备侧持久化 (拔电不丢)。'
            '写入后用 0xC1 回读确认 —— 设备对每条命令都会回 ACK, 但一律以回读为准。')
        self.tgl_screen = Toggle(True)
        self.tgl_screen.toggled = self._screen_switch_changed
        sv.addWidget(_setting_row('屏幕显示', '关掉可省电 / 防烧屏; 信息卡与自定义图片会一起熄灭',
                                  '🖥️', self.tgl_screen))
        self.lbl_screen = QLabel('状态未知 (未连接)')
        self.lbl_screen.setObjectName('CardHint')
        sv.addWidget(self.lbl_screen)
        self.tgl_param_push = Toggle(bool(getattr(self.cfg, 'screen_param_push', True)))
        self.tgl_param_push.toggled = self._param_push_changed
        sv.addWidget(_setting_row(
            '实时温度参数页（0x07）',
            '每秒刷新温度和时间，上传图片后保留此设置。板载曲线需要持续接收温度，关闭后仍会喂温。',
            '🌡️', self.tgl_param_push))
        self.tgl_cards = Toggle(getattr(self.cfg, 'screen_cards', True))
        self.tgl_cards.toggled = self._cards_toggled
        sv.addWidget(_setting_row(
            '情境卡片',
            '全屏游戏时切游戏卡；≥85°C 推警报卡；关闭则恒显信息卡',
            '🃏', self.tgl_cards))
        self.tgl_card_auto = Toggle(getattr(self.cfg, 'screen_card_auto', True))
        self.tgl_card_auto.toggled = self._card_auto_toggled
        sv.addWidget(_setting_row(
            '自动上屏',
            '连接时自动恢复信息卡或上次上传的图片；关闭后仅手动更新屏幕',
            '🪪', self.tgl_card_auto))
        self.btn_param = QPushButton('参数页显示…')
        self.btn_param.clicked.connect(self._param_options)
        self.btn_param.setToolTip('自定义散热器参数页三格显示的参数与左右顺序 (官方同款协议)')
        sv.addWidget(_setting_row('参数页显示', '三格各选一项参数 (左→右), 保存后推送到散热器屏幕', '📺', self.btn_param))
        n = int(getattr(self.cfg, 'screen_upload_count', 0) or 0)
        self.lbl_wear = QLabel()
        self._on_upload_count(n)
        self.lbl_wear.setObjectName('CardHint')
        self.lbl_wear.setWordWrap(True)
        sv.addWidget(self.lbl_wear)
        if hasattr(getattr(ctx['worker'], 'uploadCountChanged', None), 'connect'):
            ctx['worker'].uploadCountChanged.connect(self._on_upload_count)
        v.addWidget(sw_card)

        # --- 官方历史图片 (0.1.9): 读官方软件的画布缓存, 零转换直传 ---
        self.hist_list = None
        hist_bins = [] if ctx.get('simulated') else self._scan_history_bins()
        if hist_bins:
            card2, _, hv2 = _card(
                '历史图片',
                '官方软件 (黑鲨装备箱) 缓存过的屏幕图片, 点击选中后直接上传 (格式互认, 零转换)。')
            self.hist_list = QListWidget()
            self.hist_list.setViewMode(QListWidget.IconMode)
            self.hist_list.setIconSize(QSize(128, 42))
            self.hist_list.setResizeMode(QListWidget.Adjust)
            self.hist_list.setSpacing(8)
            self.hist_list.setFixedHeight(96)
            self.hist_list.itemClicked.connect(self._hist_clicked)
            for path, ts in hist_bins:
                img = self._load_canvas_bin(path)
                if img.isNull():
                    continue
                import datetime
                when = datetime.datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')
                item = QListWidgetItem(QIcon(QPixmap.fromImage(img)), when)
                item.setData(Qt.UserRole, path)
                item.setToolTip(os.path.basename(path) + '  ' + when)
                self.hist_list.addItem(item)
            hv2.addWidget(self.hist_list)
            v.addWidget(card2)
        v.addStretch(1)

        w = ctx['worker']
        w.uploadProgress.connect(self._on_progress)
        w.uploadFinished.connect(self._on_finished)
        w.connectionChanged.connect(self._on_conn_changed)
        w.screenReadFinished.connect(self._on_read_finished)
        self._sync_buttons()

        last = getattr(self.cfg, 'last_image_path', '') or ''
        if last and os.path.isfile(last):
            self._set_path(last, remember=False)     # 恢复上次选图

        self._request_lcd_switch_refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self._request_lcd_switch_refresh()

    def _cards_toggled(self, on):
        cfg = self.ctx['cfg']
        cfg.screen_cards = on
        cfg.save()

    def _card_auto_toggled(self, on):
        cfg = self.ctx['cfg']
        cfg.screen_card_auto = on
        cfg.save()

    def _param_options(self):
        from PySide6.QtWidgets import QDialog, QDialogButtonBox
        from ..protocol import LCD_PARAM_DEFS
        cfg = self.ctx['cfg']
        cur = [int(i) for i in (getattr(cfg, 'param_page_ids', None) or [0, 1, 7])][:3]
        dlg = QDialog(self)
        dlg.setWindowTitle('参数页显示')
        v = QVBoxLayout(dlg)
        title = QLabel('参数页显示')
        title.setObjectName('PageTitle')
        title.setAlignment(Qt.AlignCenter)
        v.addWidget(title)
        hint = QLabel('三格各选一项参数, 左→右即屏幕从左到右 (最多 3 项)')
        hint.setObjectName('CardHint')
        v.addWidget(hint)
        combos = []
        for gi, cur_id in enumerate(cur):
            row = QHBoxLayout()
            row.addWidget(QLabel(f'第 {gi + 1} 格'))
            cmb = QComboBox()
            for pid, name in LCD_PARAM_DEFS:
                cmb.addItem(name, pid)
            cmb.setCurrentIndex(max(0, cmb.findData(cur_id)))
            row.addWidget(cmb)
            v.addLayout(row)
            combos.append(cmb)

        # 从设备读取当前布局 (0xC3 = 0xC2 的读回对; 固件 FUN_1b496 实证)
        rd_row = QHBoxLayout()
        btn_read = QPushButton('从设备读取当前布局')
        btn_read.setToolTip('读取散热器当前参数页布局 (0xC3 读回), 填入上方三格')
        lbl_read = QLabel('')
        lbl_read.setObjectName('CardHint')
        rd_row.addWidget(btn_read)
        rd_row.addWidget(lbl_read, 1)
        v.addLayout(rd_row)

        def _do_read():
            try:
                rb = self.ctx['worker'].read_param_page_layout()
            except Exception:
                rb = None
            if not rb or not rb.get('items'):
                lbl_read.setText('读取失败 (未连接或无应答)')
                return
            ids = [it[0] for it in rb['items']]
            for cmb, pid in zip(combos, ids):
                idx = cmb.findData(pid)
                if idx >= 0:
                    cmb.setCurrentIndex(idx)
            names = ' / '.join(dict(LCD_PARAM_DEFS).get(p, f'id{p}') for p in ids)
            lbl_read.setText(f'设备当前: {names}')
        btn_read.clicked.connect(_do_read)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        # 手册 §4: 对话框开 ease-out / 关 ease-in 各 150ms。
        # 必须经 fader.close 走淡出 —— 直接连 dlg.accept 会在动画开始前就 done+hide。
        from . import motion
        fader = motion.dialog_fade(dlg)
        bb.accepted.connect(lambda: fader.close(QDialog.Accepted))
        bb.rejected.connect(lambda: fader.close(QDialog.Rejected))
        v.addWidget(bb)
        if dlg.exec() == QDialog.Accepted:
            cfg.param_page_ids = [c.currentData() for c in combos]
            cfg.save()
            try:
                self.ctx['worker'].send_param_page_config()
            except Exception:
                pass

    def _on_upload_count(self, n):
        try:
            self.lbl_wear.setText(
                f'📊 屏幕闪存已上屏 {int(n)} 次' +
                (f' ≈ 寿命消耗 {int(n) / 10.0:.1f}% (按 10 万次擦写/页 估算)' if n else ''))
        except Exception:
            pass

    # ---- 选择 / 拖入 ----
    @property
    def _fit(self) -> str:
        return self.fit_combo.currentData() or 'stretch'

    def _set_path(self, path: str, remember: bool = True):
        self._path = path
        self._render_preview()
        self.bar.setValue(0)
        self.result.setText('')
        if remember:
            try:
                self.cfg.last_image_path = path
                self.cfg.save()
            except Exception:
                pass
        self._sync_buttons()

    @staticmethod
    def _scan_history_bins():
        """官方画布缓存目录 → [(path, mtime)] 按时间倒序 (无目录返回空)。"""
        d = r'C:\ProgramData\BlackSharkEquipmentBox\Brb02Image'
        try:
            if not os.path.isdir(d):
                return []
            out = []
            for name in os.listdir(d):
                if name.lower().endswith('.bin'):
                    p = os.path.join(d, name)
                    try:
                        if os.path.getsize(p) == SCREEN_W * SCREEN_H * 2:
                            out.append((p, os.path.getmtime(p)))
                    except OSError:
                        pass
            out.sort(key=lambda x: -x[1])
            return out[:24]                  # 最多 24 张 (UI 密度)
        except Exception:
            return []

    def _hist_clicked(self, item):
        path = item.data(Qt.UserRole)
        if path:
            self._set_path(path)             # .bin 直传通道, fit 无效但预览原样

    def _pick(self):
        from PySide6.QtWidgets import QFileDialog
        start = os.path.dirname(self._path) if self._path else ''
        path, _ = QFileDialog.getOpenFileName(self, '选择图片', start, IMG_FILTER)
        if path:
            self._set_path(path)

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls() and any(
                u.isLocalFile()
                and os.path.splitext(u.toLocalFile())[1].lower() in IMG_EXTS
                for u in ev.mimeData().urls()):
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dropEvent(self, ev):
        for u in ev.mimeData().urls():
            if u.isLocalFile():
                path = u.toLocalFile()
                # 只接受图片扩展名的本地文件 (拖入 .exe/.zip 等一律忽略)
                if os.path.splitext(path)[1].lower() in IMG_EXTS:
                    self._set_path(path)
                    ev.acceptProposedAction()
                    return

    # ---- 预览 ----
    @staticmethod
    def _load_canvas_bin(path: str) -> QImage:
        """官方缓存画布 (121,552B RGB565 **大端**) → QImage。

        ⚠️ Format_RGB16 是小端解读 —— 必须先 byteswap, 否则每像素通道错乱 (花屏)。"""
        try:
            with open(path, 'rb') as stream:
                data = stream.read()
        except Exception:
            return QImage()
        if len(data) != SCREEN_W * SCREEN_H * 2:
            return QImage()
        import array
        a = array.array('H', data)
        a.byteswap()                         # BE → LE (Qt Format_RGB16 期望小端)
        buf = a.tobytes()                    # ⚠️ 必须保活到 copy(): QImage 不拷贝数据,
        img = QImage(buf, SCREEN_W, SCREEN_H, SCREEN_W * 2,   # 临时对象回收 = 悬挂指针 UB
                     QImage.Format_RGB16)
        return img.copy()                    # copy 深拷贝后 buf 才可释放

    def _render_preview(self):
        if self._path and self._path.lower().endswith('.bin'):
            img = self._load_canvas_bin(self._path)
        else:
            img = QImage(self._path) if self._path else QImage()
        if not img.isNull() and self._fit == 'cover':
            zoom, px, py = self._zoom_pan_values()
            img = _cover_with_zoom_pan(img, zoom, px, py)
        self._img_valid = not img.isNull()   # 解码失败 → 置无效, _sync_buttons 据此禁上传
        if img.isNull():
            self.preview.setPixmap(QPixmap())
            self.preview.setText('无法解码该图片 (请用 PNG/JPG)')
            return
        img = fit_image(img, self._fit)
        if FLIP_H or FLIP_V:
            img = img.mirrored(FLIP_H, FLIP_V)
        self.preview.setText('')
        self.preview.setPixmap(QPixmap.fromImage(img))

    def _zoom_pan_values(self):
        return (self.sld_zoom.value(), self.sld_panx.value(), self.sld_pany.value())

    def _zoom_pan_changed(self, *_):
        if not hasattr(self, 'sld_pany'):    # 构造期控件未齐 (setValue 触发)
            return
        self.lbl_zoom.setText(f'{self.sld_zoom.value()}%')
        en = self._fit == 'cover'
        for s in (self.sld_zoom, self.sld_panx, self.sld_pany):
            s.setEnabled(en)
        self._render_preview()

    def _sync_zoom_enabled(self):
        """缩放/平移**仅在「等比裁边」(cover) 下生效** —— 拉伸铺满时三个滑条禁用, 并给出原因。

        ⚠️ 2026-10-08 修复: 此前只禁用不解释, 用户看到滑条"滑不动"以为是坏了;
        且 QSS 缺 `:disabled` 规则 ⇒ 禁用态仍是主色蓝, 看起来像可用 (用户截图)。
        """
        en = self._fit == 'cover'
        for s in (self.sld_zoom, self.sld_panx, self.sld_pany):
            s.setEnabled(en)
        if hasattr(self, 'lbl_zoom_hint'):
            self.lbl_zoom_hint.setText(
                '' if en else
                '⚠️ 当前是「拉伸铺满」—— 缩放与平移只在「等比裁边」模式下生效。'
                '要放大/移动画面, 请在下方"缩放方式"里切到等比裁边。')

    def _stable_changed(self, on):
        """已废弃 (v0.1.18): 「上传稳定模式」开关已移除, 固定走节拍模式。
        保留空实现仅为兼容旧配置里的 upload_stable 字段 (不再被读取)。"""
        self.cfg.upload_stable = False

    def _on_fit_changed(self, _idx):
        try:
            self.cfg.image_fit = self._fit
            self.cfg.save()
        except Exception:
            pass
        self._sync_zoom_enabled()            # 切 cover 启用缩放/平移, 切回禁用 (自检③)
        if self._path:
            self._render_preview()

    # ---- 上传 ----
    def _sync_buttons(self):
        """按钮态统一计算: 上传按钮要求 已连接 + USB 通道 + 已选图有效 + 非上传中
        (自动上屏执行/排队时也算忙, 防忙态击穿)。"""
        w = self.ctx['worker']
        has_screen = getattr(w.device, 'model_id', '') != 'BRB03'
        usb_ok = has_screen and bool(getattr(w.device, 'connected', False)) \
            and getattr(w.device, 'conn_type', 'usb') == 'usb'
        screen_busy = bool(getattr(w, 'screen_active', False) or getattr(w, 'uploading', False))
        busy = self._busy or screen_busy
        self.tgl_screen.setEnabled(has_screen and bool(w.device.connected) and not busy)
        self.btn_up.setEnabled(usb_ok and self._path is not None and self._img_valid and not busy)
        if hasattr(self, 'btn_card'):
            self.btn_card.setEnabled(not busy)
            self.btn_card.setToolTip(
                '屏幕上屏进行中, 请等完成后再恢复信息卡' if busy
                else '切回默认信息卡 (CPU/GPU 型号 + 日期), 已连接时立即上屏'
            )
        if hasattr(self, 'btn_read'):
            self.btn_read.setEnabled(usb_ok and not busy)
        if hasattr(self, 'tgl_param_push'):
            self.tgl_param_push.setChecked(bool(getattr(self.cfg, 'screen_param_push', True)))
            self.tgl_param_push.setEnabled(not busy)
            self.tgl_param_push.setToolTip('屏幕上屏进行中，完成后再切换' if busy else '')
        if not getattr(w.device, 'connected', False):
            tip = '设备未连接'
        elif not usb_ok:
            tip = '图片上传仅支持 USB 连接 (蓝牙通道已禁用)'
        elif screen_busy:
            tip = '自动上屏执行中, 完成后再上传'
        else:
            tip = ''
        self.btn_up.setToolTip(tip)

    # ---- 屏幕开关 (0xC0/0xC1) ----
    def _screen_switch_changed(self, on):
        """用户拨动开关 → 下发 0xC0, 按**回读结果**回填标签; 未确认则回滚 UI 到设备真实态。"""
        w = self.ctx['worker']
        self._lcd_generation += 1
        self._lcd_fetch_inflight = False
        res = w.set_lcd_switch(on)
        if res is None:
            cur = w.get_lcd_switch_status()
            if cur is not None:
                self.tgl_screen.setChecked(bool(cur))     # 回滚 (setChecked 不触发 toggled, 不会回环)
                self.lbl_screen.setText(f'设备当前: {"开启" if cur else "关闭"} (本次未生效)')
            else:
                self.lbl_screen.setText('⚠️ 未确认 (设备未就绪或上传中), 请稍后重试')
        else:
            self.lbl_screen.setText('设备当前: ' + ('开启' if res else '关闭'))

    def _apply_screen_switch_ui(self, st):
        self.tgl_screen.setChecked(bool(st))
        self.lbl_screen.setText('设备当前: ' + ('开启' if st else '关闭'))

    def _lcd_fetched(self, result):
        generation, state = result
        if generation != self._lcd_generation:
            return
        self._lcd_fetch_inflight = False
        device = self.ctx['worker'].device
        if not device.connected or getattr(device, 'model_id', '') == 'BRB03':
            self._on_conn_changed(False, '')
        elif state is not None:
            self._apply_screen_switch_ui(state)
        elif self.lbl_screen.text() == '正在读取屏幕状态…':
            self.lbl_screen.setText('状态未知 (未确认)')

    def _request_lcd_switch_refresh(self):
        import threading
        worker = self.ctx['worker']
        device = worker.device
        if not device.connected or getattr(device, 'model_id', '') == 'BRB03':
            self._on_conn_changed(False, '')
            return
        self._sync_buttons()
        cached = getattr(device, 'screen_on', None)
        if isinstance(cached, (bool, int)):
            self._apply_screen_switch_ui(cached)
        if self.ctx.get('simulated') or self._lcd_fetch_inflight:
            return
        if cached is None:
            self.lbl_screen.setText('正在读取屏幕状态…')
        self._lcd_fetch_inflight = True
        generation = self._lcd_generation

        def fetch():
            try:
                state = worker.get_lcd_switch_status()
            except Exception:
                state = None
            try:
                self._lcdSwitchFetched.emit((generation, state))
            except RuntimeError:
                pass  # 页面已销毁

        threading.Thread(target=fetch, daemon=True).start()

    def _on_conn_changed(self, ok, msg):
        if ok:
            self._request_lcd_switch_refresh()
            return
        self._lcd_generation += 1
        self._lcd_fetch_inflight = False
        self._sync_buttons()
        self.tgl_screen.setEnabled(False)
        self.lbl_screen.setText('状态未知 (未连接)')

    def _upload(self):
        if not self._path or self._busy or not self._img_valid:
            return
        w = self.ctx['worker']
        if not w.device.connected:
            self.result.setText('设备未连接 —— 请先在设备页连接散热器。')
            return
        if w.device.conn_type != 'usb':
            # 硬性禁止 (v3.28): 蓝牙图传实测 ~100s/张 且未经验证, 防误点出残图
            self.result.setText('图片上传仅支持 USB 连接 —— 蓝牙通道已禁用。请插上 USB 线后重试。')
            return
        if getattr(w, 'screen_active', False) or getattr(w, 'uploading', False):
            # 自动上屏 (信息卡/情境卡) 正在执行或排队: 设备被独占, 拒绝并发
            self.result.setText('自动上屏执行中, 请等完成后再次上传。')
            return
        self._busy = True
        self.btn_pick.setEnabled(False)
        self.btn_up.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        if hasattr(self, 'btn_card'):
            self.btn_card.setEnabled(False)
        self.bar.setValue(0)
        self.result.setText('上传中... (约 16 秒, 请勿操作设备)')
        self._sync_buttons()
        try:
            # zoom/pan 与预览同源 (0.1.10, GitHub issue #1): 「缩放与位置」滑条当前值随请求传入
            sent = w.start_image_upload(self._path, flip_h=FLIP_H, flip_v=FLIP_V, fit=self._fit,
                                        zoom=int(self.sld_zoom.value()),
                                        pan_x=int(self.sld_panx.value()),
                                        pan_y=int(self.sld_pany.value()))
            if sent is False:
                self._busy = False
                self.btn_pick.setEnabled(True)
                self._sync_buttons()
                self.btn_cancel.setEnabled(False)
                self.result.setText('发起上传失败: 后台引擎未连接，请稍后重试。')
                return
        except Exception as e:
            # 防御 (issue #1): 此前这里的异常会让 _busy 永远为 True → 上传按钮永久卡死
            self._busy = False
            self.btn_pick.setEnabled(True)
            self._sync_buttons()
            self.btn_cancel.setEnabled(False)
            self.result.setText(f'发起上传失败: {e}')
            return
        self.sync_screen_param_push()

    def _cancel(self):
        self.ctx['worker'].cancel_image_upload()
        self.btn_cancel.setEnabled(False)
        self.result.setText('正在取消...')

    def _read_screen(self):
        if self._busy:
            return
        w = self.ctx['worker']
        if not w.device.connected or w.device.conn_type != 'usb':
            self.result.setText('屏图备份仅支持 USB 连接 —— 请插线后重试。')
            return
        if getattr(w, 'screen_active', False) or getattr(w, 'uploading', False):
            self.result.setText('自动上屏执行中, 请等完成后再备份。')
            return
        try:
            sent = w.start_screen_read()
        except Exception as e:
            self.result.setText(f'屏图备份请求发送失败: {e}')
            return
        if not sent:
            self.result.setText('当前忙 (上传/读回/自动上屏进行中), 请稍后再试。')
            return
        self._busy = True
        self._sync_read_controls()
        self.bar.setValue(0)
        self.result.setText('正在从散热器读回当前屏图… (约几十秒, 勿拔线)')

    def _sync_read_controls(self):
        self._sync_buttons()

    def _on_read_finished(self, res: dict):
        self._busy = False
        self._sync_read_controls()
        if res.get('canceled'):
            self.result.setText('屏图备份已取消。')
            return
        if res.get('ok'):
            p = res.get('saved_path', '')
            self.result.setText(f'屏图备份成功 ({res.get("frames", 0)} 帧) —— 已保存: {p}')
        else:
            self.result.setText(f"屏图备份失败: {res.get('reason', '?')}")

    def _param_push_changed(self, on):
        if self._busy or bool(getattr(self.ctx['worker'], 'screen_active', False)):
            self.sync_screen_param_push()
            return
        self.cfg.screen_param_push = bool(on)
        self.cfg.save()
        self.sync_screen_param_push()

    def sync_screen_param_push(self):
        self._sync_buttons()

    def _restore_card(self):
        """切回默认信息卡: 已连接 (USB) 时立即上屏, 否则保存偏好待连接后生效。"""
        w = self.ctx['worker']
        if self._busy or getattr(w, 'screen_active', False) or getattr(w, 'uploading', False):
            self._sync_buttons()
            self.result.setText('屏幕上屏进行中, 请等完成后再恢复信息卡。')
            return
        try:
            sent = w.restore_info_card()
        except Exception as e:
            self._restore_pending = False
            self._sync_buttons()
            self.result.setText(f'恢复信息卡请求发送失败: {e}')
            return
        if sent is False:
            self._restore_pending = False
            self._sync_buttons()
            self.result.setText('恢复信息卡请求发送失败, 请确认后台引擎已连接后重试。')
            return
        self._sync_buttons()
        if not w.device.connected:
            self._restore_pending = False
            self.result.setText('已切回信息卡模式 (连接时点本按钮即可上屏)。')
        elif w.device.conn_type == 'ble':
            self._restore_pending = False
            self.result.setText('已切回信息卡模式 —— 蓝牙通道无法上传, 请改用 USB。')
        else:
            self._restore_pending = True
            self.result.setText('信息卡上屏中... (约 11 秒)')

    # ---- worker 回调 ----
    def _on_progress(self, done, total):
        self.bar.setMaximum(total)
        self.bar.setValue(done)

    def _can_fit_onboard(self):
        return (getattr(self.ctx['worker'].device, 'model_id', '') == 'BRB02'
                and self.cfg.curve_enabled and not self.cfg.brb02_onboard_curve_enabled
                and not self.cfg.button_follow_enabled and not self.cfg.tec_auto_enabled)

    def _fit_onboard(self):
        self.fit_banner.hide()
        if not self._can_fit_onboard():
            return
        cfg = self.cfg
        profile = dict(points=fit_four(cfg.curve), level=4,
                       source='gpu' if cfg.curve_source == 'gpu' else 'cpu')
        profiles = cfg.brb02_onboard_curve_profiles
        if '默认' not in profiles:
            target_name = '默认'
        else:
            target_name = '19点拟合'
            idx = 2
            while target_name in profiles:
                target_name = f'19点拟合{idx}'
                idx += 1
        res = apply_profile(self.ctx, target_name, profile)
        if res.get('ok'):
            page = self.ctx['main'].pages.get('curve')
            if hasattr(page, 'onboard'):
                page.onboard.reload_profiles(target_name)
        self.result.setText(res['message'])

    def _on_finished(self, res: dict):
        # 自动上屏 (信息卡/情境卡) 的结果不进手动结果框, 也不复位手动上传忙态/按钮
        # (LOGBUF 已有对应日志, 见 service._run_screen_upload)
        if getattr(self.ctx['worker'], 'last_upload_kind', 'manual') != 'manual':
            self._sync_buttons()
            if res.get('ok') and not res.get('canceled'):
                self.fit_banner.hide()
            is_restore = res.get('is_restore_info_card')
            if is_restore is None:
                is_restore = bool(res.get('restore_rejected') or res.get('disable_param_push'))
            if res.get('restore_rejected'):
                self._restore_pending = False
                self.result.setText(f'恢复信息卡请求被拒绝: {res.get("reason", "未知错误")}')
            elif getattr(self, '_restore_pending', False) and is_restore:
                self._restore_pending = False
                if res.get('ok') and not res.get('canceled'):
                    self.result.setText('信息卡已恢复上屏')
                elif res.get('canceled'):
                    self.result.setText('信息卡上屏已取消')
                else:
                    self.result.setText(f'信息卡上屏失败: {res.get("reason", "未知错误")}')
            return
        self._busy = False
        self.btn_pick.setEnabled(True)
        self._sync_buttons()
        self.btn_cancel.setEnabled(False)
        self.fit_banner.setVisible(bool(res.get('ok') and not res.get('canceled')
                                        and not res.get('is_restore_info_card') and 'screen_key' not in res
                                        and self._can_fit_onboard()))
        if res.get('ok'):
            self.bar.setValue(self.bar.maximum())
        hist = res.get('status_hist') or {}
        hist_items = []
        for k, v in hist.items():
            try:
                ki = k if isinstance(k, int) else int(str(k), 0)
                hist_items.append((0, ki, f'{ki:#04x}×{v}'))
            except (TypeError, ValueError):
                hist_items.append((1, str(k), f'{k}×{v}'))
        hist_items.sort(key=lambda item: (item[0], item[1]))
        hist_txt = ', '.join(item[2] for item in hist_items) or '无'
        lines = [f'结果: {res.get("reason", "")}',
                 f'C6 应答 {res.get("c6_total", 0)} 条 · 状态 {{{hist_txt}}}',
                 f'C4 ACK {res.get("c4_ack_ms", 0.0):.0f}ms · '
                 f'耗时 {res.get("elapsed_ms", 0.0) / 1000:.1f}s']
        fb = res.get('first_bad')
        if fb:
            try:
                fb_val = fb[1] if isinstance(fb[1], int) else int(str(fb[1]), 0)
                fb_txt = f'{fb_val:#04x}'
            except (TypeError, ValueError):
                fb_txt = str(fb[1])
            lines.append(f'首个非 00: C6#{fb[0]} = {fb_txt}')
        self.result.setText('\n'.join(lines))
