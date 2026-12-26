# -*- coding: utf-8 -*-
"""FanControl-inspired extension cards, search/filter toolbar, and status badges."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QLineEdit, QProgressBar, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)

from . import motion
from .glass import GlassFrame
from .widgets import draw_icon_pixmap

_STATUS_TEXT = {
    'running': '运行中',
    'ready': '已安装',
    'absent': '未安装',
}


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def make_extension_subcard(title: str | None = None, hint: str | None = None):
    """Sub-section card nested inside an expanded extension drawer."""
    frame = QFrame()
    frame.setProperty('card', True)
    frame.setObjectName('ExtSubCard')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 16)
    layout.setSpacing(10)
    title_lbl = None
    if title:
        title_lbl = QLabel(title)
        title_lbl.setObjectName('CardTitle')
        layout.addWidget(title_lbl)
    if hint:
        hint_lbl = QLabel(hint)
        hint_lbl.setObjectName('CardHint')
        hint_lbl.setWordWrap(True)
        layout.addWidget(hint_lbl)
    return frame, title_lbl, layout


class ExtensionCard(GlassFrame):
    """Single extension card with FanControl-inspired header, badges, and inline drawer."""

    def __init__(
        self,
        *,
        ext_id: str,
        name: str,
        version: str,
        mode_label: str,
        description: str,
        status: str,
        toggle_widget: QWidget,
        installed: bool,
        icon_kind: str = 'overlay',
        accent_color: str = '#2f6df6',
        secondary_label: str | None = None,
        on_secondary=None,
        secondary_enabled: bool = True,
        primary_label: str | None = None,
        on_primary=None,
        primary_enabled: bool = True,
        expanded: bool = True,
        keywords: str = '',
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setProperty('card', True)
        self.setObjectName('ExtCard')
        self.ext_id = ext_id
        self.installed = bool(installed)
        self.status = status
        self._expanded = bool(expanded)
        self._icon_kind = icon_kind
        self._accent_color = accent_color
        self._search_blob = ' '.join((ext_id, name, version, mode_label, description, keywords)).lower()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 16)
        outer.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(12)

        icon_box = QFrame()
        icon_box.setObjectName('ExtIconBox')
        icon_box.setFixedSize(40, 40)
        icon_lay = QVBoxLayout(icon_box)
        icon_lay.setContentsMargins(0, 0, 0, 0)
        self.icon_label = QLabel()
        self.icon_label.setAlignment(Qt.AlignCenter)
        self.icon_label.setStyleSheet('background: transparent;')
        self.icon_label.setPixmap(draw_icon_pixmap(icon_kind, 20, accent_color))
        icon_lay.addWidget(self.icon_label)
        header.addWidget(icon_box, 0, Qt.AlignTop)

        info_col = QVBoxLayout()
        info_col.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.lbl_title = QLabel(name)
        self.lbl_title.setObjectName('CardTitle')
        self.pill_version = QLabel(f'v{version}')
        self.pill_version.setObjectName('ExtVerPill')
        self.pill_mode = QLabel(mode_label)
        self.pill_mode.setObjectName('ExtModePill')
        self.pill_status = QLabel(_STATUS_TEXT.get(status, status))
        self.pill_status.setObjectName('ExtStatusPill')
        self.pill_status.setProperty('status', status)
        for badge in (self.lbl_title, self.pill_version, self.pill_mode, self.pill_status):
            title_row.addWidget(badge)
        title_row.addStretch(1)
        info_col.addLayout(title_row)

        self.lbl_desc = QLabel(description)
        self.lbl_desc.setObjectName('CardHint')
        self.lbl_desc.setWordWrap(True)
        info_col.addWidget(self.lbl_desc)
        header.addLayout(info_col, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.btn_toggle_drawer = QPushButton()
        self.btn_toggle_drawer.setObjectName('ExtActionBtn')
        self.btn_toggle_drawer.setMinimumHeight(32)
        self.btn_toggle_drawer.setCursor(Qt.PointingHandCursor)
        self.btn_toggle_drawer.clicked.connect(self.toggle_drawer)
        actions.addWidget(self.btn_toggle_drawer)

        self.btn_primary = None
        if primary_label:
            btn_pri = QPushButton(primary_label)
            btn_pri.setObjectName('Primary')
            btn_pri.setMinimumHeight(32)
            btn_pri.setCursor(Qt.PointingHandCursor)
            btn_pri.setEnabled(bool(primary_enabled))
            if callable(on_primary):
                btn_pri.clicked.connect(on_primary)
            actions.addWidget(btn_pri)
            self.btn_primary = btn_pri

        self.btn_secondary = None
        if secondary_label:
            btn_sec = QPushButton(secondary_label)
            btn_sec.setObjectName('ExtActionBtn')
            btn_sec.setMinimumHeight(32)
            btn_sec.setCursor(Qt.PointingHandCursor)
            btn_sec.setEnabled(bool(secondary_enabled))
            if callable(on_secondary):
                btn_sec.clicked.connect(on_secondary)
            actions.addWidget(btn_sec)
            self.btn_secondary = btn_sec

        toggle_widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.toggle_widget = toggle_widget
        actions.addWidget(toggle_widget, 0, Qt.AlignVCenter)
        header.addLayout(actions, 0)
        outer.addLayout(header)

        self.progress_wrap = QWidget()
        prog_lay = QVBoxLayout(self.progress_wrap)
        prog_lay.setContentsMargins(0, 0, 0, 0)
        prog_lay.setSpacing(4)
        self.lbl_progress = QLabel('')
        self.lbl_progress.setObjectName('CardHint')
        self.lbl_progress.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        prog_lay.addWidget(self.lbl_progress)
        prog_lay.addWidget(self.progress_bar)
        self.progress_wrap.hide()
        outer.addWidget(self.progress_wrap)

        self.drawer = QWidget()
        self.drawer.setObjectName('ExtDrawer')
        drawer_outer = QVBoxLayout(self.drawer)
        drawer_outer.setContentsMargins(0, 2, 0, 0)
        drawer_outer.setSpacing(12)
        divider = QFrame()
        divider.setObjectName('ExtDivider')
        divider.setFixedHeight(1)
        drawer_outer.addWidget(divider)
        self.drawer_layout = QVBoxLayout()
        self.drawer_layout.setContentsMargins(0, 0, 0, 0)
        self.drawer_layout.setSpacing(10)
        drawer_outer.addLayout(self.drawer_layout)
        outer.addWidget(self.drawer)

        self.set_expanded(self._expanded)

    def _drawer_label(self) -> str:
        if self.installed:
            return '收起设置' if self._expanded else '展开设置'
        return '收起说明' if self._expanded else '安装说明'

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self.drawer.setVisible(self._expanded)
        self.btn_toggle_drawer.setText(self._drawer_label())

    def toggle_drawer(self) -> None:
        self.set_expanded(not self._expanded)

    def set_accent(self, accent_color: str) -> None:
        self._accent_color = accent_color
        self.icon_label.setPixmap(draw_icon_pixmap(self._icon_kind, 20, accent_color))

    def set_status(self, status: str) -> None:
        self.status = status
        self.pill_status.setText(_STATUS_TEXT.get(status, status))
        self.pill_status.setProperty('status', status)
        _repolish(self.pill_status)

    def set_progress(self, text: str, percent: int | None = None) -> None:
        """Display inline extension download/install progress or status text."""
        self.lbl_progress.setText(str(text or ''))
        if percent is None:
            self.progress_bar.hide()
        elif percent < 0:
            self.progress_bar.show()
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.show()
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, int(percent))))
        self.progress_wrap.show()

    def clear_progress(self) -> None:
        """Hide inline extension progress area."""
        self.lbl_progress.setText('')
        self.progress_wrap.hide()

    def matches(self, query: str, filter_key: str) -> bool:
        if filter_key == 'installed' and not self.installed:
            return False
        if filter_key == 'running' and self.status != 'running':
            return False
        if filter_key == 'absent' and self.installed:
            return False
        q = (query or '').strip().lower()
        return not q or q in self._search_blob


class ExtensionsPanel(QWidget):
    """Top search/filter bar + extension card list + empty state placeholder."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.cards: list[ExtensionCard] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        toolbar_host = QWidget(self)
        toolbar = QHBoxLayout(toolbar_host)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        self.search_input = QLineEdit()
        self.search_input.setObjectName('ExtSearch')
        self.search_input.setFixedHeight(36)
        self.search_input.setPlaceholderText('搜索扩展名称、ID 或说明…')
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.apply_filters)
        toolbar.addWidget(self.search_input, 1)

        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        self.filter_buttons: dict[str, QPushButton] = {}
        for key, label in (('all', '全部'), ('installed', '已安装'), ('running', '运行中'), ('absent', '未安装')):
            btn = QPushButton(label)
            btn.setObjectName('ExtFilterPill')
            btn.setFixedHeight(34)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setChecked(key == 'all')
            self.filter_group.addButton(btn)
            self.filter_buttons[key] = btn
            toolbar.addWidget(btn)
        self.filter_group.buttonClicked.connect(lambda _b: self.apply_filters())
        self.btn_refresh = QPushButton('⟳ 刷新扩展')
        self.btn_refresh.setObjectName('ExtActionBtn')
        self.btn_refresh.setFixedHeight(34)
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.setToolTip('立即重新检测扩展安装状态并热加载/热卸载，无需重启工具箱')
        toolbar.addWidget(self.btn_refresh)
        self.btn_check_updates = QPushButton('检查扩展更新')
        self.btn_check_updates.setObjectName('ExtActionBtn')
        self.btn_check_updates.setFixedHeight(34)
        self.btn_check_updates.setCursor(Qt.PointingHandCursor)
        toolbar.addWidget(self.btn_check_updates)
        root.addWidget(toolbar_host)
        self.filter_slide = motion.attach_selection_slide(
            toolbar_host, self.filter_group, radius=14, paint_at_rest=False,
            border_width=1.6, fill_alpha=(24, 32),
        )
        self.filter_slide.slidingChanged.connect(self._set_filter_sliding)

        self.cards_layout = QVBoxLayout()
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setSpacing(12)
        root.addLayout(self.cards_layout)

        self.empty_card = GlassFrame()
        self.empty_card.setProperty('card', True)
        empty_lay = QVBoxLayout(self.empty_card)
        empty_lay.setContentsMargins(20, 22, 20, 22)
        empty_lay.setSpacing(4)
        self.lbl_empty_title = QLabel('没有匹配的扩展')
        self.lbl_empty_title.setObjectName('CardTitle')
        self.lbl_empty_title.setAlignment(Qt.AlignCenter)
        self.lbl_empty_hint = QLabel('可清空搜索词或切换筛选状态查看全部扩展')
        self.lbl_empty_hint.setObjectName('CardHint')
        self.lbl_empty_hint.setAlignment(Qt.AlignCenter)
        empty_lay.addWidget(self.lbl_empty_title)
        empty_lay.addWidget(self.lbl_empty_hint)
        self.empty_card.hide()
        root.addWidget(self.empty_card)
        root.addStretch(1)

    def _set_filter_sliding(self, sliding: bool) -> None:
        for button in self.filter_buttons.values():
            button.setProperty('selectionSliding', sliding)
            _repolish(button)

    def current_filter(self) -> str:
        for key, btn in self.filter_buttons.items():
            if btn.isChecked():
                return key
        return 'all'

    def add_card(self, card: ExtensionCard) -> None:
        self.cards.append(card)
        self.cards_layout.addWidget(card)
        self.apply_filters()

    def clear_cards(self) -> None:
        """Remove and dispose all current extension cards before hot rebuild."""
        while self.cards:
            card = self.cards.pop()
            self.cards_layout.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self.apply_filters()

    def apply_filters(self) -> None:
        query = self.search_input.text()
        fkey = self.current_filter()
        visible = 0
        for card in self.cards:
            show = card.matches(query, fkey)
            card.setVisible(show)
            if show:
                visible += 1
        self.empty_card.setVisible(visible == 0)
