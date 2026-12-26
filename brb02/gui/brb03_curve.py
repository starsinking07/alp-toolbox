"""BRB03 chart editor. Chart gestures change the draft RPM values."""
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from brb02.brb03_cooling import (
    PLAN_TEMPERATURES, estimate_rpm, fit_device_curve, is_curve_plan, sample_curve_plan,
)
from brb02.brb03_protocol import MAX_RPM, MIN_RPM
from .theme import active_theme, chart_color

MAX_TEMP = 110
_CPU_MARKER, _GPU_MARKER = '#4f8ff7', '#f19343'


def cooling_points(cooling):
    data = cooling or {}
    if data.get('mode') == 'curve':
        return data.get('curve') or []
    rpm = data.get('rpm')
    if data.get('mode') == 'fixed' and isinstance(rpm, int) and MIN_RPM <= rpm <= MAX_RPM:
        return [[0, rpm], [MAX_TEMP, rpm]]
    return []


class Brb03Curve(QWidget):
    pointsChanged = Signal(object)
    fixedRpmChanged = Signal(int)

    def __init__(self, dark=False, parent=None, *, lock_temperatures=False):
        super().__init__(parent)
        self.dark = dark
        self.accent = None
        self.percent = False
        self.lock_temperatures = lock_temperatures
        self.points = []
        self.readback_points = []
        self.sensor_points = []
        self.editable = False
        self.drag = None
        self.setMinimumSize(320, 230)

    @property
    def fixed(self):
        return len(self.points) == 2

    def set_dark(self, dark):
        self.dark = bool(dark)
        self.update()

    def set_accent(self, accent):
        self.accent = accent
        self.update()

    def set_percent(self, percent):
        self.percent = bool(percent)
        self.update()

    def set_editable(self, editable):
        if self.editable == editable:
            return
        self.editable = editable
        if not editable:
            self.drag = None
        self.setCursor(Qt.CrossCursor if editable else Qt.ArrowCursor)
        self.update()

    def set_points(self, points, editable=False):
        if len(points) != len(self.points):
            self.drag = None
        self.points = [list(point) for point in points]
        self.set_editable(editable)
        self.update()

    def set_reference(self, points):
        self.readback_points = points
        self.update()

    def set_plan_speed(self, index, rpm):
        rpm = max(MIN_RPM, min(MAX_RPM, rpm))
        if self.points[index][1] == rpm:
            return
        # Keep the plan non-decreasing, like the Pro editor.
        for point in self.points[:index]:
            point[1] = min(point[1], rpm)
        self.points[index][1] = rpm
        for point in self.points[index + 1:]:
            point[1] = max(point[1], rpm)
        self.update()
        self.pointsChanged.emit([list(point) for point in self.points])

    def set_readback(self, cooling, cpu, gpu):
        points = cooling_points(cooling)
        markers = []
        if (cooling or {}).get('mode') == 'curve':
            for temperature, color in ((cpu, _CPU_MARKER), (gpu, _GPU_MARKER)):
                rpm = estimate_rpm(points, temperature)
                if rpm is not None:
                    markers.append((temperature, rpm, color))
        if points != self.readback_points or markers != self.sensor_points:
            self.readback_points = points
            self.sensor_points = markers
            self.update()

    def plot_rect(self):
        return QRectF(58, 20, max(1, self.width() - 80), max(1, self.height() - 54))

    def point_pos(self, temperature, rpm):
        rect = self.plot_rect()
        return QPointF(rect.left() + rect.width() * temperature / MAX_TEMP,
                       rect.top() + rect.height() * (MAX_RPM - rpm) / (MAX_RPM - MIN_RPM))

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton or not self.editable:
            return
        pos = event.position()
        if self.fixed:
            if self.plot_rect().contains(pos):
                self.drag = 0
                self._move_point(pos)
            return
        distances = [(self.point_pos(temp, rpm) - pos).manhattanLength()
                     for temp, rpm in self.points]
        self.drag = min(range(len(distances)), key=distances.__getitem__) if distances else None
        if self.drag is not None and distances[self.drag] >= 24:
            self.drag = None

    def mouseMoveEvent(self, event):
        if self.editable and self.drag is not None and event.buttons() & Qt.LeftButton:
            self._move_point(event.position())

    def mouseReleaseEvent(self, event):
        self.drag = None

    def _move_point(self, pos):
        rect = self.plot_rect()
        rpm = round(MAX_RPM - (pos.y() - rect.top()) / rect.height() * (MAX_RPM - MIN_RPM))
        if self.fixed:
            self.fixedRpmChanged.emit(max(MIN_RPM, min(MAX_RPM, rpm)))
            return

        index = self.drag
        if self.lock_temperatures:
            self.set_plan_speed(index, rpm)
            return
        temperature = round((pos.x() - rect.left()) / rect.width() * MAX_TEMP)
        low = self.points[index - 1] if index else (-1, MIN_RPM)
        high = self.points[index + 1] if index + 1 < len(self.points) else (MAX_TEMP + 1, MAX_RPM)
        self.points[index] = [max(low[0] + 1, min(high[0] - 1, temperature)),
                              max(low[1], min(high[1], rpm))]
        self.pointsChanged.emit([list(point) for point in self.points])

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        grid = QColor('#252b35' if self.dark else '#e8edf5')
        foreground = QColor('#b8c1d1' if self.dark else '#607087')
        accent = QColor(self.accent or ('#ff4b26' if self.dark else '#2f6df6'))
        themed = active_theme() is not None
        if themed:
            grid = QColor(chart_color('grid', self.dark))
            foreground = QColor(chart_color('tick', self.dark))
            accent = QColor(chart_color('fan', self.dark))
        rect = self.plot_rect()
        for temperature in (0, 20, 40, 60, 80, 100, MAX_TEMP):
            x = self.point_pos(temperature, MIN_RPM).x()
            p.setPen(grid)
            p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            p.setPen(foreground)
            p.drawText(QRectF(x - 15, rect.bottom() + 3, 30, 20), Qt.AlignCenter, str(temperature))
        for rpm in (MIN_RPM, 2000, 2800, 3600, MAX_RPM):
            y = self.point_pos(0, rpm).y()
            p.setPen(grid)
            p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            p.setPen(foreground)
            label = f'{rpm / MAX_RPM:.0%}' if self.percent else str(rpm)
            p.drawText(QRectF(0, y - 10, 50, 20), Qt.AlignRight | Qt.AlignVCenter, label)
        p.setPen(foreground)
        p.drawText(5, 14, '%' if self.percent else 'RPM')
        p.drawText(self.width() - 53, self.height() - 2, '°C')

        def draw_curve(points, pen):
            path = QPainterPath(self.point_pos(0, points[0][1]))
            for temperature, rpm in points:
                path.lineTo(self.point_pos(temperature, rpm))
            path.lineTo(self.point_pos(MAX_TEMP, points[-1][1]))
            p.setPen(pen)
            p.drawPath(path)

        if self.readback_points and self.readback_points != self.points:
            draw_curve(self.readback_points, QPen(foreground, 1.8, Qt.DashLine))
        if self.points:
            draw_curve(self.points, QPen(accent, 2.5))
        p.setPen(Qt.NoPen)
        for temperature, rpm, color in self.sensor_points:
            if themed:
                color = chart_color('cpu' if color == _CPU_MARKER else 'gpu', self.dark)
            p.setBrush(QColor(color))
            p.drawEllipse(self.point_pos(temperature, rpm), 4, 4)
        p.setPen(QPen(accent, 2.5))
        if self.editable:
            p.setBrush(accent)
            handles = [(MAX_TEMP / 2, self.points[0][1])] if self.fixed else self.points
            for temperature, rpm in handles:
                p.drawEllipse(self.point_pos(temperature, rpm), 5, 5)


class Brb03CurvePlanDialog(QDialog):
    """Edit 19 local temperatures and preview the four points sent on explicit apply."""

    def __init__(self, device_points, saved_rpms, *, dark, accent, percent, parent=None):
        super().__init__(parent)
        self.setWindowTitle('19 点温控方案')
        self.resize(740, 475)
        self.sample = sample_curve_plan(device_points)
        layout = QVBoxLayout(self)
        description = QLabel(
            '拖动温度点，或在下方输入精确转速。实线是 19 点方案，虚线是散热器可用的四点曲线。'
        )
        description.setWordWrap(True)
        layout.addWidget(description)

        self.graph = Brb03Curve(dark, lock_temperatures=True)
        self.graph.set_accent(accent)
        self.graph.set_percent(percent)
        layout.addWidget(self.graph, 1)

        row = QHBoxLayout()
        label = QLabel('温度点')
        self.temperature = QComboBox()
        for value in PLAN_TEMPERATURES:
            self.temperature.addItem(f'{value} °C', value)
        label.setBuddy(self.temperature)
        row.addWidget(label)
        row.addWidget(self.temperature)
        self.speed = QSpinBox()
        self.speed.setRange(MIN_RPM, MAX_RPM)
        self.speed.setSingleStep(50)
        self.speed.setCorrectionMode(QAbstractSpinBox.CorrectionMode.CorrectToNearestValue)
        self.speed.setSuffix(' RPM')
        self.speed.setAccessibleName('所选温度点的转速')
        self.speed.setKeyboardTracking(False)
        row.addWidget(self.speed)
        row.addStretch()
        reset = QPushButton('从当前四点取样')
        reset.clicked.connect(lambda: self._load_plan(self.sample))
        row.addWidget(reset)
        layout.addLayout(row)

        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        buttons = QDialogButtonBox()
        use = buttons.addButton('填入四点草稿', QDialogButtonBox.ButtonRole.AcceptRole)
        use.setDefault(False)
        use.setAutoDefault(False)
        cancel = buttons.addButton('取消', QDialogButtonBox.ButtonRole.RejectRole)
        cancel.setDefault(False)
        cancel.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.temperature.currentIndexChanged.connect(self._sync_speed)
        self.speed.valueChanged.connect(
            lambda rpm: self.graph.set_plan_speed(self.temperature.currentIndex(), rpm))
        self.graph.pointsChanged.connect(self._refresh_fit)
        self._load_plan(saved_rpms if is_curve_plan(saved_rpms) else self.sample)

    def _load_plan(self, rpms):
        self.graph.set_points(list(zip(PLAN_TEMPERATURES, rpms)), editable=True)
        self._refresh_fit(self.graph.points)

    def _sync_speed(self, *_):
        was_blocked = self.speed.blockSignals(True)
        self.speed.setValue(self.graph.points[self.temperature.currentIndex()][1])
        self.speed.blockSignals(was_blocked)

    def _refresh_fit(self, points):
        self.rpms = [rpm for _, rpm in points]
        self.fitted, self.error = fit_device_curve(self.rpms)
        self.graph.set_reference(self.fitted)
        self._sync_speed()
        anchors = '　'.join(f'{temp} °C → {rpm} RPM' for temp, rpm in self.fitted)
        self.summary.setText(f'预计最大差值 {self.error} RPM\n{anchors}')
