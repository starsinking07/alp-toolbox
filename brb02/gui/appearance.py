"""Toolbox appearance preferences and the window background."""
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QSlider, QWidget)


from .builtin_theme_assets import get_builtin_asset_bytes
from .glass import GlassFrame, make_scene


DEFAULT_WALLPAPER = Path(__file__).with_name('lens_assets') / 'default-wallpaper.png'


def load_theme_image(path: str, max_dim: int = 2048) -> QImage:
    if not path or max_dim < 1:
        return QImage()
    if path.startswith('builtin://'):
        buffer = QBuffer()
        buffer.setData(get_builtin_asset_bytes(path.removeprefix('builtin://')))
        buffer.open(QIODevice.ReadOnly)
        reader = QImageReader(buffer)
    else:
        reader = QImageReader(path)

    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    if reader.format() not in (b'png', b'jpeg', b'webp', b'bmp'):
        return QImage()
    size = reader.size()
    if size.isEmpty() or size.width() * size.height() > 60_000_000:
        return QImage()
    if max(size.width(), size.height()) > max_dim:
        scaled = size.scaled(QSize(max_dim, max_dim), Qt.KeepAspectRatio)
        reader.setScaledSize(scaled.expandedTo(QSize(1, 1)))
    return reader.read()


def load_background(path: str) -> QImage:
    return load_theme_image(path)


class AppearanceShell(QWidget):
    def __init__(self):
        super().__init__()
        self._path = ''
        self._blur = 0
        self._image = QImage()
        self._background = QPixmap()
        self._tint = QColor()
        self._tint_baked = False
        self._image_opacity = 100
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

    def set_background(self, path, blur, background_color, dark, *, liquid=False, prepared=None,
                       tint_alpha: int | None = None, image_opacity=100, reload=False):
        self._background_spec = path, blur, QColor(background_color), dark, liquid, tint_alpha, image_opacity
        self._background_released = False
        theme_changed = self.liquid_glass != liquid or self.glass_dark != dark
        self.liquid_glass = liquid
        self.glass_dark = dark
        tint = QColor(background_color)
        tint.setAlpha((82 if dark else 58) if tint_alpha is None else tint_alpha)
        bake_tint = liquid and tint_alpha is not None
        tint_changed = self._tint != tint
        bake_changed = self._tint_baked != bake_tint or (bake_tint and tint_changed)
        opacity_changed = self._image_opacity != image_opacity
        self._tint, self._image_opacity, self._tint_baked = tint, image_opacity, bake_tint
        if path != self._path or prepared is not None or reload:
            self._path = path
            self._image = prepared if prepared is not None else load_background(path) if path else QImage()
            self._blur = None
        custom_loaded = bool(path and not self._image.isNull())
        reprocess = self._blur != blur or theme_changed or bake_changed
        if not (reprocess or tint_changed or opacity_changed):
            return custom_loaded
        self._glass_scene = QPixmap()
        if reprocess:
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
            if bake_tint and not self._background.isNull():
                # Give the cached Qt scene and Lens the same tinted source image.
                painter = QPainter(self._background)
                painter.fillRect(self._background.rect(), tint)
                painter.end()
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
            path, blur, tint, dark, liquid, tint_alpha, opacity = self._background_spec
            self.set_background(path, blur, tint, dark, liquid=liquid, tint_alpha=tint_alpha,
                                image_opacity=opacity)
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
            tint = QColor(Qt.transparent) if self._tint_baked else self._tint
            self._glass_scene = make_scene(self.size(), self._background, tint, self.glass_dark)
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
        painter.setOpacity(self._image_opacity / 100)
        painter.drawPixmap(target, self._background, QRectF(self._background.rect()))
        painter.fillRect(bounds, self._tint)


class AppearanceSettings(QWidget):
    manage_requested = Signal()

    def __init__(self, config, apply, apply_background, apply_opacity):
        super().__init__()
        self.config = config
        self.apply = apply
        self.apply_background = apply_background
        self.apply_opacity = apply_opacity
        self._pack = None
        self._preview_key = ''
        self._pending_overrides = {}
        self._preview = QTimer(self, singleShot=True, interval=60)
        self._preview.timeout.connect(self._preview_override)
        form = QFormLayout(self)
        form.setContentsMargins(8, 6, 8, 8)
        form.setHorizontalSpacing(22)
        form.setVerticalSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        themes = QHBoxLayout()
        self.theme_combo = QComboBox()
        self.theme_combo.setAccessibleName('主题包')
        self.theme_combo.addItem('未启用', '')
        self.theme_combo.currentIndexChanged.connect(self._theme_selected)
        self.manage_button = QPushButton('管理主题…')
        self.manage_button.clicked.connect(self.manage_requested)
        themes.addWidget(self.theme_combo, 1)
        themes.addWidget(self.manage_button)
        form.addRow('主题包', themes)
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
        self.file_label.setTextFormat(Qt.PlainText)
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
        self.blur.sliderReleased.connect(self._commit_preview)
        form.addRow('模糊程度', self.blur)
        self.opacity = QSlider(Qt.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.setTracking(False)
        self.opacity.setAccessibleName('卡片与侧栏不透明度')
        self.opacity.valueChanged.connect(self._opacity_changed)
        self.opacity.sliderReleased.connect(self._commit_preview)
        self.opacity_value = QLabel()
        self.opacity.sliderMoved.connect(lambda value: self.opacity_value.setText(f'{value}%'))
        opacity_row = QHBoxLayout()
        opacity_row.addWidget(self.opacity, 1)
        opacity_row.addWidget(self.opacity_value)
        self.opacity_label = QLabel('卡片与侧栏不透明度')
        form.addRow(self.opacity_label, opacity_row)
        reset = QPushButton('恢复默认外观')
        reset.clicked.connect(self._reset)
        form.addRow('', reset)
        self.refresh_background_state(bool(config.appearance_background))

    def refresh_background_state(self, loaded):
        pack = self._pack
        path = pack.background_path if pack else self.config.appearance_background
        style = pack.card_style if pack else self.config.appearance_card_style
        solid, liquid = style == 'solid', style == 'liquid'
        adjustable = not solid or bool(pack and path)
        if solid and pack is None:
            text = '实色使用主题背景。切换到柔透或液态玻璃可使用背景图片。'
        elif loaded:
            text = '内置实拍幕布' if path.startswith('builtin://') else Path(path).name
        elif path:
            text = '图片无法读取，正在使用默认背景'
        else:
            text = '库莉姆 Cream · 病弱人偶' if liquid else '默认背景'
        self.file_label.setText(text)
        pack_hint = '此项由主题包提供。选回「未启用」或点击「恢复默认外观」可继续手动设置。'
        self.accent.setEnabled(pack is None)
        self.surface.setEnabled(pack is None)
        self.choose.setEnabled(pack is None and not solid)
        self.clear.setEnabled(pack is None and not solid and bool(path))
        self.accent.setToolTip(pack_hint if pack else '')
        self.surface.setToolTip(pack_hint if pack else '液态玻璃使用原版 Lens 厚润材质。WebGL2 不可用时使用兼容材质。')
        for button in (self.choose, self.clear):
            button.setToolTip(pack_hint if pack else '')
        self.blur.setEnabled(adjustable if pack else not solid and (loaded or liquid))
        self.blur.setToolTip('当前主题没有背景图片。调整值会为此主题保留。'
                             if pack and not path and not liquid else '向右调高背景模糊程度')
        self.opacity.setEnabled(adjustable)
        opacity_label = '背景图片不透明度' if pack and solid and path else '卡片与侧栏不透明度'
        self.opacity_label.setText(opacity_label)
        self.opacity.setAccessibleName(opacity_label)
        if pack:
            overrides = self.config.appearance_theme_overrides.get(pack.id, {})
            blur = self._pending_overrides.get(
                (pack.id, 'blur'), overrides.get('blur', pack.background.blur if pack.background else 0))
            value = self._pending_overrides.get(
                (pack.id, 'opacity'), overrides.get('opacity', pack.opacity))
        else:
            blur = self.config.appearance_background_blur
            value = getattr(self.config, self._opacity_setting)
        with QSignalBlocker(self.surface), QSignalBlocker(self.accent):
            self.surface.setCurrentIndex(self.surface.findData(style))
            self.accent.setCurrentIndex(max(0, self.accent.findData(self.config.appearance_accent)))
        with QSignalBlocker(self.blur), QSignalBlocker(self.opacity):
            self.blur.setValue(blur)
            self.opacity.setValue(value)
        self.opacity_value.setText(f'{value}%' if adjustable else '—')

    def pending_override(self, pack_id: str, key: str, default):
        return self._pending_overrides.get((pack_id, key), default)

    def set_theme_packs(self, packs):
        selected = self.config.appearance_theme_id
        same_pack_dragging = (
            self._pack is not None and self._pack.id == selected
            and packs.get(selected) is not None
            and (self.blur.isSliderDown() or self.opacity.isSliderDown())
        )
        if not same_pack_dragging:
            self._clear_preview(save=True)
        self._pack = packs.get(selected)
        self.blur.setTracking(self._pack is not None)
        self.opacity.setTracking(self._pack is not None)
        with QSignalBlocker(self.theme_combo):
            self.theme_combo.clear()
            self.theme_combo.addItem('未启用', '')
            for pack in packs.values():
                self.theme_combo.addItem(pack.name, pack.id)
            self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(selected)))

    def _theme_selected(self, _index):
        self.config.appearance_theme_id = self.theme_combo.currentData() or ''
        self.config.save()
        self.apply()

    @property
    def _opacity_setting(self):
        return 'appearance_liquid_opacity' if self.config.appearance_card_style == 'liquid' else 'appearance_soft_opacity'

    def _opacity_changed(self, value):
        self.opacity_value.setText(f'{value}%')
        if self._pack:
            self._set_override('opacity', value, self.opacity)
            return
        setattr(self.config, self._opacity_setting, value)
        self.config.save()
        self.apply_opacity()

    def _choose(self):
        if self._pack:
            return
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
        if self._pack:
            if name == 'appearance_background_blur':
                self._set_override('blur', value, self.blur)
            return
        setattr(self.config, name, value)
        self.config.save()
        if name in ('appearance_background', 'appearance_background_blur'):
            self.apply_background()
        else:
            self.apply()

    def _apply_pending_overrides_to_config(self):
        if not self._pending_overrides:
            return False
        overrides = {tid: dict(vals) for tid, vals in self.config.appearance_theme_overrides.items()}
        for (pack_id, key), value in self._pending_overrides.items():
            overrides.setdefault(pack_id, {})[key] = value
        self.config.appearance_theme_overrides = overrides
        return True

    def _set_override(self, key, value, slider):
        self._pending_overrides[(self._pack.id, key)] = value
        self._apply_pending_overrides_to_config()
        self._preview_key = key
        if slider.isSliderDown():
            # Resampling and QSS repolishing are coalesced while the slider is held.
            if not self._preview.isActive():
                self._preview.start()
        else:
            self._preview_override()
            self._clear_preview(save=True)

    def _preview_override(self):
        self._apply_pending_overrides_to_config()
        if self._preview_key == 'blur':
            self.apply_background()
        elif self._preview_key == 'opacity':
            self.apply_opacity()

    def _clear_preview(self, *, save):
        had_pending = bool(self._preview_key or self._pending_overrides)
        self._preview.stop()
        if save and self._pending_overrides:
            self._apply_pending_overrides_to_config()
            if getattr(self.config, '_suppress_sync', False):
                if not (self.blur.isSliderDown() or self.opacity.isSliderDown()):
                    QTimer.singleShot(0, self._commit_preview)
                return
        self._preview_key = ''
        self._pending_overrides.clear()
        if save and had_pending:
            self.config.save()

    def _commit_preview(self):
        if self._preview.isActive() or self._pending_overrides:
            self._preview_override()
        self._clear_preview(save=True)

    def hideEvent(self, event):
        self._commit_preview()
        super().hideEvent(event)

    def _reset(self):
        self._clear_preview(save=False)
        self.config.appearance_theme_id = ''
        self.config.appearance_theme_overrides = {}
        self.config.appearance_accent = 'default'
        self.config.appearance_card_style = 'solid'
        self.config.appearance_background = ''
        self.config.appearance_background_blur = 0
        self.config.appearance_soft_opacity = 80
        self.config.appearance_liquid_opacity = 28
        self._pack = None
        with QSignalBlocker(self.theme_combo):
            self.theme_combo.setCurrentIndex(0)
        self.refresh_background_state(False)
        self.config.save()
        self.apply()
