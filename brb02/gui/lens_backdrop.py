"""Local Qt host for the unmodified Lens design-system renderer."""
from base64 import b64encode
import json
from pathlib import Path

from PySide6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPoint, QRect, Qt, QTimer, QUrl
from PySide6.QtGui import QColor
from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                     QWebEngineSettings, QWebEngineUrlRequestInterceptor)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QWidget

from .glass import GlassFrame
from . import motion


ASSETS = Path(__file__).with_name('lens_assets').resolve()


class _LocalAssetsOnly(QWebEngineUrlRequestInterceptor):
    def interceptRequest(self, info):
        url = info.requestUrl()
        if url.scheme() == 'data':
            return
        try:
            allowed = url.isLocalFile() and Path(url.toLocalFile()).resolve().is_relative_to(ASSETS)
        except (OSError, ValueError):
            allowed = False
        info.block(not allowed)


class LensBackdrop(QObject):
    GEOMETRY_EVENTS = frozenset((QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show,
                                 QEvent.Type.Hide, QEvent.Type.LayoutRequest))

    def __init__(self, shell):
        super().__init__(shell)
        self.shell = shell
        self.loaded = False
        self.enabled = False
        self.failed = False
        self.wait_checks = 0
        self.retried = False
        self.last_layout = None
        self.last_art = None
        self.last_pointer = None
        self.view = QWebEngineView(shell)
        self.view.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.view.setFocusPolicy(Qt.NoFocus)
        self.view.setContextMenuPolicy(Qt.NoContextMenu)
        self.view.setGeometry(shell.rect())
        self.view.lower()
        self.view.hide()
        # Keep the private profile alive until its page is destroyed.
        app = QApplication.instance()
        self.profile = QWebEngineProfile(app)
        self.profile.setUrlRequestInterceptor(_LocalAssetsOnly(self.profile))
        self.page = QWebEnginePage(self.profile, self.view)
        self.page.destroyed.connect(self.profile.deleteLater)
        self.page.setBackgroundColor(QColor('#213953' if shell.glass_dark else '#cfdeed'))
        self.view.setPage(self.page)
        settings = self.page.settings()
        settings.setAttribute(QWebEngineSettings.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.LocalContentCanAccessRemoteUrls, False)
        self.view.loadFinished.connect(self._loaded)
        self.page.renderProcessTerminated.connect(self._renderer_failed)
        self.refresh = QTimer(self, singleShot=True, interval=16)
        self.refresh.timeout.connect(self._apply_layout)
        self.probe = QTimer(self, interval=180)
        self.probe.timeout.connect(self._check_renderer)
        app.installEventFilter(self)
        self.view.load(QUrl.fromLocalFile(str(ASSETS / 'index.html')))

    def _loaded(self, ok):
        if not ok:
            self._renderer_failed()
            return
        self.loaded = True
        self.configure()

    def configure(self):
        visible = self.loaded and not self.failed and self.shell._needs_lens()
        self.enabled = visible
        if not visible:
            self._set_active(False)
        self.view.setVisible(visible)
        self.page.setVisible(visible)
        if visible:
            self.page.setBackgroundColor(QColor('#213953' if self.shell.glass_dark else '#cfdeed'))
            self.view.setGeometry(self.shell.rect())
            self.view.lower()
            self.refresh.start()
            if not self.probe.isActive():
                self.wait_checks = 0
                self.probe.start(180)
        else:
            self.refresh.stop()
            self.probe.stop()

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind not in self.GEOMETRY_EVENTS and kind != QEvent.Type.MouseMove:
            return False
        if not self.enabled or not isinstance(obj, QWidget):
            return False
        if obj is self.view or self.view.isAncestorOf(obj):
            return False
        if obj is not self.shell and not self.shell.isAncestorOf(obj):
            return False
        if kind in self.GEOMETRY_EVENTS:
            if not self.refresh.isActive():
                self.refresh.start()
        elif self.shell.lens_active and not motion.reduced_motion():
            position = self.shell.mapFromGlobal(event.globalPosition().toPoint())
            if self.last_pointer != position:
                self.last_pointer = position
                self.page.runJavaScript(f'window.alpLens?.pointer({position.x()},{position.y()})')
        return False

    def _rectangles(self):
        sidebar = self.shell.findChild(QWidget, 'Sidebar')
        for panel in (sidebar, *self.shell.findChildren(GlassFrame)):
            if panel is None or not panel.isVisibleTo(self.shell):
                continue
            visible = panel.visibleRegion().boundingRect()
            if visible.isEmpty():
                continue
            origin = panel.mapTo(self.shell, QPoint())
            # Clip to the scroll viewport, leaving room for the original Lens shadow.
            clip = self.shell.rect()
            parent = panel.parentWidget()
            while parent is not None and parent is not self.shell:
                area = parent.parentWidget()
                if isinstance(area, QAbstractScrollArea) and area.viewport() is parent:
                    clip = clip.intersected(QRect(parent.mapTo(self.shell, QPoint()), parent.size()))
                parent = area
            yield [id(panel), origin.x(), origin.y(), panel.width(), panel.height(),
                   clip.x(), clip.y(), clip.width(), clip.height(), 20 if panel is sidebar else 22]

    def _apply_layout(self):
        if not self.enabled:
            return
        self.view.setGeometry(self.shell.rect())
        rects = list(self._rectangles())
        background = self.shell._background
        art = self.shell.glass_dark, background.cacheKey()
        reduced = motion.reduced_motion()
        model = art, rects, reduced
        if model == self.last_layout:
            return
        self.last_layout = model
        data = dict(dark=art[0], rects=rects, wallpaperId=str(art[1]), reduced=reduced)
        if art != self.last_art:
            self.last_art = art
            data['wallpaper'] = ''
            if not background.isNull():
                encoded = QBuffer()
                encoded.open(QIODevice.OpenModeFlag.WriteOnly)
                image = background.scaled(1200, 1200, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                if image.save(encoded, 'JPEG', 86):
                    data['wallpaper'] = 'data:image/jpeg;base64,' + b64encode(encoded.data().data()).decode('ascii')
        self.page.runJavaScript('window.alpLens?.apply(' + json.dumps(data, separators=(',', ':')) + ')')

    def _check_renderer(self):
        if self.enabled:
            self.page.runJavaScript('window.alpLens?.state()', self._on_renderer_state)

    def _on_renderer_state(self, state):
        if not self.enabled or not self.shell.liquid_glass:
            return
        if state == 'active':
            self.wait_checks = 0
            self.retried = False
            self._set_active(True)
            self.probe.setInterval(1200)
        else:
            self._set_active(False)
            self.probe.setInterval(180)
            self.wait_checks += 1
            if self.wait_checks >= 12:
                if self.retried:
                    self._renderer_failed()
                else:
                    # A suspended context can fail to resume on some Qt builds.
                    self.retried = True
                    self.loaded = False
                    self.last_layout = self.last_art = None
                    self.configure()
                    self.view.reload()

    def _set_active(self, active):
        if self.shell.lens_active == active:
            return
        self.shell.lens_active = active
        self.shell.update()
        control = getattr(self.shell.window(), 'pages', {}).get('control')
        if control is not None:
            control.sync_motion_preferences()
        for panel in self.shell.findChildren(GlassFrame):
            panel.update()
        sidebar = self.shell.findChild(QWidget, 'Sidebar')
        if sidebar is not None:
            sidebar.update()

    def dispose(self):
        """Release the renderer and profile rather than retaining a hidden WebEngine view."""
        self.failed = True
        self.configure()
        QApplication.instance().removeEventFilter(self)
        self.view.deleteLater()
        self.deleteLater()

    def _renderer_failed(self, *_):
        self.failed = True
        self.configure()
