"""Shared stepped fan speed slider for both cooler models."""
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import motion
from .theme import LIGHT, theme_colors


GEAR_COLORS = ('#10b981', '#3b82f6', '#a855f7', '#f97316', '#ef4444')


class GearSlider(QWidget):
    # Preview can update a draft. Selection commits once per completed gesture.
    levelPreviewed = None
    levelSelected = None
    # An editor can return a callback to restore its draft on cancellation.
    gestureStarted = None

    def __init__(self, parent=None, *, step_suffix='档'):
        super().__init__(parent)
        self.level = 4
        self._visual_level = 4.0
        self._hover_idx = -1
        self._drag_start = None
        self._key_gesture: tuple[int, int] | None = None
        self._restore_draft = None
        self._drag_stretch = 0.0
        self._colors = LIGHT
        self._drag_anim = motion.FrameAnimation(self, self._set_drag_stretch)
        self.show_selection = True
        self.n = len(GEAR_COLORS) * 3
        self.step_suffix = step_suffix
        self.setMinimumHeight(72)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)

    def set_dark(self, dark: bool, accent: str | None = None):
        self._colors = theme_colors(dark, accent or 'default')
        self.update()

    def _track_bounds(self):
        return 30.0, max(31.0, float(self.width() - 30))

    def _index_for_x(self, px: float) -> int:
        track_l, track_r = self._track_bounds()
        k = round((px - track_l) / (track_r - track_l) * (self.n - 1))
        return max(0, min(self.n - 1, k))

    def _animate_visual_to(self, target: float, animate: bool):
        if (not animate or not motion.visible_for_motion(self) or motion.reduced_motion()
                or abs(self._visual_level - target) < 0.01):
            old = getattr(self, '_alp_chase', None)
            if old is not None:
                old.stop()
            self._visual_level = target
            self.update()
            return
        start = self._visual_level

        def _tick(v):
            self._visual_level = start + (target - start) * v
            self.update()

        motion.chase(self, start, target, 130, _tick)

    def _set_drag_stretch(self, stretch):
        self._drag_stretch = stretch
        self.update()

    def _animate_drag_stretch(self, dragging: bool):
        visible = motion.visible_for_motion(self)
        target = float(dragging and visible)
        ms = motion.duration(120)
        if not ms or not visible or self._drag_stretch == target:
            self._drag_anim.stop()
            self._set_drag_stretch(target)
            return
        self._drag_anim.start(self._drag_stretch, target, ms)

    def sync_motion(self):
        visible = motion.visible_for_motion(self)
        if not visible or motion.reduced_motion():
            self._animate_visual_to(float(self.level), animate=False)
            self._drag_anim.stop()
            self._set_drag_stretch(float(visible and self._drag_start is not None))

    def hideEvent(self, ev):
        super().hideEvent(ev)
        self._drag_anim.stop()
        self._drag_stretch = 0.0
        self._animate_visual_to(float(self.level), animate=False)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        y = self.height() / 2 - 10
        track_l, track_r = self._track_bounds()
        p.setPen(QPen(QColor(self._colors['input']), 5, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(int(track_l), int(y), int(track_r), int(y))
        n = self.n
        if self.show_selection:
            ax = track_l + (track_r - track_l) * self._visual_level / (n - 1)
            gi = max(0, min(len(GEAR_COLORS) - 1, int(round(self._visual_level)) // 3))
            halo = QColor(GEAR_COLORS[gi])
            halo.setAlpha(48)
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(QPointF(ax, y), 14.5, 14.5)
        f = self.font()
        f.setPointSize(8)
        bold = QFont(f)
        bold.setBold(True)
        edge = QPen(QColor(self._colors['card']), 2)
        muted = QColor(self._colors['muted_fg'])
        for k in range(n):
            x = track_l + (track_r - track_l) * k / (n - 1)
            color = QColor(GEAR_COLORS[k // 3])
            weight = max(0.0, 1.0 - abs(k - self._visual_level)) if self.show_selection else 0.0
            r = 7.0 + 3.0 * weight
            if k == self._hover_idx and not (self.show_selection and k == self.level):
                r = max(r, 8.5)
            stretch = 3.0 * self._drag_stretch * weight
            p.setBrush(color)
            p.setPen(edge)
            p.drawRoundedRect(QRectF(x - r - stretch, y - r, 2 * (r + stretch), 2 * r), r, r)
            label = QRectF(x - 18, y + 16 - 2.5 * weight, 36, 14)
            text = f'{k + 1}{self.step_suffix}'
            if weight < 1.0:
                p.setOpacity(1.0 - weight)
                p.setFont(f)
                p.setPen(muted)
                p.drawText(label, Qt.AlignCenter, text)
            if weight > 0.0:
                p.setOpacity(weight)
                p.setFont(bold)
                p.setPen(color)
                p.drawText(label, Qt.AlignCenter, text)
            p.setOpacity(1.0)

        if self.hasFocus():
            p.setPen(QPen(QColor(self._colors['primary']), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1.25, 1.25, -1.25, -1.25), 8, 8)

    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return super().mousePressEvent(ev)
        self._cancel_key_gesture()
        self._drag_start = self.level
        if self.gestureStarted:
            self._restore_draft = self.gestureStarted()
        self._animate_drag_stretch(True)
        level = self._index_for_x(ev.position().x())
        self._preview_at(level, animate=abs(level - self._visual_level) > 0.2)
        ev.accept()

    def mouseMoveEvent(self, ev):
        k = self._index_for_x(ev.position().x())
        if self._hover_idx != k:
            self._hover_idx = k
            self.update()
        if self._drag_start is not None and ev.buttons() & Qt.LeftButton and k != self.level:
            self._preview_at(k)
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if ev.button() != Qt.LeftButton or self._drag_start is None:
            return super().mouseReleaseEvent(ev)
        self._drag_start = None
        self._restore_draft = None
        self._animate_drag_stretch(False)
        if self.isEnabled() and self.levelSelected:
            self.levelSelected(self.level)
        ev.accept()

    def _preview_at(self, level: int, *, animate: bool = False):
        self.level = level
        self._animate_visual_to(float(level), animate=animate)
        if self.levelPreviewed:
            self.levelPreviewed(level)

    def _restore_preview(self, previous):
        restore, self._restore_draft = self._restore_draft, None
        if restore is None:
            self._preview_at(previous)
        else:
            self.level = previous
            self._animate_visual_to(float(previous), animate=False)
            restore()

    def _cancel_drag(self):
        previous = self._drag_start
        self._drag_start = None
        if previous is not None:
            self._animate_drag_stretch(False)
            self._restore_preview(previous)

    def _cancel_key_gesture(self):
        if self._key_gesture is not None:
            _, previous = self._key_gesture
            self._key_gesture = None
            if previous != self.level:
                self._restore_preview(previous)
            else:
                self._restore_draft = None

    def event(self, ev):
        kind = ev.type()
        interrupted = (kind in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate, QEvent.Type.FocusOut)
                       or (kind == QEvent.Type.EnabledChange and not self.isEnabled()))
        if getattr(self, '_drag_start', None) is not None and (
            interrupted or kind == QEvent.Type.UngrabMouse
        ):
            self._cancel_drag()
        if interrupted and getattr(self, '_key_gesture', None) is not None:
            self._cancel_key_gesture()
        return super().event(ev)

    def leaveEvent(self, ev):
        self._hover_idx = -1
        self.update()
        super().leaveEvent(ev)

    def keyPressEvent(self, ev):
        key = ev.key()
        if self._drag_start is not None:
            if key == Qt.Key_Escape:
                self._cancel_drag()
                ev.accept()
                return
            return super().keyPressEvent(ev)
        if key == Qt.Key_Escape and self._key_gesture is not None:
            self._cancel_key_gesture()
            ev.accept()
            return
        if key == Qt.Key_Left:
            level = self.level - 1
        elif key == Qt.Key_Right:
            level = self.level + 1
        elif key == Qt.Key_Home:
            level = 0
        elif key == Qt.Key_End:
            level = self.n - 1
        else:
            return super().keyPressEvent(ev)
        ev.accept()
        if self._key_gesture is None:
            # A key held through cancellation can keep sending repeats.
            if ev.isAutoRepeat():
                return
            self._key_gesture = (key, self.level)
            if self.gestureStarted:
                self._restore_draft = self.gestureStarted()
        elif key != self._key_gesture[0]:
            return

        level = max(0, min(self.n - 1, level))
        if level != self.level:
            self._preview_at(level)

    def keyReleaseEvent(self, ev):
        gesture = self._key_gesture
        if gesture is None or ev.key() != gesture[0]:
            return super().keyReleaseEvent(ev)
        ev.accept()
        if ev.isAutoRepeat():
            return
        self._key_gesture = None
        self._restore_draft = None
        if self.isEnabled() and self.level != gesture[1] and self.levelSelected:
            self.levelSelected(self.level)

    def set_level(self, k: int):
        """程序化/快捷键设置选中点: 瞬时到位不加装饰动画 (挡位卡 ↔ 滑条同步 / 全局热键)。"""
        self._key_gesture = None
        self._restore_draft = None
        if self._drag_start is not None:
            self._drag_start = None
            self._animate_drag_stretch(False)
        self.level = max(0, min(self.n - 1, int(k)))
        self._animate_visual_to(float(self.level), animate=False)
