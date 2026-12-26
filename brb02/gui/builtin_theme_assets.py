"""Empty built-in theme asset registry (themes are downloaded on demand from alp-toolbox-plugins)."""
from __future__ import annotations

from types import MappingProxyType

BUILTIN_THEME_ASSETS = MappingProxyType({})


def get_builtin_asset_bytes(key: str) -> bytes:
    """Return embedded bytes for a builtin:// asset key, or empty bytes when none are bundled."""
    return b''
