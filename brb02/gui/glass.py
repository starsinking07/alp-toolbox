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


def _paint_hero_overlay(widget):
    """Draw full-bleed bottom-flush theme hero art clipped to the 22px rounded card border."""
    pixmap = getattr(widget, '_hero_art_pixmap', None)
    if pixmap is None or pixmap.isNull():
        return
    w, h = widget.width(), widget.height()
    if w < 220 or h < 72:
        return
    from .theme import active_theme
    pack = active_theme()
    tid = pack.id if pack is not None else ''
    p = QPainter(widget)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), 21.0, 21.0)
    p.setClipPath(clip)

    # Theme-specific Hero card ambient accents behind the character cutout
    if tid == 'cyberpunk2077':
        # Left yellow diagonal HUD stripe + subtle scanlines matching theme.css:350-355
        stripe = QPainterPath(QPointF(0, 0))
        stripe.lineTo(10, 0)
        stripe.lineTo(2, h)
        stripe.lineTo(0, h)
        stripe.closeSubpath()
        p.fillPath(stripe, QColor(232, 221, 50, 72))
        p.setPen(QPen(QColor(255, 255, 255, 7), 1))
        for sy in range(7, h, 8):
            p.drawLine(0, sy, w, sy)
    elif tid == 'doro':
        g = QRadialGradient(QPointF(w * 0.84, h * 0.30), h * 1.1)
        g.setColorAt(0.0, QColor(204, 127, 159, 36))
        g.setColorAt(1.0, QColor(204, 127, 159, 0))
        p.fillRect(0, 0, w, h, g)
    elif tid == 'maodie':
        g = QRadialGradient(QPointF(w * 0.82, h * 0.35), h * 1.1)
        g.setColorAt(0.0, QColor(221, 180, 126, 42))
        g.setColorAt(1.0, QColor(221, 180, 126, 0))
        p.fillRect(0, 0, w, h, g)
    elif tid == 'miku-01':
        g = QRadialGradient(QPointF(w * 0.82, h * 0.50), h * 1.15)
        g.setColorAt(0.0, QColor(57, 197, 187, 40))
        g.setColorAt(1.0, QColor(57, 197, 187, 0))
        p.fillRect(0, 0, w, h, g)
    elif tid == 'xiaoba':
        g = QRadialGradient(QPointF(w * 0.84, h * 0.72), h * 1.1)
        g.setColorAt(0.0, QColor(139, 207, 186, 46))
        g.setColorAt(1.0, QColor(139, 207, 186, 0))
        p.fillRect(0, 0, w, h, g)
    elif tid == 'shinchan':
        g = QRadialGradient(QPointF(w * 0.84, h * 0.55), h * 1.15)
        g.setColorAt(0.0, QColor(255, 211, 77, 52))
        g.setColorAt(1.0, QColor(255, 211, 77, 0))
        p.fillRect(0, 0, w, h, g)

    # Draw hero art FLUSH to the bottom border (0px floating gap!)
    max_w = max(140.0, min(w * 0.48, 430.0))
    max_h = max(70.0, h - 3.0)
    scale = min(max_w / max(1, pixmap.width()), max_h / max(1, pixmap.height()))
    draw_w = pixmap.width() * scale
    draw_h = pixmap.height() * scale
    target = QRectF(w - draw_w - 14.0, h - draw_h - 1.0, draw_w, draw_h)
    p.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
    p.end()


def _paint_theme_chrome(widget):
    """Draw lightweight static per-theme IP corner details on cards (zero timers)."""
    from .theme import active_theme
    pack = active_theme()
    if pack is None or not widget.property('card'):
        return
    w, h = widget.width(), widget.height()
    if w < 140 or h < 64:
        return
    tid = pack.id
    if tid not in ('cyberpunk2077', 'doro', 'maodie', 'miku-01', 'xiaoba', 'shinchan'):
        return
    p = QPainter(widget)
    p.setRenderHint(QPainter.Antialiasing)
    if tid == 'cyberpunk2077':
        m = 9.0
        x1, y1, x2, y2 = m, m, w - m, h - m
        p.setPen(QPen(QColor(232, 221, 50, 92), 1.0))
        p.drawLine(QPointF(x1, y1), QPointF(x1 + 18, y1))
        p.drawLine(QPointF(x1, y1), QPointF(x1, y1 + 16))
        p.setPen(QPen(QColor(0, 215, 255, 86), 1.0))
        p.drawLine(QPointF(x2 - 18, y1), QPointF(x2, y1))
        p.drawLine(QPointF(x2, y1), QPointF(x2, y1 + 12))
        p.setPen(QPen(QColor(227, 76, 200, 68), 1.0))
        p.drawLine(QPointF(x1, y2), QPointF(x1 + 16, y2))
        p.drawLine(QPointF(x1, y2 - 14), QPointF(x1, y2))
        p.setPen(QPen(QColor(232, 221, 50, 82), 1.0))
        p.drawLine(QPointF(x2 - 16, y2), QPointF(x2, y2))
        p.drawLine(QPointF(x2, y2 - 12), QPointF(x2, y2))
        if w >= 220 and h >= 90:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(232, 221, 50, 150))
            p.drawRoundedRect(QRectF(w - 34.0, h - 13.0, 12.0, 2.2), 1.0, 1.0)
            p.setBrush(QColor(0, 215, 255, 138))
            p.drawRoundedRect(QRectF(w - 19.0, h - 13.0, 7.0, 2.2), 1.0, 1.0)
    elif tid == 'doro' and w >= 220 and h >= 90:
        # Delicate champagne 4-point pearl sparkle & rose dot in bottom-right
        cx, cy = w - 22.0, h - 18.0
        star = QPainterPath(QPointF(cx, cy - 6))
        for px, py in ((cx + 1.8, cy - 1.8), (cx + 6, cy), (cx + 1.8, cy + 1.8),
                       (cx, cy + 6), (cx - 1.8, cy + 1.8), (cx - 6, cy), (cx - 1.8, cy - 1.8)):
            star.lineTo(px, py)
        star.closeSubpath()
        p.fillPath(star, QColor(207, 176, 103, 128))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(204, 127, 159, 115))
        p.drawEllipse(QPointF(cx - 12, cy + 2), 2.5, 2.5)
    elif tid == 'maodie' and w >= 220 and h >= 90:
        # Subtle caramel 3-claw scratch mark tucked in bottom-right
        ox, oy = w - 36.0, h - 24.0
        for i in range(3):
            pen = QPen(QColor(166, 111, 61, 66), 1.8, Qt.SolidLine, Qt.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(ox + i * 7.5, oy + 12), QPointF(ox + i * 7.5 + 7, oy))
    elif tid == 'miku-01' and w >= 220 and h >= 90:
        # Digital-stage teal/pink equalizer micro-bars in bottom-right
        p.setPen(Qt.NoPen)
        for idx, (bh, col) in enumerate(((5.0, QColor(39, 159, 152, 130)),
                                         (9.0, QColor(57, 197, 187, 155)),
                                         (6.5, QColor(219, 95, 145, 135)),
                                         (11.0, QColor(39, 159, 152, 145)))):
            p.setBrush(col)
            p.drawRoundedRect(QRectF(w - 36.0 + idx * 6.0, h - 10.0 - bh, 3.2, bh), 1.5, 1.5)
    elif tid == 'xiaoba' and w >= 220 and h >= 90:
        # Pastel sky/pink/mint trio micro-dots in bottom-right
        p.setPen(Qt.NoPen)
        for idx, col in enumerate((QColor(115, 165, 200, 145),
                                   QColor(255, 150, 168, 145),
                                   QColor(140, 207, 186, 155))):
            p.setBrush(col)
            p.drawEllipse(QPointF(w - 34.0 + idx * 9.0, h - 14.0), 2.8, 2.8)
    elif tid == 'shinchan' and w >= 220 and h >= 90:
        # Playful crayon red/yellow/blue confetti ticks in bottom-right
        p.setPen(Qt.NoPen)
        for dx, dy, ang, col in ((-34, -15, -18, QColor(239, 75, 42, 150)),
                                 (-23, -13, 14, QColor(255, 196, 46, 175)),
                                 (-14, -16, -24, QColor(92, 180, 232, 155))):
            p.save()
            p.translate(w + dx, h + dy)
            p.rotate(ang)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(-4.5, -1.8, 9.0, 3.6), 1.6, 1.6)
            p.restore()
    p.end()


class GlassFrame(QFrame):
    def paintEvent(self, event):
        paint_glass(self, 22)
        super().paintEvent(event)
        _paint_hero_overlay(self)
        _paint_theme_chrome(self)
