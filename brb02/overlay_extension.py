"""Locate the first-party optional performance overlay for this Windows installation."""
from __future__ import annotations

import ctypes
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

from .github_mirror import rewrite_github_url

FILES = ('PresentMon.exe', 'PresentMon-LICENSE.txt', 'PresentMon-NOTICE.txt')
PRESENTMON_SHA256 = '226847b84157a168dc0cddd6cfe7cef2c04128b2dd333205c37b141af8e0bf4f'
INSTALLER_NAME = 'Alp-Performance-Overlay-setup-v1.exe'
EXTENSION_ID = 'alp.performance-overlay'
EXTENSION_VERSION = '1.0.0'
EXTENSION_INSTALLER_SHA256 = '6e3e6a771661e03b2be152366b444c678626bf55a55c9defa5e9b42757f7c6e3'
EXTENSION_INSTALLER_SIZE = 284665
EXTENSION_UNINSTALL_REG_KEY = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\Alp Performance Overlay'
PLUGINS_REPO_URL = 'https://github.com/starsinking07/alp-toolbox-plugins'
PLUGINS_BRANCH = 'main'
PLUGINS_URL = PLUGINS_REPO_URL
PLUGINS_CATALOG_URL = f'https://raw.githubusercontent.com/starsinking07/alp-toolbox-plugins/{PLUGINS_BRANCH}/catalog.json'
EXTENSION_PAGE_URL = f'{PLUGINS_REPO_URL}/tree/{PLUGINS_BRANCH}/plugins/performance-overlay'
EXTENSION_DOWNLOAD_URL = (
    f'{PLUGINS_REPO_URL}/raw/{PLUGINS_BRANCH}'
    f'/plugins/performance-overlay/dist/{INSTALLER_NAME}'
)
RELEASES_URL = PLUGINS_URL


def resolve_plugins_url(
    url: str = PLUGINS_URL,
    *,
    mirror: str = 'direct',
    mirror_custom: str = '',
) -> str:
    """Resolve an official plugin repository/download URL with optional GitHub mirror."""
    return rewrite_github_url(url, mirror, mirror_custom)


def is_valid_sha256(digest: str) -> bool:
    """Return True iff digest is a 64-character hexadecimal SHA-256 string."""
    return isinstance(digest, str) and bool(re.fullmatch(r'[0-9a-fA-F]{64}', digest.strip()))


def is_trusted_plugin_download_url(url: str) -> bool:
    """Allow only HTTPS download URLs hosted under the official alp-toolbox-plugins repo."""
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw or len(raw) > 2048 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    if any(ch in raw for ch in ('?', '#', '\\')):
        return False
    parsed = urlsplit(raw)
    try:
        port = parsed.port
    except ValueError:
        return False
    if (parsed.scheme.lower() != 'https' or parsed.username is not None or parsed.password is not None
            or (port is not None and port != 443)):
        return False
    host = (parsed.hostname or '').lower()
    segments = [seg for seg in (parsed.path or '').split('/') if seg]
    if any(seg in ('.', '..') for seg in segments):
        return False
    if host == 'github.com':
        return (
            len(segments) >= 5
            and segments[0].lower() == 'starsinking07'
            and segments[1].lower() == 'alp-toolbox-plugins'
            and segments[2] in ('raw', 'releases')
        )
    if host == 'raw.githubusercontent.com':
        return (
            len(segments) >= 4
            and segments[0].lower() == 'starsinking07'
            and segments[1].lower() == 'alp-toolbox-plugins'
        )
    return False


def parse_plugin_catalog(raw: bytes | str) -> list[dict]:
    """Parse catalog.json payload into normalized plugin dicts."""
    text = raw.decode('utf-8') if isinstance(raw, (bytes, bytearray)) else str(raw)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f'目录不是有效的 JSON: {exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('plugins'), list):
        raise ValueError('目录缺少 plugins 列表')
    items: list[dict] = []
    for entry in data['plugins']:
        if not isinstance(entry, dict):
            continue
        raw_size = entry.get('size')
        if raw_size is None or raw_size == '':
            size_val = 0
        elif type(raw_size) is int:
            size_val = raw_size
        elif isinstance(raw_size, str):
            stripped = raw_size.strip()
            if not stripped:
                size_val = 0
            elif stripped.isascii() and stripped.isdigit():
                size_val = int(stripped)
            else:
                raise ValueError(f'目录条目 size 无效: {raw_size!r}')
        else:
            raise ValueError(f'目录条目 size 无效: {raw_size!r}')
        if size_val < 0:
            raise ValueError(f'目录条目 size 不能为负数: {raw_size!r}')
        dl_url = str(entry.get('downloadUrl') or '').strip()
        if dl_url and not is_trusted_plugin_download_url(dl_url):
            raise ValueError(f'目录条目 downloadUrl 不在官方扩展仓库: {dl_url[:120]}')
        items.append({
            'id': str(entry.get('id') or ''),
            'name': str(entry.get('name') or ''),
            'version': str(entry.get('version') or ''),
            'description': str(entry.get('description') or ''),
            'installerName': Path(str(entry.get('installerName') or '')).name,
            'downloadUrl': dl_url,
            'sha256': str(entry.get('sha256') or '').strip().lower(),
            'payloadSha256': str(entry.get('payloadSha256') or '').strip().lower(),
            'size': size_val,
            'homepage': str(entry.get('homepage') or ''),
            'restartRequired': bool(entry.get('restartRequired', True)),
        })
    return items


def _preview_url(url):
    if url is None or url == '':
        return ''
    if (not isinstance(url, str) or len(url) > 2048 or not url.isprintable()
            or re.search(r'[\s\\?#]|%(?![0-9a-fA-F]{2})', url)):
        raise ValueError('主题预览地址无效')
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    path = unquote(parsed.path, errors='strict')
    if (parsed.scheme != 'https' or parsed.username is not None or parsed.port not in (None, 443)
            or parsed.netloc.endswith(':') or len(host) > 253
            or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                   for part in host.split('.'))
            or not path.isprintable() or '\\' in path or {'.', '..'}.intersection(path.split('/'))
            or not parsed.path.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))):
        raise ValueError('主题预览须使用有效的 HTTPS 图片地址')
    return url


def parse_theme_catalog(raw: bytes | str) -> list[dict]:
    """Read the optional theme group without changing how plugins are parsed."""
    from .config import valid_theme_id
    from .gui.theme_store import BASES, CARD_STYLES, MAX_ZIP_BYTES, theme_color, theme_text, theme_version

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError('主题目录不是有效的 JSON') from exc
    if not isinstance(data, dict) or not isinstance(data.get('themes', []), list):
        raise ValueError('themes 须为列表')
    items = []
    seen = set()
    for entry in data.get('themes', []):
        if not isinstance(entry, dict):
            raise ValueError('主题目录条目须为对象')
        theme_id = entry.get('id')
        if not valid_theme_id(theme_id) or theme_id in seen:
            raise ValueError('主题目录 ID 无效或重复')
        seen.add(theme_id)
        base, style = entry.get('base'), entry.get('card_style')
        if base not in BASES or style not in CARD_STYLES:
            raise ValueError(f'{theme_id} 的明暗或卡片材质无效')
        url = entry.get('downloadUrl')
        if (not isinstance(url, str) or len(url) > 2048 or '\\' in url
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url)):
            raise ValueError(f'{theme_id} 的下载地址无效')
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.port == 0):
            raise ValueError(f'{theme_id} 的下载地址须使用 HTTPS')
        size, digest = entry.get('size'), entry.get('sha256')
        if type(size) is not int or not 0 < size <= MAX_ZIP_BYTES:
            raise ValueError(f'{theme_id} 的 ZIP 大小无效')
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', digest):
            raise ValueError(f'{theme_id} 的 SHA-256 无效')
        preview = entry.get('previewColors')
        if not isinstance(preview, list) or not 1 <= len(preview) <= 8:
            raise ValueError(f'{theme_id} 的 previewColors 须包含 1–8 个色值')
        items.append({
            'id': theme_id, 'base': base, 'card_style': style,
            'name': theme_text(entry.get('name'), 'name', 80),
            'version': theme_version(entry.get('version')),
            'author': theme_text(entry.get('author'), 'author', 80),
            'description': theme_text(entry.get('description'), 'description', 512, optional=True),
            'downloadUrl': url, 'size': size, 'sha256': digest.lower(),
            'previewColors': [theme_color(color) for color in preview],
            'previewUrl': _preview_url(entry.get('previewUrl')),
        })
    return items


def select_catalog_plugin(plugins: list[dict], plugin_id: str = EXTENSION_ID) -> dict | None:
    """Pick the matching plugin entry from a parsed catalog list."""
    target = str(plugin_id or '').strip()
    for item in plugins or ():
        if isinstance(item, dict) and str(item.get('id') or '') == target:
            return item
    return None


def verify_installer_file(
    path: Path | str,
    *,
    expected_sha256: str = '',
    expected_size: int = 0,
) -> tuple[bool, str]:
    """Verify downloaded installer size and SHA-256 digest before execution."""
    file_path = Path(path)
    if not file_path.is_file():
        return False, '安装文件不存在'
    try:
        actual_size = file_path.stat().st_size
    except OSError as exc:
        return False, f'无法读取安装文件: {exc}'
    if actual_size <= 0:
        return False, '安装文件为空'
    if expected_size > 0 and actual_size != int(expected_size):
        return False, f'文件大小不匹配（期望 {expected_size} 字节，实际 {actual_size} 字节）'
    try:
        with file_path.open('rb') as handle:
            actual_sha256 = hashlib.file_digest(handle, 'sha256').hexdigest().lower()
    except OSError as exc:
        return False, f'校验文件哈希失败: {exc}'
    wanted_sha256 = str(expected_sha256 or '').strip().lower()
    if wanted_sha256 and actual_sha256 != wanted_sha256:
        return False, f'SHA-256 不一致（{actual_sha256[:12]}…）'
    return True, actual_sha256


def installed_overlay_version(binary_path: str | None = None) -> str:
    """Return installed Performance Overlay semantic version if present."""
    if binary_path is None:
        binary_path = overlay_extension_binary()
    if not binary_path:
        return ''
    if sys.platform == 'win32':
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, EXTENSION_UNINSTALL_REG_KEY) as key:
                raw_ver, _ = winreg.QueryValueEx(key, 'DisplayVersion')
                ver = str(raw_ver or '').strip().lstrip('vV')
                if ver:
                    if ver.isdigit():
                        return f'{ver}.0.0'
                    return ver
        except OSError:
            pass
    return EXTENSION_VERSION


def overlay_extension_binary() -> str | None:
    """Return the verified collector in the machine-wide extension directory."""
    if sys.platform != 'win32':
        return None
    path_buffer = ctypes.create_unicode_buffer(260)
    # CSIDL_PROGRAM_FILES (x64 tool and installer use the same protected directory).
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, path_buffer) != 0:
        return None
    binary = (Path(path_buffer.value) / 'Alp Toolbox Extensions' /
              'Performance Overlay' / 'v1' / FILES[0])
    try:
        with binary.open('rb') as source:
            if hashlib.file_digest(source, 'sha256').hexdigest() == PRESENTMON_SHA256:
                return str(binary)
    except OSError:
        pass
    return None


def overlay_extension_info(*, binary: str | None = None, installed: bool | None = None) -> dict:
    """Return UI metadata for the official Performance Overlay extension."""
    resolved = binary if binary is not None else (overlay_extension_binary() if installed is not False else None)
    is_installed = bool(installed) if installed is not None else bool(resolved)
    uninstaller = None
    if resolved:
        cand = Path(resolved).with_name('Uninstall.exe')
        if cand.is_file():
            uninstaller = str(cand)
    return {
        'id': EXTENSION_ID,
        'name': '性能浮窗',
        'version': EXTENSION_VERSION,
        'mode_label': '按需加载 · 热插拔',
        'description': '在桌面与无边框游戏中实时显示帧率（PresentMon ETW）、温度、负载、功耗与散热器转速，零进程注入',
        'keywords': 'overlay fps presentmon performance monitor osd 帧率 浮窗',
        'installer_name': INSTALLER_NAME,
        'install_dir_hint': r'Program Files\Alp Toolbox Extensions\Performance Overlay\v1',
        'plugins_url': PLUGINS_URL,
        'catalog_url': PLUGINS_CATALOG_URL,
        'extension_url': EXTENSION_PAGE_URL,
        'download_url': EXTENSION_DOWNLOAD_URL,
        'installer_sha256': EXTENSION_INSTALLER_SHA256,
        'installer_size': EXTENSION_INSTALLER_SIZE,
        'installed_version': installed_overlay_version(resolved) if is_installed else '',
        'releases_url': PLUGINS_URL,
        'binary': resolved,
        'uninstaller': uninstaller,
        'installed': is_installed,
    }
