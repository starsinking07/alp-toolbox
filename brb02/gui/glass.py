"""Qt liquid glass drawn from the window's cached background."""
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QLinearGradient, QPainter, QPainterPath,
                           QPen, QPixmap, QRadialGradient)
from PySide6.QtWidgets import QFrame


def make_scene(size, wallpaper, tint, dark):
    """Draw the backdrop once for each size or appearance change."""
    scene = QPixmap(size)
    scene.fill(QColor('#0a1725' if dark else '#deedf6'))
    painter = QPainter(scene)
    painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    w, h = size.width(), size.height()
    bounds = QRectF(0, 0, w, h)
    if not wallpaper.isNull():
        fit = wallpaper.size().scaled(size, Qt.KeepAspectRatioByExpanding)
        target = QRectF((w - fit.width()) / 2, (h - fit.height()) / 2, fit.width(), fit.height())
        painter.drawPixmap(target, wallpaper, QRectF(wallpaper.rect()))
        painter.fillRect(bounds, tint)
    else:
        for x, y, color in ((.86, .24, '#394c96' if dark else '#adc6f0'),
                            (.17, .75, '#175567' if dark else '#a4dfd6')):
            gradient = QRadialGradient(QPointF(x*w, y*h), max(w, h) * .61)
            gradient.setColorAt(0, QColor(color))
            edge = QColor(color)
            edge.setAlpha(0)
            gradient.setColorAt(1, edge)
            painter.fillRect(bounds, gradient)
        ribbon = QPainterPath(QPointF(-.05*w, .94*h))
        ribbon.cubicTo(.26*w, .87*h, .38*w, .22*h, .71*w, .29*h)
        ribbon.cubicTo(.86*w, .32*h, .96*w, .40*h, 1.06*w, .35*h)
        for width, alpha in ((54, 6), (30, 13), (13, 18), (4, 40), (1.25, 95)):
            color = QColor('#72e6ef' if dark else '#ffffff')
            color.setAlpha(alpha)
            painter.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap))
            painter.drawPath(ribbon)
    painter.end()
    return scene


def paint_glass(widget, radius):
    """Refract the backdrop through inset bands, then add a tinted surface."""
    get_scene = getattr(widget.window(), 'centralWidget', None)
    shell = get_scene() if get_scene else None
    if shell is None or not getattr(shell, 'liquid_glass', False):
        return
    bounds = QRectF(widget.rect()).adjusted(.6, .6, -.6, -.6)
    if min(bounds.width(), bounds.height()) <= 2:
        return
    source = bounds.translated(widget.mapTo(shell, QPoint()))
    radius = min(radius, bounds.height() / 2, bounds.width() / 2)

    def rounded(inset):
        path = QPainterPath()
        path.addRoundedRect(bounds.adjusted(inset, inset, -inset, -inset),
                            max(0, radius - inset), max(0, radius - inset))
        return path

    outline = rounded(0)
    opacity = round(shell.glass_opacity * 255 / 100)
    tint = QColor('#101d31' if shell.glass_dark else '#f6f8fc')
    tint.setAlpha(opacity)
    if shell.lens_active:
        painter = QPainter(widget)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillPath(rounded(2), tint)
        painter.end()
        return
    scene = shell.glass_scene()
    if scene.isNull():
        return
    painter = QPainter(widget)
    painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    painter.setClipPath(outline)
    # Each contour samples the same scene at a different magnification.
    edge = min(13, bounds.width() / 5, bounds.height() / 5)
    painter.drawPixmap(bounds, scene, source.adjusted(edge, edge, -edge, -edge))
    for inset, shift in ((edge * .31, edge * .56), (edge * .66, edge * .22), (edge, 0)):
        painter.setClipPath(rounded(inset))
        painter.drawPixmap(bounds, scene, source.adjusted(shift, shift, -shift, -shift))
    painter.setClipPath(outline)
    painter.fillPath(outline, tint)
    rim = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
    rim.setColorAt(0, QColor(224, 255, 255, 154 if shell.glass_dark else 238))
    rim.setColorAt(.51, QColor(117, 219, 238, 45 if shell.glass_dark else 104))
    rim.setColorAt(1, QColor(152, 236, 255, 112 if shell.glass_dark else 212))
    painter.setPen(QPen(rim, 1.35))
    painter.drawPath(rounded(1))
    painter.setPen(QPen(QColor(111, 221, 240, 47), 1))
    painter.drawPath(rounded(2.8))
    painter.end()


class GlassFrame(QFrame):
    def paintEvent(self, event):
        paint_glass(self, 22)
        super().paintEvent(event)
