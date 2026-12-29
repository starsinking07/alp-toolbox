"""QtNetwork catalog fetcher and installer launcher for in-app extensions."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import subprocess
import sys

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, QUrl, Signal
from PySide6.QtGui import QImage, QImageReader
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from brb02.github_mirror import build_github_candidate_urls, format_network_error
from brb02.logbuf import LOGBUF
from brb02.overlay_extension import (
    PLUGINS_CATALOG_URL,
    parse_plugin_catalog,
    parse_theme_catalog,
)
from brb02.update_check import _retire_reply

from .theme_store import MAX_ZIP_BYTES

USER_AGENT = 'Alp-Toolbox-Extensions'


def _connect_finished(reply, slot) -> None:
    if isinstance(reply, QNetworkReply):
        reply.finished.connect(slot, Qt.ConnectionType.QueuedConnection)
    else:
        reply.finished.connect(slot)
_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_WAIT_TIMEOUT = 0x00000102
_STILL_ACTIVE = 259


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('fMask', wintypes.ULONG),
        ('hwnd', wintypes.HWND),
        ('lpVerb', wintypes.LPCWSTR),
        ('lpFile', wintypes.LPCWSTR),
        ('lpParameters', wintypes.LPCWSTR),
        ('lpDirectory', wintypes.LPCWSTR),
        ('nShow', ctypes.c_int),
        ('hInstApp', wintypes.HINSTANCE),
        ('lpIDList', ctypes.c_void_p),
        ('lpClass', wintypes.LPCWSTR),
        ('hkeyClass', wintypes.HKEY),
        ('dwHotKey', wintypes.DWORD),
        ('hIconOrMonitor', wintypes.HANDLE),
        ('hProcess', wintypes.HANDLE),
    ]


class InstallerProcess:
    """Non-blocking handle wrapper returning exit code when installer finishes."""

    def __init__(self, *, popen: subprocess.Popen | None = None, handle: int | None = None):
        self._popen = popen
        self._handle = handle
        self._closed = False

    def poll(self) -> int | None:
        if self._popen is not None:
            return self._popen.poll()
        if not self._handle:
            return 0
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        wait_fn = kernel32.WaitForSingleObject
        wait_fn.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait_fn.restype = wintypes.DWORD
        if wait_fn(self._handle, 0) == _WAIT_TIMEOUT:
            return None
        code = wintypes.DWORD()
        get_code = kernel32.GetExitCodeProcess
        get_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_code.restype = wintypes.BOOL
        if get_code(self._handle, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
            return int(code.value)
        return 0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._handle:
            try:
                kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
                close_fn = kernel32.CloseHandle
                close_fn.argtypes = [wintypes.HANDLE]
                close_fn.restype = wintypes.BOOL
                close_fn(self._handle)
            except Exception:
                pass
            self._handle = None


def _is_admin() -> bool:
    if sys.platform != 'win32':
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def launch_overlay_installer(path: str, parameters: str = '/S') -> tuple[InstallerProcess | None, str]:
    """Launch verified extension installer or uninstaller and return a pollable process handle."""
    args = [path, parameters] if parameters else [path]
    if _is_admin():
        try:
            proc = subprocess.Popen(
                args,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            return InstallerProcess(popen=proc), ''
        except OSError as exc:
            return None, str(exc)
    if sys.platform == 'win32':
        try:
            info = _SHELLEXECUTEINFOW()
            info.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
            info.fMask = _SEE_MASK_NOCLOSEPROCESS
            info.lpVerb = 'runas'
            info.lpFile = path
            info.lpParameters = parameters or None
            info.nShow = 1
            shell = ctypes.WinDLL('shell32', use_last_error=True)
            exec_ex = shell.ShellExecuteExW
            exec_ex.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
            exec_ex.restype = wintypes.BOOL
            if exec_ex(ctypes.byref(info)) and info.hProcess:
                return InstallerProcess(handle=info.hProcess), ''
            err_code = ctypes.get_last_error()
            return None, f'UAC 授权未完成或被取消 (code={err_code})'
        except Exception as exc:
            return None, str(exc)
    return None, '仅支持 Windows 安装'


def _reset_connection_cache(nam: object) -> None:
    """Clear pooled keep-alive sockets before requests/retries to avoid stale VPN/proxy resets."""
    clear_fn = getattr(nam, 'clearConnectionCache', None)
    if callable(clear_fn):
        try:
            clear_fn()
        except Exception:
            pass


def _build_https_request(url: str, *, accept_json: bool = False) -> QNetworkRequest:
    """Create a hardened HTTPS QNetworkRequest that avoids Windows proxy HTTP/2 & keep-alive resets."""
    req = QNetworkRequest(QUrl(url))
    if accept_json:
        req.setRawHeader(b'Accept', b'application/json')
    req.setRawHeader(b'User-Agent', USER_AGENT.encode('ascii'))
    req.setRawHeader(b'Connection', b'close')
    req.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.NoLessSafeRedirectPolicy)
    if hasattr(QNetworkRequest, 'Http2AllowedAttribute'):
        req.setAttribute(QNetworkRequest.Http2AllowedAttribute, False)
    return req


class PluginCatalogFetcher(QObject):
    """Fetch official catalog.json asynchronously with multi-source HTTPS fallback."""

    done = Signal(list)
    themes_done = Signal(list)
    fail = Signal(str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._nam.setTransferTimeout(12000)
        self._reply: QNetworkReply | None = None
        self._seq = 0
        self._fallbacks: list[str] = []
        self._tried_fallbacks = False
        self._active_url = ''
        self.last_source_is_official_direct = False

    def abort(self) -> None:
        self._seq += 1
        self._fallbacks = []
        self._tried_fallbacks = False
        self._active_url = ''
        reply, self._reply = self._reply, None
        if reply is not None:
            reply.abort()
            _retire_reply(reply)

    def fetch(self, *, mirror: str = 'direct', mirror_custom: str = '') -> None:
        self.abort()
        self.last_source_is_official_direct = False
        seq = self._seq
        candidates = build_github_candidate_urls(PLUGINS_CATALOG_URL, mirror, mirror_custom)
        self._fallbacks = candidates[1:]
        self._tried_fallbacks = False
        self._send(candidates[0], seq)

    def _send(self, url: str, seq: int) -> None:
        self._active_url = url
        _reset_connection_cache(self._nam)
        req = _build_https_request(url, accept_json=True)
        reply = self._nam.get(req)
        self._reply = reply
        _connect_finished(reply, lambda s=seq, r=reply: self._on_finished(s, r))

    def _on_finished(self, seq: int, reply: QNetworkReply) -> None:
        if seq != self._seq:
            _retire_reply(reply)
            return
        self._reply = None
        err = reply.error()
        err_text = reply.errorString()
        body = bytes(reply.readAll()) if err == QNetworkReply.NoError else b''
        _retire_reply(reply)
        if err != QNetworkReply.NoError:
            if self._fallbacks:
                next_url = self._fallbacks.pop(0)
                self._tried_fallbacks = True
                LOGBUF.write(f'[扩展] 当前源获取目录失败 ({err_text})，自动切换备用源重试')
                self._send(next_url, seq)
                return
            self.fail.emit(format_network_error(err_text or '网络请求失败', tried_fallbacks=self._tried_fallbacks))
            return
        try:
            plugins = parse_plugin_catalog(body)
        except ValueError as exc:
            if self._fallbacks:
                next_url = self._fallbacks.pop(0)
                self._tried_fallbacks = True
                LOGBUF.write(f'[扩展] 当前源目录解析异常 ({exc})，自动切换备用源重试')
                self._send(next_url, seq)
                return
            self.fail.emit(f'扩展目录解析失败: {exc}')
            return
        self._fallbacks = []
        self._tried_fallbacks = False
        self.last_source_is_official_direct = (self._active_url == PLUGINS_CATALOG_URL)
        try:
            themes = parse_theme_catalog(body)
        except Exception as exc:
            LOGBUF.write(f'[主题] 在线主题目录无效：{exc}')
            themes = []
        self.done.emit(plugins)
        if seq == self._seq:
            self.themes_done.emit(themes)


MAX_PREVIEW_BYTES = 1_500_000


class ThemePreviewFetcher(QObject):
    ready = Signal(str, QImage)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._nam.setTransferTimeout(12000)
        self._generation = 0
        self._active = {}
        self._cache = {}

    def fetch(self, url, *, mirror='direct', mirror_custom=''):
        if not url:
            return
        if url in self._cache:
            self.ready.emit(url, self._cache[url])
            return
        if any(job[0] == url for job in self._active.values()):
            return
        sources = iter(build_github_candidate_urls(url, mirror, mirror_custom))
        self._send(url, sources, self._generation)

    def _send(self, url, sources, generation):
        if generation != self._generation:
            return
        source = next(sources, None)
        if not source:
            self.failed.emit(url)
            return
        _reset_connection_cache(self._nam)
        reply = self._nam.get(_build_https_request(source))
        self._active[reply] = (url, sources, generation, bytearray())
        reply.setReadBufferSize(MAX_PREVIEW_BYTES + 1)
        reply.readyRead.connect(self._read)
        _connect_finished(reply, self._finish)

    def _release(self, reply, *, cancel=False):
        try:
            reply.readyRead.disconnect(self._read)
        except (RuntimeError, TypeError):
            pass
        try:
            reply.finished.disconnect(self._finish)
        except (RuntimeError, TypeError):
            pass
        if cancel:
            reply.abort()
        _retire_reply(reply)

    def _read(self):
        reply = self.sender()
        if reply not in self._active:
            return
        url, _, _, body = self._active[reply]
        if reply.bytesAvailable() <= MAX_PREVIEW_BYTES - len(body):
            body.extend(bytes(reply.readAll()))
            if len(body) <= MAX_PREVIEW_BYTES:
                return
        del self._active[reply]
        self._release(reply, cancel=True)
        self.failed.emit(url)

    @staticmethod
    def _decode(data):
        # Reject oversized image headers before allocating the pixel buffer.
        # Distinguish oversized valid images ('oversized') from non-image/corrupt mirror pages (None).
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if bytes(reader.format()) not in (b'png', b'jpeg', b'webp') or size.width() <= 0 or size.height() <= 0:
            return None
        if size.width() > 2048 or size.height() > 2048:
            return 'oversized'
        image = QImage.fromData(data)
        return image if (not image.isNull() and image.size() == size) else None

    def _finish(self):
        reply = self.sender()
        self._read()
        job = self._active.pop(reply, None)
        if job is None:
            return
        url, sources, generation, body = job
        ok = reply.error() == QNetworkReply.NoError
        self._release(reply)
        if not ok:
            self._send(url, sources, generation)
            return
        image = self._decode(bytes(body))
        if image is None:
            self._send(url, sources, generation)
            return
        if image == 'oversized':
            self.failed.emit(url)
            return
        if len(self._cache) >= 8:
            self._cache.pop(next(iter(self._cache)))
        self._cache[url] = image
        self.ready.emit(url, image)

    def abort(self):
        self._generation += 1
        replies, self._active = self._active, {}
        for reply in replies:
            self._release(reply, cancel=True)


class ThemeArchiveDownloader(QObject):
    """Download at most the declared ZIP length using HTTPS and multi-source fallback."""

    done = Signal(object)
    fail = Signal(str)
    progress = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._nam.setTransferTimeout(15000)
        self._reply = None
        self._body = bytearray()
        self._size = 0
        self._fallbacks: list[str] = []
        self._tried_fallbacks = False

    def download(self, url: str, size: int, *, mirror: str, mirror_custom: str) -> None:
        self.abort()
        if (type(size) is not int or not 0 < size <= MAX_ZIP_BYTES
                or not QUrl(url).isValid() or QUrl(url).scheme() != 'https'):
            self.fail.emit('在线主题的下载地址或大小无效')
            return
        self._size = size
        candidates = build_github_candidate_urls(url, mirror, mirror_custom)
        self._fallbacks = candidates[1:]
        self._tried_fallbacks = False
        self._send(candidates[0])

    def _send(self, url: str) -> None:
        _reset_connection_cache(self._nam)
        req = _build_https_request(url, accept_json=False)
        reply = self._nam.get(req)
        self._reply = reply
        reply.setReadBufferSize(64 * 1024)
        reply.readyRead.connect(lambda: self._read(reply))
        _connect_finished(reply, lambda r=reply: self._finish(r))

    def _read(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            return
        if len(self._body) + reply.bytesAvailable() > self._size:
            self._fail('主题 ZIP 超过目录声明的大小')
            return
        self._body.extend(bytes(reply.readAll()))
        self.progress.emit(len(self._body), self._size)

    def _finish(self, reply: QNetworkReply) -> None:
        if reply is not self._reply:
            return
        if reply.error() != QNetworkReply.NoError:
            self._fail(reply.errorString())
            return
        self._read(reply)
        if reply is not self._reply:
            return
        if len(self._body) != self._size:
            self._fail('主题 ZIP 大小与在线目录不一致')
            return
        body = self._body
        self.abort()
        self.done.emit(body)

    def _fail(self, reason: str) -> None:
        next_url = self._fallbacks[0] if self._fallbacks else ''
        remaining = self._fallbacks[1:] if next_url else []
        tried = self._tried_fallbacks
        self.abort()
        if next_url:
            self._fallbacks = remaining
            self._tried_fallbacks = True
            LOGBUF.write(f'[主题] 当前源下载失败（{reason}），自动切换备用源重试')
            self._send(next_url)
        else:
            self.fail.emit(format_network_error(reason, tried_fallbacks=tried))

    def abort(self) -> None:
        self._fallbacks = []
        self._tried_fallbacks = False
        self._body = bytearray()
        reply, self._reply = self._reply, None
        if reply is not None:
            if not reply.isFinished():
                reply.abort()
            _retire_reply(reply)
