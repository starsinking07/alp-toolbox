"""QtNetwork catalog fetcher and installer launcher for in-app extensions."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import subprocess
import sys

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from brb02.logbuf import LOGBUF
from brb02.overlay_extension import (
    PLUGINS_CATALOG_URL,
    parse_plugin_catalog,
    resolve_plugins_url,
)

USER_AGENT = 'Alp-Toolbox-Extensions'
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


class PluginCatalogFetcher(QObject):
    """Fetch official catalog.json asynchronously with optional GitHub mirror fallback."""

    done = Signal(list)
    fail = Signal(str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._nam = QNetworkAccessManager(self)
        self._nam.setTransferTimeout(12000)
        self._reply: QNetworkReply | None = None
        self._seq = 0
        self._fallback_url = ''

    def abort(self) -> None:
        self._seq += 1
        self._fallback_url = ''
        reply, self._reply = self._reply, None
        if reply is not None:
            reply.abort()
            reply.deleteLater()

    def fetch(self, *, mirror: str = 'direct', mirror_custom: str = '') -> None:
        self.abort()
        seq = self._seq
        target = resolve_plugins_url(PLUGINS_CATALOG_URL, mirror=mirror, mirror_custom=mirror_custom)
        self._fallback_url = PLUGINS_CATALOG_URL if target != PLUGINS_CATALOG_URL else ''
        self._send(target, seq)

    def _send(self, url: str, seq: int) -> None:
        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(b'Accept', b'application/json')
        req.setRawHeader(b'User-Agent', USER_AGENT.encode('ascii'))
        req.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.NoLessSafeRedirectPolicy)
        reply = self._nam.get(req)
        self._reply = reply
        reply.finished.connect(lambda s=seq, r=reply: self._on_finished(s, r))

    def _on_finished(self, seq: int, reply: QNetworkReply) -> None:
        if seq != self._seq:
            reply.deleteLater()
            return
        self._reply = None
        err = reply.error()
        err_text = reply.errorString()
        body = bytes(reply.readAll()) if err == QNetworkReply.NoError else b''
        reply.deleteLater()
        if err != QNetworkReply.NoError:
            if self._fallback_url:
                direct, self._fallback_url = self._fallback_url, ''
                LOGBUF.write(f'[扩展] 镜像获取目录失败 ({err_text})，已回退 GitHub 直连')
                self._send(direct, seq)
                return
            self.fail.emit(err_text or '网络请求失败')
            return
        try:
            plugins = parse_plugin_catalog(body)
        except ValueError as exc:
            if self._fallback_url:
                direct, self._fallback_url = self._fallback_url, ''
                LOGBUF.write(f'[扩展] 镜像目录解析异常 ({exc})，已回退 GitHub 直连')
                self._send(direct, seq)
                return
            self.fail.emit(f'扩展目录解析失败: {exc}')
            return
        self._fallback_url = ''
        self.done.emit(plugins)
