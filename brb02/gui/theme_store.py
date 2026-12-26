"""Declarative theme manifests and bounded, staged theme installation."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import sys
import tempfile
from threading import RLock
from types import MappingProxyType
from typing import Mapping
import zipfile
import zlib

from brb02.config import valid_theme_id
from brb02.logbuf import LOGBUF


CONTRACT = 'alp-theme/v1'
MAX_ZIP_BYTES = 15 * 1024 * 1024
MAX_FILES = 32
MAX_MANIFEST_BYTES = 64 * 1024
BASES = ('light', 'dark')
CARD_STYLES = ('solid', 'soft', 'liquid')
PALETTE_KEYS = frozenset({
    'bg', 'fg', 'card', 'muted', 'muted_fg', 'border', 'input', 'primary', 'primary_fg',
    'danger', 'sidebar', 'sidebar_border', 'sidebar_accent', 'hot', 'warm', 'ok',
    'chip_bg', 'chip_border', 'tile', 'hover_line', 'nav_indicator', 'control', 'focus', 'caption',
})
CHART_KEYS = frozenset({'cpu', 'gpu', 'fan', 'grid', 'tick'})
_HEX = re.compile(r'#[0-9a-fA-F]{6}')
_RGBA = re.compile(r'rgba\(\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*,\s*'
                   r'([0-9]{1,3})\s*,\s*([0-9]{1,3}|[01]?\.[0-9]{1,8})\s*\)')
_VERSION = re.compile(r'[vV]?[0-9]+(?:\.[0-9]+){0,3}'
                      r'(?:-[0-9a-zA-Z]+(?:[.-][0-9a-zA-Z]+)*)?'
                      r'(?:\+[0-9a-zA-Z]+(?:[.-][0-9a-zA-Z]+)*)?')
_LOCK = RLock()


class ThemeError(ValueError):
    """An unreadable manifest, asset, or archive."""


@dataclass(frozen=True, slots=True)
class ThemeBackground:
    file: str
    blur: int = 0
    opacity: int | None = None
    tint_alpha: int | None = None


@dataclass(frozen=True, slots=True)
class ThemeArt:
    file: str


@dataclass(frozen=True, slots=True)
class ThemeFont:
    file: str
    size_delta: int = 0


@dataclass(frozen=True, slots=True)
class ThemePack:
    id: str
    name: str
    version: str
    base: str
    card_style: str
    palette: Mapping[str, str] = field(default_factory=dict)
    chart: Mapping[str, str] = field(default_factory=dict)
    background: ThemeBackground | None = None
    font: ThemeFont | None = None
    author: str = ''
    description: str = ''
    source: str = 'user'
    directory: Path | None = None
    hero: ThemeArt | None = None
    sidebar_art: ThemeArt | None = None
    contract: str = field(default=CONTRACT, init=False)

    def __post_init__(self):
        object.__setattr__(self, 'palette', MappingProxyType(dict(self.palette)))
        object.__setattr__(self, 'chart', MappingProxyType(dict(self.chart)))

    @property
    def dark(self) -> bool:
        return self.base == 'dark'

    @property
    def background_path(self) -> str:
        return self._image_path(self.background)

    @property
    def hero_path(self) -> str:
        return self._image_path(self.hero)

    @property
    def sidebar_art_path(self) -> str:
        return self._image_path(self.sidebar_art)

    def _image_path(self, asset: ThemeBackground | ThemeArt | None) -> str:
        if asset is None:
            return ''
        if asset.file.startswith('builtin://'):
            return asset.file if self.source == 'builtin' else ''
        return str(self.directory / asset.file) if self.directory is not None else ''

    @property
    def font_path(self) -> str:
        return str(self.directory / self.font.file) if self.font and self.directory else ''

    @property
    def opacity(self) -> int:
        if self.background is not None and self.background.opacity is not None:
            return self.background.opacity
        return {'solid': 100, 'soft': 80, 'liquid': 28}[self.card_style]


BUILTIN_THEMES: tuple[ThemePack, ...] = ()

LEGACY_BUILTIN_MIGRATIONS = MappingProxyType({
    'cyber-night': 'cyberpunk2077',
    'cyber-overdrive': 'cyberpunk2077',
    'glacier-mist': 'miku-01',
})


def migrate_legacy_theme_config(cfg, packs: Mapping[str, ThemePack]) -> bool:
    """Migrate removed v1 builtin theme IDs and their overrides unless a local pack supplies the old ID."""
    changed = False
    selected = getattr(cfg, 'appearance_theme_id', '')
    migrated_from = ''
    if selected in LEGACY_BUILTIN_MIGRATIONS and selected not in packs:
        target = LEGACY_BUILTIN_MIGRATIONS[selected]
        if target in packs:
            cfg.appearance_theme_id = target
            migrated_from = selected
            changed = True
    overrides = getattr(cfg, 'appearance_theme_overrides', None)
    if isinstance(overrides, dict):
        updated = None
        for old_id, new_id in LEGACY_BUILTIN_MIGRATIONS.items():
            if old_id in overrides and old_id not in packs and new_id in packs:
                if updated is None:
                    updated = {tid: dict(vals) for tid, vals in overrides.items() if isinstance(vals, dict)}
                old_vals = updated.pop(old_id, None)
                if isinstance(old_vals, dict) and old_vals:
                    existing = updated.get(new_id, {})
                    if old_id == migrated_from:
                        # Active selection migrated from old_id -> new_id: keep active tweaks over stale leftovers.
                        merged = dict(existing)
                        merged.update(old_vals)
                    else:
                        # User already uses new_id (or another theme): preserve existing new_id tweaks.
                        merged = dict(old_vals)
                        merged.update(existing)
                    updated[new_id] = merged
        if updated is not None:
            cfg.appearance_theme_overrides = updated
            changed = True
    return changed


def theme_text(value: object, name: str, limit: int, *, optional: bool = False) -> str:
    if (not isinstance(value, str) or len(value) > limit or (not optional and not value.strip())
            or any(not ch.isprintable() and not (name == 'description' and ch == '\n') for ch in value)):
        raise ThemeError(f'{name} 不是有效的文本')
    return value.strip()


def theme_version(value: object) -> str:
    if not isinstance(value, str) or len(value) > 48 or _VERSION.fullmatch(value) is None:
        raise ThemeError('version 无效')
    return value


def theme_color(value: object) -> str:
    """Return a Qt color name usable by both QSS and QColor."""
    if isinstance(value, str) and len(value) <= 64:
        if _HEX.fullmatch(value):
            return value.lower()
        match = _RGBA.fullmatch(value)
        if match:
            red, green, blue = map(int, match.groups()[:3])
            alpha = match[4]
            opacity = round(float(alpha) * 255) if '.' in alpha or alpha == '1' else int(alpha)
            if max(red, green, blue, opacity) <= 255 and ('.' not in alpha or float(alpha) <= 1):
                rgb = f'{red:02x}{green:02x}{blue:02x}'
                return f'#{rgb}' if opacity == 255 else f'#{opacity:02x}{rgb}'
    raise ThemeError('色值须为 #RRGGBB 或 rgba(...)')


def _fields(data, keys, name):
    if not isinstance(data, dict) or data.keys() - keys:
        raise ThemeError(f'{name} 含无效字段')
    return data


def _integer(data, name, low, high, default):
    value = data.get(name, default)
    if name in data and (type(value) is not int or not low <= value <= high):
        raise ThemeError(f'{name} 须为 {low}–{high} 的整数')
    return value


def _path_parts(name: object) -> tuple[str, ...]:
    if not isinstance(name, str) or '\\' in name or len(name) > 200:
        raise ThemeError('主题资源须使用相对路径')
    parts = tuple(name.split('/'))
    if any(not part or part in ('.', '..') or ':' in part or ntpath.isreserved(part) for part in parts):
        raise ThemeError(f'不安全的主题路径 {name!r}')
    return parts


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ThemeError('theme.json 含重复字段')
    return result


def _parse_art(data: dict, name: str) -> ThemeArt | None:
    if name not in data:
        return None
    entry = _fields(data[name], {'file'}, name)
    return ThemeArt('/'.join(_path_parts(entry.get('file'))))


def parse_theme_manifest(raw: bytes | str) -> ThemePack:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ThemeError('theme.json 超出大小限制')
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        raise ThemeError(f'theme.json 无效：{exc}') from exc
    _fields(data, {'contract', 'id', 'name', 'version', 'base', 'card_style', 'palette', 'chart',
                   'background', 'hero', 'sidebar_art', 'font', 'author', 'description'}, 'theme.json')
    if data.get('contract') != CONTRACT:
        raise ThemeError(f'contract 须为 {CONTRACT}')
    if not valid_theme_id(data.get('id')):
        raise ThemeError('主题 ID 无效')
    if data.get('base') not in BASES or data.get('card_style') not in CARD_STYLES:
        raise ThemeError('主题明暗或卡片材质无效')
    palette = {key: theme_color(value) for key, value in
               _fields(data.get('palette', {}), PALETTE_KEYS, 'palette').items()}
    chart = {key: theme_color(value) for key, value in
             _fields(data.get('chart', {}), CHART_KEYS, 'chart').items()}
    background = font = None
    if 'background' in data:
        bg = _fields(data['background'], {'file', 'blur', 'opacity', 'tint_alpha'}, 'background')
        background = ThemeBackground('/'.join(_path_parts(bg.get('file'))),
                                     _integer(bg, 'blur', 0, 24, 0),
                                     _integer(bg, 'opacity', 0, 100, None),
                                     _integer(bg, 'tint_alpha', 0, 255, None))
    if 'font' in data:
        entry = _fields(data['font'], {'file', 'size_delta'}, 'font')
        file = '/'.join(_path_parts(entry.get('file')))
        if Path(file).suffix.lower() not in ('.ttf', '.otf'):
            raise ThemeError('字体须为 .ttf 或 .otf')
        font = ThemeFont(file, _integer(entry, 'size_delta', -2, 2, 0))
    return ThemePack(data['id'], theme_text(data.get('name'), 'name', 80),
                     theme_version(data.get('version')), data['base'], data['card_style'],
                     palette, chart, background, font,
                     theme_text(data.get('author', ''), 'author', 80, optional=True),
                     theme_text(data.get('description', ''), 'description', 512, optional=True),
                     hero=_parse_art(data, 'hero'), sidebar_art=_parse_art(data, 'sidebar_art'))


def user_theme_dir() -> Path:
    return Path(os.environ.get('APPDATA') or Path.home()) / 'Brb02Toolbox' / 'themes'


def _checked_stat(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    is_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not is_type(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ThemeError(f'无效的主题文件类型: {path.name}')
    return info


def _files(pack: ThemePack):
    assets = (pack.background, pack.hero, pack.sidebar_art, pack.font)
    return ['theme.json', *dict.fromkeys(asset.file for asset in assets if asset is not None)]


def _file_stamp(root: Path, relative: str) -> tuple[int, int, int]:
    parts = _path_parts(relative)
    parent = root
    for part in parts[:-1]:
        parent /= part
        _checked_stat(parent, directory=True)
    info = _checked_stat(parent / parts[-1], directory=False)
    return info.st_size, info.st_mtime_ns, info.st_ino


def _stamp(pack: ThemePack) -> tuple:
    stamps = tuple(_file_stamp(pack.directory, name) for name in _files(pack))
    if stamps[0][0] > MAX_MANIFEST_BYTES or sum(stamp[0] for stamp in stamps) > MAX_ZIP_BYTES:
        raise ThemeError('主题资源超出大小限制')
    return stamps


def _validate_assets(pack: ThemePack) -> None:
    images = ((pack.background, pack.background_path, '背景'),
              (pack.hero, pack.hero_path, '首页图片'),
              (pack.sidebar_art, pack.sidebar_art_path, '侧栏图片'))
    for asset, path, label in images:
        if asset is not None:
            from .appearance import load_theme_image

            if load_theme_image(path).isNull():
                raise ThemeError(f'{label}须为可读取的 PNG、JPEG、WebP 或 BMP，且不超过 60 MP')
    if pack.font:
        from PySide6.QtGui import QGuiApplication, QRawFont

        with open(pack.font_path, 'rb') as handle:
            header = handle.read(12)
            if len(header) < 12 or header[:4] not in (b'\x00\x01\x00\x00', b'OTTO', b'true'):
                raise ThemeError('字体文件头无效')
            count = int.from_bytes(header[4:6], 'big')
            size = os.fstat(handle.fileno()).st_size
            if not 1 <= count <= 256 or 12 + count * 16 > size:
                raise ThemeError('字体目录无效')
            tables = set()
            for tag, _checksum, offset, length in struct.iter_unpack('>4sIII', handle.read(count * 16)):
                if offset + length > size:
                    raise ThemeError('字体表超出文件范围')
                tables.add(tag)
            if not {b'cmap', b'name', b'head', b'maxp'} <= tables:
                raise ThemeError('字体缺少必需的表')
        if isinstance(QGuiApplication.instance(), QGuiApplication) and not QRawFont(pack.font_path, 14.0).isValid():
            raise ThemeError('Qt 无法读取此字体')


class ThemeStore:
    """Scan theme folders by ID. Cache manifest metadata, never decoded assets."""

    def __init__(self, directory: Path | str | None = None, *, portable_dir: Path | str | None = None):
        if directory is None and portable_dir is None and getattr(sys, 'frozen', False):
            portable_dir = Path(sys.executable).with_name('themes')
        self.directory = user_theme_dir() if directory is None else Path(directory)
        self.portable_dir = Path(portable_dir) if portable_dir is not None else None
        self._validated = {}

    def scan(self) -> dict[str, ThemePack]:
        with _LOCK:
            return self._scan()

    def _scan(self) -> dict[str, ThemePack]:
        themes = {pack.id: pack for pack in BUILTIN_THEMES}
        validated = {}
        for root in dict.fromkeys((self.portable_dir, self.directory)):
            if root is None:
                continue
            try:
                _checked_stat(root, directory=True)
                _recover_interrupted_installs(root)
                folders = sorted(root.iterdir())
            except FileNotFoundError:
                continue
            except (ThemeError, OSError) as exc:
                LOGBUF.write(f'[主题] 无法读取主题目录 {root}：{exc}')
                continue
            for folder in folders:
                if not valid_theme_id(folder.name) or not folder.is_dir():
                    continue
                try:
                    _checked_stat(folder, directory=True)
                    pack, stamp = self._validated.get(folder, (None, ()))
                    manifest_stamp = _file_stamp(folder, 'theme.json')
                    if pack is None or manifest_stamp != stamp[0] or _stamp(pack) != stamp:
                        with (folder / 'theme.json').open('rb') as manifest:
                            pack = replace(parse_theme_manifest(manifest.read(MAX_MANIFEST_BYTES + 1)),
                                           directory=folder)
                        if pack.id != folder.name:
                            raise ThemeError('主题 ID 与目录名称不一致')
                        stamp = _stamp(pack)
                        _validate_assets(pack)
                    validated[folder] = pack, stamp
                    themes[pack.id] = pack
                except (OSError, ValueError, RuntimeError, struct.error) as exc:
                    LOGBUF.write(f'[主题] 跳过 {folder.name}：{exc}')
        self._validated = validated
        return themes


def _zip_members(archive: zipfile.ZipFile) -> tuple[dict[str, zipfile.ZipInfo], str]:
    files, seen = {}, set()
    expanded = compressed = 0
    for info in archive.infolist():
        is_dir = info.is_dir()
        raw = info.orig_filename
        parts = _path_parts(raw.removesuffix('/') if is_dir else raw)
        name = '/'.join(parts)
        key = name.casefold()
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (key in seen or len(seen) >= MAX_FILES * 4 or info.external_attr & 0x400
                or kind not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ThemeError(f'ZIP 存在重复路径、链接或不受支持的条目: {raw!r}')
        seen.add(key)
        expanded += info.file_size
        compressed += info.compress_size
        if not is_dir:
            files[name] = info
        if len(files) > MAX_FILES or max(expanded, compressed) > MAX_ZIP_BYTES:
            raise ThemeError('ZIP 须在 15 MiB 内，且最多包含 32 个文件')
    manifests = [name for name in files if name.split('/')[-1] == 'theme.json' and name.count('/') <= 1]
    if len(manifests) != 1:
        raise ThemeError('ZIP 须在顶层或唯一根目录内包含 theme.json')
    manifest = manifests[0]
    prefix = manifest.removesuffix('theme.json')
    if prefix and any(not name.startswith(prefix) for name in files):
        raise ThemeError('ZIP 包含主题根目录外的文件')
    return files, prefix


def _stage_archive(handle, payload: Path, *, expected_id, expected_version) -> ThemePack:
    with zipfile.ZipFile(handle) as archive:
        files, prefix = _zip_members(archive)
        manifest = files[prefix + 'theme.json']
        if manifest.file_size > MAX_MANIFEST_BYTES:
            raise ThemeError('theme.json 超出大小限制')
        raw = archive.read(manifest)
        pack = replace(parse_theme_manifest(raw), directory=payload)
        if expected_id is not None and pack.id != expected_id:
            raise ThemeError('主题 ID 与在线目录不一致')
        if expected_version is not None and pack.version != expected_version:
            raise ThemeError('主题版本与在线目录不一致')
        payload.mkdir()
        (payload / 'theme.json').write_bytes(raw)
        for relative in _files(pack)[1:]:
            if relative.casefold() == 'theme.json' or prefix + relative not in files:
                raise ThemeError(f'ZIP 缺少主题资源: {relative}')
            target = payload / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(files[prefix + relative]) as source, target.open('xb') as dest:
                shutil.copyfileobj(source, dest, length=64 * 1024)
    _stamp(pack)
    _validate_assets(pack)
    return pack


def _verify_replaceable_theme_dir(target: Path, theme_id: str) -> None:
    _checked_stat(target, directory=True)
    try:
        manifest_stamp = _file_stamp(target, 'theme.json')
        if manifest_stamp[0] > MAX_MANIFEST_BYTES:
            raise ThemeError('theme.json 超出大小限制')
        with (target / 'theme.json').open('rb') as handle:
            existing = replace(parse_theme_manifest(handle.read(MAX_MANIFEST_BYTES + 1)),
                               directory=target)
        if existing.id != theme_id:
            raise ThemeError('主题 ID 与目录名称不一致')
        _stamp(existing)
        _validate_assets(existing)
        expected_files = {rel.casefold() for rel in _files(existing)}
        expected_dirs = set()
        for rel in _files(existing):
            parts = _path_parts(rel)
            for idx in range(1, len(parts)):
                expected_dirs.add('/'.join(parts[:idx]).casefold())
        stack = [target]
        while stack:
            current = stack.pop()
            for child in current.iterdir():
                rel = child.relative_to(target).as_posix().casefold()
                info = child.lstat()
                if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ThemeError('目录包含不支持的链接')
                if stat.S_ISDIR(info.st_mode):
                    if rel not in expected_dirs:
                        raise ThemeError(f'目录包含非主题子目录: {rel}')
                    stack.append(child)
                elif stat.S_ISREG(info.st_mode):
                    if rel not in expected_files:
                        raise ThemeError(f'目录包含非主题文件: {rel}')
                else:
                    raise ThemeError(f'无效的文件类型: {rel}')
    except (OSError, ThemeError, struct.error, RuntimeError) as exc:
        raise ThemeError(
            f'目标目录 {theme_id} 已存在且不是有效的已安装主题，已中止操作以保护原文件'
        ) from exc


def _recover_interrupted_installs(root: Path) -> None:
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith('.alp-theme-'):
            continue
        try:
            _checked_stat(entry, directory=True)
            previous = entry / 'previous'
            _checked_stat(previous, directory=True)
            manifest_stamp = _file_stamp(previous, 'theme.json')
            if manifest_stamp[0] > MAX_MANIFEST_BYTES:
                continue
            with (previous / 'theme.json').open('rb') as handle:
                prev_pack = replace(parse_theme_manifest(handle.read(MAX_MANIFEST_BYTES + 1)),
                                    directory=previous)
            if not valid_theme_id(prev_pack.id) or ntpath.isreserved(prev_pack.id):
                continue
            _stamp(prev_pack)
            target = root / prev_pack.id
            if not target.exists():
                os.replace(previous, target)
                LOGBUF.write(f'[主题] 已从中断的更新恢复原主题 {prev_pack.id}')
                _cleanup_directory(entry)
            else:
                try:
                    _verify_replaceable_theme_dir(target, prev_pack.id)
                except ThemeError:
                    continue
                _cleanup_directory(entry)
        except (FileNotFoundError, OSError, ThemeError):
            continue


def install_theme_zip(path: Path | str, themes_dir: Path | str | None = None, *,
                      expected_sha256: str | None = None, expected_size: int | None = None,
                      expected_id: str | None = None, expected_version: str | None = None) -> ThemePack:
    """Validate the archive in a sibling staging directory before publishing it."""
    root = user_theme_dir() if themes_dir is None else Path(themes_dir)
    if Path(path).suffix.lower() != '.zip':
        raise ThemeError('请选择 .zip 主题包')
    with _LOCK, Path(path).open('rb') as handle:
        size = os.fstat(handle.fileno()).st_size
        if not 0 < size <= MAX_ZIP_BYTES:
            raise ThemeError('主题 ZIP 须在 15 MiB 内')
        if expected_size is not None and (type(expected_size) is not int or size != expected_size):
            raise ThemeError('ZIP 大小与在线目录不一致')
        if expected_sha256 is not None:
            if (not isinstance(expected_sha256, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', expected_sha256)
                    or hashlib.file_digest(handle, 'sha256').hexdigest() != expected_sha256.lower()):
                raise ThemeError('主题 SHA-256 校验失败')
            handle.seek(0)
        root.mkdir(parents=True, exist_ok=True)
        _checked_stat(root, directory=True)
        stage = Path(tempfile.mkdtemp(prefix='.alp-theme-', dir=root))
        prior = stage / 'previous'
        target = None
        retain_stage = False
        try:
            pack = _stage_archive(handle, stage / 'payload', expected_id=expected_id,
                                  expected_version=expected_version)
            if ntpath.isreserved(pack.id):
                raise ThemeError('主题 ID 是 Windows 保留名称')
            target = root / pack.id
            try:
                _verify_replaceable_theme_dir(target, pack.id)
            except FileNotFoundError:
                pass
            else:
                os.replace(target, prior)
            try:
                os.replace(pack.directory, target)
            except BaseException:
                if prior.exists() and not target.exists():
                    try:
                        os.replace(prior, target)
                    except BaseException:
                        retain_stage = True
                        LOGBUF.write(f'[主题] 回滚失败，原主题保留在 {prior}')
                raise
            return replace(pack, directory=target)
        except (zipfile.BadZipFile, EOFError, NotImplementedError, RuntimeError, struct.error, zlib.error) as exc:
            raise ThemeError(f'主题 ZIP 无法读取：{exc}') from exc
        finally:
            if prior.exists() and target is not None and not target.exists():
                try:
                    os.replace(prior, target)
                except BaseException:
                    retain_stage = True
                    LOGBUF.write(f'[主题] 退出清理前回滚失败，原主题保留在 {prior}')
            if not retain_stage and not (prior.exists() and (target is None or not target.exists())):
                _cleanup_directory(stage)


def _cleanup_directory(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        LOGBUF.write(f'[主题] 无法清理临时目录 {directory}：{exc}')


def delete_user_theme(theme_id: str, themes_dir: Path | str | None = None) -> bool:
    if not valid_theme_id(theme_id) or ntpath.isreserved(theme_id):
        raise ThemeError('主题 ID 无效')
    root = user_theme_dir() if themes_dir is None else Path(themes_dir)
    with _LOCK:
        target = root / theme_id
        try:
            _checked_stat(root, directory=True)
            _verify_replaceable_theme_dir(target, theme_id)
        except FileNotFoundError:
            return False
        stage = Path(tempfile.mkdtemp(prefix='.alp-theme-', dir=root))
        try:
            os.replace(target, stage / 'deleted')
        finally:
            _cleanup_directory(stage)
        return True
