# -*- coding: utf-8 -*-
"""主窗口外壳: 悬浮圆角侧栏 + 自定义标题栏 + 页面切换 + 托盘 + 快捷键。"""
from __future__ import annotations

import os
import sys
from tempfile import TemporaryDirectory
import threading
import time
from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPainterPath, QPixmap, QRegion
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QHBoxLayout, QLabel, QMainWindow, QMenu, QPushButton,
    QSizePolicy, QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from brb02.hotkeys import (HK_CYCLE_GEAR, HK_PROBE_FULLSCREEN, HK_TOGGLE_OVERLAY,
                           HK_TOGGLE_SMART, HotkeyManager)
from brb02.logbuf import LOGBUF
from brb02.device_models import model_info
from brb02 import overlay_extension
from brb02.overlay_extension import overlay_extension_binary

_ORIG_OVERLAY_EXTENSION_BINARY = overlay_extension_binary

from .theme import (active_theme, appearance_colors, build_palette, build_qss, set_active_theme,
                    temp_color, theme_colors)
from .theme_store import ThemeStore, migrate_legacy_theme_config
from .appearance import AppearanceShell, load_theme_image
from .gear_slider import GearSlider
from .glass import paint_glass
from .device_integration import LIGHTS_KEY
from brb02.ai_assistant import AI_PAGE_KEY
from . import motion
from .widgets import Badge, CopyButton, FanIcon, Toggle, nav_icon, style_combo_popup
from .pages import (AboutPage, ButtonPage, ControlPage, CurvePage, DevicePage,
                    ScreenPage, StatusPage, MAX_RPM, brb02_mode_text)

APP_NAME = 'Alp 工具箱'
DOCK_COLLAPSED = 64      # §2: w-16
DOCK_EXPANDED = 192     # §2: 192px

NAV = [('状态', 'status', 'status'), ('曲线', 'curve', 'curve'),
       ('灯效', LIGHTS_KEY, 'light'),
       ('按键', 'buttons', 'buttons'),
       ('屏幕', 'screen', 'screen'),
       ('设置', 'control', 'control'), ('设备', 'devices', 'devices')]
ABOUT_KEY = 'about'


def _make_app_icon(color='#2f6df6') -> QIcon:
    return nav_icon('control', color, 32)


def _style_refresh(w: QWidget):
    w.style().unpolish(w)
    w.style().polish(w)


def _release_theme(owner, temporary):
    if owner[0] is not None and active_theme() is owner[0]:
        set_active_theme(None)
    owner[0] = None
    if temporary is not None:
        try:
            temporary.cleanup()
        except OSError as exc:
            LOGBUF.write(f'[主题] 无法释放模拟主题目录：{exc}')


class TitleBar(QWidget):
    def __init__(self, win: 'MainWindow'):
        super().__init__(win)
        self.win = win
        self.setFixedHeight(40)      # §2: h-10 (40px 自绘标题栏)
        self.setObjectName('TitleBar')
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 0, 6, 0)   # §2: px-3
        h.setSpacing(10)

        self.badge_conn = Badge('离线', icon_kind='wifi_off', dark=win.cfg.dark)
        self.badge_mode = Badge('手动模式', icon_kind='sparkles', dark=win.cfg.dark)
        self.badge_temp = Badge('--°C', icon_kind='thermometer', dark=win.cfg.dark)
        self.badge_rpm = Badge('-- RPM', icon_kind='fan', dark=win.cfg.dark)
        h.addWidget(self.badge_conn)
        h.addWidget(self.badge_mode)
        h.addWidget(self.badge_temp)
        h.addWidget(self.badge_rpm)
        h.addStretch(1)

        self.win_btns = []
        for obj, kind, cb in (('WinBtn', 'min', self._min), ('WinBtn', 'max', self._max),
                              ('WinBtnClose', 'close', self._close)):
            b = QPushButton('')
            b.setObjectName(obj)
            b.setFixedSize(40, 32)    # §2: h-8 w-10
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(cb)
            h.addWidget(b)
            self.win_btns.append((b, kind))
        self._btn_mode = getattr(win.cfg, 'titlebar_btn', 'thin')
        self._apply_win_btn_style()

    def set_btn_style(self, mode: str = 'thin'):
        """窗口按钮字形档位 (用户设置): thin 纤细 (默认) / normal 加粗放大 (矢量绘制)。"""
        self._btn_mode = mode if mode in ('thin', 'normal') else 'thin'
        self._apply_win_btn_style()

    def _apply_win_btn_style(self):
        from .widgets import draw_caption_glyph
        t = appearance_colors(self.win.cfg.dark, self.win.appearance_accent(),
                              liquid=self.win.cfg.appearance_card_style == 'liquid')
        normal = self._btn_mode == 'normal'
        size = 17 if normal else 13
        pen_w = 2.6 if normal else 1.5
        for b, kind in self.win_btns:
            b.setIcon(QIcon(draw_caption_glyph(kind, size, t['muted_fg'], pen_w)))
            b.setIconSize(QSize(size, size))

    def _min(self):
        self.win.showMinimized()

    def _max(self):
        self.win.showNormal() if self.win.isMaximized() else self.win.showMaximized()

    def _close(self):
        # ✕ = 隐藏到托盘 (后台温控不停); 真退出走托盘菜单「退出」
        self.win.hide_to_tray()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.win.windowHandle().startSystemMove()

    def mouseDoubleClickEvent(self, ev):
        self._max()

    def on_status(self, st: dict, dark: bool):
        rpm = None if st.get('pending') else st.get('rpm')
        self.badge_rpm.set_state(f'{rpm} RPM' if rpm is not None else '-- RPM', False, 'fan', dark)

    def on_conn(self, ok: bool):
        channel = getattr(self.win.worker.device, 'conn_type', None)
        icon = {'usb': 'usb', 'ble': 'bluetooth'}.get(channel, 'devices')
        self.badge_conn.set_state('已连接' if ok else '离线', ok,
                                  icon if ok else 'wifi_off', self._dark())

    def on_mode(self, smart: bool):
        if getattr(self.win.worker.device, 'model_id', '') == 'BRB03':
            from brb02.brb03_cooling import mode_text
            self.badge_mode.set_state(mode_text(getattr(self.win.worker.device, 'last_cooling', None)), False,
                                      'sparkles', self._dark())
            return
        follow = (getattr(self.win.worker.device, 'model_id', '') == 'BRB02'
                  and self.win.cfg.button_follow_enabled)
        mode = brb02_mode_text(self.win.cfg)
        self.badge_mode.set_state(mode, smart or follow, 'sparkles', self._dark())

    def _dark(self):
        pack = active_theme()
        return pack.dark if pack is not None else self.win.cfg.dark

    def on_temps(self, cpu, gpu, dark: bool):
        t = max(cpu or 0, gpu or 0)
        self.win.last_temp = t
        self.badge_temp.set_state(f'{t:.0f}°C' if t else '--°C', False, 'thermometer', dark)
        if active_theme() is not None:
            self._temperature_color(t, dark)

    def set_dark(self, dark: bool):
        for b in (self.badge_conn, self.badge_mode, self.badge_rpm):
            b.set_dark(dark)
        t = getattr(self.win, 'last_temp', 0) or 0
        self.badge_temp.set_dark(dark)
        self._temperature_color(t, dark)
        self.on_status({'rpm': self.win.last_rpm, 'pending': self.win._rpm_pending}, dark)
        self._apply_win_btn_style()   # 窗口按钮字形颜色随主题

    def _temperature_color(self, temperature, dark):
        self.badge_temp.text_lbl.setStyleSheet(
            f'background: transparent; font-size: 13px; font-weight: 700;'
            f' color: {temp_color(temperature, dark)};')


class Sidebar(QWidget):
    """悬浮圆角面板: 图标导航, 激活项药丸高亮。"""

    ICON_KIND = {LIGHTS_KEY: 'light', 'status': 'status', 'curve': 'curve', 'control': 'control',
                 'buttons': 'buttons', 'screen': 'screen', 'devices': 'devices',
                 AI_PAGE_KEY: 'ai', ABOUT_KEY: 'about'}
    LABEL = {LIGHTS_KEY: '灯效', 'status': '状态', 'curve': '曲线', 'control': '设置',
             'buttons': '按键', 'screen': '屏幕', 'devices': '设备',
             AI_PAGE_KEY: 'AI 助手', ABOUT_KEY: '关于'}

    def __init__(self, win: 'MainWindow'):
        super().__init__(win)
        self.win = win
        self.setObjectName('Sidebar')
        self.setFixedWidth(DOCK_COLLAPSED)
        self.expanded = False
        self.dark = False
        self.setAttribute(Qt.WA_StyledBackground, True)   # QSS 圆角/背景生效
        v = QVBoxLayout(self)
        v.setContentsMargins(10, 18, 10, 16)
        v.setSpacing(6)

        self.brand = QLabel('Alp')
        self.brand.setObjectName('Brand')
        self.brand.setAlignment(Qt.AlignCenter)
        v.addWidget(self.brand)
        v.addSpacing(18)

        # Keep the highlight directly beneath the currently selected button.
        self.indicator = motion.NavIndicator(self)
        self.indicator.setObjectName('NavIndicator')
        self.indicator.hide()
        self._indicator_button = None

        self.nav_group = QButtonGroup(self)
        self.nav_btns = []
        for name, key, kind in NAV:
            b = self._make_btn(name, key, kind)
            v.addWidget(b)
            self.nav_btns.append(b)
        v.addStretch(1)
        # Keep theme art outside the layout so the navigation positions stay fixed.
        self.art_label = QLabel(self)
        self.art_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.art_label.setScaledContents(True)
        self.art_label.hide()
        self._art_pack = None
        self.nav_btns.append(self._make_btn('关于', ABOUT_KEY, 'about'))
        v.addWidget(self.nav_btns[-1])
        self.btn_toggle = QPushButton('»')
        self.btn_toggle.setObjectName('DockBtn')
        self.btn_toggle.setCursor(Qt.PointingHandCursor)
        self.btn_toggle.setFixedHeight(44)
        self.btn_toggle.clicked.connect(self.toggle)
        self._apply_collapsed_text()          # 收起态默认无文字 (防省略号残留)
        v.addWidget(self.btn_toggle)

    def _make_btn(self, name, key, kind) -> QPushButton:
        b = QPushButton(name)
        b.setObjectName('DockBtn')
        b.setCheckable(True)
        self.nav_group.addButton(b)
        b.setCursor(Qt.PointingHandCursor)
        b.setIcon(nav_icon(kind, '#98a2b3', 21))   # 画布=显示尺寸, 杜绝 18→21 升采样糊
        b.setIconSize(QSize(21, 21))
        b.setToolTip(name)
        b._page_key = key
        b.clicked.connect(lambda _, k=key: self.win.switch_page(k))
        return b

    def _apply_collapsed_text(self):
        for b in self.nav_btns:
            name = self.LABEL[b._page_key]
            b.setText(('　' + name) if self.expanded else '')
            b.setToolTip(name)
            # QSS 按 [collapsed="true"] 切换居中/左对齐 (收起态必须居中, 否则图标偏心)
            b.setProperty('collapsed', 'false' if self.expanded else 'true')
            b.style().unpolish(b)
            b.style().polish(b)

    def apply_theme(self, dark: bool):
        self.dark = dark
        pack = active_theme()
        liquid = (pack.card_style if pack is not None else self.win.cfg.appearance_card_style) == 'liquid'
        colors = appearance_colors(dark, self.win.appearance_accent(), liquid=liquid)
        self.indicator.set_color(colors['nav_indicator'])
        active = colors['primary']
        inactive = colors['muted_fg'] if liquid or pack is not None else '#98a2b3'
        for b in self.nav_btns:
            motion.cancel_icon_pop(b)
            kind = self.ICON_KIND[b._page_key]
            b.setIcon(nav_icon(kind, active if b.isChecked() else inactive, 21))
        if pack is not self._art_pack:
            self._art_pack = pack
            path = pack.sidebar_art_path if pack is not None else ''
            pixmap = QPixmap.fromImage(load_theme_image(path)) if path else QPixmap()
            self.art_label.setPixmap(pixmap)
        self._sync_art_position()

    def _sync_art_position(self):
        art = self.art_label
        pixmap = art.pixmap()
        if pixmap.isNull():
            art.hide()
            return
        layout = self.layout()
        layout.activate()
        footer = self.nav_btns[-1]
        main = next((b for b in reversed(self.nav_btns[:-1]) if not b.isHidden()), self.nav_btns[0])
        margin = layout.spacing()
        top = main.geometry().bottom() + 1 + margin
        bottom = footer.y() - margin
        margins = layout.contentsMargins()
        width = self.width() - margins.left() - margins.right()
        space = QSize(width, bottom - top)
        if space.isEmpty():
            art.hide()
            return
        size = pixmap.size().scaled(space, Qt.KeepAspectRatio).expandedTo(QSize(1, 1))
        art.setGeometry(margins.left() + (width - size.width()) // 2,
                        top + (space.height() - size.height()) // 2,
                        size.width(), size.height())
        art.show()

    def paintEvent(self, event):
        paint_glass(self, 20)
        super().paintEvent(event)

    def mark(self, key: str):
        btn = next((b for b in self.nav_btns if b._page_key == key and not b.isHidden()), None)
        if btn is None:
            self._indicator_button = None
            motion.cancel_nav_indicator(self.indicator)
            self.indicator.hide()
            return
        btn.setChecked(True)
        self.apply_theme(self.dark)
        self._place_indicator(btn, animate=True)
        if self.isVisible():
            from .widgets import draw_icon_pixmap
            active = theme_colors(self.dark, self.win.appearance_accent())['primary']
            motion.pop_icon(btn, draw_icon_pixmap(self.ICON_KIND[key], 21, active))

    def _target_rect(self, btn: QPushButton) -> QRect:
        if self.layout() is not None:
            self.layout().activate()
        pos = btn.mapTo(self, QPoint(0, 0))
        bh = btn.height() or 48
        # 按钮本身已由 Sidebar 布局左右留白 10px (pos.x()=10, 宽=self.width()-20),
        # 滑块与按钮同框对齐 (旧版多加了 +11 导致滑块整体右偏 11px)
        return QRect(pos.x(), pos.y(), max(24, self.width() - 20), bh)

    def _place_indicator(self, button: QPushButton, animate: bool = False):
        previous, self._indicator_button = self._indicator_button, button
        target = self._target_rect(button)
        was_visible = self.indicator.isVisible()
        self.indicator.show()
        self.indicator.lower()
        width_anim = getattr(self, '_alp_width_anim', None)
        width_running = (width_anim is not None
                         and width_anim.state() == motion.FrameAnimation.State.Running)
        if (not animate or not was_visible or width_running or previous is None
                or previous is button or previous.isHidden()
                or self.indicator.width() != target.width()):
            motion.cancel_nav_indicator(self.indicator)
            self.indicator.setGeometry(target)
            return

        visible_buttons = [b for b in self.nav_btns if not b.isHidden()]
        first, last = sorted((visible_buttons.index(previous), visible_buttons.index(button)))
        path = visible_buttons[first:last + 1]
        crosses_footer = (previous._page_key == ABOUT_KEY) != (button._page_key == ABOUT_KEY)
        # 逐段检查，相隔多格但中间按钮连续排列时仍可滑动。
        has_gap = any(later.geometry().center().y() - earlier.geometry().center().y() > later.height() * 3
                      for earlier, later in zip(path, path[1:]))
        if crosses_footer or has_gap:
            motion.fade_nav_indicator(self.indicator, target)
        else:
            ms = motion.MS_POP + min(30, 10 * max(0, last - first - 2))
            motion.animate_nav_indicator(self.indicator, target, ms=ms, anchor_first_frame=True)

    def _sync_indicator_position(self):
        btn = self._indicator_button
        if btn is not None and not btn.isHidden():
            self._place_indicator(btn)
        else:
            motion.cancel_nav_indicator(self.indicator)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_indicator_position()
        self._sync_art_position()

    def toggle(self):
        self._sync_indicator_position()
        self.expanded = not self.expanded
        # 展开方向: 先出文字随宽度逐渐露出; 收起方向: 宽度收完再清文字/居中,
        # 避免动画中途图标跳位。220ms 签名 ease-out (减少动态效果时自动瞬时)。
        self.btn_toggle.setText('« 收起' if self.expanded else '»')
        for b in self.nav_btns:
            name = self.LABEL[b._page_key]
            b.setToolTip('' if self.expanded else name)
        if self.expanded:
            self._apply_collapsed_text()
            motion.animate_width(self, DOCK_EXPANDED)
        else:
            motion.animate_width(
                self, DOCK_COLLAPSED,
                on_done=lambda: self._apply_collapsed_text())
        # 滑块和图片随 resizeEvent 校正位置。


class MainWindow(QMainWindow):
    # 2026-10-28: 风扇曲线一改就广播, 让状态页那张「风扇速度曲线」卡片立刻跟上,
    # 而不是等下一次状态刷新 (原来最多差一拍, 用户感知为"同步有延迟")。
    curveChanged = Signal()

    def _owns_tray(self):
        """Return whether this window owns and shows a Qt tray icon."""
        return bool(getattr(self, '_own_tray', not getattr(self, 'simulated', False)))

    def __init__(self, cfg, worker, *, simulated=False, own_tray=True, theme_store=None):
        super().__init__()
        self.cfg = cfg
        self.simulated = simulated
        self._theme_temporary = (TemporaryDirectory(prefix='alp-simulated-themes-', ignore_cleanup_errors=True)
                                 if simulated and theme_store is None else None)
        self.theme_store = theme_store or ThemeStore(self._theme_temporary.name if self._theme_temporary else None)
        self._theme_owner = [None]
        self.destroyed.connect(lambda _obj=None, owner=self._theme_owner, temporary=self._theme_temporary:
                               _release_theme(owner, temporary))
        QApplication.instance().aboutToQuit.connect(self._release_theme_resources)
        self._own_tray = bool(own_tray) and not bool(simulated)
        motion.set_fast_mode(cfg.motion_fast_mode)
        self.worker = worker
        self.last_temp = 0.0
        self.last_rpm = 0
        self._rpm_pending = False
        self.is_connected = False
        self._curve_cache = None
        self._info_cache = {}
        self._ui_suspended = False
        self._deferred_status = self._deferred_temps = self._deferred_info = None
        self.setWindowTitle(APP_NAME)
        self.resize(1240, 820)
        self._cur_page_key = ''          # 当前页键 (页面切换算方向用)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        translucent = os.environ.get('ALP_ROUND') == '1'
        self._rounded_window = (QApplication.platformName() == 'windows'
                                and not translucent and os.environ.get('ALP_SQUARE') != '1')
        self._native_rounding = False
        if translucent:
            self.setAttribute(Qt.WA_TranslucentBackground)
        else:
            self.setObjectName('AppShellSquare')

        shell = AppearanceShell()
        shell.setObjectName('AppShell')
        shell.setAttribute(Qt.WA_StyledBackground, True)   # 让 QSS 圆角生效
        root = QHBoxLayout(shell)
        root.setContentsMargins(12, 12, 16, 12)     # 侧栏悬浮留边
        root.setSpacing(14)

        self.sidebar = Sidebar(self)
        root.addWidget(self.sidebar)

        content = QWidget()
        content.setObjectName('ContentArea')
        cv = QVBoxLayout(content)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        self.titlebar = TitleBar(self)
        cv.addWidget(self.titlebar)
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        cv.addWidget(self.stack, 1)
        root.addWidget(content, 1)
        self.setCentralWidget(shell)

        # 页面 + 滚动容器 (切换时用 wrapper 查找!)
        self.overlay = None
        self.ctx = {'cfg': cfg, 'worker': worker, 'main': self, 'dark': cfg.dark,
                    'theme': self.theme_tokens(), 'overlay': None, 'simulated': simulated}
        extension = self._resolve_overlay_binary()
        if extension:
            self._attach_overlay(extension, sync_tray=False)
        self._page_factories = {'screen': ScreenPage, 'devices': DevicePage, ABOUT_KEY: AboutPage}
        self.pages = {
            'status': StatusPage(self.ctx),
            'curve': CurvePage(self.ctx),
            'screen': QWidget(),
            'control': ControlPage(self.ctx),
            'devices': QWidget(),
            'buttons': ButtonPage(self.ctx),
            ABOUT_KEY: QWidget(),
        }
        self.wrappers = {}
        for key, page in self.pages.items():
            self.wrappers[key] = self._wrap_scroll(page)
            self.stack.addWidget(self.wrappers[key])
        from .device_integration import install
        install(self)
        from brb02.ai_assistant.host import install_ai_assistant
        install_ai_assistant(self)
        self.switch_page('status')
        self.sync_mode_exclusivity()     # 启动即按互斥状态置灰各页的模式控件

        # 托盘 (原生 Win11 菜单: 信息行 + 温控曲线子菜单 + 智能变频)
        self.tray = QSystemTrayIcon(_make_app_icon())
        menu = QMenu()
        a_show = QAction('打开 Alp 工具箱', self)
        a_show.triggered.connect(self._show)
        menu.addAction(a_show)
        menu.addSeparator()

        # 信息行 (常亮显示, 点击无动作)
        self.tray_info = {}
        for key in ('device', 'cpu_t', 'gpu_t', 'cpu_p', 'gpu_p', 'rpm'):
            a = QAction('—', self)
            self.tray_info[key] = a
            menu.addAction(a)
        menu.addSeparator()

        self.menu_curve = QMenu('温控曲线', self)
        self.menu_curve.aboutToShow.connect(self._rebuild_curve_menu)
        menu.addMenu(self.menu_curve)

        a_curve = QAction('智能变频', self)
        a_curve.setCheckable(True)
        a_curve.setChecked(cfg.curve_enabled)
        a_curve.toggled.connect(lambda on: self._tray_mode('curve', on))
        menu.addAction(a_curve)

        # 控制方式三选一 (2026-10-11 用户要求): 与工具箱同步, 开一个另两个置灰
        self._tray_onboard_action = QAction('板载四点曲线', self)
        self._tray_onboard_action.setCheckable(True)
        self._tray_onboard_action.toggled.connect(lambda on: self._tray_mode('onboard', on))
        menu.addAction(self._tray_onboard_action)
        a_tec = QAction('档位自动切换', self)
        a_tec.setCheckable(True)
        a_tec.setChecked(bool(cfg.tec_auto_enabled))
        a_tec.toggled.connect(lambda on: self._tray_mode('tec', on))
        menu.addAction(a_tec)

        a_follow = QAction('物理按键控制', self)
        a_follow.setCheckable(True)
        a_follow.setChecked(bool(cfg.button_follow_enabled))
        a_follow.toggled.connect(lambda on: self._tray_mode('follow', on))
        menu.addAction(a_follow)
        menu.addSeparator()

        # 性能浮窗 (0.2.1): 类 NVIDIA 统计浮层, 托盘一键开关 + Ctrl+Alt+F3 全局快捷键
        self._tray_menu = menu
        self._tray_overlay_action = None

        # FPS 采集 (PresentMon/ETW) 需要管理员权限; 非管理员时给出可执行的一键入口
        a_elevate = QAction('以管理员身份重启', self)
        a_elevate.triggered.connect(self.relaunch_as_admin)
        self._tray_elevate_action = a_elevate
        if self.overlay is not None:
            self._ensure_tray_overlay_action()
        menu.addAction(a_elevate)
        menu.addSeparator()

        # 流畅优先 (2026-10-25): perf_log 判读 —— 该机器对窗口光栅路径极慢,
        # 任何动画帧都 60-300ms。此开关一键把全部动效退化为瞬时 (motion._REDUCED
        # 即全部 duration()=0 的既有通道), 切换/交错/hover/仪表追赶全部零成本。
        a_fast = QAction('流畅优先 (关闭全部动效)', self)
        a_fast.setCheckable(True)
        a_fast.setChecked(getattr(motion, '_FAST_MODE', False))
        a_fast.toggled.connect(self._set_fast_mode)
        self._tray_fast_action = a_fast
        menu.addAction(a_fast)
        a_page_preview = QAction('丝滑切页（实验）', self)
        a_page_preview.setCheckable(True)
        a_page_preview.setChecked(bool(cfg.page_motion_preview))
        a_page_preview.toggled.connect(self._set_page_preview)
        self._tray_page_preview_action = a_page_preview
        menu.addAction(a_page_preview)
        menu.addSeparator()

        a_quit = QAction('退出 Alp 工具箱', self)
        a_quit.triggered.connect(self.real_quit)
        menu.addAction(a_quit)

        self.tray.setContextMenu(menu)
        if self._owns_tray():
            self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(self._tray_activated)
        self._tray_curve_action = a_curve
        self._tray_tec_action = a_tec
        self._tray_follow_action = a_follow
        self._fps_admin_hint_shown = False
        if not simulated:
            if self._owns_tray():
                self.tray.show()
            if self.overlay is not None and cfg.overlay_enabled:
                QTimer.singleShot(4000, self._fps_startup_verify)
                QTimer.singleShot(150, lambda: self.overlay.set_overlay_enabled(True, persist=False))

        self._tray_timer = QTimer(self)
        self._tray_timer.timeout.connect(self._update_tray_info)
        self._tray_timer.setInterval(1000)
        menu.aboutToShow.connect(self._open_tray_info)
        menu.aboutToHide.connect(self._tray_timer.stop)
        # 关闭行为 (v3.24): ✕/Alt+F4 = 隐藏到托盘; 真退出只走托盘菜单
        self._really_quit = simulated
        self._tray_hint_shown = False

        # 快捷键
        self.hotkeys = None
        self._gear_idx = 1
        self.apply_hotkey_setting(cfg.hotkeys_enabled)

        # worker 信号
        worker.statusChanged.connect(self._on_status)
        worker.tempsChanged.connect(self._on_temps)
        worker.connectionChanged.connect(self._on_conn)
        worker.deviceGearChanged.connect(self._on_device_gear)
        worker.infoChanged.connect(self._on_info)
        if hasattr(worker, 'uploadFinished'):
            worker.uploadFinished.connect(self._on_upload_finished_sync)

        self.apply_theme(cfg.dark)
        self.switch_page('status')
        self._sync_motion_ui()

        self.ui_timer = QTimer(self)
        self.ui_timer.timeout.connect(self._ui_heartbeat)
        self.ui_timer.start(3000)

    def _on_upload_finished_sync(self, _res=None):
        self.sync_screen_param_push()

    def sync_screen_param_push(self):
        pg = self.pages.get('screen')
        if pg is not None and hasattr(pg, 'sync_screen_param_push'):
            pg.sync_screen_param_push()

    def _update_window_shape(self):
        if not getattr(self, '_rounded_window', False) or self._native_rounding:
            return
        if self.isMaximized() or self.isFullScreen():
            if not self.mask().isEmpty():
                self.clearMask()
            return
        # Clip the entire opaque window, including the WebEngine background.
        # DWM's corner preference alone is optional for frameless windows.
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 14, 14)
        shape = QRegion(path.toFillPolygon().toPolygon())
        if self.mask() != shape:
            self.setMask(shape)

    def _enable_native_rounding(self):
        if not getattr(self, '_rounded_window', False) or sys.getwindowsversion().build < 22000:
            return False
        import ctypes
        from ctypes import wintypes

        class Margins(ctypes.Structure):
            _fields_ = [(edge, ctypes.c_int) for edge in ('left', 'right', 'top', 'bottom')]

        try:
            dwm = ctypes.windll.dwmapi
            extend = dwm.DwmExtendFrameIntoClientArea
            extend.argtypes = (wintypes.HWND, ctypes.POINTER(Margins))
            preference = dwm.DwmSetWindowAttribute
            preference.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
            hwnd = int(self.winId())
            # A thin DWM-managed frame gives a frameless Qt window a composited edge.
            if extend(hwnd, ctypes.byref(Margins(1, 1, 1, 1))) != 0:
                return False
            corner = ctypes.c_int(2)  # DWMWCP_ROUND
            return preference(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner)) == 0
        except (AttributeError, OSError):
            return False

    def showEvent(self, event):
        super().showEvent(event)
        self._native_rounding = self._enable_native_rounding()
        if self._native_rounding:
            self.clearMask()
        else:
            self._update_window_shape()
        if not self.isMinimized():
            self._set_ui_suspended(False)

    def hideEvent(self, event):
        super().hideEvent(event)
        self._set_ui_suspended(True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_window_shape()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._update_window_shape()
            self._set_ui_suspended(not self.isVisible() or self.isMinimized())
            shell = self.centralWidget()
            if isinstance(shell, AppearanceShell):
                shell._configure_lens()

    # ---- 滚动容器 ----
    def _wrap_scroll(self, w: QWidget) -> QWidget:
        from PySide6.QtWidgets import QFrame, QScrollArea
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        # Reserve the right gutter even when the current page fits vertically.
        sa.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        bar = sa.verticalScrollBar()
        bar.setObjectName('PageScrollBar')
        bar.setAccessibleName('页面垂直滚动条')
        bar.rangeChanged.connect(lambda minimum, maximum: bar.setEnabled(maximum > minimum))
        bar.setEnabled(False)
        # On narrow windows, keep controls beyond the right edge reachable.
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sa.horizontalScrollBar().setAccessibleName('页面水平滚动条')
        sa.setWidget(w)

        def refresh_glass(_):
            if self.centralWidget().liquid_glass and sa.widget() is not None:
                sa.widget().update()

        bar.valueChanged.connect(refresh_glass)
        sa.horizontalScrollBar().valueChanged.connect(refresh_glass)
        return sa

    def appearance_accent(self):
        return self.cfg.appearance_accent

    def appearance_dark(self):
        pack = self._theme_owner[0]
        return pack.dark if pack is not None else self.cfg.dark

    def appearance_card_style(self):
        pack = self._theme_owner[0]
        return pack.card_style if pack is not None else self.cfg.appearance_card_style

    def _theme_override(self, pack_id: str, key: str, default):
        value = self.cfg.appearance_theme_overrides.get(pack_id, {}).get(key, default)
        control = getattr(self, 'pages', {}).get('control')
        settings = getattr(control, 'appearance_settings', None)
        if settings is not None:
            value = settings.pending_override(pack_id, key, value)
        return value

    def _appearance_opacity(self, style):
        pack = self._theme_owner[0]
        if pack is not None:
            return self._theme_override(pack.id, 'opacity', pack.opacity)
        return self.cfg.appearance_liquid_opacity if style == 'liquid' else self.cfg.appearance_soft_opacity

    def _release_theme_resources(self):
        if not hasattr(self, '_theme_owner'):
            return
        control = getattr(self, 'pages', {}).get('control')
        if getattr(control, '_theme_dialog', None) is not None:
            control._theme_dialog.reject()
        if control is not None:
            control.theme_library.abort()
        _release_theme(self._theme_owner, self._theme_temporary)

    def theme_tokens(self):
        from . import theme

        class T:
            DARK = theme.DARK

            def __init__(self, dark, accent):
                self.dark = dark
                self.t = theme_colors(dark, accent)

            def __getattr__(self, k):
                return self.t[k]
        return T(self.appearance_dark(), self.appearance_accent())

    def apply_theme(self, dark: bool):
        # Theme or wallpaper changes invalidate the pixels of any active transition.
        motion._cancel_transition(self.stack)
        current = self.stack.currentWidget()
        if current is not None:
            motion._cancel_stagger(current)
        selected = self.cfg.appearance_theme_id
        if not selected:
            self.cfg.dark = dark
        packs = self.theme_store.scan()
        if migrate_legacy_theme_config(self.cfg, packs):
            if self.cfg.appearance_theme_id != selected:
                LOGBUF.write(f'[主题] 已将旧内置主题 {selected} 迁移至 {self.cfg.appearance_theme_id}')
            self.cfg.save()
            selected = self.cfg.appearance_theme_id
        previous, pack = self._theme_owner[0], packs.get(selected)
        if not set_active_theme(pack):
            LOGBUF.write(f'[主题] {selected} 的字体无法注册')
            packs.pop(selected)
            pack = None
        if selected and pack is None:
            LOGBUF.write(f'[主题] {selected} 不可用，已恢复内置默认')
            self.cfg.appearance_theme_id = ''
            self.cfg.save()
        self._theme_owner[0] = pack
        dark = self.appearance_dark()
        accent = self.appearance_accent()
        style = self.appearance_card_style()
        liquid = style == 'liquid'
        colors = appearance_colors(dark, accent, liquid=liquid)
        self.ctx['dark'] = dark
        self.ctx['theme'] = self.theme_tokens()
        control = self.pages['control']
        control.appearance_settings.set_theme_packs(packs)
        with QSignalBlocker(control.cmb_theme):
            control.cmb_theme.setCurrentIndex(int(dark))
        self.apply_wallpaper(reload=pack is not previous)
        self.centralWidget().set_glass_opacity(self._appearance_opacity(style) if liquid
                                               else self.cfg.appearance_liquid_opacity)
        for page in (self.pages['status'], self.pages['curve']):
            page.set_dark(dark)
        self.titlebar.set_dark(dark)
        self.titlebar.on_mode(self.cfg.curve_enabled)   # 徽章配色+文案随主题重置
        QApplication.instance().setPalette(build_palette(dark, accent, liquid=liquid))   # 裸 QLabel 文字兜底
        QApplication.instance().setStyleSheet(build_qss(dark, accent, style == 'soft', liquid=liquid,
                                                        soft_opacity=self._appearance_opacity(style)))
        self.sidebar.apply_theme(dark)
        from .brb03_curve import Brb03Curve
        from .curve_editor import CurveEditor
        from .extensions_ui import ExtensionCard
        for graph in self.findChildren(Brb03Curve):
            graph.set_dark(dark)
            graph.set_accent(colors['primary'])
        for graph in self.findChildren(CurveEditor):
            graph.dark = dark
            graph.update()
        for card in self.findChildren(ExtensionCard):
            card.set_accent(colors['primary'])
        for combo in self.findChildren(QComboBox):
            style_combo_popup(combo, colors)
        self._sync_widget_theme(self, dark, accent)
        control.theme_library.set_packs(packs)

    @staticmethod
    def _sync_widget_theme(root: QWidget, dark: bool, accent: str):
        for kind in (Toggle, GearSlider, CopyButton, motion.SelectionSlideOverlay):
            for widget in root.findChildren(kind):
                widget.set_dark(dark, accent)

    def apply_wallpaper(self, *, prepared=None, reload=False):
        pack = self._theme_owner[0]
        style = self.appearance_card_style()
        dark = self.appearance_dark()
        tint_alpha = None
        image_opacity = 100
        if pack is not None:
            path = pack.background_path
            blur = self._theme_override(pack.id, 'blur', pack.background.blur if pack.background else 0)
            tint_alpha = pack.background.tint_alpha if pack.background else None
            if style == 'solid':
                image_opacity = self._appearance_opacity(style)
        else:
            path = self.cfg.appearance_background if style != 'solid' else ''
            blur = self.cfg.appearance_background_blur if style != 'solid' else 0
        colors = appearance_colors(dark, self.appearance_accent(), liquid=style == 'liquid')
        loaded = self.centralWidget().set_background(
            path, blur, colors['bg'], dark, liquid=style == 'liquid', prepared=prepared,
            tint_alpha=tint_alpha, image_opacity=image_opacity, reload=reload)
        self.pages['control'].appearance_settings.refresh_background_state(loaded)
        self.stack.update()

    def apply_surface_opacity(self):
        style = self.appearance_card_style()
        if style == 'liquid':
            self.centralWidget().set_glass_opacity(self._appearance_opacity(style))
        elif style == 'soft':
            QApplication.instance().setStyleSheet(build_qss(
                self.appearance_dark(), self.appearance_accent(), True,
                soft_opacity=self._appearance_opacity(style)))
        elif self._theme_owner[0] is not None:
            self.apply_wallpaper()

    def ensure_page(self, key):
        factory = self._page_factories.get(key)
        if factory is not None:
            page = factory(self.ctx)
            scroll = self.wrappers[key]
            placeholder = scroll.takeWidget()
            scroll.setWidget(page)
            if placeholder is not None:
                placeholder.deleteLater()
            self.pages[key] = page
            del self._page_factories[key]
            accent = self.appearance_accent()
            dark = self.appearance_dark()
            colors = appearance_colors(dark, accent, liquid=self.appearance_card_style() == 'liquid')
            for combo in page.findChildren(QComboBox):
                style_combo_popup(combo, colors)
            self._sync_widget_theme(page, dark, accent)
        return self.pages[key]

    def switch_page(self, key: str):
        standard = model_info(self.worker.device)['model'] == 'BRB03'
        if standard and key in ('screen', 'buttons'):
            key = 'status'
        if key not in self.wrappers:
            return
        if key in self._page_factories:
            self.ensure_page(key)
        old = self.stack.currentWidget()
        new = self.wrappers[key]
        if old is new:
            self._cur_page_key = key      # 启动时首屏就是当前页, 也要记住, 否则后续方向恒为 0
            self.sidebar.mark(key)
            return
        self._cur_page_key = key
        if old is not None:
            motion._cancel_stagger(old)
        motion.page_swap(self.stack, old, new)
        self.sidebar.mark(key)
        if self.cfg.page_motion_preview and not self.centralWidget().lens_active:
            motion.tint_page_entry(self.stack)

    # ---- 快捷键 ----
    def _hotkey_join(self):
        """停掉旧热键线程并等它退出 (线程不退会一直占着 RegisterHotKey)。"""
        if self.hotkeys is None:
            return
        self.hotkeys.stop()
        try:
            self.hotkeys.join(1.0)
        except Exception:
            pass
        self.hotkeys = None

    def apply_hotkey_setting(self, on: bool):
        if getattr(self, 'simulated', False):
            return
        if on:
            # 重复开启: 先彻底停掉旧实例再新建, 防旧线程残留导致注册失败
            self._hotkey_join()
            self.hotkeys = HotkeyManager(overlay=self.overlay is not None)
            self.hotkeys.triggered.connect(self._on_hotkey)
            self.hotkeys.start()
        elif not on and self.hotkeys is not None:
            self._hotkey_join()

    def _on_hotkey(self, hk_id: int):
        model_id = model_info(getattr(getattr(self, 'worker', None), 'device', None))['model']
        if hk_id == HK_CYCLE_GEAR:
            if (model_id != 'BRB02'
                    or self.cfg.button_follow_enabled or self.cfg.tec_auto_enabled
                    or self.cfg.brb02_onboard_curve_enabled
                    or getattr(self.worker, '_paused', False)
                    or getattr(self.worker, '_uploading', False)):
                return
            self._gear_idx = (self._gear_idx + 1) % 5
            presets = ['低噪', '平衡', '强效', '超频', '极限']
            rpm = self.cfg.presets.get(presets[self._gear_idx], 1600)
            self.worker.apply_fixed_rpm(rpm)
            self.worker.gear_light_hook(self._gear_idx)
            # 与曲线页 _gear_clicked 收尾一致: 挡位落盘 + GUI 同步 (防御式, 页面可能未就绪)
            self.cfg.fixed_rpm = rpm
            self.cfg.save()
            # 与曲线页 _gear_clicked 收尾一致: 滑条/挡位卡/状态页标签同步 (防御式)
            try:
                self.pages['curve'].slider12.set_level(self._gear_idx * 3 + 2)   # 满档点同步
                self.pages['curve'].gear_btns[self._gear_idx].setChecked(True)   # 挡位卡选中
            except Exception:
                pass
            try:
                self.pages['status'].refresh_mode_labels()
            except Exception:
                pass
            self.tray.showMessage('挡位切换', f'{presets[self._gear_idx]} · {rpm} RPM',
                                  QSystemTrayIcon.Information, 1500)
        elif hk_id == HK_TOGGLE_SMART:
            if model_id == 'BRB03':
                cooling = getattr(getattr(self.worker, 'device', None), 'last_cooling', None) or {}
                self.set_exclusive_mode('manual' if cooling.get('mode') == 'curve' else 'curve')
            elif self.cfg.brb02_onboard_curve_enabled or self.cfg.curve_enabled:
                self.set_exclusive_mode('manual')
            else:
                self.set_exclusive_mode('onboard' if self.cfg.brb02_smart_engine == 'onboard' else 'curve')
        elif hk_id == HK_TOGGLE_OVERLAY:
            self.toggle_overlay(not bool(self.cfg.overlay_enabled))
        elif hk_id == HK_PROBE_FULLSCREEN and self.overlay is not None:
            # 在游戏里直接按 Ctrl+Alt+F4 取证 —— 不切前台, 现场才不会被破坏。
            try:
                ctrl = self.pages.get('control')
                fn = getattr(ctrl, '_ov_fullscreen_probe', None)
                if fn is not None:
                    self.tray.showMessage('全屏排障快照', '已记录现场并抓屏',
                                          QSystemTrayIcon.Information, 2000)
                    fn(quiet=True)
            except Exception as e:
                LOGBUF.write(f'[全屏排障] 热键取证失败: {e!r}')

    def _ensure_tray_overlay_action(self):
        menu = getattr(self, '_tray_menu', None)
        elev = getattr(self, '_tray_elevate_action', None)
        act = getattr(self, '_tray_overlay_action', None)
        if act is None and menu is not None:
            act = QAction('性能浮窗 (Ctrl+Alt+F3)', self)
            act.setCheckable(True)
            act.setChecked(bool(getattr(self.cfg, 'overlay_enabled', False)))
            act.toggled.connect(self.toggle_overlay)
            self._tray_overlay_action = act
        if menu is not None and act is not None and act not in menu.actions():
            if elev is not None and elev in menu.actions():
                menu.insertAction(elev, act)
            else:
                menu.addAction(act)
        return act

    def _attach_overlay(self, binary_path: str, *, sync_tray: bool = True) -> None:
        from brb02.fps_monitor import FpsMonitor
        from brb02.overlay import PerformanceOverlay

        ov = PerformanceOverlay(self.cfg, self.worker, fps_monitor=FpsMonitor(binary_path=binary_path))
        ov.enabledChanged.connect(self._sync_overlay_ui)
        ov.metricsUpdated.connect(self._on_overlay_metrics)
        ov.occlusionChanged.connect(self._on_overlay_occlusion)
        ov.exclusiveFullscreenChanged.connect(self._on_exclusive_fullscreen_changed)
        self.overlay = ov
        self.ctx['overlay'] = ov
        if sync_tray:
            self._ensure_tray_overlay_action()
            self._sync_overlay_ui(bool(getattr(self.cfg, 'overlay_enabled', False)))
            if hasattr(self, 'hotkeys'):
                self.apply_hotkey_setting(self.cfg.hotkeys_enabled)

    def unload_overlay(self, *, persist: bool = True) -> None:
        """Synchronously stop and detach the Performance Overlay so PresentMon files are unlocked."""
        ov = getattr(self, 'overlay', None)
        self.overlay = None
        if isinstance(getattr(self, 'ctx', None), dict):
            self.ctx['overlay'] = None
        if ov is not None:
            for sig_name, slot in (
                ('enabledChanged', self._sync_overlay_ui),
                ('metricsUpdated', self._on_overlay_metrics),
                ('occlusionChanged', self._on_overlay_occlusion),
                ('exclusiveFullscreenChanged', self._on_exclusive_fullscreen_changed),
            ):
                try:
                    getattr(ov, sig_name).disconnect(slot)
                except Exception:
                    pass
            try:
                ov.set_overlay_enabled(False, persist=False)
            except Exception:
                pass
            try:
                ov.shutdown(wait=True)
            except Exception:
                pass
            try:
                ov.deleteLater()
            except Exception:
                pass
        if persist and getattr(self.cfg, 'overlay_enabled', False):
            self.cfg.overlay_enabled = False
            self.cfg.save()
        menu = getattr(self, '_tray_menu', None)
        act = getattr(self, '_tray_overlay_action', None)
        if menu is not None and act is not None and act in menu.actions():
            menu.removeAction(act)
        if act is not None:
            try:
                act.deleteLater()
            except Exception:
                pass
        self._tray_overlay_action = None
        self._sync_overlay_ui(False)
        if hasattr(self, 'hotkeys'):
            self.apply_hotkey_setting(self.cfg.hotkeys_enabled)

    @staticmethod
    def _resolve_overlay_binary() -> str | None:
        if overlay_extension_binary is not _ORIG_OVERLAY_EXTENSION_BINARY:
            return overlay_extension_binary()
        return overlay_extension.overlay_extension_binary()

    def reload_extensions(self, *, notify_engine: bool = True) -> bool:
        """Hot-load or hot-unload extensions without restarting the toolbox."""
        if getattr(self, 'simulated', False):
            return False
        binary = self._resolve_overlay_binary()
        if binary:
            current_bin = getattr(getattr(self.overlay, 'fps_monitor', None), 'binary_path', None) if self.overlay is not None else None
            if self.overlay is None or str(current_bin or '') != str(binary):
                if self.overlay is not None:
                    self.unload_overlay(persist=False)
                self._attach_overlay(binary, sync_tray=True)
        elif self.overlay is not None:
            self.unload_overlay(persist=True)
        if notify_engine and hasattr(self.worker, 'reload_extensions'):
            try:
                self.worker.reload_extensions()
            except Exception as exc:
                LOGBUF.write(f'[扩展] 通知后台刷新扩展失败: {exc!r}')
        ctrl = self.pages.get('control')
        if ctrl is not None and hasattr(ctrl, 'rebuild_extensions_tab'):
            try:
                ctrl.rebuild_extensions_tab()
            except Exception as exc:
                LOGBUF.write(f'[扩展] 刷新扩展页失败: {exc!r}')
        return self.overlay is not None

    def toggle_overlay(self, on: bool):
        """切换性能浮窗开关 (托盘 / 快捷键 / 设置页共用入口, 绝不抢夺前台游戏焦点)。"""
        if getattr(self, 'simulated', False):
            self._sync_overlay_ui(False)
            return
        if self.overlay is None:
            return
        on = bool(on)
        self.overlay.set_overlay_enabled(on, persist=True)
        self._sync_overlay_ui(on)
        LOGBUF.write(f'[浮窗] 性能浮窗 = {"开启" if on else "关闭"}')

    def _sync_overlay_ui(self, on: bool):
        act = getattr(self, '_tray_overlay_action', None)
        if act is not None:
            act.blockSignals(True)
            act.setChecked(bool(on))
            act.blockSignals(False)
        ctrl = self.pages.get('control')
        if ctrl is not None and hasattr(ctrl, 'sync_overlay_state'):
            try:
                ctrl.sync_overlay_state(bool(on))
            except Exception:
                pass

    # ---- FPS 采集权限 ----
    def _fps_startup_verify(self):
        """启动 4s 后自动跑一次 PresentMon 限时自检, 把结论写进 app.log。

        目的: 用户不需要点任何按钮, 只要启动过一次, 日志里就有一份完整的
        「FPS 采集为什么不行」的判定 —— 排障不再依赖用户手动复现。
        """
        ov = getattr(self, 'overlay', None)
        mon = getattr(ov, 'fps_monitor', None) if ov is not None else None
        if mon is None:
            return
        cfg = getattr(self, 'cfg', None)
        if cfg is None or not getattr(cfg, 'overlay_enabled', False) \
                or 'fps' not in (getattr(cfg, 'overlay_items', None) or []):
            LOGBUF.write('[浮窗] 启动自检跳过: 浮窗未启用或未勾选 FPS 项')
            return
        LOGBUF.write('[浮窗] 启动自检开始: PresentMon 6s 限时采集 '
                     '(含 ~2s ETW 建会话固定开销)')

        def _work():
            try:
                r = mon.run_self_test(6.0)
                LOGBUF.write(
                    f'[浮窗] 启动自检结果: ok={r.get("ok")} stage={r.get("stage")} '
                    f'title={r.get("title")}')
                if r.get('detail'):
                    LOGBUF.write(f'[浮窗] 自检详情: {r.get("detail")}')
                if r.get('raw'):
                    LOGBUF.write('[浮窗] 自检原始输出: '
                                 + str(r['raw']).replace('\n', ' ⏎ ')[:600])
                # 同步落一份单文件结论, 用户只需发这一个 txt
                try:
                    d = os.environ.get('APPDATA') or os.path.expanduser('~')
                    p = os.path.join(d, 'Brb02Toolbox', 'fps_verdict.txt')
                    diag = mon.diagnose()
                    with open(p, 'w', encoding='utf-8') as f:
                        f.write(f'时间: {time.strftime("%Y-%m-%d %H:%M:%S")}\n')
                        f.write(f'管理员: {diag.get("backup_privilege")} '
                                f'(备份特权) / reason={__import__("ctypes").windll.shell32.IsUserAnAdmin()}\n')
                        f.write(f'结论: ok={r.get("ok")} stage={r.get("stage")}\n')
                        f.write(f'标题: {r.get("title")}\n')
                        f.write(f'详情: {r.get("detail")}\n')
                        f.write(f'PresentMon: {diag.get("binary")}\n')
                        f.write(f'命令: {" ".join(diag.get("command") or [])}\n')
                        f.write(f'stderr: {r.get("raw")}\n')
                except Exception:
                    pass
            except Exception as e:
                LOGBUF.write(f'[浮窗] 启动自检异常: {e!r}')

        threading.Thread(target=_work, name='FpsStartupVerify', daemon=True).start()

    def _on_overlay_metrics(self, metrics: dict):
        """使用浮窗已采集的 FPS 诊断快照记录状态跃迁和心跳。"""
        diag = metrics.get('fps_diagnostics')
        if not diag:
            self._fps_log_key = None
            return
        st = metrics.get('fps_status')
        fps = metrics.get('fps')
        # 状态跃迁 或 首次拿到 FPS 时记一次日志
        key = (st, 'fps' if fps else ('rows' if diag.get('frame_rows') else 'silent'))
        if key != getattr(self, '_fps_log_key', None):
            self._fps_log_key = key
            LOGBUF.write(
                f'[浮窗] FPS 采集: status={st} '
                f'fps={fps} 原始行={diag.get("raw_lines")} 帧行={diag.get("frame_rows")} '
                f'活动进程={diag.get("active_procs")} bin={os.path.basename(diag.get("binary") or "-")}'
                + (f' err={diag.get("last_error")[:200]}' if diag.get('last_error') else '')
            )
        # 心跳: 每 15s 无条件记一行, 「采一会就断」时能看到断点的前后状态
        now = time.time()
        if now - getattr(self, '_fps_hb_ts', 0.0) >= 15.0:
            self._fps_hb_ts = now
            LOGBUF.write(
                f'[浮窗] FPS 心跳: fps={fps} 1%低={(metrics or {}).get("fps1low")} '
                f'选中={(metrics or {}).get("app") or "-"} '
                f'原始行={diag.get("raw_lines")} '
                f'帧行={diag.get("frame_rows")} 活动进程={diag.get("active_procs")} '
                f'静默={diag.get("last_feed_age_s")}s 分块={diag.get("chunk_count")}'
                f'(失败{diag.get("chunk_fail")}) 传输={diag.get("transport")} '
                f'呈现进程={diag.get("top_apps")} 交换链={diag.get("chains")} '
                f'被滤={diag.get("filtered")}'
            )
        if 'fps' in (self.cfg.overlay_items or []):
            self._trace_fps(fps, metrics.get('fps1low'), metrics.get('app') or '')
        if st == 'no_admin' and not self._fps_admin_hint_shown:
            self._fps_admin_hint_shown = True
            self.tray.showMessage(
                'FPS 需要管理员权限',
                'PresentMon 无法创建 ETW 会话, 所以 FPS 显示 --。'
                '右键托盘 →「以管理员身份重启」后即可显示。',
                QSystemTrayIcon.Information, 8000)
        elif st == 'running':
            self._fps_admin_hint_shown = False

    def _trace_fps(self, fps, low1, app: str):
        """记录「浮窗此刻到底显示了什么」到 fps_trace.csv。

        采样间隔 = 浮窗刷新节拍 (300ms), 不是 1 秒 —— 实测教训: 原先用
        `now - last < 1.0` 去节流, 但浮窗是 300ms 一拍, 真正落盘间隔变成 1.2s,
        于是每 5~6 秒漏 1 秒 (60 秒里丢 9 秒)。对手分析时不能用"行号×1秒"推时刻。
        更关键的是: 1Hz 采样抓不到两次采样之间的瞬时低值 —— 实测有一张截图浮窗显示
        178, 而 1Hz trace 全量最小值是 195, 无法判定这个 178 是真实卡顿还是 UI 抖动。
        改成 300ms 落盘 (约 3.3 行/秒, 4MB 轮转 ≈ 8 小时) 才能定论。
        """
        try:
            now = time.time()
            if getattr(self, '_trace_path', None) is None:
                base = os.environ.get('APPDATA') or os.path.expanduser('~')
                d = os.path.join(base, 'Brb02Toolbox')
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, 'fps_trace.csv')
                try:
                    if os.path.exists(p) and os.path.getsize(p) > 4 * 1024 * 1024:
                        os.replace(p, p + '.1')
                except OSError:
                    pass
                new = not os.path.exists(p)
                with open(p, 'a', encoding='utf-8') as f:
                    if new:
                        f.write('epoch,iso,fps,fps1low,app\n')
                self._trace_path = p
            with open(self._trace_path, 'a', encoding='utf-8') as f:
                f.write(f'{now:.3f},{time.strftime("%H:%M:%S", time.localtime(now))}'
                        f'.{int((now % 1) * 1000):03d},'
                        f'{fps if fps is not None else ""},'
                        f'{low1 if low1 is not None else ""},{app}\n')
        except Exception:
            pass

    # ---- 全屏遮挡 ----
    def _on_fps_selfhealed(self, n: int):
        """采集链自愈重启 (raw_lines 30s 不增长)。"""
        LOGBUF.write(f'[浮窗] FPS 采集链自愈重启 (第 {n} 次) —— '
                     f'上一轮 30s 无新 CSV 行')

    def _on_overlay_occlusion(self, occluded: bool, cover: str):
        """浮窗被别的窗口盖住/压掉时记一条 —— 全屏游戏"看不到浮窗"的判定依据。"""
        if occluded:
            LOGBUF.write(f'[浮窗] ⚠️ 被遮挡: {cover} (已尝试置顶保活)')
            if not getattr(self, '_occl_hint_shown', False):
                self._occl_hint_shown = True
                self.tray.showMessage(
                    '浮窗被全屏窗口遮挡',
                    '若游戏处于「独占全屏」模式，置顶浮窗会被系统合成层绕过。'
                    '请检查游戏设置，建议把游戏画面改为「无边框窗口 / 全屏窗口化」。',
                    QSystemTrayIcon.Information, 9000)
        else:
            self._occl_hint_shown = False
            LOGBUF.write('[浮窗] 遮挡解除 (浮窗已处于最顶层)')

    def _on_exclusive_fullscreen_changed(self, is_exclusive: bool, desc: str):
        """处理独占全屏检测事件: 引导用户切为全屏窗口化 / 无边框。"""
        if is_exclusive:
            LOGBUF.write(f'[浮窗] ⚠️ 检测到游戏独占全屏: {desc} (DWM桌面合成已暂停)')
            if not getattr(self, '_exclusive_hint_shown', False):
                self._exclusive_hint_shown = True
                self.tray.showMessage(
                    '检测到游戏独占全屏',
                    '当前游戏处于「独占全屏」模式，系统 DWM 停止桌面合成导致置顶浮窗未可呈现。'
                    '建议在游戏设置中切换为「全屏窗口化 / 无边框」，即可正常显示实时浮窗。',
                    QSystemTrayIcon.Information, 8000)
        else:
            self._exclusive_hint_shown = False
            LOGBUF.write('[浮窗] 退出独占全屏模式，恢复桌面置顶合成')
            try:
                self.overlay._burst_topmost()
            except Exception:
                pass

    def relaunch_as_admin(self):
        """以管理员权限重启本程序 (FPS 采集的 ETW 会话需要管理员)。"""
        if not getattr(sys, 'frozen', False):
            self.tray.showMessage(
                '源码模式请手动提权',
                '请在「以管理员身份运行」的终端里执行: py -3.14 main.py',
                QSystemTrayIcon.Information, 6000)
            return
        try:
            import ctypes
            from brb02.process_lifecycle import restart_as_admin
            self._really_quit = True
            if not restart_as_admin():
                self._really_quit = False
                self.tray.showMessage('提权被拒绝', '已保持当前权限继续运行。',
                                      QSystemTrayIcon.Warning, 4000)
                return
            LOGBUF.write('[浮窗] 已请求以管理员身份重启')
            QTimer.singleShot(300, self.real_quit)
        except Exception as e:
            self._really_quit = False
            LOGBUF.write(f'[浮窗] 提权重启失败: {e!r}')

    # ---- 托盘 ----
    def _show(self):
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def hide_to_tray(self):
        """关闭窗口时隐藏到托盘。提示按用户设置每次启动最多显示一次。"""
        if getattr(self, 'simulated', False):
            self.real_quit()
            return
        self.hide()
        # Startup directly into the tray does not emit a hide event.
        self._set_ui_suspended(True)
        shell = self.centralWidget()
        if isinstance(shell, AppearanceShell):
            shell._configure_lens()
        if getattr(self.cfg, 'tray_close_notice', False) and not self._tray_hint_shown:
            self._tray_hint_shown = True
            self.tray.showMessage('Alp 工具箱仍在运行',
                                  '散热器控制持续后台运行。点托盘图标打开窗口, '
                                  '退出请右键托盘菜单选「退出」。',
                                  QSystemTrayIcon.Information, 3000)

    def _set_fast_mode(self, on: bool):
        """Settings and tray share one persisted user preference."""
        from . import motion
        on = bool(on)
        cfg = getattr(self, 'cfg', None)
        if cfg is not None and cfg.motion_fast_mode != on:
            cfg.motion_fast_mode = on
            cfg.save()
        motion.set_fast_mode(on)
        if on and getattr(self, 'stack', None) is not None:
            motion._cancel_transition(self.stack)
        try:
            from .widgets import FanIcon
            for fi in self.findChildren(FanIcon):
                fi._fast_mode = on
            for widget in self.findChildren(QWidget):
                sync = getattr(widget, 'sync_motion', None)
                if callable(sync):
                    sync()
        except Exception:
            pass
        sync_ui = getattr(self, '_sync_motion_ui', None)
        if callable(sync_ui):
            sync_ui()
        LOGBUF.write(f'[动效] 流畅优先 = {on}')

    def _set_page_preview(self, on: bool):
        self.cfg.page_motion_preview = bool(on)
        self.cfg.save()
        motion._cancel_transition(self.stack)
        for wrapper in self.wrappers.values():
            motion._cancel_stagger(wrapper)
        sync_ui = getattr(self, '_sync_motion_ui', None)
        if callable(sync_ui):
            sync_ui()

    def _sync_motion_ui(self):
        for name, checked in (('_tray_fast_action', self.cfg.motion_fast_mode),
                              ('_tray_page_preview_action', self.cfg.page_motion_preview)):
            action = getattr(self, name, None)
            if action is not None:
                blocked = action.blockSignals(True)
                action.setChecked(bool(checked))
                action.blockSignals(blocked)
        ctrl = self.pages.get('control')
        if ctrl is not None:
            ctrl.sync_motion_preferences()

    def real_quit(self):
        """托盘「退出」: 优雅真退出 (走 closeEvent 停 worker/热键, 不留后台)。"""
        self._really_quit = True
        QApplication.instance().setQuitOnLastWindowClosed(False)
        self.close()

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self._show()

    def _open_tray_info(self):
        self._update_tray_info()
        self._tray_timer.start()

    def _update_tray_info(self):
        """Refresh the tray menu on open and while it is visible."""
        t = self.worker.temps
        conn = bool(self.is_connected)
        rpm = self.last_rpm or 0

        def fmt(v, unit, *, gpu_sleeping=False):
            if v and v > 0:
                return f'{v:.0f}{unit}'
            return '休眠中' if gpu_sleeping else '无数据'

        from brb02.runtime.dgpu_guard import GPU_STATE_NOT_POLLED
        gpu_sleeping = (getattr(t, 'gpu_temp_source', None) == GPU_STATE_NOT_POLLED)
        self.tray_info['device'].setText(f'{model_info(self.worker.device)["device_name"]}: {"已连接" if conn else "未连接"}')
        self.tray_info['cpu_t'].setText(f'CPU 温度: {fmt(t.cpu, "°C")}')
        self.tray_info['gpu_t'].setText(f'GPU 温度: {fmt(t.gpu, "°C", gpu_sleeping=gpu_sleeping)}')
        self.tray_info['cpu_p'].setText(f'CPU 功耗: {fmt(t.cpu_power, " W")}')
        self.tray_info['gpu_p'].setText(f'GPU 功耗: {fmt(t.gpu_power, " W", gpu_sleeping=gpu_sleeping)}')
        self.tray_info['rpm'].setText(f'风扇转速: {rpm} RPM' if rpm else '风扇转速: 无数据')

    def _rebuild_curve_menu(self):
        """温控曲线子菜单: 每次展开时按当前方案重建"""
        m = self.menu_curve
        m.clear()
        if model_info(self.worker.device)['model'] == 'BRB03':
            from brb02.brb03_profiles import list_brb03_profile_names
            active = getattr(self.cfg, 'brb03_curve_active', '默认')
            for name in list_brb03_profile_names(self.cfg):
                a = QAction(name, self)
                a.setCheckable(True)
                a.setChecked(name == active)
                a.triggered.connect(lambda _=False, n=name: self._switch_profile(n))
                m.addAction(a)
            return
        onboard = self.cfg.use_onboard_profiles()
        active = self.cfg.brb02_onboard_curve_active if onboard else self.cfg.curve_active
        profiles = self.cfg.brb02_onboard_curve_profiles if onboard else self.cfg.curve_profiles
        for name in ['默认'] + sorted(set(profiles) - {'默认'}):
            a = QAction(name, self)
            a.setCheckable(True)
            a.setChecked(name == active)
            a.triggered.connect(lambda _=False, n=name: self._switch_profile(n))
            m.addAction(a)

    def _switch_profile(self, name):
        """托盘切换曲线方案: 与曲线页同一入口, 编辑器/缓存自动同步"""
        if model_info(self.worker.device)['model'] == 'BRB03':
            try:
                controls = self.pages['control'].brb03_panel.controls
                controls.apply_curve_profile_by_name(name, apply_now=self.is_connected)
            except Exception:
                pass
            return
        if self.cfg.use_onboard_profiles():
            self._apply_onboard_profile(name)
            return
        try:
            self.pages['curve']._profile_switched(name)
        except Exception:
            pass

    def _tray_curve(self, on: bool):
        """同步托盘/标题栏/各页开关的智能变频显示 (**不改配置** —— 配置统一由
        set_exclusive_mode 管, 免得绕过互斥)。"""
        self.pages['status'].sync_smart(on)
        self.pages['curve'].sync_smart(on)
        self.pages['control'].sync_smart(on)
        self._tray_curve_action.blockSignals(True)
        self._tray_curve_action.setChecked(on)
        self._tray_curve_action.blockSignals(False)
        self.titlebar.on_mode(on)

    def _tray_mode(self, mode: str, on: bool):
        """托盘切换控制方式: 开启某个模式 (自动关掉其余); 取消则回到手动。"""
        if (on and mode == 'curve' and self.cfg.brb02_smart_engine == 'onboard'
                and model_info(self.worker.device)['model'] == 'BRB02'):
            mode = 'onboard'
        self.set_exclusive_mode(mode if on else 'manual')

    def _sync_tray_mode_actions(self):
        """托盘三项与配置同步; 已激活的保持可点 (以便取消), 其余置灰 (用户要求)。"""
        cfg = self.cfg
        if model_info(getattr(getattr(self, 'worker', None), 'device', None))['model'] == 'BRB03':
            cooling = getattr(getattr(self.worker, 'device', None), 'last_cooling', None) or {}
            is_curve = (cooling.get('mode') == 'curve')
            self._tray_onboard_action.setVisible(False)
            self._tray_curve_action.blockSignals(True)
            self._tray_curve_action.setChecked(is_curve)
            self._tray_curve_action.blockSignals(False)
            self._tray_curve_action.setEnabled(bool(self.is_connected))
            for act in (self._tray_tec_action, self._tray_follow_action):
                act.blockSignals(True)
                act.setChecked(False)
                act.blockSignals(False)
                act.setEnabled(False)
            return
        self._tray_onboard_action.setVisible(True)
        active = ('onboard' if cfg.brb02_onboard_curve_enabled else
                  'curve' if cfg.curve_enabled else
                  'tec' if cfg.tec_auto_enabled else
                  'follow' if cfg.button_follow_enabled else None)
        for key, act, val in (('curve', self._tray_curve_action, cfg.curve_enabled),
                              ('onboard', self._tray_onboard_action, cfg.brb02_onboard_curve_enabled),
                              ('tec', self._tray_tec_action, cfg.tec_auto_enabled),
                              ('follow', self._tray_follow_action, cfg.button_follow_enabled)):
            act.blockSignals(True)
            act.setChecked(bool(val))
            act.blockSignals(False)
            act.setEnabled(active in (None, key))

    def sync_curve_toggle(self, on: bool):
        self._tray_curve(on)
        self.sync_mode_exclusivity()

    def toggle_exclusive_mode(self, mode):
        key = {'onboard': 'brb02_onboard_curve_enabled', 'curve': 'curve_enabled',
               'follow': 'button_follow_enabled', 'tec': 'tec_auto_enabled'}.get(mode)
        self.set_exclusive_mode('manual' if key and getattr(self.cfg, key) else mode)

    def _apply_onboard_profile(self, name=None):
        from .brb02_onboard_curve import apply_profile
        profile = self.cfg.onboard_profile(name)
        if profile:
            result = apply_profile(self.ctx, name, profile)
            editor = self.pages['curve'].onboard
            if result.get('ok') and name is not None:
                editor.reload_profiles()
            editor.note.setText(result['message'])
            if not result.get('ok'):
                self.pages['status'].tgl_smart.setToolTip(result['message'])

    def set_exclusive_mode(self, mode: str):
        """在手动、主机曲线、板载曲线、按键跟随和自动档位间切换。"""
        cfg = self.cfg
        if model_info(getattr(getattr(self, 'worker', None), 'device', None))['model'] == 'BRB03':
            if mode in ('curve', 'manual'):
                try:
                    controls = self.pages['control'].brb03_panel.controls
                    controls.quick_set_smart(mode == 'curve')
                except Exception:
                    pass
                self._sync_tray_mode_actions()
            return
        if mode not in ('manual', 'curve', 'follow', 'tec', 'onboard'):
            return
        if mode == 'onboard':
            self._apply_onboard_profile()
            return
        if mode == 'curve':
            cfg.brb02_smart_engine = 'host'
        cfg.curve_enabled = mode == 'curve'
        cfg.button_follow_enabled = mode == 'follow'
        cfg.tec_auto_enabled = mode == 'tec'
        cfg.brb02_onboard_curve_enabled = mode == 'onboard'
        if mode != 'onboard' and hasattr(getattr(self, 'worker', None), '_forget_onboard'):
            self.worker._forget_onboard()
        cfg.save()
        self.sync_mode_exclusivity()

    def sync_mode_exclusivity(self):
        """让每个页面按当前互斥状态刷新自己的控件 (置灰 + 说明原因), 托盘菜单一并同步。"""
        for key in ('status', 'curve', 'control', 'buttons'):
            pg = self.pages.get(key)
            fn = getattr(pg, 'sync_mode_state', None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        try:
            if model_info(getattr(getattr(self, 'worker', None), 'device', None))['model'] == 'BRB03':
                cooling = getattr(getattr(self.worker, 'device', None), 'last_cooling', None) or {}
                self.titlebar.on_mode(cooling.get('mode') == 'curve')
            else:
                self._tray_curve(self.cfg.curve_enabled)      # 标题栏模式徽章 + 各页开关回填
            self._sync_tray_mode_actions()
        except Exception:
            pass

    def refresh_curve_cache(self):
        self._curve_cache = None
        try:
            self.curveChanged.emit()
        except Exception:
            pass

    def curve_pct(self):
        """曲线 → **19 点**百分比, 与曲线编辑器**同一重采样** (`CurveEditor.resample_pairs`)。

        ⚠️ 2026-10-08 修复: 旧实现直接 `[round(rpm/4800*100) for (t,rpm) in cfg.curve]` ——
        当 `cfg.curve` 少于 19 点 (默认曲线 / 曲线方案预设就是 4 个锚点) 时只返回 4 个值,
        状态页的 `set_curve` 只好用最后一个值补满 19 点 ⇒ **图形被压扁在前 4 个温度点
        (20/25/30/35°C) 之后一路拉平**, 与曲线页画的不是同一条曲线 (用户截图实测:
        4 锚点 `[[40,2000],[60,3000],[80,4000],[90,4500]]` → 状态页 `[42,62,83,94,94,…]`,
        曲线页 `[42,42,42,42,42,47,…,94]`)。改为复用编辑器的线性插值, 两处显示从此一致。
        """
        if self._curve_cache is None:
            from .curve_editor import CurveEditor      # 延迟导入, 避免与 pages 的导入环
            self._curve_cache = CurveEditor.resample_pairs(self.cfg.curve, MAX_RPM)
        return self._curve_cache

    def _set_ui_suspended(self, suspended):
        if not hasattr(self, 'ui_timer') or suspended == self._ui_suspended:
            return
        self._ui_suspended = suspended
        if getattr(self, '_shutdown_started', False) or getattr(self, '_shutdown_ready', False):
            return
        self.ui_timer.start(10000 if suspended else 3000)
        if not suspended:
            status, temps, info = self._deferred_status, self._deferred_temps, self._deferred_info
            self._deferred_status = self._deferred_temps = self._deferred_info = None
            if info is not None:
                self._on_info(info)
            if status is not None:
                self._on_status(status)
            if temps is not None:
                self._on_temps(*temps)
            self._ui_heartbeat()

    def _ui_heartbeat(self):
        cpu, gpu = self.worker.temps.snapshot()
        cpu_text = f'{cpu:.0f}°C' if cpu else '—'
        gpu_text = f'{gpu:.0f}°C' if gpu else '—'
        if getattr(self.worker.device, 'model_id', '') == 'BRB03':
            from brb02.brb03_cooling import mode_text
            mode = mode_text(getattr(self.worker.device, 'last_cooling', None))
        else:
            mode = brb02_mode_text(self.cfg)
        if self._owns_tray():
            self.tray.setToolTip(
                f'{APP_NAME} {mode}\n'
                f'风扇 {"--" if self._rpm_pending else self.last_rpm} RPM\n'
                f'CPU {cpu_text} · GPU {gpu_text}')
        if self._ui_suspended:
            return
        self.titlebar.on_mode(self.cfg.curve_enabled)
        self.pages['curve'].tick_ui()
        self.pages['buttons'].tick_ui()      # 物理按键页: 刷新"当前设备档位"显示

    # ---- worker 信号 ----
    def _on_status(self, st: dict):
        self._rpm_pending = bool(st.get('pending') or st.get('rpm') is None)
        self.last_rpm = 0 if self._rpm_pending else st['rpm']
        # 忙态变化也可能只随快照送达，屏幕操作不依赖页面可见性或重新选图。
        self.sync_screen_param_push()
        if not self._ui_suspended:
            dev = getattr(self.worker, 'device', None)
            pop_fn = getattr(dev, 'pop_brb03_pushed_snapshot', None)
            if callable(pop_fn):
                pushed = pop_fn()
                if pushed:
                    ctrl = self.pages.get('control')
                    panel = getattr(ctrl, 'brb03_panel', None)
                    controls = getattr(panel, 'controls', None)
                    if controls is not None:
                        controls.finished({
                            'ok': True,
                            'action': 'device_push',
                            'snapshot': pushed,
                            'message': '已同步机身物理按键切换',
                        })
                    self._sync_device_capabilities()
        if self._ui_suspended:
            self._deferred_status = st
            return
        self.titlebar.on_status(st, self.appearance_dark())
        self.pages['status'].on_status(st)
        # 控制页「实时速度」也走每 tick 通道 (2026-10-08: 旧版只在 15s 的 on_info 刷, 明显滞后)
        self.pages['control'].on_status(st)

    def _on_temps(self, cpu, gpu):
        if self._ui_suspended:
            self._deferred_temps = (cpu, gpu)
            return
        from brb02.temps import display_temperature

        reader = self.worker.temps
        raw_cpu = getattr(reader, 'cpu', None)
        if isinstance(raw_cpu, (int, float)) and 90 <= raw_cpu < 120:
            cpu = raw_cpu
        raw_gpu = getattr(reader, 'gpu', None)
        if isinstance(raw_gpu, (int, float)) and 90 <= raw_gpu < 120:
            gpu = raw_gpu
        gpu_source = getattr(reader, 'gpu_temp_source', None)
        from brb02.runtime.dgpu_guard import GPU_STATE_UNAVAILABLE
        if gpu_source == GPU_STATE_UNAVAILABLE:
            gpu = 0.0
        if getattr(self.cfg, 'smooth_temperature_display', True):
            previous_cpu, previous_gpu = getattr(self, '_display_temperatures', (0.0, 0.0))
            cpu = display_temperature(previous_cpu, cpu)
            gpu = display_temperature(previous_gpu, gpu)
        self._display_temperatures = (cpu, gpu)
        self.titlebar.on_temps(cpu, gpu, self.appearance_dark())
        self.pages['status'].on_temps(cpu, gpu)
        self.pages['curve'].onboard.on_temps(cpu, gpu)
        buttons = self.pages.get('buttons')
        if hasattr(buttons, 'onboard'):
            buttons.onboard.on_temps(cpu, gpu)
        self.pages['control'].on_temps(cpu, gpu)

    def _on_device_gear(self, level: int, rpm: int):
        """物理按钮换档被工具箱接管 (worker 发起, 仅告知)。"""
        # 物理按键控制模式: 是"跟随"而不是"接管", 日志与提示文案要区分开 (否则误导用户)
        follow = bool(getattr(self.cfg, 'button_follow_enabled', False))
        speed = '智能变频' if rpm < 0 else f'{int(rpm)} RPM'
        if follow:
            LOGBUF.write(f'[按键] 已跟随物理按键: LV{level} · {speed}')
        else:
            LOGBUF.write(f'[档位] 物理按钮换档 (L{level} · {speed}) —— 已按当前模式接管')
        if self._owns_tray():
            try:
                self.tray.showMessage(
                    '挡位切换',
                    f'物理按键 LV{level} · {speed}' + ('（工具箱跟随）' if follow else '（已接管）'),
                    QSystemTrayIcon.Information, 1500)
            except Exception:
                pass
            self.tray.setToolTip(f'{APP_NAME} — L{level} · {speed}')
        try:
            if follow:
                self.pages['status'].on_follow_gear(level, rpm)
            else:
                self.pages['status'].refresh_mode_labels()
        except Exception:
            pass
        try:
            self.pages['buttons']._update_level()        # 按键页的"当前设备档位"立即刷新
        except Exception:
            pass

    def _on_conn(self, ok, msg):
        import time as _t
        self.is_connected = ok
        if not ok:
            self._deferred_status = self._deferred_info = None
            # 断线: 转速数据源失效, 复位显示并立即刷新托盘信息行
            self.last_rpm = 0
            self._rpm_pending = False
        self.titlebar.on_conn(ok)
        # ⚠️ 连接态必须**立即**反映到两个页面 —— 放在日志节流**之前**
        # (旧版把 pages['status'].on_info 放在节流之后, 且完全不通知控制页 ⇒ 连接/断开后
        #  最长 15s 页面还显示旧状态)
        identity = model_info(self.worker.device)
        previous = self._info_cache or {}
        if previous.get('model') != identity['model']:
            self.last_rpm = 0
            self._info_cache = {}
            self._on_status({'rpm': None, 'pending': True} if ok else {'rpm': 0})
        _info = {**(self._info_cache if ok else {}), **identity}
        if identity['model'] == 'BRB02' and self.cfg.button_follow_enabled:
            _info.pop('cooling', None)
        self.titlebar.on_mode(self.cfg.curve_enabled)
        self._sync_device_capabilities()
        self.pages['status'].on_info(_info)
        self.pages['control'].on_info(_info)
        self._update_tray_info()
        if not msg:
            return
        from brb02.device_models import is_manual_disconnect_cancel_error
        now_mono = _t.monotonic()
        if ok:
            self._manual_disconnect_ts = None
        elif msg.startswith('已断开'):
            self._manual_disconnect_ts = now_mono
        elif (
            getattr(self, '_manual_disconnect_ts', None) is not None
            and (now_mono - self._manual_disconnect_ts) <= 3.0
            and is_manual_disconnect_cancel_error(msg)
        ):
            return
        # 相同消息节流: 5 秒内不重复写日志 (只节流日志, 不再影响界面刷新)
        if msg == getattr(self, '_last_conn_msg', None) and \
                _t.time() - getattr(self, '_last_conn_msg_ts', 0) < 5.0:
            return
        self._last_conn_msg = msg
        self._last_conn_msg_ts = _t.time()
        LOGBUF.write(f'[连接] {msg}')

    def _on_info(self, info: dict):
        self._info_cache = info
        if self._ui_suspended:
            self._deferred_info = info
            return
        self.titlebar.on_mode(self.cfg.curve_enabled)
        self.pages['status'].on_info(info)
        self.pages['control'].on_info(info)
        self._sync_device_capabilities()

    def _sync_device_capabilities(self):
        standard = model_info(self.worker.device)['model'] == 'BRB03'
        from .device_integration import update
        update(self)
        current = getattr(self, '_cur_page_key', '')
        if standard and current in ('screen', 'buttons'):
            self.switch_page('status')
        self.sync_mode_exclusivity()
        if getattr(self, '_tray_timer', None) is not None and self._tray_timer.isActive():
            self._update_tray_info()

    def closeEvent(self, e):
        # 注销/关机: 系统会话保存阶段也发 close 事件, 藏托盘会被整体吞掉 → 强制真退出
        if not self._really_quit and QApplication.instance().isSavingSession():
            self._really_quit = True
        if not self._really_quit and e.spontaneous():
            e.ignore()                      # ✕ / Alt+F4: 隐藏到托盘, 不退出
            self.hide_to_tray()
            return
        if getattr(self, '_shutdown_ready', False):
            self._release_theme_resources()
            e.accept()
            return
        e.ignore()
        if getattr(self, '_shutdown_started', False):
            return
        if getattr(self, 'simulated', False):
            from brb02.ai_assistant.host import shutdown_ai_assistant
            shutdown_ai_assistant(self)
            self.pages['control'].brb03_panel.shutdown()
            self.worker.stop()
            self.ui_timer.stop()
            self._tray_timer.stop()
            self._shutdown_ready = True
            self._release_theme_resources()
            e.accept()
            return
        self._shutdown_started = True
        from brb02.ai_assistant.host import shutdown_ai_assistant
        shutdown_ai_assistant(self)
        self.setEnabled(False)
        self.setWindowTitle(APP_NAME + ' — 正在退出…')
        # Capture cancellation needs the worker alive until its result is saved.
        control_page = getattr(self, 'pages', {}).get('control')
        self._capture_shutdown_panel = getattr(control_page, 'brb03_panel', None)
        if self._capture_shutdown_panel is not None:
            self._capture_shutdown_panel.shutdown()
        self._worker_stop_requested = False
        if self._capture_shutdown_panel is None or not self._capture_shutdown_panel.is_busy():
            self.worker.stop()
            self._worker_stop_requested = True
        devices_page = (None if 'devices' in getattr(self, '_page_factories', {})
                        else getattr(self, 'pages', {}).get('devices'))
        if devices_page is not None:
            devices_page.shutdown()
        self.ui_timer.stop()
        self._tray_timer.stop()
        if self.hotkeys:
            self.hotkeys.stop()
        if self.overlay is not None:
            self.overlay.shutdown(wait=False)

        # Keep Qt objects alive while native threads/PresentMon are being released.
        # Only the final poll is allowed to close the window and stop the event loop.
        def cleanup():
            try:
                if self.overlay is not None:
                    self.overlay.fps_monitor.shutdown()
                if self.hotkeys:
                    self.hotkeys.join()
            except Exception as exc:
                LOGBUF.write(f'[退出] 后台清理异常: {exc!r}')
        self._shutdown_thread = threading.Thread(target=cleanup, name='Alp-Shutdown', daemon=True)
        self._shutdown_thread.start()
        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(50)
        self._shutdown_timer.timeout.connect(self._poll_shutdown)
        self._shutdown_timer.start()

    def _poll_shutdown(self):
        panel = getattr(self, '_capture_shutdown_panel', None)
        if panel is not None and panel.is_busy():
            return
        if not getattr(self, '_worker_stop_requested', False):
            self.worker.stop()
            self._worker_stop_requested = True
        devices_page = (None if 'devices' in getattr(self, '_page_factories', {})
                        else getattr(self, 'pages', {}).get('devices'))
        if devices_page is not None and devices_page.is_busy():
            return
        if self.worker.isRunning() or self._shutdown_thread.is_alive():
            return
        self._shutdown_timer.stop()
        self._shutdown_ready = True
        if self._owns_tray():
            self.tray.hide()
        self.close()
        if self._really_quit:
            QApplication.quit()
