"""双机型横向灯条本地演示，不读取音频或设备。"""
import math
import time

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QImage, QLinearGradient,
    QPainter, QPainterPath, QPen, QRadialGradient, QTransform,
)
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from .. import protocol as rgb
from ..brb03_protocol import DECORATIVE_MODES
from ..device_models import GEAR_NAMES
from ..lighting_specs import strip_spec
from . import motion



_ASSETS = Path(__file__).parent
_SLOTS = {
    'BRB02': (.068, .686, .532, .752),
    'BRB03': (.048, .708, .592, .854),
}


# 每行六位，从高位到低位对应从左到右的方格。
_LCD_ROWS = {
    'F': (0x3f, 0x30, 0x30, 0x3e, 0x30, 0x30, 0x30),
    'A': (0x1e, 0x33, 0x33, 0x3f, 0x33, 0x33, 0x33),
    'N': (0x33, 0x33, 0x3b, 0x3f, 0x37, 0x33, 0x33),
    'L': (0x30, 0x30, 0x30, 0x30, 0x30, 0x30, 0x3f),
    'V': (0x33, 0x33, 0x33, 0x33, 0x33, 0x1e, 0x0c),
    'G': (0x1f, 0x30, 0x30, 0x37, 0x33, 0x33, 0x1f),
    'P': (0x3e, 0x33, 0x33, 0x3e, 0x30, 0x30, 0x30),
    'U': (0x33, 0x33, 0x33, 0x33, 0x33, 0x33, 0x1e),
    'C': (0x1f, 0x30, 0x30, 0x30, 0x30, 0x30, 0x1f),
    '/': (0x03, 0x03, 0x06, 0x0c, 0x18, 0x30, 0x30),
    '°': (0x1e, 0x12, 0x12, 0x1e, 0, 0, 0),
    '%': (0x33, 0x36, 0x06, 0x0c, 0x18, 0x1b, 0x33),
    '0': (0x1e, 0x33, 0x33, 0x33, 0x33, 0x33, 0x1e),
    '1': (0x0c, 0x1c, 0x0c, 0x0c, 0x0c, 0x0c, 0x3f),
    '2': (0x1e, 0x33, 0x03, 0x06, 0x0c, 0x18, 0x3f),
    '3': (0x3e, 0x03, 0x03, 0x1e, 0x03, 0x03, 0x3e),
    '4': (0x06, 0x0e, 0x1e, 0x36, 0x3f, 0x06, 0x06),
    '5': (0x3f, 0x30, 0x30, 0x3e, 0x03, 0x03, 0x3e),
    '6': (0x1e, 0x30, 0x30, 0x3e, 0x33, 0x33, 0x1e),
    '7': (0x3f, 0x03, 0x06, 0x0c, 0x18, 0x18, 0x18),
    '8': (0x1e, 0x33, 0x33, 0x1e, 0x33, 0x33, 0x1e),
    '9': (0x1e, 0x33, 0x33, 0x1f, 0x03, 0x03, 0x1e),
    ' ': (),
}


@lru_cache(maxsize=16)
def _lcd_path(text):
    path = QPainterPath()
    x = 0
    for char in text:
        for y, bits in enumerate(_LCD_ROWS[char]):
            for col in range(6):
                if bits & (32 >> col):
                    path.addRect(x + col, y - 7, 1, 1)
        x += 4 if char == ' ' else 7
    return path.simplified()


def _lcd_text(p, x, baseline, text, pitch, color):
    p.save()
    p.translate(x, baseline)
    p.scale(pitch, pitch)
    p.fillPath(_lcd_path(text), QColor(color))
    p.restore()


def _font(size):
    font = QFont()
    font.setFamilies(['Microsoft YaHei UI', 'Microsoft YaHei', 'Segoe UI', 'Noto Sans CJK SC'])
    font.setStyleHint(QFont.SansSerif)
    font.setWeight(QFont.Weight.DemiBold)
    font.setPixelSize(size)
    return font


@lru_cache(maxsize=2)
def _photo(model):
    image = QImage(str(_ASSETS / 'product_images' / (model + '.png')))
    if image.isNull():
        return image
    image = image.convertToFormat(QImage.Format_ARGB32)
    w, h = image.width(), image.height()
    x0, y0, x1, y1 = _SLOTS[model]
    for x in range(w):
        t = (x / w - x0) / (x1 - x0)
        center = y0 + t * (y1 - y0)
        for y in range(int(h * .64), h):
            ny = y / h
            in_slot = -.03 <= t <= 1.03 and abs(ny - center) < .032
            fade = model == 'BRB02' and ny > .77
            if not (fade or in_slot):
                continue
            c = image.pixelColor(x, y)
            if in_slot and c.saturation() > 24:
                gray = int(c.value() * .27)
                c.setRgb(gray, gray, gray, c.alpha())
            if fade:
                c.setAlpha(round(c.alpha() * max(0., 1 - (ny - .77) / .09)))
            image.setPixelColor(x, y, c)
    return image


def _gradient(rect, *colors):
    g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    for i, color in enumerate(colors):
        g.setColorAt(i / (len(colors) - 1), QColor(color))
    return g


def _box(p, rect, radius, brush, edge=None):
    p.setPen(QPen(QColor(edge), 1) if edge else Qt.NoPen)
    p.setBrush(brush)
    p.drawRoundedRect(rect, radius, radius)
    p.setPen(Qt.NoPen)


def _label(p, rect, text, color, size=12, align=Qt.AlignCenter):
    font = _font(size)
    p.setFont(font)
    p.setPen(QColor(color))
    p.save()
    p.translate(rect.topLeft())
    width = max(rect.width(), QFontMetricsF(font).horizontalAdvance(text) + 2)
    p.scale(rect.width() / width, 1)
    p.drawText(QRectF(0, 0, width, rect.height()), align | Qt.AlignVCenter, text)
    p.restore()
    p.setPen(Qt.NoPen)


def _key(p, silver):
    rim = QRectF(15, 30, 44, 48) if not silver else QRectF(23, 37, 61, 34)
    radius = 17 if silver else 12
    _box(p, rim, radius, QColor('#020305'), '#414854')
    key = rim.adjusted(4, 3, -4, -5)
    colors = ('#ffffff', '#d6dce5', '#89919e') if silver else ('#525d70', '#242c39', '#10141c')
    _box(p, key, radius - 3, _gradient(key, *colors), '#eff6ff' if silver else '#687488')
    _box(p, QRectF(key.center().x() - 6, 52, 12, 2), 1, QColor('#596370' if silver else '#070a10'))


class _StripPreview(QWidget):
    COUNT = 19
    PAIRS = (('#258bff', '#a949ff'), ('#ffe122', '#47ee50'),
             ('#ff3546', '#287aff'), ('#ff881c', '#aa41ff'))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(286)
        self.setMinimumWidth(290)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._host = None
        self._pulse = time.monotonic()
        self._origin = 0
        self.mode = None
        self.set_effect(rgb.RGB_MODE_STEADY, 3000, 80, rgb.RGB_COLOR_SINGLE,
                        (47, 109, 246), None, True, 1)

    def set_effect(self, mode, speed, brightness, color_mode, color, palette, rgb_on, sensitivity):
        self._preset = mode & 0x0F
        brightness = max(0, min(100, brightness))
        if mode != self.mode:
            self._pulse = time.monotonic()
        self.mode, self.speed, self.brightness = mode, speed, brightness
        self.multi = self._preset != rgb.RGB_MODE_STEADY and color_mode == rgb.RGB_COLOR_MULTI
        self.color, self.palette_id = QColor(*color), max(0, min(len(self.PAIRS), palette or 0))
        self.rgb_on, self.sensitivity = rgb_on, max(0, min(2, sensitivity))
        self._sync_timer()
        self.update()

    def _dynamic(self):
        if self._preset == rgb.RGB_MODE_REACTIVE:
            if (time.monotonic() - self._pulse) * 1000 > 1.8 * max(1, self.speed):
                return False
        return self.rgb_on and self.brightness > 0 and self._preset != rgb.RGB_MODE_STEADY

    def _tick(self):
        if not self._dynamic():
            self._timer.stop()
        self.update()

    def _sync_timer(self):
        if (self._dynamic()
                and self.isVisible() and not self.window().isMinimized()):
            interval = motion.frame_interval(self)
            if not self._timer.isActive() or self._timer.interval() != interval:
                self._timer.start(interval)
        else:
            self._timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        self._host = self.window()
        self._host.installEventFilter(self)
        self._sync_timer()

    def hideEvent(self, event):
        self._timer.stop()
        if self._host is not None and isValid(self._host):
            self._host.removeEventFilter(self)
        self._host = None
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        if obj is self._host and event.type() in (QEvent.WindowStateChange, QEvent.ScreenChangeInternal):
            self._sync_timer()
        return False

    def _bar_rect(self):
        return QRectF(24, self.height() - 48, self.width() - 48, 14)

    def _bar_points(self):
        bar = self._bar_rect()
        return [QPointF(bar.left() + (i + .5) * bar.width() / self.COUNT, bar.center().y())
                for i in range(self.COUNT)]

    def mousePressEvent(self, event):
        bar = self._bar_rect()
        if (event.button() == Qt.LeftButton and self.rgb_on and self._preset == rgb.RGB_MODE_REACTIVE
                and bar.adjusted(0, -10, 0, 10).contains(event.position())):
            x = (event.position().x() - bar.left()) / bar.width()
            self._origin = min(self.COUNT - 1, int(x * self.COUNT))
            self._pulse = time.monotonic()
            self._sync_timer()
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def _led(self, i, elapsed):
        phase = elapsed * 1000 / max(1, self.speed)
        offset = (i / self.COUNT - phase) % 1
        mode = self._preset
        color, level = self.color, 1.
        if self.multi or mode == rgb.RGB_MODE_CYCLE:
            color = QColor.fromHsvF(phase % 1, .87, 1.)
        if mode == (rgb.RGB_MODE_FLOW & 0x0F):
            if self.palette_id:
                a, b = map(QColor, self.PAIRS[self.palette_id - 1])
                mix = .5 + .5 * math.cos(math.tau * offset * 2)
                color = QColor(*(round(x + mix * (y - x)) for x, y in zip(a.getRgb(), b.getRgb())))
                if self.palette_id == 1:
                    level = .2 + .8 * mix
            else:
                color = QColor.fromHsvF(offset, .9, 1.)
        elif mode == rgb.RGB_MODE_BREATH:
            level = .52 - .48 * math.cos(math.tau * phase)
        elif mode == rgb.RGB_MODE_BLINK:
            level = float(phase % 1 < .5)
        elif mode == rgb.RGB_MODE_REACTIVE:
            distance = abs(i - self._origin)
            level = .04 + .96 * math.exp(-((distance - phase * self.COUNT) / 1.8) ** 2)
        elif mode == rgb.RGB_MODE_AUDIO:
            beat = elapsed % .72
            envelope = max(0., min(beat / .1, (.6 - beat) / .5))
            peak = envelope * (1., .68, .36)[self.sensitivity]
            level = min(1., max(0., peak * self.COUNT - i))
        elif mode == rgb.RGB_MODE_REFRESH:
            color = QColor.fromHsvF(i / self.COUNT, .8, 1.)
            head = (phase % 1) * (self.COUNT + 6)
            level = math.exp(-abs(head - i) * (.38 if i <= head else 2.5))
        return color, level * self.brightness / 100 if self.rgb_on else 0.

    def _badges(self):
        spec = strip_spec(self.mode)
        speed = f'{self.speed / 1000:.2f}s' if spec['period_range'] else '—'
        return ('黑鲨风神 Pro · LCD', f"模式: {spec['name']}", f'亮度: {self.brightness}%',
                f'周期: {speed}', '灯带已开' if self.rgb_on else '灯带已关')

    @staticmethod
    def _glow(p, point, color, level, rx, ry):
        if level <= 0:
            return
        p.save()
        p.translate(point)
        p.scale(rx, ry)
        glow = QRadialGradient(QPointF(), 1)
        tint = QColor(color)
        tint.setAlphaF(level)
        glow.setColorAt(0, tint)
        tint.setAlpha(0)
        glow.setColorAt(1, tint)
        p.setBrush(glow)
        p.drawEllipse(QPointF(), 1, 1)
        p.restore()

    def _draw_bar(self, p, leds):
        bar = self._bar_rect()
        pitch = bar.width() / self.COUNT
        p.setBrush(QColor('#050912'))
        p.drawRoundedRect(bar.adjusted(-3, -3, 3, 3), 8, 8)
        diffuser = QLinearGradient(bar.topLeft(), bar.topRight())
        for i, point in enumerate(self._bar_points()):
            color, level = leds[i]
            self._glow(p, point + QPointF(0, 24), color, level * .22, pitch * 2.2, 23)
            self._glow(p, point, color, level * .38, pitch * 1.6, 18)
            color = QColor(color)
            color.setAlphaF(level)
            diffuser.setColorAt((i + .5) / self.COUNT, color)
        for brush in (QColor('#253041'), diffuser):
            p.setBrush(brush)
            p.drawRoundedRect(bar, 6, 6)
        p.setBrush(QColor(255, 255, 255, 46))
        for point in self._bar_points():
            p.drawRoundedRect(QRectF(point.x() - pitch * .39, point.y() - 5, pitch * .78, 2), 2, 2)

    def _draw_badges(self, p):
        labels = self._badges()
        metrics = QFontMetricsF(_font(12))
        widths = [math.ceil(metrics.horizontalAdvance(s)) + 20 for s in labels]
        available = self.width() - 20
        rows = [(0, 5)] if sum(widths) + 24 <= available else [(0, 2), (2, 5)]
        for row, (start, end) in enumerate(rows):
            gap = 6
            total = sum(widths[start:end])
            gaps = gap * (end - start - 1)
            scale = min(1., (available - gaps) / total)
            x = (self.width() - total * scale - gaps) / 2
            for i in range(start, end):
                rect = QRectF(x, 10 + row * 25, widths[i] * scale, 22)
                active = i == 4 and self.rgb_on
                _box(p, rect, 11, QColor(51, 236, 190, 26) if active else QColor(255, 255, 255, 18))
                _label(p, rect.adjusted(6, 0, -6, 0), labels[i], '#80f5d3' if active else '#e3ebff')
                x += rect.width() + gap
        return 36 if len(rows) == 1 else 60

    def _draw_photo(self, p, rect, panel, leds):
        image = _photo(self.MODEL)
        if image.isNull():
            return
        p.drawImage(rect, image)

        def point(x, y):
            return rect.topLeft() + QPointF(x * rect.width(), y * rect.height())

        x0, y0, x1, y1 = _SLOTS[self.MODEL]
        delta = point(x1, y1) - point(x0, y0)
        length = math.hypot(delta.x(), delta.y())
        pitch = length / self.COUNT
        p.save()
        p.translate(point(x0, y0))
        p.rotate(math.degrees(math.atan2(delta.y(), delta.x())))
        strip = QRectF(0, -1, length, 2)
        _box(p, strip, 1, QColor('#131924'))
        gradient = QLinearGradient(strip.topLeft(), strip.topRight())
        for i, (color, level) in enumerate(leds):
            x = (i + .5) * pitch
            self._glow(p, QPointF(x, 4), color, level * .42, pitch * 2, 9)
            if self.MODEL == 'BRB03':
                self._glow(p, QPointF(x, -2), color, level * .17, pitch * 2, 6)
            tint = QColor(color)
            tint.setAlphaF(level)
            gradient.setColorAt(x / length, tint)
        _box(p, strip, 1, gradient)
        p.restore()

        start = point(*self.ANCHOR)
        end = QPointF(panel.left(), panel.center().y())
        path = QPainterPath(start)
        path.lineTo((start.x() + end.x()) / 2, start.y())
        path.lineTo(end.x() - 12, end.y())
        path.lineTo(end)
        p.setPen(QPen(QColor('#70d8ff'), 1, Qt.DashLine))
        p.drawPath(path)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor('#90eaff'))
        for pt in (start, end):
            p.drawEllipse(pt, 3, 3)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            card = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
            clip = QPainterPath()
            clip.addRoundedRect(card, 18, 18)
            p.setClipPath(clip)
            p.fillPath(clip, _gradient(card, '#192234', '#0e1523', '#070b14'))
            top = self._draw_badges(p)
            now = time.monotonic()
            leds = [self._led(i, now - self._pulse) for i in range(self.COUNT)]
            bar = self._bar_rect()
            divider = bar.top() - 39
            cy = (top + divider) / 2
            width = min(self.width() - 32, 790)
            pw = min(width * .47, (divider - top - 30) * 300 / 108)
            panel = QRectF(self.width() / 2 + 8, cy + 11 - pw * .18, pw, pw * .36)
            image_w = min(width * .49, (divider - top) * 315 / 135)
            photo = QRectF(self.width() / 2 - image_w - 10, cy - image_w * .20,
                           image_w, image_w * 135 / 315)
            if pw < 215:
                for i, line in enumerate(self.TITLE.split(' · ')):
                    _label(p, QRectF(panel.x(), panel.y() - 36 + i * 15, pw, 15), line, '#b6cbe4', 10)
            else:
                _label(p, QRectF(panel.x(), panel.y() - 25, pw, 22), self.TITLE, '#b6cbe4', 11)
            p.save()
            p.translate(panel.topLeft())
            p.scale(pw / 300, pw / 300)
            face = QRectF(0, 0, 300, 108)
            _box(p, face, 16, _gradient(face, '#202733', '#06080d', '#0b0e14'), '#495667')
            self._draw_face(p, now)
            p.restore()
            self._draw_photo(p, photo, panel, leds)
            p.fillRect(QRectF(bar.left(), divider, bar.width(), 1), QColor(255, 255, 255, 26))
            reactive = self._preset == rgb.RGB_MODE_REACTIVE
            title = QRectF(bar.left(), divider + 6, bar.width(), 25)
            if reactive and bar.width() < 350:
                title = QRectF(bar.left(), divider + 2, bar.width(), 16)
                _label(p, title.translated(0, 15), '点击灯条触发扩散波纹', '#81d9ff', 10, Qt.AlignRight)
            elif reactive:
                title.setWidth(bar.width() * .62)
                hint = QRectF(title.right(), title.top(), bar.width() - title.width(), 25)
                _label(p, hint, '点击灯条触发扩散波纹', '#81d9ff', 11, Qt.AlignRight)
            _label(p, title, '底部 19 颗横向 RGB 实时灯条（左 → 右）', '#c9d8ee', 12, Qt.AlignLeft)
            self._draw_bar(p, leds)
            p.setClipping(False)
            p.strokePath(clip, QPen(QColor(255, 255, 255, 28), 1))


class ProLightPreviewWidget(_StripPreview):
    MODEL = 'BRB02'
    ANCHOR = (.445, .635)
    TITLE = '前面板 1:1 实时特写 · 物理键 + LCD 小屏'

    def _draw_face(self, p, now):
        _key(p, False)
        screen = QRectF(72, 12, 215, 84)
        self._glow(p, screen.center(), QColor('#126aff'), .28, 138, 70)
        _box(p, screen, 8, _gradient(screen, '#0a1b3d', '#050d20'), '#294372')
        p.setBrush(QColor(186, 222, 255, 14))
        p.drawConvexPolygon([QPointF(82, 14), QPointF(151, 14), QPointF(107, 93), QPointF(75, 93)])
        self._glow(p, QPointF(126, 29), QColor('#38bdf8'), .18, 59, 16)
        _lcd_text(p, 84, 35, 'FAN LV 1', 1.75, '#e8f4ff')
        white = QColor('#f2f8ff')
        self._glow(p, QPointF(263, 30), white, .08, 15, 16)
        cable = QPainterPath(QPointF(254.5, 23))
        cable.lineTo(254.5, 34)
        cable.cubicTo(254.5, 41, 263, 41, 263, 34)
        cable.lineTo(263, 26)
        cable.cubicTo(263, 19, 271.5, 19, 271.5, 26)
        cable.lineTo(271.5, 35)
        p.strokePath(cable, QPen(white, 1.5))
        for x, y in ((254.5, 23), (271.5, 35)):
            p.fillRect(QRectF(x - 2.25, y - 2.25, 4.5, 4.5), white)
        for x, name, value in ((79, 'GPU/°C', '42'), (154, 'CPU/°C', '65'), (229, 'CPU/%', '6')):
            _lcd_text(p, x, 84, name, 1, '#93c5fd')
            _lcd_text(p, x + len(name) * 7 + 3, 84, value, 1.85, '#f4f9ff')


class Brb03LightPreviewWidget(_StripPreview):
    MODEL = 'BRB03'
    ANCHOR = (.475, .715)
    TITLE = '前面板 1:1 实时特写 · 胶囊键 / 标志灯 / 档位斜杠'

    def __init__(self, parent=None):
        self.logo_mode = self.slot = 0
        self.logo_brightness = self.gear_brightness = 80
        self.logo_speed = 1000
        self.gear_cycle_speed = 5000
        self.logo_color = self.gear_color = QColor('#00ff00')
        self._logo_pulse = self._gear_start = time.monotonic()
        super().__init__(parent)

    def set_zones(self, *, preset, speed, brightness, color_mode, color, rgb_on, audio_sens,
                  logo_mode, logo_speed, logo_brightness, logo_color,
                  slot, gear_cycle_speed, gear_brightness, gear_color):
        if not isinstance(logo_mode, int) or logo_mode not in range(len(DECORATIVE_MODES)):
            logo_mode = 0
        if self.logo_mode != logo_mode:
            self._logo_pulse = time.monotonic()
        self.logo_mode = logo_mode
        self.logo_speed = max(1, logo_speed)
        self.logo_brightness = max(0, min(100, logo_brightness))
        self.logo_color = QColor(*logo_color)
        self.slot = max(0, min(len(GEAR_NAMES) - 1, slot if isinstance(slot, int) else 0))
        self.gear_cycle_speed = max(2000, min(15000, gear_cycle_speed))
        self.gear_brightness = max(0, min(100, gear_brightness))
        self.gear_color = QColor(*gear_color)
        sensitivity = {'high': 0, 'medium': 1, 'low': 2}.get(audio_sens, 1)
        self.set_effect(preset, speed, brightness, color_mode, color, None, rgb_on, sensitivity)

    def _dynamic(self):
        logo_active = self.logo_mode != 0 and self.logo_brightness > 0
        if self.logo_mode == 3 and (time.monotonic() - self._logo_pulse) * 1000 > 1.8 * self.logo_speed:
            logo_active = False
        return (super()._dynamic() or logo_active
                or (self.slot == 3 and self.gear_brightness > 0))

    def _badges(self):
        return ('黑鲨风神标准版', f"灯带: {strip_spec(self.mode)['name']}",
                f'标志: {DECORATIVE_MODES[self.logo_mode]}', f'档位: {GEAR_NAMES[self.slot]}',
                '灯带已开' if self.rgb_on else '灯带已关')

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.logo_mode == 3:
            self._logo_pulse = time.monotonic()
            self._sync_timer()
            self.update()
        super().mousePressEvent(event)

    def _logo(self, elapsed):
        phase = elapsed * 1000 / self.logo_speed
        color, level = self.logo_color, 1.
        if self.logo_mode == 1:
            level = .52 - .48 * math.cos(math.tau * phase)
        elif self.logo_mode == 2:
            level = float(phase % 1 < .5)
        elif self.logo_mode == 3:
            level = .08 + .92 * math.exp(-4 * phase)
        elif self.logo_mode == 4:
            color = QColor.fromHsvF(phase % 1, .87, 1.)
        return color, level * self.logo_brightness / 100

    def _gear(self, i, elapsed):
        color = self.gear_color
        if self.slot == 3:
            step = int(elapsed * 10000 / self.gear_cycle_speed)
            color = QColor.fromHsv(((step - i) % 10) * 36, 230, 255)
        return color, self.gear_brightness / 100 if i <= self.slot else 0.

    @staticmethod
    def _gear_slashes():
        return [(QPointF(x - 7, 72), QPointF(x + 7, 36)) for x in (232, 249, 266)]

    @staticmethod
    @lru_cache(maxsize=1)
    def _wordmark():
        font = QFont()
        font.setFamilies(['Manrope', 'Arial Black', 'Segoe UI', 'Microsoft YaHei UI'])
        font.setWeight(QFont.Weight.Black)
        font.setPixelSize(25)
        font.setLetterSpacing(QFont.AbsoluteSpacing, 1.1)
        mark = QPainterPath()
        for text, y in (('BLACK', 51), ('SHARK', 74)):
            row = QPainterPath()
            row.addText(0, 0, font, text)
            row = QTransform().shear(-.22, 0).map(row)
            bounds = row.boundingRect()
            if bounds.isEmpty():
                continue
            row = QTransform.fromScale(100 / bounds.width(), 20 / bounds.height()).map(row)
            mark.addPath(row.translated(152 - row.boundingRect().center().x(), y - row.boundingRect().bottom()))
        return mark

    def _draw_face(self, p, now):
        p.setBrush(QColor(255, 255, 255, 10))
        p.drawConvexPolygon([QPointF(42, 2), QPointF(138, 2), QPointF(82, 106), QPointF(14, 106)])
        _key(p, True)
        color, level = self._logo(now - self._logo_pulse)
        mark = self._wordmark()
        p.fillPath(mark, QColor('#303945'))
        self._glow(p, QPointF(152, 54), color, level * .24, 78, 42)
        tint = QColor(color)
        for width, alpha in ((7, .05), (3, .12)):
            tint.setAlphaF(level * alpha)
            p.strokePath(mark, QPen(tint, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        tint.setAlphaF(level)
        p.fillPath(mark, tint)
        for i, (a, b) in enumerate(self._gear_slashes()):
            color, level = self._gear(i, now - self._gear_start)
            p.save()
            p.translate((a + b) / 2)
            p.rotate(math.degrees(math.atan2(b.y() - a.y(), b.x() - a.x())))
            slot = QRectF(-19, -2.5, 38, 5)
            _box(p, slot, 2, QColor('#303945'))
            self._glow(p, QPointF(), color, .62 * level, 27, 9)
            tint = QColor(color)
            tint.setAlphaF(level)
            _box(p, slot, 2, tint)
            p.restore()
