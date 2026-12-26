# -*- coding: utf-8 -*-
"""动效系统 —— 复刻 FanControl 2.9.0 的动效语言 (Qt 版)。

来源: `docs-ref/动效复刻手册.md` (从 FanControl Next.js 产物逐条还原的原始数值, 非估算)。

设计哲学 (手册 §0): **快 (120–320ms)、轻 (位移 ≤18px + 透明度)、只在一个签名缓动上统一**。

本模块只做动效, 不碰业务。Qt 移植要点 (交接文档 §7 实测结论):
  - 页面由 QStackedWidget 布局托管。侧栏即时切换，选用动效时只淡入当前页。
  - QSS 不支持 transition ⇒ hover 走「动画阴影 + QSS :hover 态」组合;
  - QGraphicsOpacityEffect 用完**必须移除** (常驻会让子树离屏合成掉帧);
  - 一切时长过 `duration()` —— 系统开了"减少动态效果"全部退化为瞬时, ALP_NO_ANIM=1 可强制。
"""
from __future__ import annotations

import atexit
import ctypes
import math
import os
import sys
import time as _time
from collections import deque
from copy import copy
from ctypes.wintypes import MSG

from PySide6.QtCore import (QAbstractAnimation, QAbstractNativeEventFilter, QEasingCurve,
                            QEvent, QObject, QPoint, QPointF, QPropertyAnimation,
                            QRect, QRectF, Qt, QTimer, Property, Signal)
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QApplication, QButtonGroup, QDialog, QFrame, QGraphicsDropShadowEffect,
                               QGraphicsOpacityEffect, QLabel, QScrollArea,
                               QWidget)
from shiboken6 import isValid as _qt_valid

from .theme import theme_colors

# ─────────────────────────── 令牌 (手册 §1) ───────────────────────────
EASE_SIGNATURE = (0.22, 1.0, 0.36, 1.0)      # 签名缓动 easeOutQuint 系, 全应用统一
EASE_EXPO = (0.16, 1.0, 0.3, 1.0)            # 长过渡 (420ms)
EASE_BACK = (0.18, 0.9, 0.26, 1.14)          # 主题层过冲回弹 (y>1)
EASE_DEFAULT = (0.4, 0.0, 0.2, 1.0)          # Tailwind 默认 150ms

MS_INSTANT = 0
MS_MICRO = 150       # hover / 颜色 / 开关微过渡
MS_PAGE_OUT = 190    # 出场 (140→190: 帧更便宜后补足平滑度, 仍 < 200ms)
MS_PAGE_IN = 180
MS_DIALOG = 150
MS_PANEL = 200       # 浮动面板
MS_DOCK = 220        # 侧栏宽度: <300ms 上限, 与签名 ease-out 节奏一致
MS_STAGGER = 35      # 卡片交错步进 (3*35 + 180 = 285ms < 300ms)
MS_STAGGER_DUR = 180
MS_STAGGER_MAX = 4
MS_GAUGE = 420       # 仪表环追赶 (§9)
MS_POP = 160         # 侧栏选中轻触收束 pop (§12)

# 卡片 hover 阴影档位 (blur, yOffset, alpha) —— 搭配 theme.py 的 QSS :hover 边框色
# 流畅度: 基准档与 make_card 同步为 blur 22 (卡内常驻动画经 effect 有 4× 合成乘数,
# 模糊半径是主成本; α46 下 22 与 32 肉眼几乎无差)
CARD_SHADOW_REST = (22, 7, 46)
CARD_SHADOW_HOVER = (32, 10, 78)


def ease(points=EASE_SIGNATURE) -> QEasingCurve:
    """把 CSS cubic-bezier(x1,y1,x2,y2) 还原成 QEasingCurve。"""
    x1, y1, x2, y2 = points
    c = QEasingCurve(QEasingCurve.Type.BezierSpline)
    c.addCubicBezierSegment(QPointF(x1, y1), QPointF(x2, y2), QPointF(1.0, 1.0))
    return c


# ─────────────────────────── 无障碍 (手册 §11) ───────────────────────────
_REDUCED: bool | None = None
_FAST_MODE = False


def set_fast_mode(enabled: bool) -> None:
    """User override is additive; it must not overwrite the OS preference."""
    global _FAST_MODE
    _FAST_MODE = bool(enabled)
    if _FAST_MODE:
        _finish_frame_animations()


def reduced_motion() -> bool:
    """系统是否要求减少动态效果。环境变量 ALP_NO_ANIM=1 可强制关闭 (排查用)。"""
    global _REDUCED
    if _FAST_MODE or os.environ.get('ALP_NO_ANIM') == '1':
        _finish_frame_animations()
        return True
    if _REDUCED is None:
        try:
            # SPI_GETCLIENTAREAANIMATION = 0x1042 (Win10+): 设置 → 辅助功能 → 视觉效果 → 动画效果
            enabled = ctypes.c_int(1)
            ok = ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0)
            _REDUCED = (not ok) or (enabled.value == 0)
        except (AttributeError, OSError):
            _REDUCED = False
    if _REDUCED:
        _finish_frame_animations()
    return _REDUCED


def duration(ms: int) -> int:
    return 0 if reduced_motion() else ms


def visible_for_motion(widget: QWidget) -> bool:
    # A minimized Qt window can still report isVisible() after a spontaneous hide.
    if not _qt_valid(widget) or not widget.isVisible():
        return False
    window = widget.window()
    return window is not None and _qt_valid(window) and not window.isMinimized()


# ─────────────────────────── 微动效帧时钟 ───────────────────────────
_POWER_CACHE_SECONDS = 5.0
_IDLE_CLOCK_SECONDS = 0.75
_DEFAULT_RECOVERY_FRAMES = 12
_PROBE_FRAMES = 16
_power_cache = None


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [('ACLineStatus', ctypes.c_ubyte), ('BatteryFlag', ctypes.c_ubyte),
                ('BatteryLifePercent', ctypes.c_ubyte), ('SystemStatusFlag', ctypes.c_ubyte),
                ('BatteryLifeTime', ctypes.c_uint32), ('BatteryFullLifeTime', ctypes.c_uint32)]


def _read_power_saver() -> bool:
    if sys.platform == 'win32':
        status = _SystemPowerStatus()
        try:
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
                return status.SystemStatusFlag == 1
        except (AttributeError, OSError):
            pass
    return False


def _power_saver(now=None) -> bool:
    global _power_cache
    now = _time.monotonic() if now is None else now
    if _power_cache is None or not 0 <= now - _power_cache[0] < _POWER_CACHE_SECONDS:
        _power_cache = (now, _read_power_saver())
    return _power_cache[1]


class _TimerResolution:
    """Pair WinMM calls across all running animations on the GUI thread."""

    def __init__(self):
        self.references = 0
        self._end_period = None
        self.saving_power = False

    @property
    def winmm_references(self) -> int:
        """The shared WinMM request is either held once or released."""
        return int(self._end_period is not None)

    def _begin(self):
        if sys.platform != 'win32' or self.saving_power or self._end_period is not None:
            return
        try:
            winmm = ctypes.windll.winmm
            end_period = winmm.timeEndPeriod
            if winmm.timeBeginPeriod(1) == 0:
                self._end_period = end_period
        except (AttributeError, OSError):
            pass  # PreciseTimer still drives the animation without WinMM.

    def acquire(self):
        self.references += 1
        if self.references == 1:
            self._begin()

    def set_power_saver(self, enabled):
        self.saving_power = enabled
        if enabled:
            self.close()
        elif self.references:
            self._begin()

    def release(self):
        self.references -= 1
        if self.references == 0:
            self.close()

    def close(self):
        if self._end_period is not None:
            try:
                if self._end_period(1) == 0:
                    self._end_period = None
            except OSError:
                pass  # Keep the request so a later release can retry.


_timer_resolution = _TimerResolution()
atexit.register(_timer_resolution.close)
_frame_animations = set()
_finishing_animations = False


def _finish_frame_animations(*, quitting=False):
    global _finishing_animations
    if _finishing_animations:
        return
    _finishing_animations = True
    try:
        for animation in tuple(_frame_animations):
            if quitting and animation._cancel_on_hide:
                animation.stop()
            else:
                animation.finish()
    finally:
        _finishing_animations = False


def _sync_power_policy(now=None):
    saving = _power_saver(now)
    if saving != _timer_resolution.saving_power:
        _timer_resolution.set_power_saver(saving)
        for animation in tuple(_frame_animations):
            animation._update_clock(saving)
    return saving


class _PowerEvents(QAbstractNativeEventFilter):
    def nativeEventFilter(self, event_type, message):
        global _power_cache
        if event_type == b'windows_generic_MSG':
            msg = MSG.from_address(int(message))
            if msg.message == 0x0218 and msg.wParam in (0x000A, 0x0012):
                # WM_POWERBROADCAST: power status changed or resumed from sleep.
                _power_cache = None
                _sync_power_policy()
        return False, 0


def _screen_rate(screen, saving):
    hz = 60.0
    if screen is not None and (not isinstance(screen, QObject) or _qt_valid(screen)):
        refresh = screen.refreshRate()
        if math.isfinite(refresh) and refresh > 0:
            hz = max(48.0, refresh)
    limit = 60.0 if saving else 180.0
    return hz / math.ceil(hz / limit)


def target_frame_rate(owner: QObject) -> float:
    """Nominal cadence before the active ticker accounts for rendering load."""
    screen = owner.screen() if isinstance(owner, QWidget) and _qt_valid(owner) else QApplication.primaryScreen()
    return _screen_rate(screen, _power_saver())


def frame_interval(owner: QObject) -> int:
    """Integer-millisecond budget for the nominal cadence."""
    return max(5, min(21, math.floor(1000.0 / target_frame_rate(owner))))


class _FrameTicker:
    """Share absolute frame deadlines among animations at the same cadence."""

    def __init__(self, app, rate, timer=None):
        self.timer = QTimer(app) if timer is None else timer
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._tick)
        self.animations = set()
        self.rate = rate
        self._deadline = self.idle_since = None
        self._reset_budget()

    def _reset_budget(self):
        self._divisor = 1
        self._recovery_frames = _DEFAULT_RECOVERY_FRAMES
        self._recovery_settle_frames = 0
        self._probe_from = None
        self._probe_frames = 0
        self._prev_tick_now = None
        self._prev_callback_spacing = 0.0
        self._cost = None
        self._paint_cost = 0.0
        self._slow_frames = self._fast_frames = 0

    @property
    def period(self):
        return self._divisor / self.rate

    def _arm(self, now):
        self._deadline = now + self.period
        self.timer.start(math.floor(1000 * self.period))

    def set_rate(self, rate):
        self.rate = rate
        self._reset_budget()
        if self.animations:
            self._arm(_time.monotonic())

    def add(self, animation):
        if not self.animations:
            now = _time.monotonic()
            if self.idle_since is None or not 0 <= now - self.idle_since < _IDLE_CLOCK_SECONDS:
                self._reset_budget()
            self._arm(now)
        self.animations.add(animation)

    def remove(self, animation):
        self.animations.remove(animation)
        if not self.animations:
            if _qt_valid(self.timer):
                self.timer.stop()
            self._deadline = None
            self.idle_since = _time.monotonic()
            self._paint_cost = 0.0
            self._prev_tick_now = None
            self._prev_callback_spacing = 0.0

    def _adjust_budget(self, cost):
        if self._cost is None:
            self._cost = 0.0  # Initial layouts and captures can make the first frame unusually expensive.
            return
        self._cost += 0.25 * (cost - self._cost)
        over = cost > 0.75 * self.period
        # Repeated missed frames can alternate with on-time ones on the deadline grid.
        self._slow_frames = self._slow_frames + 1 if over else max(0, self._slow_frames - 1)
        if (self._slow_frames >= 4 and self._cost > 0.75 * self.period
                and self.rate / (self._divisor + 1) >= 24.0):
            self._divisor += 1
            self._slow_frames = self._fast_frames = 0
            if self._probe_from is not None and self._divisor >= self._probe_from:
                # Deferred paint can fit at the slower cadence without any wakeup lateness.
                self._recovery_frames = min(240, max(120, self._recovery_frames * 2))
                # Let the restored cadence settle before counting sustained spare capacity.
                self._recovery_settle_frames = _PROBE_FRAMES
                self._probe_from = None
                self._probe_frames = 0
            return
        if self._probe_frames:
            self._probe_frames -= 1
            if not self._probe_frames:
                self._recovery_frames = _DEFAULT_RECOVERY_FRAMES
                self._probe_from = None
        if self._recovery_settle_frames:
            self._recovery_settle_frames -= 1
            return
        if self._divisor > 1:
            faster_period = (self._divisor - 1) / self.rate
            spare = max(cost, self._cost) < 0.55 * faster_period
            self._fast_frames = self._fast_frames + 1 if spare else 0
            if self._fast_frames >= self._recovery_frames and self._probe_from is None:
                self._probe_from = self._divisor
                self._probe_frames = _PROBE_FRAMES
                self._divisor -= 1
                self._slow_frames = self._fast_frames = 0

    def _tick(self):
        now = _time.monotonic()
        deadline = self._deadline
        if deadline is None:
            return
        _sync_power_policy(now)
        if self._deadline != deadline:
            return  # The new power policy has already rescheduled this cadence.
        paint_cost, self._paint_cost = self._paint_cost, 0.0
        try:
            for animation in tuple(self.animations):
                if animation in self.animations:
                    animation._tick(now)
        finally:
            # A callback may stop the last animation or reschedule the clock.
            if self._deadline == deadline:
                ended = _time.monotonic()
                previous_period = self.period
                overshoot = 0.0
                if self._prev_tick_now is not None:
                    overshoot = max(0.0, now - self._prev_tick_now - previous_period
                                    - self._prev_callback_spacing)
                self._adjust_budget(ended - now + max(paint_cost, now - deadline, overshoot))
                # Preserve the fractional phase and skip deadlines too close to this frame.
                period = self.period
                earliest = ended + period / 2
                steps = max(1, math.floor((earliest - deadline) / period) + 1)
                self._deadline = deadline + steps * period
                if period == previous_period:
                    # Remember only the slots skipped due to already measured callback work.
                    callback_free_steps = max(1, math.floor((now + period / 2 - deadline) / period) + 1)
                    self._prev_callback_spacing = (steps - callback_free_steps) * period
                    self._prev_tick_now = now
                else:
                    self._prev_tick_now = None
                    self._prev_callback_spacing = 0.0
                delay_ms = math.floor(1000 * (self._deadline - ended))
                self.timer.start(max(math.ceil(500 * period), delay_ms))


def _frame_app():
    app = QApplication.instance()
    if not hasattr(app, '_alp_frame_tickers'):
        app._alp_frame_tickers = {}
        app.aboutToQuit.connect(lambda: _finish_frame_animations(quitting=True))
        if sys.platform == 'win32':
            app._alp_power_events = _PowerEvents()
            app.installNativeEventFilter(app._alp_power_events)
    return app


def _frame_ticker(rate):
    app = _frame_app()
    tickers = app._alp_frame_tickers
    now = _time.monotonic()
    for key, ticker in tuple(tickers.items()):
        if (not ticker.animations and ticker.idle_since is not None
                and now - ticker.idle_since >= _IDLE_CLOCK_SECONDS):
            ticker.timer.deleteLater()
            del tickers[key]
    if rate not in tickers:
        tickers[rate] = _FrameTicker(app, rate)
    return tickers[rate]


class FrameAnimation(QObject):
    """Interpolate scalar values on precise ticks without starting QUnifiedTimer."""

    State = QAbstractAnimation.State
    activeChanged = Signal(bool)
    finished = Signal()

    def __init__(self, owner, on_frame, *, curve=EASE_SIGNATURE,
                 anchor_first_frame=False, timer=None):
        super().__init__(owner)
        self._owner = owner
        self._on_frame = on_frame
        self._curve = curve if isinstance(curve, QEasingCurve) else ease(curve)
        self._anchor_first_frame = anchor_first_frame
        self._state = self.State.Stopped
        self._elapsed = 0.0
        self._last_tick = None
        self._cancel_on_hide = False
        self._ms = 0
        self._start_value = self._end_value = None
        self._ticker = None
        self._local_ticker = _FrameTicker(None, 60.0, timer) if timer is not None else None
        self._widget = self._window = self._screen = None
        self._screen_connection = self._window_connection = None
        owner.destroyed.connect(self._owner_destroyed)

    def state(self):
        return self._state

    def duration(self):
        return self._ms

    def currentTime(self):
        return self._elapsed

    def startValue(self):
        return copy(self._start_value)

    def endValue(self):
        return copy(self._end_value)

    def easingCurve(self):
        return self._curve

    def start(self, start, end, ms, *, start_value=None, end_value=None):
        widget = self._owner if isinstance(self._owner, QWidget) else None
        instant = (ms <= 0 or _finishing_animations or reduced_motion()
                   or (widget is not None and not visible_for_motion(widget)))
        previous = self._state
        self._start, self._end, self._ms = start, end, ms
        # A progress animation can expose the values it drives, such as rectangles.
        self._start_value = copy(self._start if start_value is None else start_value)
        self._end_value = copy(self._end if end_value is None else end_value)
        self._elapsed = 0.0
        self._last_tick = None
        if instant:
            self._complete()
            return
        saving = _sync_power_policy()
        self._t0 = None if self._anchor_first_frame else _time.monotonic()
        if previous == self.State.Stopped:
            self._watch(widget)
            _frame_animations.add(self)
        self._state = self.State.Running
        if previous != self.State.Running:
            _timer_resolution.acquire()
        self._update_clock(saving)
        if previous == self.State.Stopped:
            self.activeChanged.emit(True)

    def _update_clock(self, saving):
        if self._state != self.State.Running:
            return
        rate = _screen_rate(self._screen, saving)
        if self._ticker is not None and self._ticker.rate == rate:
            return
        if self._local_ticker is not None:
            self._local_ticker.set_rate(rate)
            if self._ticker is None:
                self._ticker = self._local_ticker
                self._ticker.add(self)
        else:
            if self._ticker is not None:
                self._ticker.remove(self)
            self._ticker = _frame_ticker(rate)
            self._ticker.add(self)

    def _stop_clock(self):
        self._ticker.remove(self)
        self._ticker = None
        _timer_resolution.release()

    def _deactivate(self):
        if self._state == self.State.Running:
            self._stop_clock()
        self._last_tick = None
        self._state = self.State.Stopped
        _frame_animations.discard(self)

    def _watch(self, widget):
        app = _frame_app()
        self._widget = widget
        if widget is None:
            self._window_connection = app.primaryScreenChanged.connect(self._screen_changed)
            self._bind_screen(app.primaryScreen())
        else:
            self._window = widget.window()
            widget.installEventFilter(self)
            if self._window is not widget:
                self._window.installEventFilter(self)
            self._bind_window_handle()
            self._bind_screen(widget.screen())

    def _bind_window_handle(self):
        if self._window_connection:
            QObject.disconnect(self._window_connection)
        self._window_connection = None
        handle = self._window.windowHandle()
        if handle is not None and _qt_valid(handle):
            self._window_connection = handle.screenChanged.connect(self._screen_changed)

    def _bind_screen(self, screen):
        if self._screen_connection:
            QObject.disconnect(self._screen_connection)
        self._screen_connection = None
        self._screen = screen
        if isinstance(screen, QObject) and _qt_valid(screen):
            self._screen_connection = screen.refreshRateChanged.connect(self._refresh_changed)

    def _screen_changed(self, screen):
        self._bind_screen(screen)
        self._refresh_changed()

    def _refresh_changed(self, _rate=None):
        self._update_clock(_sync_power_policy())

    def _unwatch(self):
        for connection in (self._window_connection, self._screen_connection):
            if connection:
                QObject.disconnect(connection)
        self._screen_connection = self._window_connection = None
        self._screen = None
        widget, self._widget = self._widget, None
        window, self._window = self._window, None
        if _qt_valid(self):
            if widget is not None and _qt_valid(widget):
                widget.removeEventFilter(self)
            if window is not None and window is not widget and _qt_valid(window):
                window.removeEventFilter(self)

    def stop(self):
        if self._state != self.State.Stopped:
            self._deactivate()
            self._unwatch()
            self.activeChanged.emit(False)

    def finish(self):
        if self._state != self.State.Stopped:
            self._complete()

    def _visibility_lost(self):
        if self._cancel_on_hide:
            self.stop()
        else:
            self.finish()

    def _complete(self):
        self._elapsed = self._ms
        self._deactivate()
        self._unwatch()
        if _qt_valid(self) and _qt_valid(self._owner):
            self._on_frame(self._end)
        if _qt_valid(self) and _qt_valid(self._owner) and self._state == self.State.Stopped:
            self.activeChanged.emit(False)
            if _qt_valid(self):
                self.finished.emit()

    def pause(self):
        if self._state == self.State.Running:
            self._stop_clock()
            self._state = self.State.Paused

    def resume(self):
        if self._state == self.State.Paused and not (_finishing_animations or reduced_motion()):
            saving = _sync_power_policy()
            if self._t0 is not None:
                self._t0 = _time.monotonic() - self._elapsed / 1000.0
            self._state = self.State.Running
            _timer_resolution.acquire()
            self._update_clock(saving)

    def setCurrentTime(self, elapsed):
        if self._state != self.State.Stopped:
            self._t0 = _time.monotonic() - elapsed / 1000.0
            self._advance(elapsed)

    def _advance(self, elapsed):
        if elapsed >= self._ms:
            self.finish()
        else:
            self._elapsed = max(0.0, elapsed)
            progress = self._curve.valueForProgress(self._elapsed / self._ms)
            self._on_frame(self._start + (self._end - self._start) * progress)

    def _tick(self, now):
        if self._state != self.State.Running or reduced_motion():
            return
        if not _qt_valid(self._owner):
            self._owner_destroyed()
            return
        if self._widget is not None and not visible_for_motion(self._widget):
            self._visibility_lost()
            return
        if not self._screen_connection:
            # Also handle a missing screen or a backend without a refresh-rate signal.
            self._screen = self._widget.screen() if self._widget is not None else QApplication.primaryScreen()
            self._update_clock(_timer_resolution.saving_power)
        delivered = max(now, _time.monotonic())
        if self._last_tick is not None and delivered - self._last_tick < self._ticker.period / 2:
            return  # A move into an active ticker must not deliver the same frame twice.
        self._last_tick = delivered
        if self._t0 is None:
            self._t0 = now  # Layout before the first tick consumes none of the slide.
        self._advance((now - self._t0) * 1000.0)
        if self._state == self.State.Running and self._last_tick == delivered:
            self._last_tick = max(delivered, _time.monotonic())

    def _record_paint(self, cost):
        if self._ticker is not None:
            self._ticker._paint_cost += cost

    def eventFilter(self, obj, event):
        kind = event.type()
        if self._state == self.State.Stopped:
            return False
        if kind in (QEvent.Hide, QEvent.WindowStateChange, QEvent.WinIdChange):
            if not _qt_valid(self._owner) or not _qt_valid(self._window):
                self._owner_destroyed()
            elif kind == QEvent.Hide or (kind == QEvent.WindowStateChange and self._window.isMinimized()):
                self._visibility_lost()
            elif kind == QEvent.WinIdChange and obj is self._window:
                self._bind_window_handle()
                self._screen_changed(self._widget.screen())
        return False

    def event(self, event):
        if event.type() == QEvent.DeferredDelete:
            self._owner_destroyed()
        return super().event(event)

    def _owner_destroyed(self):
        self._deactivate()
        self._unwatch()


def _animate_values(owner, attr, start, end, ms, tick, curve=EASE_SIGNATURE, *,
                    start_value=None, end_value=None, on_done=None, widget=None,
                    cancel_on_hide=False, anchor_first_frame=False):
    animation = FrameAnimation(owner if widget is None else widget, tick, curve=curve,
                               anchor_first_frame=anchor_first_frame)
    animation._cancel_on_hide = cancel_on_hide

    def release(active):
        if not active:
            if getattr(owner, attr, None) is animation:
                setattr(owner, attr, None)
            animation.deleteLater()

    animation.activeChanged.connect(release)
    if on_done is not None:
        animation.finished.connect(on_done)
    setattr(owner, attr, animation)
    animation.start(start, end, ms, start_value=start_value, end_value=end_value)
    return animation


def _animate_progress(owner, attr, ms, tick, curve=EASE_SIGNATURE, *, start_value=None,
                      end_value=None, anchor_first_frame=False):
    return _animate_values(owner, attr, 0.0, 1.0, ms, tick, curve,
                           start_value=start_value, end_value=end_value,
                           anchor_first_frame=anchor_first_frame)


# ─────────────────────────── 通用原子 ───────────────────────────
def _ensure_opacity(w: QWidget) -> QGraphicsOpacityEffect:
    eff = w.graphicsEffect()
    if isinstance(eff, QGraphicsOpacityEffect):
        return eff
    eff = QGraphicsOpacityEffect(w)
    eff.setOpacity(1.0)
    w.setGraphicsEffect(eff)
    return eff


def _drop_opacity(w: QWidget) -> None:
    """动画结束移除 effect —— 常驻 QGraphicsOpacityEffect 会让整棵子树走离屏合成。"""
    try:
        if isinstance(w.graphicsEffect(), QGraphicsOpacityEffect):
            w.setGraphicsEffect(None)
    except RuntimeError:
        pass          # C++ 对象已销毁 (窗口被删)


def fade(w: QWidget, start: float, end: float, ms: int = MS_PANEL,
         curve=EASE_SIGNATURE, on_done=None) -> QPropertyAnimation | None:
    if duration(ms) == 0 or not w.isVisible():
        try:
            if end <= 0.01 and w.isVisible():
                w.setVisible(False)
            elif end >= 0.99:
                # 交错定时器迟到 + 页面已被切走: 直接复位满透明并摘 effect,
                # 否则卡片会永远停在预隐藏的 0 透明度 (连点必现)。
                eff = w.graphicsEffect()
                if isinstance(eff, QGraphicsOpacityEffect):
                    eff.setOpacity(1.0)
                    _drop_opacity(w)
        except Exception:
            pass
        if on_done:
            on_done()
        return None
    eff = _ensure_opacity(w)
    eff.setOpacity(start)
    anim = QPropertyAnimation(eff, b'opacity', w)
    anim.setDuration(ms)
    anim.setStartValue(start)
    anim.setEndValue(end)
    anim.setEasingCurve(ease(curve))

    def _finish():
        # 淡入结束同样要摘 effect (旧版只在淡出时摘 —— 常驻 effect 是掉帧隐患)
        if end >= 0.99 or end <= 0.01:
            _drop_opacity(w)
        if on_done:
            on_done()

    anim.finished.connect(_finish)
    anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
    return anim


def slide_to(w: QWidget, target: QPoint, ms: int = MS_PAGE_IN,
             curve=EASE_SIGNATURE, on_done=None) -> QPropertyAnimation | None:
    if duration(ms) == 0:
        w.move(target)
        if on_done:
            on_done()
        return None
    anim = QPropertyAnimation(w, b'pos', w)
    anim.setDuration(ms)
    anim.setStartValue(w.pos())
    anim.setEndValue(target)
    anim.setEasingCurve(ease(curve))
    if on_done:
        anim.finished.connect(on_done)
    anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
    return anim


def chase(owner: QObject, start: float, end: float, ms: int, tick,
          curve=EASE_SIGNATURE, *, start_value=None, end_value=None) -> FrameAnimation | None:
    """通用数值追赶动画 (手册 §9 仪表环 600ms 签名缓动): 每帧以缓动进度回调 tick(v)。

    数据每秒刷新时从**当前值**重启 —— 与 CSS transition 的重启语义一致,
    指针永远平滑追赶目标而不是跳变。"""
    old = getattr(owner, '_alp_chase', None)
    if old is not None:
        try:
            old.stop()
        except RuntimeError:
            pass
    if duration(ms) == 0 or start == end or (
        isinstance(owner, QWidget) and not visible_for_motion(owner)
    ):
        tick(1.0)
        return None
    return _animate_progress(owner, '_alp_chase', ms, tick, curve,
                             start_value=start_value, end_value=end_value)


# ─────────────────────────── 页面切换 (手册 §2, mode="wait") ───────────────────────────
def _cancel_transition(stack: QWidget) -> int:
    """中止进行中的页面切换: 停动画、删快照、把被压透明的页面复原。返回新代际号。"""
    st = getattr(stack, '_alp_pt', None)
    if st:
        for a in st.get('anims', []):
            try:
                a.stop()
            except RuntimeError:
                pass
        ov = st.get('overlay')
        if ov is not None:
            try:
                ov.hide()
                ov.deleteLater()
            except RuntimeError:
                pass
        tgt = st.get('target')
        if tgt is not None:
            _drop_opacity(tgt)
        stack._alp_pt = None
    stack._alp_gen = getattr(stack, '_alp_gen', 0) + 1
    return stack._alp_gen


class _PageOverlay(QWidget):
    """页面切换覆盖层: 自绘旧页快照 (painter 透明度 + 纵向偏移), 一次 blit/帧。

    取代 QLabel+QGraphicsOpacityEffect+move 三件套 —— effect 会把全窗口快照
    拖进离屏合成管线, 这里的每帧成本只是一次 drawPixmap。"""

    def __init__(self, parent: QWidget, old_pm, dy: int):
        super().__init__(parent)
        self._pm = old_pm
        self._dy = dy
        self._k = 0.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setGeometry(parent.rect())
        self.animation = FrameAnimation(self, self._set_k)

    def _get_k(self) -> float:
        return self._k

    def _set_k(self, v: float) -> None:
        self._k = v
        self.update()

    k = Property(float, _get_k, _set_k)

    def paintEvent(self, ev):
        if self._pm.isNull() or self._k >= 1.0:
            return
        started = _time.perf_counter()
        p = QPainter(self)
        p.setOpacity(1.0 - self._k)
        p.drawPixmap(0, int(self._dy * self._k), self._pm)
        p.end()
        self.animation._record_paint(_time.perf_counter() - started)


class _SnapshotGuard(QObject):
    """Invalidate a cached page as soon as its visible content can change.

    An application filter also sees newly added descendants. It removes itself
    on the first invalidation, so a dirty/live page does not retain a hot filter.
    """
    EVENTS = frozenset((QEvent.Paint, QEvent.UpdateLater, QEvent.LayoutRequest,
                        QEvent.StyleChange, QEvent.PaletteChange, QEvent.FontChange,
                        QEvent.Resize, QEvent.Move, QEvent.Wheel, QEvent.KeyPress,
                        QEvent.MouseButtonPress, QEvent.ChildAdded, QEvent.ChildRemoved))

    def __init__(self, wrapper):
        super().__init__(wrapper)
        self.wrapper = wrapper
        QApplication.instance().installEventFilter(self)

    def invalidate(self):
        self.wrapper._alp_snap = None
        self.wrapper._alp_snap_guard = None
        QApplication.instance().removeEventFilter(self)
        self.deleteLater()

    def eventFilter(self, obj, ev):
        if ev.type() in self.EVENTS and isinstance(obj, QWidget):
            if obj is self.wrapper or self.wrapper.isAncestorOf(obj):
                self.invalidate()
        return False


def _remember_snapshot(wrapper, pixmap):
    previous = getattr(wrapper, '_alp_snap_guard', None)
    if previous is not None:
        previous.invalidate()
    # Construct the guard before storing the image (ChildAdded may be delivered
    # synchronously while parenting a new QObject).
    wrapper._alp_snap_guard = _SnapshotGuard(wrapper)
    wrapper._alp_snap = (pixmap, _time.time())


def _cached_snapshot(wrapper: QWidget):
    """Reuse only unmodified recent content; dirty/expired pages need a new grab."""
    snap = getattr(wrapper, '_alp_snap', None)
    if snap is not None:
        pm, ts = snap
        if _time.time() - ts <= 10.0:
            return pm
    return None


def _prime_snapshot(stack: QWidget, wrapper: QWidget, gen: int) -> None:
    """落地 600ms 后抓一张快照存起, 之后每 3s 续期 (期间温标变化 1-2 度,
    在 140ms 交叉淡出里不可见); 离开该页即停。

    动机 (2026-10-25 用户实测"切出曲线页很卡"): 现场整页 grab 7-17ms,
    正好发生在点击切换的那一帧 —— 主线程停顿一下。提前备好即零成本。"""
    if duration(MS_PAGE_OUT) == 0:
        return

    def _do():
        if (not _qt_valid(wrapper) or not visible_for_motion(stack) or reduced_motion()
                or getattr(stack, '_alp_gen', 0) != gen or stack.currentWidget() is not wrapper):
            return                            # 已切走, 链终止
        try:
            pm = wrapper.grab()
            dpr = wrapper.devicePixelRatioF() or 1.0
            if abs(pm.devicePixelRatioF() - dpr) > 0.01:
                pm.setDevicePixelRatio(dpr)
            _remember_snapshot(wrapper, pm)
        except RuntimeError:
            return
        # 不续期 (2026-10-25): 每 3s 整页 grab 在真机上是周期性绘制风暴;
        # 10s TTL 内切出直接用缓存, 更久则现场 grab 一次。

    if visible_for_motion(stack):
        QTimer.singleShot(600, stack, _do)


def page_swap(stack, old: QWidget | None, new: QWidget, direction: int = 1,
               enter=None, on_done=None) -> None:
    """零整窗动画的页面切换 (2026-10-25 定稿默认路径)。

    perf_log 实证 (用户真机): 整窗覆盖层动画在慢机上以 ~80ms/帧 (12fps)
    爬行 —— 全窗动画没法在所有机器上保证顺。此路径只做:
    瞬时换栈 (单次绘制) + 帘子级联 (小圆角矩形动画, C++ 60fps 驱动)。
    方向感交由侧栏 pop 与卡片级联承担。滑走效果保留在 page_transition,
    set ALP_SLIDE=1 启用对照。"""
    _cancel_transition(stack)
    stack.setCurrentWidget(new)
    if enter:
        try:
            enter()
        except Exception:
            pass
    if on_done:
        on_done()


def page_transition(stack, old: QWidget | None, new: QWidget, direction: int = 1,
                    enter=None, on_done=None) -> None:
    """方向感知的页面切换 (2026-10-25 流畅度改版):

      单层合成: 旧页快照 140ms 淡出 + 反向滑走 `-14px×dir`, 新页**从第一帧就可见**;
      卡片交错 (`enter` 钩子) 与快照淡出**并行**起步。

    ⚠️ 旧版是串行的: 新页压成 opacity 0 → 等 150ms 出场结束 → 再 180ms 淡入。
    总耗时 330ms, 而且前 150ms 快照底下是**空白页**, 观感就是"先空一下再慢慢出来"
    (用户反馈"切进来切出去都卡")。串行还多一层全尺寸离屏合成。
    现在只动快照一层, 140ms 内新页已完全就位, 视觉上反而更快更稳。
    方向感仍由出场快照的位移建立 (Qt 无法给布局托管的新页做位移, 见交接文档 §7.1)。
    快照按 devicePixelRatioF 标注, 高 DPI 屏不糊。
    """
    if duration(MS_PAGE_OUT) == 0 or old is None or old is new or not visible_for_motion(stack):
        _cancel_transition(stack)
        stack.setCurrentWidget(new)
        if enter:
            enter()
        if on_done:
            on_done()
        return

    gen = _cancel_transition(stack)          # 快速连点: 旧代际立即作废

    pix = _cached_snapshot(old)
    if pix is None:
        dpr = old.devicePixelRatioF() or 1.0
        pix = old.grab()
        if abs(pix.devicePixelRatioF() - dpr) > 0.01:
            pix.setDevicePixelRatio(dpr)      # grab() 返回物理像素, 不标 DPR 高 DPI 下会糊
    overlay = _PageOverlay(stack, pix, -14 * direction)
    overlay.show()
    overlay.raise_()

    stack.setCurrentWidget(new)
    _cancel_stagger(new)                      # 新页若残留上次中断的半透明卡片, 先复原
    # ⚠️ 2026-10-25 流畅度优化: 旧版把新页压成 opacity 0, 等出场 150ms 结束才淡入 180ms
    # ⇒ 总耗时 330ms, 且前 150ms 快照底下是**空白页**, 观感是"先空一下再慢慢出来"(用户反馈卡)。
    # 现在: 新页立刻可见, 只有快照在淡出+滑走 (单层合成), 卡片入场与出场**并行** ⇒ 150ms 到位。
    _drop_opacity(new)

    st = {'gen': gen, 'overlay': overlay, 'target': new, 'anims': []}
    stack._alp_pt = st

    if enter:
        try:
            enter()                           # 卡片交错立即起步, 与快照淡出重叠
        except Exception:
            pass

    def finish():
        if getattr(stack, '_alp_pt', None) is not st:
            return
        stack._alp_pt = None
        overlay.hide()
        overlay.deleteLater()
        if not _finishing_animations:
            _prime_snapshot(stack, new, gen)
        if on_done:
            on_done()

    if stack._alp_pt is st:
        animation = overlay.animation
        animation.finished.connect(finish)
        st['anims'].append(animation)
        animation.start(0.0, 1.0, MS_PAGE_OUT)


class _PageTint(QWidget):
    """A brief tint over the live destination page. It never holds page content."""

    def __init__(self, stack, color, finish):
        super().__init__(stack)
        self.color = QColor(color)
        self.color.setAlpha(38)
        self.finish = finish
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setGeometry(stack.rect())
        stack.installEventFilter(self)
        self.animation = FrameAnimation(self, self._set_alpha)
        self.animation.finished.connect(finish)

    def _set_alpha(self, alpha):
        self.color.setAlpha(round(alpha))
        self.update()

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.Hide):
            self.finish()
        return False

    def paintEvent(self, event):
        started = _time.perf_counter()
        painter = QPainter(self)
        painter.fillRect(event.rect(), self.color)
        painter.end()
        self.animation._record_paint(_time.perf_counter() - started)


def tint_page_entry(stack):
    milliseconds = duration(110)
    if not milliseconds or not visible_for_motion(stack):
        return
    from .theme import DARK, LIGHT

    gen = stack._alp_gen

    def finish():
        if stack._alp_gen == gen:
            _cancel_transition(stack)

    dark = bool(getattr(getattr(stack.window(), 'cfg', None), 'dark', False))
    layer = _PageTint(stack, (DARK if dark else LIGHT)['bg'], finish)
    stack._alp_pt = {'overlay': layer, 'anims': [layer.animation]}
    layer.show()
    layer.raise_()
    layer.animation.start(38, 0, milliseconds)


# ─────────────────────────── 历史快照预览与性能对照 ───────────────────────────
PREVIEW_CAPTURE_BUDGET_MS = 80   # 一次性截图；不当成连续动画的帧耗时
PREVIEW_FRAME_BUDGET_MS = 40     # 连续两帧超时才判定帧节奏持续不稳


class _PreviewLayer(QWidget):
    """Crossfade two composited page snapshots over a stationary backdrop."""
    def __init__(self, stack, old_pm, new_pm, background, stats):
        super().__init__(stack)
        self.old_pm, self.new_pm = old_pm, new_pm
        self.background = QColor(background)
        self.stats = stats
        self._progress = 0.0
        self._curve = ease()
        self._last_paint = None
        self._slow_frames = 0
        self.abort = None
        self.animation = FrameAnimation(self, self.set_progress, curve=QEasingCurve(QEasingCurve.Type.Linear))
        # We fill every pixel before blending the snapshot. Without this hint
        # Qt repaints the entire live page under the overlay on every frame.
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setGeometry(stack.rect())
        stack.installEventFilter(self)

    def eventFilter(self, obj, ev):
        if ev.type() in (QEvent.Resize, QEvent.Hide) and self.abort:
            self.abort()
        return False

    def get_progress(self):
        return self._progress

    def set_progress(self, value):
        self._progress = value
        self.update()

    progress = Property(float, get_progress, set_progress)

    def paintEvent(self, ev):
        started = _time.perf_counter()
        if self._last_paint is not None:
            gap = (started - self._last_paint) * 1000
            self.stats['frame_intervals_ms'].append(round(gap, 3))
            self.stats['frame_intervals_ms'][:] = self.stats['frame_intervals_ms'][-60:]
            self._slow_frames = self._slow_frames + 1 if gap > PREVIEW_FRAME_BUDGET_MS else 0
        self._last_paint = started
        p = QPainter(self)
        p.fillRect(self.rect(), self.background)
        p.drawPixmap(0, 0, self.old_pm)
        p.setOpacity(self._curve.valueForProgress(self._progress))
        p.drawPixmap(0, 0, self.new_pm)
        p.end()
        elapsed = (_time.perf_counter() - started) * 1000
        self.animation._record_paint(elapsed / 1000)
        self.stats['paint_ms'].append(round(elapsed, 3))
        self.stats['paint_ms'][:] = self.stats['paint_ms'][-60:]
        if (elapsed > 24 or self._slow_frames >= 2) and self.abort:
            self.stats['fallback'] = 'slow_paint' if elapsed > 24 else 'slow_frames'
            self.parentWidget()._alp_preview_slow = True
            QTimer.singleShot(0, self, self.abort)


def page_preview(stack, old, new, on_done=None):
    """Crossfade pages; expensive runs fall back to page_swap.

    Real pages stay layout-managed. Snapshot capture and blits are measured,
    not claimed to guarantee desktop FPS. Reduced motion always wins.
    """
    gen = _cancel_transition(stack)
    if old is not None:
        _cancel_stagger(old)
    _cancel_stagger(new)
    stats = {'capture_ms': 0.0, 'paint_ms': [], 'frame_intervals_ms': [], 'fallback': ''}
    stack._alp_preview_stats = stats
    if (duration(MS_PAGE_IN) == 0 or old is None or old is new or
            not visible_for_motion(stack) or getattr(stack, '_alp_preview_slow', False)):
        stats['fallback'] = 'reduced_hidden_or_slow'
        page_swap(stack, old, new, on_done=on_done)
        return
    started = _time.perf_counter()
    window = stack.window()
    central = getattr(window, 'centralWidget', None)
    layered = central is not None and getattr(central(), 'has_layered_backdrop', False)
    # A page-only grab loses the shell's background. For both snapshots,
    # capture the same region of the actual window when it has a backdrop.
    region = QRect(stack.mapTo(window, QPoint()), stack.size()) if layered else None

    def capture(page):
        return window.grab(region) if region is not None else page.grab()

    old_pm = None if layered else _cached_snapshot(old)
    if (old_pm is not None and
            (old_pm.deviceIndependentSize().toSize() != old.size() or
             abs(old_pm.devicePixelRatioF() - old.devicePixelRatioF()) > 0.01)):
        old_pm = None
    stats['old_capture_cached'] = old_pm is not None
    if old_pm is None:
        old_pm = capture(old)
    stack.setCurrentWidget(new)
    new_pm = capture(new)
    if old_pm.isNull() or new_pm.isNull():
        stats['fallback'] = 'empty_capture'
        if on_done:
            on_done()
        return
    if not layered:
        _remember_snapshot(new, new_pm)
    stats['capture_ms'] = round((_time.perf_counter()-started)*1000, 3)
    if stats['capture_ms'] > PREVIEW_CAPTURE_BUDGET_MS:
        stats['fallback'] = 'slow_capture'
        stack._alp_preview_slow = True
        if on_done:
            on_done()
        return
    from .theme import DARK, LIGHT
    dark = bool(getattr(getattr(stack.window(), 'cfg', None), 'dark', False))
    layer = _PreviewLayer(stack, old_pm, new_pm,
                          (DARK if dark else LIGHT)['bg'], stats)
    st = {'overlay': layer, 'target': new, 'anims': [], 'gen': gen}
    stack._alp_pt = st

    def finish():
        if getattr(stack, '_alp_gen', 0) != gen or stack._alp_pt is not st:
            return
        _cancel_transition(stack)
        if on_done:
            on_done()

    layer.abort = finish
    layer.animation.finished.connect(finish)
    st['anims'].append(layer.animation)
    layer.show()
    layer.raise_()
    layer.animation.start(0.0, 1.0, MS_PAGE_IN)


# ─────────────────────────── 卡片交错入场 (手册 §3) ───────────────────────────
class _PaintGate(QObject):
    """卡片"封笔"器: 拦截卡片及其子树的 Paint 事件, 解封前不出像素。

    2026-10-25 设置页切入卡顿的机制修复: 换页首帧要把全部卡片挤在同一帧绘制 ——
    封笔后延迟档位的卡片占位但不绘, 到各自级联档位解封即刻摘除过滤器。"""

    def __init__(self, card: QWidget):
        super().__init__(card)
        self._card = card
        self._blocked = True
        self._targets = [card, *card.findChildren(QWidget)]
        for w in self._targets:
            w.installEventFilter(self)

    def eventFilter(self, obj, ev):
        if self._blocked and ev.type() == QEvent.Paint:
            return True                      # 吞掉: 本帧不出像素
        return False

    def open(self) -> None:
        if self._blocked:
            self._blocked = False
            self.detach()
            self._card.update()
            # Removing event filters does not release a QObject parented to the
            # card. Delayed starts are generation-guarded; defer destruction so
            # the current callback can finish safely.
            self.deleteLater()

    def detach(self) -> None:
        targets, self._targets = getattr(self, '_targets', ()), ()
        for w in targets:
            try:
                w.removeEventFilter(self)
            except RuntimeError:
                pass


class _Curtain(QWidget):
    """盖在卡片上的纯色圆角帘 —— 帘淡出 = "卡片淡入"。

    2026-10-25 结构手术: 旧交错给每张卡挂 QGraphicsOpacityEffect, 动画期间
    每帧都是整卡离屏合成; 帘子只画一个纯色圆角矩形 (≈0.05ms/帧), 卡片本体
    一次性正常绘制, 视觉与透明度淡入完全等价 (帘色=页面底色)。"""

    def __init__(self, host: QWidget, color: str, animation: FrameAnimation):
        super().__init__(host)
        self._color = color
        self._animation = animation
        self._op = 1.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setGeometry(host.rect())

    def _get_op(self) -> float:
        return self._op

    def _set_op(self, v: float) -> None:
        self._op = v
        if v <= 0.005:
            self.hide()
        else:
            self.update()

    op = Property(float, _get_op, _set_op)

    def paintEvent(self, ev):
        if self._op <= 0.005 or not self.isVisible():
            return
        started = _time.perf_counter()
        p = QPainter(self)
        p.setOpacity(self._op)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self._color))
        p.drawRoundedRect(QRectF(0.0, 0.0, float(self.width()), float(self.height())),
                          22.0, 22.0)
        p.end()
        self._animation._record_paint(_time.perf_counter() - started)


def _page_of(container: QWidget) -> QWidget:
    """滚动容器 → 真实页面 (卡片挂在页面布局里, 不在 QScrollArea 自己的布局里)。"""
    if isinstance(container, QScrollArea):
        inner = container.widget()
        if inner is not None:
            return inner
    return container


def _stagger_cards(page: QWidget) -> list:
    # 只取对当前 page 实际可见的卡片 (排除 ControlPage 内部 QStackedWidget 隐藏子页签上的 5 张卡片,
    # 避免隐藏页签卡片抢占前序交错档位导致可见卡片被延迟 165ms 后同帧扎堆绘制)
    cards = [w for w in page.findChildren(QFrame)
             if bool(w.property('card')) and w.isVisibleTo(page)]
    try:
        if page.layout() is not None:
            page.layout().activate()
        seen = set()
        for w in cards:
            p = w.parentWidget()
            while p is not None and p is not page and id(p) not in seen:
                seen.add(id(p))
                if p.layout() is not None:
                    p.layout().activate()
                p = p.parentWidget()
    except Exception:
        pass
    def _pos(w):
        p = w.mapTo(page, QPoint(0, 0))
        return (p.y(), p.x())
    cards.sort(key=_pos)
    return cards


def _cancel_stagger(container: QWidget) -> None:
    """Stop the outgoing cards and unblock any that were waiting to paint."""
    page = _page_of(container)
    st = getattr(page, '_alp_reveal', None)
    page._alp_reveal = None
    if st:
        for a in st.get('anims', []):
            if _qt_valid(a):
                a.stop()
                a.deleteLater()
        for cur in st.get('curtains', []):
            if _qt_valid(cur):
                cur.hide()
                cur.deleteLater()
        for gate in st.get('gates', []):
            if _qt_valid(gate):
                gate.open()


def stagger_reveal(container: QWidget, step_ms: int = MS_STAGGER,
                   dur_ms: int = MS_STAGGER_DUR, max_slots: int = MS_STAGGER_MAX) -> None:
    """卡片交错淡入 (手册 §3 `data-page-reveal="cards"`): 200ms/张, 40ms 步进。

    ⚠️ **全部可见卡片都参与**: 前 max_slots 张依次入场, 其余共享最后一档延迟:
    整页都在动, 没有一张"抢跑", 总时长仍封在 (max_slots-1)×step + dur。

    一条时间轴管理所有卡片，切页或隐藏时也会释放尚未到点的卡片。"""
    if duration(dur_ms) == 0 or container is None:
        return
    page = _page_of(container)
    if not visible_for_motion(page):
        return
    _cancel_stagger(container)
    cards = _stagger_cards(page)
    if not cards:
        return
    # 帘色 = 页面底色 (帘子视觉上就是"从底色里淡入")
    win = page.window()
    dark = bool(getattr(getattr(win, 'cfg', None), 'dark', False))
    from .theme import DARK, LIGHT
    bg = DARK['bg'] if dark else LIGHT['bg']
    curtains = {}
    pending = deque()
    st = {'anims': [], 'curtains': curtains, 'gates': []}
    page._alp_reveal = st
    for i, card in enumerate(cards):
        delay = min(i, max(0, max_slots - 1)) * max(0, step_ms)
        gate = _PaintGate(card) if delay else None
        if gate is not None:
            st['gates'].append(gate)
        pending.append((delay, card, gate))
    total = pending[-1][0] + dur_ms
    curve = ease()

    def tick(elapsed):
        while pending and pending[0][0] <= elapsed:
            delay, card, gate = pending.popleft()
            if gate is not None and _qt_valid(gate):
                gate.open()
            if elapsed < delay + dur_ms and visible_for_motion(card):
                curtain = _Curtain(card, bg, animation)
                curtains[curtain] = delay
                curtain.show()
                curtain.raise_()
        for curtain, delay in tuple(curtains.items()):
            progress = (elapsed - delay) / dur_ms
            if not _qt_valid(curtain):
                del curtains[curtain]
            elif progress >= 1.0:
                del curtains[curtain]
                curtain.hide()
                curtain.deleteLater()
            else:
                curtain._set_op(1.0 - curve.valueForProgress(progress))

    animation = FrameAnimation(page, tick, curve=QEasingCurve(QEasingCurve.Type.Linear))
    animation.finished.connect(lambda: _cancel_stagger(container))
    st['anims'].append(animation)
    tick(0)
    animation.start(0, total, total)


# ─────────────────────────── 卡片 hover 微交互 (手册 §8) ───────────────────────────
def attach_card_hover(frame: QWidget) -> None:
    """已退役 (2026-10-25): 卡片改平面+描边 (手册 §4.1), 无 effect 可驱动;
    hover 由 QSS border 换色承担。保留签名兼容调用。"""
    return None


# ─────────────────────────── 侧栏选中 pop (手册 §12) ───────────────────────────
def cancel_icon_pop(btn) -> None:
    anim = getattr(btn, '_alp_pop_anim', None)
    if anim is not None:
        btn._alp_pop_anim = None
        anim.stop()


def pop_icon(btn, src_pm, base: int = 21, ms: int = MS_POP) -> None:
    """选中图标轻触收束: 在固定 base×base 逻辑画布内从 0.90 顺滑归位 1.00 (无过冲弹跳),
    杜绝高 DPI 二次缩放发虚, 且不改变图标外框尺寸 (展开态文字零抖动)。"""
    cancel_icon_pop(btn)
    ms = duration(ms)
    if ms == 0 or not visible_for_motion(btn):
        return

    meta = getattr(src_pm, '_icon_meta', None)
    try:
        dpr = float(btn.devicePixelRatioF() or 1.0)
    except Exception:
        dpr = 1.0
    if meta is not None:
        kind, _sz, color, dpr = meta[0], meta[1], meta[2], float(meta[3] or dpr)
    else:
        kind = color = None

    last_q = [None]

    def _render_scale(k: float) -> QIcon:
        if kind is not None:
            from .widgets import draw_icon_pixmap, nav_icon
            if abs(k - 1.0) < 0.005:
                return nav_icon(kind, color, base, dpr=dpr)
            return QIcon(draw_icon_pixmap(kind, base, color, dpr=dpr, scale=k))
        from PySide6.QtGui import QPixmap
        px = max(2, int(round(base * dpr)))
        s = max(2, int(round(px * k)))
        scaled = src_pm.scaled(s, s, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        canvas = QPixmap(px, px)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.drawPixmap((px - scaled.width()) // 2, (px - scaled.height()) // 2, scaled)
        p.end()
        canvas.setDevicePixelRatio(dpr)
        return QIcon(canvas)

    def _scale(v):
        k = 0.90 + 0.10 * v
        q = round(k, 2)
        if q == last_q[0] and v < 1.0:
            return
        last_q[0] = q
        btn.setIcon(_render_scale(q))

    _scale(0.0)
    _animate_progress(btn, '_alp_pop_anim', ms, _scale)


# ─────────────────────────── 对话框淡入淡出 (手册 §4) ───────────────────────────
class DialogFader(QObject):
    """QDialog: 开 150ms / 关 110ms 非对称 ease-out (纯 windowOpacity, 支持中途打断)。

    拦截 Close/Esc 也走淡出; Ok/Cancel 按钮由调用方接 `fader.close(code)`
    (直接连 dlg.accept 会在淡出开始前就 done+hide, 看不到动画)。"""

    def __init__(self, dlg: QDialog, ms: int = MS_DIALOG):
        super().__init__(dlg)
        self.dlg = dlg
        self.ms = duration(ms)
        self._exit_ms = max(90, int(round(self.ms * 0.73))) if self.ms else 0
        self._closing = False
        self._closing_code = None
        self._pending_close = None
        self._anim = None
        dlg.installEventFilter(self)
        dlg.finished.connect(self._cancel_close)
        if self.ms:
            dlg.setWindowOpacity(0.0)

    def eventFilter(self, obj, ev):
        if obj is not self.dlg or not self.ms:
            return False
        t = ev.type()
        if t == QEvent.Show:
            self._closing = False
            self._closing_code = None
            self._pending_close = None
            cur = max(0.0, min(1.0, float(self.dlg.windowOpacity())))
            if cur >= 0.99:
                cur = 0.0
            self._run(cur, 1.0, ease(EASE_SIGNATURE), ms=self.ms)
        elif t == QEvent.Hide and self._closing:
            self._cancel_close()
        elif t == QEvent.Close or (t == QEvent.KeyPress and ev.key() == Qt.Key.Key_Escape):
            if self._closing:
                self._cancel_close()
                return False  # Let QDialog handle rejection after cancelling the pending result.
            if t == QEvent.Close:
                ev.ignore()
            self.close(QDialog.DialogCode.Rejected)
            return True
        return False

    def _cancel_close(self):
        self._pending_close = None
        if self._closing and self._anim is not None and _qt_valid(self._anim):
            self._anim.stop()

    def _run(self, a: float, b: float, curve, on_done=None, ms: int | None = None):
        if self._anim is not None and _qt_valid(self._anim):
            self._anim.stop()
        self.dlg.setWindowOpacity(a)
        _animate_values(self, '_anim', a, b, self.ms if ms is None else ms,
                        self.dlg.setWindowOpacity, curve, on_done=on_done, widget=self.dlg,
                        cancel_on_hide=on_done is not None)

    def close(self, code) -> None:
        """淡出后再 done(code); exec() 的返回值语义不变。重复调用只生效一次。"""
        if self._closing:
            if (self._pending_close is not None and code == QDialog.DialogCode.Rejected
                    and self._closing_code != QDialog.DialogCode.Rejected):
                self._cancel_close()
                self._closing_code = code
                self.dlg.done(code)
            return
        self._closing = True
        self._closing_code = code
        if not self.ms:
            self.dlg.done(code)
            return
        cur = max(0.0, min(1.0, float(self.dlg.windowOpacity())))
        if cur <= 0.02:
            self.dlg.done(code)
            return
        exit_ms = max(45, int(round(self._exit_ms * cur)))
        request = self._pending_close = object()

        def submit_result():
            if self._pending_close is request:
                self._pending_close = None
                if self.dlg.isVisible():
                    self.dlg.done(code)

        self._run(cur, 0.0, ease(EASE_SIGNATURE), on_done=submit_result, ms=exit_ms)


def dialog_fade(dlg: QDialog, ms: int = MS_DIALOG) -> DialogFader:
    return DialogFader(dlg, ms)


# ─────────────────────────── 条件内容出现/收起 (手册 §6 折叠 + §7 浮动面板) ───────────────────────────
_MAX_H = 16777215      # QWIDGETSIZE_MAX


def reveal_block(w: QWidget, show: bool, ms: int = 200, on_done=None) -> None:
    """条件性内容块的展开/收起: 高度 0↔内容高 + 透明度, 展开 200ms / 收起 150ms 签名缓动。

    对应手册 §6 折叠区与 §7 浮动面板的 Qt 合并映射。由同一 FrameAnimation 驱动
    高度与透明度, 支持中途反向打断自当前高度与透明度平滑续接。"""
    # 幂等: 状态没变且没有进行中的动画就直接返回 —— 控制/曲线页的周期 tick
    # 会反复调 reveal_block(True), 不挡的话信息行每 3s 重放一次开场动画
    if getattr(w, '_alp_shown', None) == show and getattr(w, '_alp_reveal_anim', None) is None:
        return
    w._alp_shown = show
    old = getattr(w, '_alp_reveal_anim', None)
    if old is not None:
        try:
            old.stop()
        except RuntimeError:
            pass
        w._alp_reveal_anim = None
    d = duration(ms)
    if d == 0:
        w.setVisible(show)
        w.setMaximumHeight(_MAX_H)
        _drop_opacity(w)
        if on_done:
            on_done()
        return

    if show:
        was_visible = w.isVisible()
        cur_h = (w.maximumHeight() if w.maximumHeight() < _MAX_H else w.height()) if was_visible else 0
        existing_eff = w.graphicsEffect()
        cur_op = float(existing_eff.opacity()) if isinstance(existing_eff, QGraphicsOpacityEffect) else (1.0 if was_visible else 0.0)
        w.setMaximumHeight(_MAX_H)           # 先复位, sizeHint 才是完整内容高
        w.setVisible(True)
        start_h = max(0, cur_h)
        h = max(1, w.sizeHint().height(), start_h)
        start_op = max(0.0, min(1.0, cur_op))
        w.setMaximumHeight(start_h)
        eff = _ensure_opacity(w)
        eff.setOpacity(start_op)
        run_ms = d

        def _tick(v):
            w.setMaximumHeight(max(0, int(round(start_h + (h - start_h) * v))))
            if _qt_valid(eff):
                eff.setOpacity(start_op + (1.0 - start_op) * v)

        def _fin():
            w.setMaximumHeight(_MAX_H)       # 复位, 后续改文案能自然重排
            _drop_opacity(w)
            if on_done:
                on_done()
    else:
        start_h = max(1, w.maximumHeight() if w.maximumHeight() < _MAX_H else w.height())
        existing_eff = w.graphicsEffect()
        start_op = float(existing_eff.opacity()) if isinstance(existing_eff, QGraphicsOpacityEffect) else 1.0
        eff = _ensure_opacity(w)
        run_ms = max(90, int(round(d * 0.75)))

        def _tick(v):
            w.setMaximumHeight(max(0, int(round(start_h * (1.0 - v)))))
            if _qt_valid(eff):
                eff.setOpacity(max(0.0, start_op * (1.0 - v)))

        def _fin():
            w.setVisible(False)
            w.setMaximumHeight(_MAX_H)
            _drop_opacity(w)
            if on_done:
                on_done()

    _animate_values(w, '_alp_reveal_anim', 0.0, 1.0, run_ms, _tick, on_done=_fin)


# ─────────────────────────── 宽度 / 导航滑块动画 ───────────────────────────
class NavIndicator(QWidget):
    """Paint a sidebar highlight at its own bounds, including during a fade."""

    def __init__(self, parent: QWidget, color: QColor | None = None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._color = QColor(theme_colors(False)['nav_indicator'] if color is None else color)
        self._alpha = self._scale = 1.0
        self._alp_rect_anim = None
        self._departure = None
        self._departure_destroyed_conn = None

    def set_color(self, color: str) -> None:
        fill = _theme_color(color)
        if self._color != fill:
            self._color = fill
            self.update()
            if self._departure is not None and _qt_valid(self._departure):
                self._departure.set_color(color)

    def _set_visual(self, alpha: float, scale: float) -> None:
        if (self._alpha, self._scale) != (alpha, scale):
            self._alpha, self._scale = alpha, scale
            self.update()

    def _set_departure(self, departure: 'NavIndicator') -> None:
        self._clear_departure()
        self._departure = departure

        def _drop(_obj=None, dep=departure):
            if _qt_valid(dep):
                dep.hide()
                dep.deleteLater()

        self._departure_destroyed_conn = self.destroyed.connect(_drop)

    def _clear_departure(self) -> None:
        conn, self._departure_destroyed_conn = self._departure_destroyed_conn, None
        if conn:
            try:
                QObject.disconnect(conn)
            except RuntimeError:
                pass
        departure, self._departure = self._departure, None
        if departure is not None and _qt_valid(departure):
            departure.hide()
            departure.deleteLater()

    def event(self, event):
        if event.type() == QEvent.DeferredDelete:
            self._clear_departure()
        return super().event(event)

    def paintEvent(self, event):
        if self._alpha <= 0.0:
            return
        bounds = QRectF(self.rect())
        center = bounds.center()
        outline = QPainterPath()
        outline.addRoundedRect(bounds, 14.0, 14.0)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(self._alpha)
        painter.translate(center)
        painter.scale(self._scale, self._scale)
        painter.translate(-center)
        painter.fillPath(outline, self._color)
        painter.setClipPath(outline)
        painter.fillRect(QRectF(0.0, 0.0, bounds.width(), 1.0), QColor(255, 255, 255, 26))
        painter.end()


def cancel_nav_indicator(indicator: QWidget) -> None:
    """停止滑动或淡入，清除离场高亮并复位绘制状态。"""
    anim = getattr(indicator, '_alp_rect_anim', None)
    if anim is not None:
        try:
            anim.stop()
        except RuntimeError:
            pass
        indicator._alp_rect_anim = None
    if isinstance(indicator, NavIndicator) and _qt_valid(indicator):
        indicator._clear_departure()
        indicator._set_visual(1.0, 1.0)


def animate_nav_indicator(indicator: QWidget, target: QRect, ms: int = MS_POP, *,
                          anchor_first_frame: bool = False) -> None:
    """侧栏选中滑块位移动画 (geometry 过渡, 支持连点中断)。"""
    cancel_nav_indicator(indicator)
    d = duration(ms)
    start = indicator.geometry()
    if d == 0 or not visible_for_motion(indicator) or start == target:
        indicator.setGeometry(target)
        return
    start_rect, end_rect = QRectF(start), QRectF(target)

    def tick(progress):
        indicator.setGeometry(_interpolate_rect(start_rect, end_rect, progress).toRect())

    _animate_progress(indicator, '_alp_rect_anim', d, tick, start_value=start, end_value=target,
                      anchor_first_frame=anchor_first_frame)


def fade_nav_indicator(indicator: NavIndicator, target: QRect) -> None:
    """Fade out at the current bounds and fade in at the target on the same clock."""
    start = indicator.geometry()
    # On a rapid reversal the current highlight may still be coming into view.
    start_alpha, start_scale = indicator._alpha, indicator._scale
    cancel_nav_indicator(indicator)
    d = duration(MS_MICRO)
    if d == 0 or start == target or not visible_for_motion(indicator):
        indicator.setGeometry(target)
        return

    exit_ms = 80
    indicator._set_visual(0.0, 0.93)
    indicator.setGeometry(target)
    departure = None
    if start_alpha > 0.0:
        departure = NavIndicator(indicator.parentWidget(), indicator._color)
        departure._set_visual(start_alpha, start_scale)
        departure.setGeometry(start)
        departure.lower()
        departure.show()
        indicator._set_departure(departure)

    def tick(progress):
        indicator._set_visual(progress, 0.93 + 0.07 * progress)
        dep = indicator._departure
        if dep is not None and _qt_valid(dep):
            animation = indicator._alp_rect_anim
            elapsed_fraction = min(1.0, animation.currentTime() / exit_ms)
            fade = animation.easingCurve().valueForProgress(elapsed_fraction)
            dep._set_visual(start_alpha * (1.0 - fade),
                            start_scale + (0.94 - start_scale) * fade)
            if elapsed_fraction == 1.0:
                indicator._clear_departure()

    def _cleanup_fade(active: bool) -> None:
        if active:
            return
        if departure is not None and _qt_valid(departure):
            if _qt_valid(indicator) and indicator._departure is departure:
                indicator._clear_departure()
            else:
                departure.hide()
                departure.deleteLater()
        if _qt_valid(indicator) and indicator._alp_rect_anim is None:
            indicator._set_visual(1.0, 1.0)

    animation = _animate_progress(indicator, '_alp_rect_anim', d, tick,
                                  start_value=start, end_value=target,
                                  anchor_first_frame=True)
    if animation.state() == FrameAnimation.State.Stopped:
        _cleanup_fade(False)
    else:
        animation.activeChanged.connect(_cleanup_fade)


def _interpolate_rect(start: QRectF, end: QRectF, progress: float) -> QRectF:
    return QRectF(start.topLeft() + (end.topLeft() - start.topLeft()) * progress,
                  start.bottomRight() + (end.bottomRight() - start.bottomRight()) * progress)


def _theme_color(value: str) -> QColor:
    if value.startswith('rgba('):
        red, green, blue, alpha = (part.strip() for part in value[5:-1].split(','))
        opacity = int(alpha) if alpha.isdecimal() else int(float(alpha) * 255)
        return QColor(int(red), int(green), int(blue), opacity)
    return QColor(value)


class SelectionSlideOverlay(QWidget):
    """Draw the group's selection across button geometries in container coordinates."""

    slidingChanged = Signal(bool)

    def __init__(self, container: QWidget, group: QButtonGroup, *, color_fn=None,
                 radius: float = 12.0, paint_at_rest: bool = True,
                 pill: bool = False, behind: bool = False, border_width: float = 1.6,
                 fill_alpha: tuple[int, int] = (15, 24)):
        super().__init__(container)
        self._container = container
        self._group = group
        self._color_fn = color_fn
        self._radius = radius
        self._paint_at_rest = paint_at_rest
        self._pill = pill
        self._behind = behind
        self._border_width = border_width
        self._fill_alphas = fill_alpha
        self._selected = None
        self._outline = QRectF()
        self._start = QRectF()
        self._target = QRectF()
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setGeometry(container.rect())
        self._animation = FrameAnimation(self, self._on_frame, anchor_first_frame=True)
        self._animation.activeChanged.connect(self._on_sliding)
        self.set_dark(False)

        watched = {container}
        for button in group.buttons():
            if container.isAncestorOf(button):
                node = button
                while node not in watched:
                    watched.add(node)
                    node = node.parentWidget()
        for widget in watched:
            widget.installEventFilter(self)
        group.buttonToggled.connect(self._on_selection)
        group.destroyed.connect(self._on_group_destroyed)
        self._refresh_selection()

    def set_dark(self, dark: bool, accent: str | None = None):
        self._colors = theme_colors(dark, accent or 'default')
        self._fill_alpha = self._fill_alphas[1 if dark else 0]
        self._update_color()
        if self._behind:
            self.lower()
        self.update(self._outline.toAlignedRect())

    def sync_motion(self):
        if reduced_motion() or not visible_for_motion(self._container):
            self._refresh_selection(snap=True)

    def refresh_selection(self):
        """Update once after a caller has applied a group of signal-blocked changes."""
        self._refresh_selection(animate=True)

    def _on_selection(self, _button, _checked):
        if self._group.checkedButton() is not self._selected:
            self.refresh_selection()

    def _on_group_destroyed(self):
        self._group = None
        self._refresh_selection()

    def _update_color(self):
        if self._pill:
            self._color = _theme_color(self._colors['chip_border'])
            self._fill = _theme_color(self._colors['chip_bg'])
        else:
            color = (self._color_fn(self._selected) if self._color_fn and self._selected is not None
                     else self._colors['primary'])
            self._color = QColor(color)
            self._fill = QColor(self._color)
            self._fill.setAlpha(self._fill_alpha)

    def _refresh_selection(self, *, animate=False, snap=False):
        button = self._group.checkedButton() if self._group is not None else None
        target = QRectF()
        if button is not None and self._container.isAncestorOf(button):
            target = QRectF(QRect(button.mapTo(self._container, QPoint()), button.size()))
        visible = not target.isEmpty() and button.isVisible() and visible_for_motion(self._container)
        if not visible:
            self._selected = button
            self._target = self._outline = target
            self._animation.stop()
            self.hide()
            return

        was_visible = self.isVisible()
        same_button = button is self._selected
        if was_visible and same_button and target == self._target and not snap:
            return
        self._selected = button
        self._target = target
        if same_button and not snap and self._animation.state() != QAbstractAnimation.Stopped:
            # Resize the destination in place while layout settles after a tab switch.
            return
        ms = duration(MS_PAGE_IN) if animate else 0
        if ms and was_visible and self._outline != target:
            self._update_color()
            self._start = self._outline
            self._animation.start(0.0, 1.0, ms)
        else:
            self._animation.stop()
            self._update_color()
            self._set_outline(target)
            if not was_visible:
                self.show()

    def _set_outline(self, rect):
        if self._outline != rect:
            dirty = self._outline.united(rect).adjusted(-1, -1, 1, 1).toAlignedRect()
            self._outline = rect
            self.update(dirty)

    def _on_sliding(self, sliding):
        self.slidingChanged.emit(sliding)
        self.update(self._outline.toAlignedRect())

    def _on_frame(self, progress):
        rect = _interpolate_rect(self._start, self._target, progress)
        if not self._pill:
            # The framed cards settle with a small horizontal overshoot near arrival.
            t = self._animation.currentTime() / self._animation.duration()
            stretch = 12.0 * t * t * (1.0 - t)
            rect.adjust(-stretch, 0, stretch, 0)
        self._set_outline(rect)

    def eventFilter(self, obj, ev):
        kind = ev.type()
        if kind == QEvent.Resize and obj is self._container:
            self.setGeometry(obj.rect())
            if self._behind:
                self.lower()
        if kind in (QEvent.Resize, QEvent.Move, QEvent.Show, QEvent.Hide):
            button = self._group.checkedButton() if self._group is not None else None
            if obj is self._container or (button is not None and (obj is button or obj.isAncestorOf(button))):
                self._refresh_selection()
        return False

    def showEvent(self, ev):
        super().showEvent(ev)
        if self._behind:
            self.lower()
        else:
            self.raise_()

    def hideEvent(self, ev):
        self._animation.stop()
        self._outline = self._target
        super().hideEvent(ev)

    def paintEvent(self, ev):
        if not self._paint_at_rest and self._animation.state() == QAbstractAnimation.Stopped:
            return
        started = _time.perf_counter()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(self._fill)
        p.setPen(QPen(self._color, self._border_width) if self._border_width else Qt.NoPen)
        # Keep the 1.6 px stroke centered across the inner edge at fractional DPI.
        inset = 1.4 if self._border_width else 0.0
        radius = self._radius - inset
        p.drawRoundedRect(self._outline.adjusted(inset, inset, -inset, -inset), radius, radius)
        p.end()
        self._animation._record_paint(_time.perf_counter() - started)


def attach_selection_slide(container: QWidget, group: QButtonGroup, *,
                           color_fn=None, radius: float = 12.0,
                           paint_at_rest: bool = True, pill: bool = False,
                           behind: bool = False, border_width: float = 1.6,
                           fill_alpha: tuple[int, int] = (15, 24)) -> SelectionSlideOverlay:
    return SelectionSlideOverlay(container, group, color_fn=color_fn, radius=radius,
                                 paint_at_rest=paint_at_rest, pill=pill, behind=behind,
                                 border_width=border_width, fill_alpha=fill_alpha)


def animate_width(w: QWidget, target: int, ms: int = MS_DOCK, on_done=None) -> None:
    """64↔192 side dock; apply each distinct width from the shared frame clock."""
    old = getattr(w, '_alp_width_anim', None)
    if old is not None:
        try:
            old.stop()
        except RuntimeError:
            pass
        w._alp_width_anim = None
    d = duration(ms)
    if d == 0 or w.width() == target or not visible_for_motion(w):
        w.setFixedWidth(target)
        if on_done:
            on_done()
        return
    def _tick(v):
        width = int(round(v))
        if width != w.width():
            w.setFixedWidth(width)

    _animate_values(w, '_alp_width_anim', float(w.width()), float(target), d, _tick, on_done=on_done)


# ─────────────────────────── 主题扫描线 (手册 §12) ───────────────────────────
class _ScanBand(QWidget):
    """宿主卡片上的竖向柔光带, 6.2s 一轮 (glacier-scan 的 Qt 版):
    ease-in-out 扫过全卡, 峰值 alpha ~12%, 圆角裁剪, 不挡鼠标。"""

    def __init__(self, host: QWidget, color_fn):
        super().__init__(host)
        self._host = host
        self._color_fn = color_fn
        self._phase = 0.0
        self._q = -1.0
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._anim = QPropertyAnimation(self, b'phase', self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(6200)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

    def _get_phase(self) -> float:
        return self._phase

    def _set_phase(self, v: float) -> None:
        self._phase = v
        # 流畅度: 6.2s × 24fps ≈ 150 步 —— 相位量化; **不可见时连 update 都不调**
        # (QStackedWidget 里深层子控件收不到显隐事件, 事件起停不可靠 —— 实证。
        #  常跑动画 + 可见才重绘: 隐藏页零成本, 无需起停)
        q = round(v * 150) / 150.0
        if q != self._q:
            self._q = q
            if self.isVisible():
                self.update()

    phase = Property(float, _get_phase, _set_phase)

    def paintEvent(self, ev):
        host = self._host
        if not host.isVisible() or host.width() <= 0 or host.height() <= 0:
            return
        w, h = self.width(), self.height()
        band_h = max(64.0, h * 0.42)
        y = -band_h + self._phase * (h + band_h)
        c = QColor(self._color_fn())
        c.setAlpha(30)
        grad = QLinearGradient(0.0, y, 0.0, y + band_h)
        grad.setColorAt(0.0, QColor(c.red(), c.green(), c.blue(), 0))
        grad.setColorAt(0.5, c)
        grad.setColorAt(1.0, QColor(c.red(), c.green(), c.blue(), 0))
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0.0, 0.0, float(w), float(h)), 21.0, 21.0)
        p.setClipPath(path)
        p.fillRect(QRectF(0.0, y, float(w), band_h), grad)
        p.end()


class _ScanHostFilter(QObject):
    """宿主卡片 Resize 跟随 / Show-Hide 起停扫描。"""

    def __init__(self, band: _ScanBand):
        super().__init__(band)
        self.band = band

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Resize:
            self.band.setGeometry(0, 0, obj.width(), obj.height())
        return False


def attach_scan(frame: QWidget, color_fn) -> None:
    """给卡片挂主题扫描线 (color_fn 每帧取色, 主题切换自动跟色)。减少动态效果时不挂。"""
    if reduced_motion():
        return
    if getattr(frame, '_alp_scan', None) is not None:
        return
    band = _ScanBand(frame, color_fn)
    band.setGeometry(0, 0, frame.width(), frame.height())
    band.raise_()
    band.show()
    flt = _ScanHostFilter(band)
    frame.installEventFilter(flt)
    frame._alp_scan = band
    frame._alp_scan_filter = flt
    try:
        band._anim.start()
    except RuntimeError:
        pass
