"""BRB02 主机 19 点曲线的温控源。"""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QWidget

from .theme import theme_colors
from .widgets import style_combo_popup


_HINTS = {
    'auto': '取 CPU 与 GPU 中较高温度调节',
    'cpu': '仅按 CPU 温度调节；CPU 温度不可用时暂停自动调速',
    'gpu': '仅按 GPU 温度调节；独显休眠或不可用时请改选 CPU 或自动',
}


def _notify(ctx):
    flush = getattr(ctx.get('worker'), 'flush_config', None)
    if callable(flush):
        flush()
    refresh = getattr(ctx.get('main'), 'refresh_curve_cache', None)
    if callable(refresh):
        refresh()


def sync_gpu_guard(ctx, previous_source):
    """关于页已归一化并保存，只需同步控件和推送回退结果。"""
    page = getattr(ctx.get('main'), 'pages', {}).get('curve')
    bar = getattr(page, 'source_bar', None)
    changed = previous_source != getattr(ctx['cfg'], 'curve_source', None)
    if bar is not None:
        bar.sync_from_config()
    if changed:
        _notify(ctx)


class CurveSourceBar(QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        label = QLabel('温控源')
        row.addWidget(label)
        self.combo = QComboBox()
        self.combo.setAccessibleName('主机曲线温控源')
        label.setBuddy(self.combo)
        self.combo.addItem('自动（取较高值）', 'auto')
        self.combo.addItem('CPU', 'cpu')
        self.combo.addItem('GPU', 'gpu')
        style_combo_popup(self.combo, theme_colors(ctx.get('dark', False)))
        row.addWidget(self.combo)
        self.hint = QLabel()
        self.hint.setObjectName('CardHint')
        self.hint.setWordWrap(True)
        row.addWidget(self.hint, 1)
        self.combo.currentIndexChanged.connect(self._selected)
        self.sync_from_config()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_from_config()

    def _selected(self):
        self._apply(self.combo.currentData())

    def sync_from_config(self):
        self._apply(getattr(self.ctx['cfg'], 'curve_source', 'auto'))

    def _apply(self, source):
        cfg = self.ctx['cfg']
        disabled = getattr(cfg, 'gpu_read_mode', 'auto') == 'never'
        if source not in ('auto', 'cpu', 'gpu'):
            source = 'auto'
        if disabled and source == 'gpu':
            source = 'cpu'
        with QSignalBlocker(self.combo):
            self.combo.model().item(self.combo.findData('gpu')).setEnabled(not disabled)
            self.combo.setCurrentIndex(self.combo.findData(source))
        self.hint.setText('已关闭独显读取，可在「关于 → 独显休眠保护」重新开启'
                          if disabled else _HINTS[source])
        if source != getattr(cfg, 'curve_source', 'auto'):
            cfg.curve_source = source
            cfg.save()
            _notify(self.ctx)
