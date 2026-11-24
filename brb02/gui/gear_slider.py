"""Shared stepped fan speed slider for both cooler models."""
from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from . import motion


GEAR_COLORS = ('#10b981', '#3b82f6', '#a855f7', '#f97316', '#ef4444')


class GearSlider(QWidget):
    # Preview can update a draft. Selection commits once per completed gesture.
    levelPreviewed = None
    levelSelected = None

    def __init__(self, parent=None, *, step_suffix='档'):
        super().__init__(parent)
        self.level = 4
        self._visual_level = 4.0
        self._hover_idx = -1
        self._drag_start = None
        self.show_selection = True
        self.n = len(GEAR_COLORS) * 3
        self.step_suffix = step_suffix
        self.setMinimumHeight(72)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

    def _track_bounds(self):
        return 30.0, max(31.0, float(self.width() - 30))

    def _index_for_x(self, px: float) -> int:
        track_l, track_r = self._track_bounds()
        k = round((px - track_l) / (track_r - track_l) * (self.n - 1))
        return max(0, min(self.n - 1, k))

    def _animate_visual_to(self, target: float, animate: bool):
        old = getattr(self, '_alp_chase', None)
        if old is not None:
            try:
                old.stop()
            except RuntimeError:
                pass
            self._alp_chase = None
        if not animate or abs(self._visual_level - target) < 0.01:
            self._visual_level = target
            self.update()
            return
        start = self._visual_level

        def _tick(v):
            self._visual_level = start + (target - start) * v
            self.update()

        motion.chase(self, start, target, 130, _tick)

    def paintEvent(self, ev):
        from PySide6.QtCore import QPointF
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        y = h / 2 - 10
        track_l, track_r = self._track_bounds()
        p.setPen(QPen(QColor('#c8ced9'), 5, Qt.SolidLine, Qt.RoundCap))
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
        f = QFont()
        f.setPointSize(8)
        p.setFont(f)
        for k in range(n):
            x = track_l + (track_r - track_l) * k / (n - 1)
            color = GEAR_COLORS[k // 3]
            if self.show_selection:
                weight = max(0.0, 1.0 - abs(k - self._visual_level))
                r = 7.0 + 3.0 * weight
            else:
                r = 7.0
            if k == self._hover_idx and not (self.show_selection and k == self.level):
                r = max(r, 8.5)
            p.setBrush(QColor(color))
            p.setPen(QPen(QColor('white'), 2))
            p.drawEllipse(QPointF(x, y), r, r)
            p.setPen(QColor('#98a2b3'))
            p.drawText(QRectF(x - 18, y + 16, 36, 14), Qt.AlignCenter, f'{k + 1}{self.step_suffix}')

    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return super().mousePressEvent(ev)
        self._drag_start = self.level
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
        if self.isEnabled() and self.levelSelected:
            self.levelSelected(self.level)
        ev.accept()

    def _preview_at(self, level: int, *, animate: bool = False):
        self.level = level
        self._animate_visual_to(float(level), animate=animate)
        if self.levelPreviewed:
            self.levelPreviewed(level)

    def _cancel_drag(self):
        previous = self._drag_start
        self._drag_start = None
        if previous is not None:
            self._preview_at(previous)

    def event(self, ev):
        kind = ev.type()
        if getattr(self, '_drag_start', None) is not None and (
            kind in (QEvent.Type.Hide, QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate)
            or (kind == QEvent.Type.EnabledChange and not self.isEnabled())
        ):
            self._cancel_drag()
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
        self.set_level(level)
        if self.levelPreviewed:
            self.levelPreviewed(self.level)
        if self.levelSelected:
            self.levelSelected(self.level)
        ev.accept()

    def set_level(self, k: int):
        """程序化/快捷键设置选中点: 瞬时到位不加装饰动画 (挡位卡 ↔ 滑条同步 / 全局热键)。"""
        self._drag_start = None
        self.level = max(0, min(self.n - 1, int(k)))
        self._animate_visual_to(float(self.level), animate=False)
