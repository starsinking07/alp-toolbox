"""Toolbox appearance preferences and the window background."""
from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QSlider, QWidget)


from .glass import GlassFrame, make_scene


DEFAULT_WALLPAPER = Path(__file__).with_name('lens_assets') / 'default-wallpaper.png'


def load_background(path: str) -> QImage:
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or size.width() * size.height() > 60_000_000:
        return QImage()
    if max(size.width(), size.height()) > 2048:
        reader.setScaledSize(size.scaled(QSize(2048, 2048), Qt.KeepAspectRatio))
    return reader.read()


class AppearanceShell(QWidget):
    def __init__(self):
        super().__init__()
        self._path = ''
        self._blur = 0
        self._image = QImage()
        self._background = QPixmap()
        self._tint = QColor()
        self.liquid_glass = False
        self.glass_opacity = 28
        self.lens_active = False
        self._lens = None
        self._lens_initializing = False
        self._lens_release = QTimer(self, singleShot=True, interval=5000)
        self._lens_release.timeout.connect(self._release_lens)
        self._lens_available = QApplication.platformName() == "windows"
        self.glass_dark = False
        self._glass_scene = QPixmap()
        self._background_spec = None
        self._background_released = False

    def set_background(self, path, blur, background_color, dark, *, liquid=False, prepared=None):
        self._background_spec = path, blur, QColor(background_color), dark, liquid
        self._background_released = False
        theme_changed = self.liquid_glass != liquid or self.glass_dark != dark
        self.liquid_glass = liquid
        self.glass_dark = dark
        self._tint = QColor(background_color)
        self._tint.setAlpha(82 if dark else 58)
        if path != self._path or prepared is not None:
            self._path = path
            self._image = prepared if prepared is not None else load_background(path) if path else QImage()
            self._blur = None
        custom_loaded = bool(path and not self._image.isNull())
        if self._blur == blur and not theme_changed:
            return custom_loaded
        self._glass_scene = QPixmap()
        if self._blur != blur or theme_changed:
            self._blur = blur
            image = self._image
            if liquid and image.isNull():
                if not hasattr(self, '_default_image'):
                    self._default_image = load_background(str(DEFAULT_WALLPAPER))
                image = self._default_image
            if blur and not image.isNull():
                # Resample once per preference change. Painting only scales the cached result.
                divisor = 1 + blur * 2
                original_size = image.size()
                size = QSize(max(1, image.width() // divisor), max(1, image.height() // divisor))
                image = image.scaled(size, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                image = image.scaled(original_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self._background = QPixmap.fromImage(image)
        self._configure_lens()
        self.update()
        return custom_loaded

    def set_glass_opacity(self, value):
        if self.glass_opacity == value:
            return
        self.glass_opacity = value
        for panel in self.findChildren(GlassFrame):
            panel.update()
        sidebar = self.findChild(QWidget, 'Sidebar')
        if sidebar is not None:
            sidebar.update()

    def _visible_for_render(self):
        return self.isVisible() and not self.window().isMinimized()

    def _needs_lens(self):
        return self.liquid_glass and self._visible_for_render()

    def _release_lens(self):
        if self._lens is not None and not self._needs_lens():
            lens, self._lens = self._lens, None
            lens.dispose()
        if not self._visible_for_render() and self._background_spec is not None:
            self._image = QImage()
            self._background = QPixmap()
            self._glass_scene = QPixmap()
            if hasattr(self, '_default_image'):
                del self._default_image
            self._path = self._blur = None
            self._background_released = True

    def _configure_lens(self):
        visible = self._visible_for_render()
        wanted = self._needs_lens()
        if visible and self._background_released:
            path, blur, tint, dark, liquid = self._background_spec
            self.set_background(path, blur, tint, dark, liquid=liquid)
            return
        if wanted or (visible and self._lens is None):
            self._lens_release.stop()
        if (wanted and self._lens is None and self._lens_available
                and not self._lens_initializing):
            # Qt WebEngine initialization can synchronously deliver another show event.
            self._lens_initializing = True
            try:
                from .lens_backdrop import LensBackdrop
                self._lens = LensBackdrop(self)
            except (ImportError, RuntimeError):
                self._lens_available = False
            finally:
                self._lens_initializing = False
        if self._lens is not None:
            self._lens.configure()
        cached = not self._background.isNull() or not self._glass_scene.isNull()
        if not wanted and (self._lens is not None or (not visible and cached)):
            if not self._lens_release.isActive():
                self._lens_release.start()

    def showEvent(self, event):
        super().showEvent(event)
        self._configure_lens()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._configure_lens()

    @property
    def has_layered_backdrop(self):
        return self.liquid_glass or not self._background.isNull()

    def glass_scene(self):
        if self._glass_scene.size() != self.size() and not self.size().isEmpty():
            self._glass_scene = make_scene(self.size(), self._background, self._tint, self.glass_dark)
        return self._glass_scene

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.lens_active or (self._background.isNull() and not self.liquid_glass):
            return
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        bounds = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(bounds, 14, 14)
        painter.setClipPath(clip)
        if self.liquid_glass:
            painter.drawPixmap(0, 0, self.glass_scene())
            return
        size = self._background.size().scaled(self.size(), Qt.KeepAspectRatioByExpanding)
        target = QRectF((self.width() - size.width()) / 2, (self.height() - size.height()) / 2,
                        size.width(), size.height())
        painter.drawPixmap(target, self._background, QRectF(self._background.rect()))
        painter.fillRect(bounds, self._tint)


class AppearanceSettings(QWidget):
    def __init__(self, config, apply, apply_background, apply_opacity):
        super().__init__()
        self.config = config
        self.apply = apply
        self.apply_background = apply_background
        self.apply_opacity = apply_opacity
        form = QFormLayout(self)
        form.setContentsMargins(8, 6, 8, 8)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.accent = QComboBox()
        for title, value in (('跟随主题', 'default'), ('湖蓝', 'blue'), ('青绿', 'teal'),
                             ('暮紫', 'violet'), ('暖橙', 'orange')):
            self.accent.addItem(title, value)
        self.accent.setCurrentIndex(max(0, self.accent.findData(config.appearance_accent)))
        self.accent.currentIndexChanged.connect(
            lambda _: self._change('appearance_accent', self.accent.currentData()))
        form.addRow('主题色', self.accent)

        self.surface = QComboBox()
        self.surface.addItem('实色', 'solid')
        self.surface.addItem('柔透', 'soft')
        self.surface.addItem('液态玻璃', 'liquid')
        self.surface.setToolTip('液态玻璃使用原版 Lens 厚润材质。WebGL2 不可用时使用兼容材质。')
        self.surface.setCurrentIndex(max(0, self.surface.findData(config.appearance_card_style)))
        self.surface.currentIndexChanged.connect(
            lambda _: self._change('appearance_card_style', self.surface.currentData()))
        form.addRow('卡片质感', self.surface)

        background = QHBoxLayout()
        self.file_label = QLabel()
        self.file_label.setObjectName('RowDesc')
        self.file_label.setWordWrap(True)
        background.addWidget(self.file_label, 1)
        self.choose = QPushButton('选择图片')
        self.choose.clicked.connect(self._choose)
        background.addWidget(self.choose)
        self.clear = QPushButton('移除')
        self.clear.clicked.connect(lambda: self._change('appearance_background', ''))
        background.addWidget(self.clear)
        form.addRow('背景图片', background)

        self.blur = QSlider(Qt.Horizontal)
        self.blur.setRange(0, 24)
        self.blur.setValue(config.appearance_background_blur)
        self.blur.setTracking(False)
        self.blur.setToolTip('向右调高背景模糊程度')
        self.blur.valueChanged.connect(lambda value: self._change('appearance_background_blur', value))
        form.addRow('模糊程度', self.blur)
        self.opacity = QSlider(Qt.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.setTracking(False)
        self.opacity.setAccessibleName('卡片与侧栏不透明度')
        self.opacity.valueChanged.connect(self._opacity_changed)
        self.opacity_value = QLabel()
        self.opacity.sliderMoved.connect(lambda value: self.opacity_value.setText(f'{value}%'))
        opacity_row = QHBoxLayout()
        opacity_row.addWidget(self.opacity, 1)
        opacity_row.addWidget(self.opacity_value)
        form.addRow('卡片与侧栏不透明度', opacity_row)
        reset = QPushButton('恢复默认外观')
        reset.clicked.connect(self._reset)
        form.addRow('', reset)
        self.refresh_background_state(bool(config.appearance_background))

    def refresh_background_state(self, loaded):
        path = self.config.appearance_background
        style = self.config.appearance_card_style
        solid, liquid = style == 'solid', style == 'liquid'
        if solid:
            text = '实色使用主题背景。切换到柔透或液态玻璃可使用背景图片。'
        elif loaded:
            text = Path(path).name
        elif path:
            text = '图片无法读取，正在使用默认背景'
        else:
            text = '库莉姆 Cream · 病弱人偶' if liquid else '默认背景'
        self.file_label.setText(text)
        self.choose.setEnabled(not solid)
        self.blur.setEnabled(not solid and (loaded or liquid))
        self.clear.setEnabled(not solid and bool(path))
        self.opacity.setEnabled(not solid)
        value = getattr(self.config, self._opacity_setting)
        self.opacity.blockSignals(True)
        self.opacity.setValue(value)
        self.opacity.blockSignals(False)
        self.opacity_value.setText('—' if solid else f'{value}%')

    @property
    def _opacity_setting(self):
        return 'appearance_liquid_opacity' if self.config.appearance_card_style == 'liquid' else 'appearance_soft_opacity'

    def _opacity_changed(self, value):
        self.opacity_value.setText(f'{value}%')
        setattr(self.config, self._opacity_setting, value)
        self.config.save()
        self.apply_opacity()

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择背景图片', '',
                                              '图片 (*.png *.jpg *.jpeg *.webp *.bmp)')
        if not path:
            return
        image = load_background(path)
        if image.isNull():
            QMessageBox.warning(self, '背景图片', '无法打开这张图片，请选择可读取的图片。')
            return
        self.config.appearance_background = path
        self.config.save()
        self.apply_background(prepared=image)

    def _change(self, name, value):
        setattr(self.config, name, value)
        self.config.save()
        if name in ('appearance_background', 'appearance_background_blur'):
            self.apply_background()
        else:
            self.apply()

    def _reset(self):
        self.config.appearance_accent = 'default'
        self.config.appearance_card_style = 'solid'
        self.config.appearance_background = ''
        self.config.appearance_background_blur = 0
        self.config.appearance_soft_opacity = 80
        self.config.appearance_liquid_opacity = 28
        for control, reset in ((self.accent, self.accent.setCurrentIndex),
                               (self.surface, self.surface.setCurrentIndex),
                               (self.blur, self.blur.setValue)):
            control.blockSignals(True)
            reset(0)
            control.blockSignals(False)
        self.config.save()
        self.apply()
