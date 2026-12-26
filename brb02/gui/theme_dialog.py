"""Theme controls shared by the settings page and theme manager dialog."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QButtonGroup, QDialog, QDialogButtonBox, QFileDialog, QFrame,
                               QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QVBoxLayout, QWidget)

from brb02.logbuf import LOGBUF
from brb02.update_check import is_newer
from .extension_installer import ThemeArchiveDownloader, ThemePreviewFetcher
from .theme import DARK, LIGHT, colors_for_pack
from .theme_store import delete_user_theme, install_theme_zip


_STYLES = {'solid': '实色', 'soft': '柔透', 'liquid': '液态玻璃'}
_EMPTY = '在线主题库暂无可用主题（可直接导入本地 .zip）'


class ThemeLibrary(QObject):
    """Share catalog, downloads and hot activation between both theme entry points."""

    local_changed = Signal()
    catalog_changed = Signal()
    state_changed = Signal()
    local_notice = Signal(str)

    def __init__(self, config, store, fetcher, apply, *, simulated, parent=None):
        super().__init__(parent)
        self.config, self.store, self.fetcher, self.apply = config, store, fetcher, apply
        self.simulated = simulated
        self.packs = store.scan()
        self.selected = config.appearance_theme_id
        self.catalog = []
        self.auto_requested = False
        self.preview_fetcher = ThemePreviewFetcher(self)
        self.catalog_pending = False
        self.catalog_status = ('模拟模式使用本地主题包' if simulated else '刷新目录以查看可用主题')
        self.download_status = ''
        self._download_entry = None
        self.fetcher.themes_done.connect(self.set_catalog)
        self.fetcher.fail.connect(self._catalog_failed)
        self.downloader = ThemeArchiveDownloader(self)
        self.downloader.done.connect(self._downloaded)
        self.downloader.progress.connect(self._download_progress)
        self.downloader.fail.connect(self._download_failed)

    def set_packs(self, packs):
        selected = self.config.appearance_theme_id
        if packs == self.packs and selected == self.selected:
            return
        self.packs, self.selected = packs, selected
        self.local_changed.emit()

    def select(self, theme_id):
        self.config.appearance_theme_id = theme_id
        self.config.save()
        self.apply()

    def import_zip(self, parent):
        path, _ = QFileDialog.getOpenFileName(parent, '导入主题包', '', '主题包 (*.zip)')
        if path:
            self.install(path)

    def install(self, path, entry=None):
        details = {} if entry is None else dict(expected_id=entry['id'], expected_version=entry['version'],
                                                expected_sha256=entry['sha256'], expected_size=entry['size'])
        try:
            pack = install_theme_zip(path, self.store.directory, **details)
        except (OSError, ValueError) as exc:
            LOGBUF.write(f'[主题] 导入失败：{exc}')
            self.local_notice.emit(f'导入失败：{exc}')
            return False
        self.select(pack.id)
        if self.config.appearance_theme_id != pack.id:
            self.local_notice.emit(f'无法应用 {pack.name}，已恢复内置默认')
            return False
        self.local_notice.emit(f'已导入 {pack.name} v{pack.version}')
        return True

    def delete(self, theme_id):
        pack = self.packs.get(theme_id)
        if pack is None or pack.source == 'builtin':
            return
        try:
            delete_user_theme(pack.id, pack.directory.parent)
        except (OSError, ValueError) as exc:
            self.local_notice.emit(f'删除主题失败：{exc}')
            return
        self.apply()
        self.local_notice.emit(f'已删除 {pack.name}')

    def open_directory(self):
        folder = self.store.directory
        try:
            folder.mkdir(parents=True, exist_ok=True)
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve())))
        except OSError:
            opened = False
        if not opened:
            self.local_notice.emit(f'无法打开主题目录 {folder}')

    def _mirror(self):
        return dict(mirror=self.config.github_mirror, mirror_custom=self.config.github_mirror_custom)

    def refresh_catalog(self):
        if self.simulated or self.catalog_pending:
            return
        self.catalog_pending = True
        self.catalog_status = '正在获取在线主题…'
        self.state_changed.emit()
        self.fetcher.fetch(**self._mirror())

    def set_catalog(self, entries):
        self.catalog_pending = False
        self.catalog = entries
        self.catalog_status = '' if entries else _EMPTY
        self.catalog_changed.emit()

    def _catalog_failed(self, reason):
        self.catalog_pending = False
        self.catalog_status = f'刷新主题目录失败：{reason}（可直接导入本地 .zip）'
        self.state_changed.emit()

    def download_label(self, entry):
        pack = self.packs.get(entry['id'])
        if pack is None:
            return '下载安装', True
        if is_newer(entry['version'], pack.version):
            return '下载安装更新', True
        return '已安装', False

    def download(self, theme_id):
        if self.simulated or self._download_entry is not None:
            return
        entry = next((row for row in self.catalog if row['id'] == theme_id), None)
        if entry is None or not self.download_label(entry)[1]:
            return
        self._download_entry = entry
        self.download_status = f'正在下载 {entry["name"]}…'
        self.state_changed.emit()
        self.downloader.download(entry['downloadUrl'], entry['size'], **self._mirror())

    @property
    def downloading(self):
        return self._download_entry is not None

    def _download_progress(self, received, total):
        if self._download_entry is None:
            return
        message = f'正在下载 {self._download_entry["name"]}（{100 * received // total}%）'
        if message != self.download_status:
            self.download_status = message
            self.state_changed.emit()

    def _downloaded(self, body):
        entry = self._download_entry
        if entry is None or self.simulated:
            return
        try:
            with TemporaryDirectory(prefix='alp-theme-download-') as folder:
                path = Path(folder, 'theme.zip')
                path.write_bytes(body)
                ok = self.install(path, entry)
        except OSError as exc:
            self._download_failed(str(exc))
            return
        self._download_entry = None
        self.download_status = (f'已应用 {entry["name"]} v{entry["version"]}' if ok
                                else '在线主题安装失败，详见主题提示')
        self.state_changed.emit()

    def _download_failed(self, reason):
        self._download_entry = None
        self.download_status = f'主题下载失败：{reason}'
        self.state_changed.emit()

    def abort(self):
        self._download_entry = None
        self.catalog_pending = False
        self.fetcher.abort()
        self.downloader.abort()
        self.preview_fetcher.abort()


def _label(text='', *, name='RowDesc'):
    label = QLabel()
    label.setObjectName(name)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setText(text)
    return label


class _Swatches(QWidget):
    def __init__(self, colors):
        super().__init__()
        self.colors = tuple(QColor(color) for color in colors)
        self.setFixedSize(len(self.colors) * 15, 18)
        self.setAccessibleName('主题色板预览')

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QColor(128, 128, 128, 72))
        for index, color in enumerate(self.colors):
            painter.fillRect(15 * index, 2, 13, 14, color)
            painter.drawRect(15 * index, 2, 12, 13)


def _row(title, version, base, style, colors, description=''):
    widget = QFrame()
    widget.setObjectName('ExtNoticeBox')
    layout = QHBoxLayout(widget)
    layout.setContentsMargins(14, 10, 14, 10)
    info = QVBoxLayout()
    info.setSpacing(4)
    heading = QHBoxLayout()
    name = _label(title, name='RowTitle')
    name.setWordWrap(False)
    name.setMinimumHeight(name.fontMetrics().height() + 8)
    heading.addWidget(name)
    mode = {'dark': '深色', 'light': '浅色'}.get(base, '浅色 / 深色')
    pill = _label(mode, name='ExtModePill')
    pill.setWordWrap(False)
    heading.addWidget(pill, 0, Qt.AlignVCenter)
    heading.addStretch(1)
    info.addLayout(heading)
    details = QHBoxLayout()
    meta = f'v{version.lstrip("vV")} · {_STYLES[style]}' if version else '随外观设置'
    details.addWidget(_label(meta))
    details.addWidget(_Swatches(colors))
    details.addStretch(1)
    info.addLayout(details)
    if description:
        info.addWidget(_label(description))
    layout.addLayout(info, 1)
    return widget, layout


def _clear(layout):
    while layout.count():
        widget = layout.takeAt(0).widget()
        widget.hide()
        widget.deleteLater()


class _Preview(QPushButton):
    def __init__(self, library, entry, *, large=False, pixmap=None):
        super().__init__()
        self.library, self.entry = library, entry
        self.large = large
        self.pixmap = pixmap
        self.setFixedSize(640, 400) if large else self.setFixedSize(144, 90)
        if large:
            self.setFocusPolicy(Qt.NoFocus)
            self.setAttribute(Qt.WA_TransparentForMouseEvents)
        else:
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip('点击查看大图预览')
            self.clicked.connect(self._open)
        self.url = entry.get('previewUrl', '')
        if self.url and not library.simulated:
            library.preview_fetcher.ready.connect(self._loaded)
            if not large:
                library.preview_fetcher.fetch(self.url, **library._mirror())

    def _loaded(self, url, image):
        if url == self.url:
            self.pixmap = QPixmap.fromImage(image)
            self.update()

    def _open(self):
        _PreviewDialog(self.window(), self.library, self.entry, self.pixmap).open()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 9, 9)
        painter.setClipPath(clip)
        dark = self.entry['base'] == 'dark'
        painter.fillRect(self.rect(), QColor('#181d29' if dark else '#edf1f7'))
        if self.pixmap is not None:
            if self.large:
                scaled = self.pixmap.scaled(self.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                painter.drawPixmap((self.width()-scaled.width())//2, (self.height()-scaled.height())//2, scaled)
            else:
                pw, ph = self.pixmap.width(), self.pixmap.height()
                tw, th = self.width(), self.height()
                if pw > 0 and ph > 0 and tw > 0 and th > 0:
                    if pw * th > tw * ph:
                        cw = max(1, round(ph * tw / th))
                        src = self.pixmap.copy((pw - cw) // 2, 0, cw, ph)
                    else:
                        ch = max(1, round(pw * th / tw))
                        src = self.pixmap.copy(0, (ph - ch) // 2, pw, ch)
                    scaled = src.scaled(self.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                    painter.drawPixmap(0, 0, scaled)
            return
        painter.scale(self.width()/160, self.height()/100)
        painter.setPen(Qt.NoPen)
        colors = self.entry['previewColors']
        bg = colors[0] if len(colors) >= 1 else ('#181d29' if dark else '#edf1f7')
        card = colors[1] if len(colors) >= 2 else ('#32394a' if dark else '#ffffff')
        accent = colors[2] if len(colors) >= 3 else colors[0]
        fg = colors[3] if len(colors) >= 4 else colors[-1]
        painter.fillRect(QRectF(0, 0, 160, 100), QColor(bg))
        def box(x, y, w, h, color, radius=3):
            painter.setBrush(QColor(color))
            painter.drawRoundedRect(QRectF(x, y, w, h), radius, radius)

        box(5, 5, 34, 90, card)
        box(11, 12, 12, 12, accent, 6)
        for i in range(5):
            box(10, 34+i*11, 24, 5, accent if i == 0 else '#608590a8')
        box(45, 5, 110, 42, card)
        box(52, 13, 47, 6, fg)
        box(52, 26, 31, 4, '#8893ac')
        box(118, 11, 30, 30, accent, 15)
        box(124, 17, 18, 18, card, 9)
        for i in range(2):
            x = 45 + i*58
            box(x, 53, 52, 42, card)
            for j, height in enumerate((9, 16, 12, 27, 21)):
                box(x+7+j*8, 88-height, 6, height, accent if (i+j) % 2 == 0 else fg)


class _PreviewDialog(QDialog):
    def __init__(self, parent, library, entry, pixmap):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle('主题预览')
        self.library, self.entry = library, entry
        layout = QVBoxLayout(self)
        layout.addWidget(_Preview(library, entry, large=True, pixmap=pixmap))
        layout.addWidget(_label(entry['name'], name='RowTitle'))
        layout.addWidget(_label(f"v{entry['version'].lstrip('vV')} · {entry['author']}"))
        layout.addWidget(_label(entry['description']))
        actions = QHBoxLayout()
        actions.addStretch()
        self.action = QPushButton()
        self.action.clicked.connect(self._download)
        actions.addWidget(self.action)
        close = QPushButton('关闭')
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        layout.addLayout(actions)
        library.state_changed.connect(self._sync)
        library.local_changed.connect(self._sync)
        library.catalog_changed.connect(self._sync)
        self._sync()

    def _download(self):
        self.library.download(self.entry['id'])

    def _sync(self):
        library = self.library
        label, available = library.download_label(self.entry)
        self.action.setText(label)
        self.action.setEnabled(available and not library.simulated and not library.downloading
                               and self.entry in library.catalog)


class ThemeOnlinePanel(QWidget):
    def __init__(self, library, *, show_controls=True):
        super().__init__()
        self.library = library
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        controls = QWidget(self)
        toolbar = QVBoxLayout(controls)
        toolbar.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        header.addWidget(_label('在线主题库', name='CardTitle'), 1)
        self.refresh_button = QPushButton('刷新目录')
        self.refresh_button.setToolTip('下载源跟随系统设置中的 GitHub 镜像选项')
        self.refresh_button.clicked.connect(library.refresh_catalog)
        header.addWidget(self.refresh_button)
        toolbar.addLayout(header)
        self.status = _label()
        toolbar.addWidget(self.status)
        controls.setVisible(show_controls)
        layout.addWidget(controls)
        self.rows = QVBoxLayout()
        layout.addLayout(self.rows)
        self.buttons = []
        library.catalog_changed.connect(self._rebuild)
        library.state_changed.connect(self._refresh_state)
        library.local_changed.connect(self._refresh_state)
        self._rebuild()

    def _rebuild(self):
        _clear(self.rows)
        self.buttons.clear()
        for entry in self.library.catalog:
            label = f'{entry["author"]} · {entry["description"]}' if entry['description'] else entry['author']
            row, layout = _row(entry['name'], entry['version'], entry['base'], entry['card_style'],
                               entry['previewColors'], label)
            layout.insertWidget(0, _Preview(self.library, entry))
            button = QPushButton()
            button.setObjectName('ExtActionBtn')
            button.clicked.connect(lambda _checked=False, key=entry['id']: self.library.download(key))
            layout.addWidget(button)
            self.rows.addWidget(row)
            self.buttons.append((entry, button))
        self._refresh_state()

    def _refresh_state(self):
        library = self.library
        text = '\n'.join(filter(None, (library.catalog_status, library.download_status)))
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self.refresh_button.setEnabled(not library.simulated and not library.catalog_pending)
        for entry, button in self.buttons:
            label, available = library.download_label(entry)
            button.setText(label)
            button.setEnabled(available and not library.simulated and not library.downloading)


class _ResponsiveToolbar(QWidget):
    """Adaptive toolbar that never pushes right-side action buttons past the scroll viewport."""

    def __init__(self, left: QWidget, right: QWidget, parent=None):
        super().__init__(parent)
        self._left = left
        self._right = right
        self._mode = None
        self._viewport = None
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(8)
        self._reflow('wide')

    def _reflow(self, mode: str):
        if self._mode == mode:
            return
        self._mode = mode
        self._grid.removeWidget(self._left)
        self._grid.removeWidget(self._right)
        for col in (0, 1, 2):
            self._grid.setColumnStretch(col, 0)
        if mode == 'wrapped':
            self._grid.setColumnStretch(0, 1)
            self._grid.addWidget(self._left, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.addWidget(self._right, 1, 0, Qt.AlignLeft | Qt.AlignVCenter)
        elif mode == 'compact_left':
            self._grid.setColumnStretch(2, 1)
            self._grid.addWidget(self._left, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.addWidget(self._right, 0, 1, Qt.AlignLeft | Qt.AlignVCenter)
        else:
            self._grid.setColumnStretch(1, 1)
            self._grid.addWidget(self._left, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
            self._grid.addWidget(self._right, 0, 1, Qt.AlignRight | Qt.AlignVCenter)

    def _attach_viewport(self):
        parent = self.parentWidget()
        vp = None
        while parent is not None:
            if isinstance(parent, QScrollArea):
                vp = parent.viewport()
                break
            parent = parent.parentWidget()
        if vp is not self._viewport:
            if self._viewport is not None:
                try:
                    self._viewport.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._viewport = vp
            if vp is not None:
                vp.installEventFilter(self)

    def _viewport_avail(self) -> int:
        if self._viewport is not None and self._viewport.width() > 0:
            left_in_vp = max(0, self.mapTo(self._viewport, QPoint(0, 0)).x())
            return max(0, self._viewport.width() - left_in_vp - 16)
        return self.width()

    def _update_wrap(self):
        self._attach_viewport()
        vp_avail = self._viewport_avail()
        avail = min(self.width(), vp_avail) if (self.width() > 0 and vp_avail > 0) else max(self.width(), vp_avail)
        if avail <= 0:
            return
        needed = self._left.sizeHint().width() + self._right.sizeHint().width() + 18
        if avail < needed:
            self._reflow('wrapped')
        elif vp_avail > 0 and self.width() > vp_avail + 2:
            self._reflow('compact_left')
        else:
            self._reflow('wide')

    def eventFilter(self, watched, event):
        if watched is self._viewport and event.type() == QEvent.Resize:
            self._update_wrap()
        return super().eventFilter(watched, event)

    def showEvent(self, ev):
        super().showEvent(ev)
        self._update_wrap()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._update_wrap()


class ThemeManagerPanel(QWidget):
    def __init__(self, library, parent=None):
        super().__init__(parent)
        self.library = library
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        segments = QWidget()
        segments.setObjectName('SegmentBar')
        segments.setAttribute(Qt.WA_StyledBackground, True)
        segment_layout = QHBoxLayout(segments)
        segment_layout.setContentsMargins(4, 4, 4, 4)
        segment_layout.setSpacing(3)
        group = QButtonGroup(self)
        self.installed_button = QPushButton()
        self.download_button = QPushButton('主题下载')
        for button in (self.installed_button, self.download_button):
            button.setObjectName('Segment')
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            group.addButton(button)
            segment_layout.addWidget(button)
        actions = QWidget()
        actions_layout = QHBoxLayout(actions)
        actions_layout.setContentsMargins(0, 0, 0, 0)
        actions_layout.setSpacing(8)
        self.check_updates_button = QPushButton('检查更新')
        self.check_updates_button.setToolTip('下载源跟随系统设置中的 GitHub 镜像选项')
        self.import_button = QPushButton('导入 .zip')
        self.directory_button = QPushButton('本地目录')
        for button, action in (
                (self.check_updates_button, library.refresh_catalog),
                (self.import_button, lambda: library.import_zip(self)),
                (self.directory_button, library.open_directory)):
            button.setObjectName('ExtActionBtn')
            button.clicked.connect(action)
            actions_layout.addWidget(button)
        self.toolbar_bar = _ResponsiveToolbar(segments, actions, self)
        layout.addWidget(self.toolbar_bar)
        self.status = _label()
        layout.addWidget(self.status)
        self.notice = _label()
        self.notice.hide()
        library.local_notice.connect(self._notice)
        layout.addWidget(self.notice)

        self._installed = QWidget()
        self.local_rows = QVBoxLayout(self._installed)
        self.local_rows.setContentsMargins(0, 0, 0, 0)
        self.local_rows.setSpacing(8)
        layout.addWidget(self._installed)
        self.online = ThemeOnlinePanel(library, show_controls=False)
        layout.addWidget(self.online)
        layout.addStretch(1)
        self.installed_button.toggled.connect(self._show_installed)
        self.installed_button.setChecked(True)
        library.local_changed.connect(self._rebuild)
        library.catalog_changed.connect(self._refresh_state)
        library.state_changed.connect(self._refresh_state)
        self._rebuild()

    def _show_installed(self, installed):
        self._installed.setVisible(installed)
        self.online.setVisible(not installed)
        library = self.library
        if (not installed and not library.simulated and not library.catalog_pending
                and not library.catalog and not library.auto_requested):
            library.auto_requested = True
            library.refresh_catalog()

    def _notice(self, text):
        self.notice.setText(text)
        self.notice.show()

    def _refresh_state(self):
        library = self.library
        self.check_updates_button.setEnabled(not library.simulated and not library.catalog_pending)
        status = library.catalog_status
        if library.simulated:
            status = '模拟模式下已停用在线检查，可导入本地主题包。'
        elif not status:
            if not library.packs:
                status = '暂未安装主题，可前往「主题下载」获取在线主题或导入本地 .zip。'
            else:
                updates = sum(entry['id'] in library.packs and library.download_label(entry)[1]
                              for entry in library.catalog)
                status = f'有 {updates} 套主题可在「主题下载」中更新。' if updates else '已安装主题暂无更新。'
        self.status.setText('\n'.join(filter(None, (status, library.download_status))))

    def _rebuild(self):
        _clear(self.local_rows)
        self.installed_button.setText(f'已安装 ({len(self.library.packs)})')
        if not self.library.packs:
            empty = _label('暂未安装任何主题，可切换至「主题下载」获取在线主题，或点击「导入 .zip」安装本地主题包。')
            self.local_rows.addWidget(empty)
            self._refresh_state()
            return
        for pack in self.library.packs.values():
            tokens = colors_for_pack(pack)
            preview = [tokens[key] for key in ('bg', 'card', 'primary', 'fg')]
            row, layout = _row(pack.name, pack.version, pack.base, pack.card_style, preview, pack.description)
            self._add_apply(layout, pack.id)
            if pack.source != 'builtin':
                remove = QPushButton('删除')
                remove.setObjectName('ExtActionBtn')
                remove.clicked.connect(lambda _checked=False, key=pack.id: self.library.delete(key))
                layout.addWidget(remove)
            self.local_rows.addWidget(row)
        self._refresh_state()

    def _add_apply(self, layout, theme_id):
        selected = self.library.selected == theme_id
        button = QPushButton('使用中' if selected else '应用')
        button.setObjectName('ExtActionBtn')
        button.setMinimumWidth(66)
        button.setEnabled(not selected)
        button.clicked.connect(lambda: self.library.select(theme_id))
        layout.addWidget(button)
        if selected and theme_id:
            deactivate = QPushButton('停用')
            deactivate.setObjectName('ExtActionBtn')
            deactivate.clicked.connect(lambda: self.library.select(''))
            layout.addWidget(deactivate)


class ThemeManagerDialog(QDialog):
    def __init__(self, library, reset, parent=None):
        super().__init__(parent)
        self.library = library
        self.setWindowTitle('管理主题')
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(670, 550)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        self.panel = ThemeManagerPanel(library)
        self.notice, self.local_rows, self.online = self.panel.notice, self.panel.local_rows, self.panel.online
        scroll.setWidget(self.panel)
        layout.addWidget(scroll, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText('关闭')
        buttons.rejected.connect(self.reject)
        buttons.addButton('恢复默认外观', QDialogButtonBox.ResetRole).clicked.connect(reset)
        layout.addWidget(buttons)
