"""GitHub mirror & download acceleration helpers (HTTPS-only, with safe fallback)."""
from __future__ import annotations

from urllib.parse import urlsplit

MIRROR_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ('direct', '直连 GitHub（默认）', ''),
    ('ghfast', 'ghfast.top 镜像加速', 'https://ghfast.top/'),
    ('ghproxy_net', 'gh-proxy.net 镜像加速', 'https://gh-proxy.net/'),
    ('custom', '自定义 HTTPS 镜像前缀', ''),
)

MIRROR_PRESETS: dict[str, str] = {mode: prefix for mode, _label, prefix in MIRROR_OPTIONS}
MIRROR_MODES: tuple[str, ...] = tuple(mode for mode, _label, _prefix in MIRROR_OPTIONS)
GITHUB_PROXY_HOSTS: frozenset[str] = frozenset({
    'github.com',
    'raw.githubusercontent.com',
    'objects.githubusercontent.com',
    'release-assets.githubusercontent.com',
})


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
    """Return the normalized HTTPS proxy prefix for a mirror mode, or '' for direct."""
    normalized = str(mode or 'direct').strip().lower()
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
    """Rewrite eligible GitHub HTTPS URLs through the selected mirror prefix."""
    if not isinstance(url, str):
        return url
    prefix = resolve_mirror_prefix(mode, custom_prefix)
    if not prefix or url.startswith(prefix):
        return url
    parsed = urlsplit(url)
    if parsed.scheme.lower() != 'https':
        return url
    host = (parsed.hostname or '').lower()
    allowed_hosts = GITHUB_PROXY_HOSTS | ({'api.github.com'} if allow_api else set())
    if host not in allowed_hosts:
        return url
    return f'{prefix}{url}'
