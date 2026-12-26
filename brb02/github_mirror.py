"""GitHub mirror & download acceleration helpers (HTTPS-only, with safe fallback)."""
from __future__ import annotations

from urllib.parse import urlsplit

MIRROR_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ('direct', '直连 GitHub（默认，失败自动切换加速源）', ''),
    ('jsdelivr', 'jsDelivr CDN 加速（目录与主题推荐）', ''),
    ('ghfast', 'ghfast.top 镜像加速', 'https://ghfast.top/'),
    ('custom', '自定义 HTTPS 镜像前缀', ''),
)

MIRROR_PRESETS: dict[str, str] = {mode: prefix for mode, _label, prefix in MIRROR_OPTIONS}
MIRROR_MODES: tuple[str, ...] = tuple(mode for mode, _label, _prefix in MIRROR_OPTIONS)
LEGACY_MIRROR_MAP: dict[str, str] = {
    'ghproxy_net': 'ghfast',
}
GITHUB_PROXY_HOSTS: frozenset[str] = frozenset({
    'github.com',
    'raw.githubusercontent.com',
    'objects.githubusercontent.com',
    'release-assets.githubusercontent.com',
})


def normalize_mirror_mode(mode: str = 'direct') -> str:
    """Normalize a configured mirror mode and migrate deprecated presets safely."""
    normalized = str(mode or 'direct').strip().lower()
    normalized = LEGACY_MIRROR_MAP.get(normalized, normalized)
    return normalized if normalized in MIRROR_MODES else 'direct'


def github_raw_to_jsdelivr(url: str) -> str:
    """Convert an eligible HTTPS GitHub raw file URL to cdn.jsdelivr.net, or '' if unsupported."""
    if not isinstance(url, str):
        return ''
    raw = url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return ''
    if any(ch in raw for ch in ('@', '?', '#', '\\')):
        return ''
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != 'https' or parsed.username is not None or parsed.password is not None:
        return ''
    try:
        port = parsed.port
    except ValueError:
        return ''
    if port is not None and port != 443:
        return ''
    host = (parsed.hostname or '').lower()
    segments = [seg for seg in (parsed.path or '').split('/') if seg]
    if any(seg in ('.', '..') for seg in segments):
        return ''
    if host == 'raw.githubusercontent.com':
        if len(segments) < 4:
            return ''
        owner, repo, branch = segments[0], segments[1], segments[2]
        file_parts = segments[3:]
    elif host == 'github.com':
        if len(segments) < 5 or segments[2] != 'raw':
            return ''
        owner, repo, branch = segments[0], segments[1], segments[3]
        file_parts = segments[4:]
    else:
        return ''
    if branch == 'refs':
        return ''
    if not owner or not repo or not branch or not file_parts:
        return ''
    rel_path = '/'.join(file_parts)
    return f'https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{rel_path}'


def validate_mirror_prefix(prefix: str) -> str:
    """Validate and normalize a custom HTTPS mirror prefix; return '' when invalid."""
    if not isinstance(prefix, str):
        return ''
    raw = prefix.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return ''
    if any(ch in raw for ch in ('@', '?', '#', '\\')):
        return ''
    parsed = urlsplit(raw)
    if parsed.scheme.lower() != 'https' or not parsed.netloc:
        return ''
    if parsed.username is not None or parsed.password is not None:
        return ''
    try:
        port = parsed.port
    except ValueError:
        return ''
    if port is not None and not 1 <= port <= 65535:
        return ''
    host = (parsed.hostname or '').strip()
    if not host or any(ch.isspace() for ch in host):
        return ''
    path = parsed.path or '/'
    if '..' in path.split('/'):
        return ''
    if not path.endswith('/'):
        path = f'{path}/'
    return f'https://{parsed.netloc}{path}'


def resolve_mirror_prefix(mode: str = 'direct', custom_prefix: str = '') -> str:
    """Return the normalized HTTPS proxy prefix for a mirror mode, or '' for direct/CDN."""
    normalized = normalize_mirror_mode(mode)
    if normalized == 'custom':
        return validate_mirror_prefix(custom_prefix)
    return MIRROR_PRESETS.get(normalized, '')


def rewrite_github_url(
    url: str,
    mode: str = 'direct',
    custom_prefix: str = '',
    *,
    allow_api: bool = False,
) -> str:
    """Rewrite eligible GitHub HTTPS URLs through the selected mirror or CDN."""
    if not isinstance(url, str):
        return url
    normalized = normalize_mirror_mode(mode)
    if normalized == 'jsdelivr':
        return github_raw_to_jsdelivr(url) or url
    prefix = resolve_mirror_prefix(normalized, custom_prefix)
    if not prefix or url.startswith(prefix):
        return url
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        return url
    if (parsed.scheme.lower() != 'https' or parsed.username is not None or parsed.password is not None
            or (port is not None and port != 443) or parsed.query or parsed.fragment):
        return url
    host = (parsed.hostname or '').lower()
    allowed_hosts = GITHUB_PROXY_HOSTS | ({'api.github.com'} if allow_api else set())
    if host not in allowed_hosts:
        return url
    return f'{prefix}{url}'


def build_github_candidate_urls(
    url: str,
    mode: str = 'direct',
    custom_prefix: str = '',
    *,
    allow_api: bool = False,
    allow_third_party_fallback: bool = True,
) -> list[str]:
    """Return an ordered, deduplicated list of HTTPS candidate URLs with safe fallbacks.

    Set ``allow_third_party_fallback=False`` for downloads without an independent integrity check
    so default ``direct`` users are never silently routed through a third-party mirror.
    """
    if not isinstance(url, str) or not url:
        return []
    normalized = normalize_mirror_mode(mode)
    primary = rewrite_github_url(url, normalized, custom_prefix, allow_api=allow_api)
    candidates: list[str] = [primary]

    def _push(candidate: str) -> None:
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    # Always keep direct GitHub immediately after any primary mirror so VPN users and
    # mirror->direct fallback paths recover on the very next hop.
    if primary != url:
        _push(url)

    if not allow_third_party_fallback:
        return candidates

    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        return candidates
    if (parsed.scheme.lower() != 'https' or parsed.username is not None or parsed.password is not None
            or (port is not None and port != 443) or parsed.query or parsed.fragment):
        return candidates
    host = (parsed.hostname or '').lower()
    allowed_hosts = GITHUB_PROXY_HOSTS | ({'api.github.com'} if allow_api else set())
    if host in allowed_hosts:
        _push(github_raw_to_jsdelivr(url))
        _push(rewrite_github_url(url, 'ghfast', allow_api=allow_api))
    return candidates


def format_network_error(err_text: str, *, tried_fallbacks: bool = False) -> str:
    """Format raw QtNetwork error strings into readable Chinese guidance while keeping key info."""
    raw = str(err_text or '').strip()
    if not raw:
        return '网络请求失败，请检查网络连接或代理设置'
    low = raw.lower()
    suffix = '，已自动尝试备用加速源仍未连通；请检查代理/VPN 或在系统设置切换 GitHub 加速' if tried_fallbacks else '；请检查代理/VPN 或在系统设置切换 GitHub 加速'
    if 'connection closed' in low or 'remote host closed' in low:
        return f'网络连接被重置（Connection closed）{suffix}'
    if 'timed out' in low or 'timeout' in low:
        return f'网络请求超时{suffix}'
    if 'operation canceled' in low:
        return f'请求超时或已取消{suffix}'
    if 'host' in low and 'not found' in low:
        return f'域名解析失败{suffix}'
    if 'ssl' in low or 'tls' in low or 'handshake' in low:
        return f'TLS 安全连接失败（{raw}）{suffix}'
    if 'insecure redirect' in low:
        return f'镜像源发生不安全的 HTTP 跳转已被拦截{suffix}'
    if 'connection refused' in low:
        return f'连接被拒绝，请检查本地代理/VPN 端口是否正常{suffix}'
    return raw
