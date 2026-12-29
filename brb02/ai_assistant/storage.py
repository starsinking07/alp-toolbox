# -*- coding: utf-8 -*-
"""Isolated AI Assistant settings and Windows DPAPI encrypted API key storage.

Settings live in %APPDATA%\\Brb02Toolbox\\ai_assistant.json (never config.json),
and the API key lives in %APPDATA%\\Brb02Toolbox\\ai_assistant.key protected by
Windows DPAPI so diagnostics exports and logs can never leak user credentials.
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Iterable
from urllib.parse import urlsplit

SETTINGS_FILENAME = 'ai_assistant.json'
SECRET_FILENAME = 'ai_assistant.key'
_DPAPI_ENTROPY = b'AlpToolbox-AI-Assistant-Key-v1'
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

PROVIDER_PRESETS: tuple[dict[str, object], ...] = (
    {
        'id': 'deepseek',
        'name': 'DeepSeek',
        'base_url': 'https://api.deepseek.com/v1',
        'default_model': 'deepseek-chat',
        'key_required': True,
    },
    {
        'id': 'openai',
        'name': 'OpenAI 官方',
        'base_url': 'https://api.openai.com/v1',
        'default_model': 'gpt-4o-mini',
        'key_required': True,
    },
    {
        'id': 'siliconflow',
        'name': '硅基流动 (SiliconFlow)',
        'base_url': 'https://api.siliconflow.cn/v1',
        'default_model': 'Qwen/Qwen2.5-72B-Instruct',
        'key_required': True,
    },
    {
        'id': 'openrouter',
        'name': 'OpenRouter',
        'base_url': 'https://openrouter.ai/api/v1',
        'default_model': 'openai/gpt-4o-mini',
        'key_required': True,
    },
    {
        'id': 'gemini_compat',
        'name': 'Gemini (OpenAI 兼容)',
        'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai',
        'default_model': 'gemini-2.5-flash',
        'key_required': True,
    },
    {
        'id': 'ollama',
        'name': 'Ollama 本地模型',
        'base_url': 'http://127.0.0.1:11434/v1',
        'default_model': 'qwen2.5:7b',
        'key_required': False,
    },
    {
        'id': 'custom',
        'name': '自定义 OpenAI 兼容接口',
        'base_url': '',
        'default_model': '',
        'key_required': False,
    },
)

_PRESET_BY_ID = {str(item['id']): item for item in PROVIDER_PRESETS}
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})

_SECRET_PATTERNS = (
    re.compile(r'(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}'),
    re.compile(r'(?i)sk-[A-Za-z0-9_\-]{12,}'),
    re.compile(r'AIza[0-9A-Za-z_\-]{20,}'),
    re.compile(r'(?i)(api[_-]?key\s*[:=]\s*["\']?)[^\s"\',;]{8,}'),
)


def _normalize_provider(provider) -> str:
    value = str(provider or '').strip().lower()
    return value if value in _PRESET_BY_ID else 'custom'


def get_preset(provider_id: str) -> dict[str, object]:
    return _PRESET_BY_ID.get(str(provider_id or '').strip(), _PRESET_BY_ID['custom'])


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, bearer tokens, and caller-supplied secrets."""
    result = str(text or '')
    if not result:
        return ''
    for secret in sorted(filter(None, extra_secrets), key=len, reverse=True):
        token = str(secret or '').strip()
        if token:
            result = result.replace(token, '[已脱敏密钥]')
    result = _SECRET_PATTERNS[0].sub(r'\1[已脱敏]', result)
    result = _SECRET_PATTERNS[1].sub('[已脱敏密钥]', result)
    result = _SECRET_PATTERNS[2].sub('[已脱敏密钥]', result)
    result = _SECRET_PATTERNS[3].sub(r'\1[已脱敏]', result)
    return result


def validate_base_url(url: str) -> tuple[bool, str]:
    """Allow HTTPS remote endpoints and HTTP only for loopback local models."""
    raw = str(url or '').strip()
    if not raw:
        return False, '请先填写 API Base URL'
    if len(raw) > 512 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False, 'API 地址包含无效字符或空白'
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False, 'API 地址格式无效'
    if '\\' in raw or '%' in parsed.netloc or parsed.query or parsed.fragment:
        return False, '请填写不含转义主机、查询参数或片段的 API 地址'
    scheme = (parsed.scheme or '').lower()
    host = (parsed.hostname or '').lower()
    if not host:
        return False, 'API 地址缺少有效主机名'
    if parsed.username is not None or parsed.password is not None:
        return False, 'API 地址中禁止内嵌账号或密码'
    try:
        _ = parsed.port
    except ValueError:
        return False, 'API 地址端口无效'
    if parsed.port == 0 or not host.isascii():
        return False, '请使用有效端口和 ASCII 域名'
    if host not in _LOOPBACK_HOSTS:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            # Reject legacy numeric forms that Qt might interpret as IPv4.
            if not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*', host) or (
                host.endswith(('.local', '.localhost', '.internal', '.lan'))
                or re.fullmatch(r'(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*', host)
            ):
                return False, '请使用公网域名或本机回环地址'
        else:
            if not ip.is_global or ip.is_multicast or ip.is_reserved or getattr(ip, 'is_site_local', False):
                return False, '禁止私网、链路本地或保留地址'
    if scheme == 'https':
        return True, ''
    if scheme == 'http' and host in _LOOPBACK_HOSTS:
        return True, ''
    return False, '远程 API 仅支持 HTTPS；仅本地回环地址（127.0.0.1 / localhost）允许 HTTP'


def chat_completions_url(base_url: str) -> str:
    raw = str(base_url or '').strip().rstrip('/')
    if raw.lower().endswith('/chat/completions'):
        return raw
    return f'{raw}/chat/completions'


def is_local_base_url(base_url: str) -> bool:
    host = (urlsplit(str(base_url or '').strip()).hostname or '').lower()
    return host in _LOOPBACK_HOSTS


@dataclass
class AiSettings:
    enabled: bool = False
    provider: str = 'deepseek'
    base_url: str = 'https://api.deepseek.com/v1'
    model: str = 'deepseek-chat'
    share_config: bool = True
    share_logs: bool = False
    temperature: float = 0.3
    timeout_s: int = 60

    def normalize(self) -> 'AiSettings':
        self.enabled = bool(self.enabled)
        self.provider = _normalize_provider(self.provider)
        self.base_url = str(self.base_url or '').strip()[:512]
        self.model = str(self.model or '').strip()[:160]
        self.share_config = bool(self.share_config)
        self.share_logs = bool(self.share_logs)
        try:
            temp = float(self.temperature)
        except (TypeError, ValueError):
            temp = 0.3
        self.temperature = round(max(0.0, min(1.5, temp)), 2)
        try:
            timeout = int(self.timeout_s)
        except (TypeError, ValueError):
            timeout = 60
        self.timeout_s = max(10, min(180, timeout))
        return self


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ('cbData', wintypes.DWORD),
        ('pbData', ctypes.POINTER(ctypes.c_char)),
    ]


def _blob_from_bytes(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array | None]:
    if not data:
        return _DATA_BLOB(0, None), None
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi_protect(plain: bytes) -> bytes:
    if sys.platform != 'win32':
        return plain
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _keep1 = _blob_from_bytes(plain)
    ent_blob, _keep2 = _blob_from_bytes(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        'AlpToolboxAIKey',
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f'DPAPI 加密失败 (code={ctypes.get_last_error()})')
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher: bytes) -> bytes:
    if sys.platform != 'win32':
        return cipher
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _keep1 = _blob_from_bytes(cipher)
    ent_blob, _keep2 = _blob_from_bytes(_DPAPI_ENTROPY)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f'DPAPI 解密失败 (code={ctypes.get_last_error()})')
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def default_storage_dir() -> Path:
    base = os.environ.get('APPDATA') or str(Path.home())
    return Path(base) / 'Brb02Toolbox'


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def credential_scope(settings: AiSettings) -> str:
    if not validate_base_url(settings.base_url)[0]:
        return ''
    url = urlsplit(settings.base_url.strip())
    host = url.hostname.lower()
    if ':' in host:
        host = ipaddress.ip_address(host).compressed
    return json.dumps([_normalize_provider(settings.provider), url.scheme, host, url.port or (
        443 if url.scheme == 'https' else 80)])


def contains_secret(value, secrets) -> bool:
    if isinstance(value, dict):
        return any(contains_secret(k, secrets) or contains_secret(v, secrets) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_secret(v, secrets) for v in value)
    return isinstance(value, str) and redact_secrets(value, secrets) != value


class AiSettingsStore:
    """Persist AI Assistant settings and DPAPI-protected API key in an isolated directory."""

    def __init__(self, base_dir: Path | str | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else default_storage_dir()

    @property
    def settings_path(self) -> Path:
        return self.base_dir / SETTINGS_FILENAME

    @property
    def secret_path(self) -> Path:
        return self.base_dir / SECRET_FILENAME

    def load_settings(self) -> AiSettings:
        settings = AiSettings()
        if not self.settings_path.is_file():
            return settings.normalize()
        try:
            raw = json.loads(self.settings_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return settings.normalize()
        if isinstance(raw, dict):
            for key in asdict(settings):
                if key in raw:
                    setattr(settings, key, raw[key])
        return settings.normalize()

    def save_settings(self, settings: AiSettings) -> AiSettings:
        settings.normalize()
        payload = json.dumps(asdict(settings), ensure_ascii=False, indent=2) + '\n'
        _atomic_write_text(self.settings_path, payload)
        return settings

    _blocked: set[Path] = set()

    @property
    def blocked_path(self) -> Path:
        return self.secret_path.with_suffix('.key.blocked')

    def _blocked_read(self):
        return self.secret_path.absolute() in self._blocked or self.blocked_path.exists()

    def _keys(self) -> dict[str, str]:
        try:
            text = self.secret_path.read_text(encoding='utf-8').strip()
            prefix, encoded = text.split(':', 1)
            if prefix != ('dpapi' if sys.platform == 'win32' else 'plain'):
                raise ValueError('无法识别密钥文件')
            plain = _dpapi_unprotect(base64.b64decode(encoded, validate=True)).decode('utf-8')
            if not plain.startswith('scoped-v2\n'):
                # Old unbound key remains available for redaction only.
                return {'legacy': plain}
            keys = json.loads(plain.split('\n', 1)[1])
            if not isinstance(keys, dict) or not all(isinstance(v, str) for v in keys.values()):
                raise ValueError('密钥文件损坏')
            return keys
        except FileNotFoundError:
            return {}

    def all_secrets(self) -> tuple[str, ...]:
        try:
            return tuple(self._keys().values())
        except (OSError, ValueError):
            return ()

    def save_api_key(self, api_key: str, settings: AiSettings | None = None) -> None:
        token = str(api_key or '').strip()
        if not token:
            ok, err = self.clear_api_key()
            if not ok:
                raise OSError(err)
            return
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
            raise ValueError('API Key 不能包含换行或控制字符')
        if sys.platform != 'win32':
            raise OSError('需要 Windows DPAPI 才能加密保存密钥')
        scope = credential_scope(settings or self.load_settings())
        if not scope:
            raise OSError('请先设置有效的 API 地址')
        try:
            keys = self._keys()
        except ValueError as exc:
            raise OSError('密钥文件无效，请先清除') from exc
        if self._blocked_read():
            raise OSError('上次清除失败，请先重试清除')
        keys[scope] = token
        raw = ('scoped-v2\n' + json.dumps(keys, ensure_ascii=False)).encode('utf-8')
        _atomic_write_text(self.secret_path, 'dpapi:' + base64.b64encode(_dpapi_protect(raw)).decode('ascii') + '\n')

    def load_api_key(self, settings: AiSettings | None = None) -> str:
        if self._blocked_read():
            return ''
        try:
            return self._keys().get(credential_scope(settings or self.load_settings()), '')
        except (OSError, ValueError):
            return ''

    def clear_api_key(self) -> tuple[bool, str]:
        path = self.secret_path.absolute()
        try:
            self.secret_path.unlink(missing_ok=True)
            self.blocked_path.unlink(missing_ok=True)
        except OSError as exc:
            self._blocked.add(path)
            error = redact_secrets(str(exc), self.all_secrets())
            try:
                _atomic_write_text(self.blocked_path, 'blocked')
            except OSError:
                return False, error + '。无法持久停用密钥，请在退出前重试清除'
            return False, error
        self._blocked.discard(path)
        return True, ''

    def has_api_key(self) -> bool:
        return bool(self.load_api_key())

    def masked_api_key(self, settings=None) -> str:
        key = self.load_api_key(settings)
        if not key:
            return ''
        if len(key) <= 8:
            return '*' * len(key)
        return f'{key[:4]}••••{key[-4:]}'
