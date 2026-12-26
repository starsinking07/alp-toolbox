"""Shared BRB02 (3.0.3) and BRB03 (1.1.2) firmware-verified lighting parameter bounds."""
from __future__ import annotations

# 0x12 / 0x13 / 0x14 strip presets indexed by low nibble (1..8).
STRIP_PRESET_SPECS: dict[int, dict] = {
    1: {
        'name': '彩色流动',
        'supports_color_mode': False,
        'supports_rgb': False,
        'force_single_color': False,
        'period_range': None,
    },
    2: {
        'name': '彩色循环',
        'supports_color_mode': False,
        'supports_rgb': False,
        'force_single_color': False,
        'period_range': (5000, 10000, 15000),
    },
    3: {
        'name': '呼吸',
        'supports_color_mode': True,
        'supports_rgb': True,
        'force_single_color': False,
        'period_range': (1000, 3000, 5000),
    },
    4: {
        'name': '常亮',
        'supports_color_mode': False,
        'supports_rgb': True,
        'force_single_color': True,
        'period_range': None,
    },
    5: {
        'name': '闪烁',
        'supports_color_mode': True,
        'supports_rgb': True,
        'force_single_color': False,
        'period_range': (450, 750, 1050),
    },
    6: {
        'name': '响应',
        'supports_color_mode': True,
        'supports_rgb': True,
        'force_single_color': False,
        'period_range': (300, 600, 1000),
    },
    7: {
        'name': '音频律动',
        'supports_color_mode': True,
        'supports_rgb': True,
        'force_single_color': False,
        'period_range': None,
    },
    8: {
        'name': '刷新',
        'supports_color_mode': False,
        'supports_rgb': False,
        'force_single_color': False,
        'period_range': (250, 500, 750),
    },
}

# BRB03 0x17 / 0x18 / 0x29 LOGO decorative lighting modes (0..4).
LOGO_MODE_SPECS: dict[int, dict] = {
    0: {'name': '常亮', 'supports_rgb': True, 'period_range': None},
    1: {'name': '呼吸', 'supports_rgb': True, 'period_range': (500, 3000, 10000)},
    2: {'name': '闪烁', 'supports_rgb': True, 'period_range': (200, 1000, 5000)},
    3: {'name': '响应', 'supports_rgb': True, 'period_range': (200, 1000, 4000)},
    4: {'name': '彩色循环', 'supports_rgb': False, 'period_range': (1000, 5000, 15000)},
}


def strip_spec(mode: int) -> dict:
    """Return firmware bounds for strip effect mode (matches low nibble 1..8)."""
    try:
        key = int(mode) & 0x0F
    except (TypeError, ValueError):
        key = 3
    return STRIP_PRESET_SPECS.get(key, STRIP_PRESET_SPECS[3])


def logo_spec(mode: int) -> dict:
    """Return firmware bounds for BRB03 0x17 LOGO mode (0..4)."""
    try:
        key = int(mode)
    except (TypeError, ValueError):
        key = 0
    return LOGO_MODE_SPECS.get(key, LOGO_MODE_SPECS[0])


def slider_to_period(slider_0_100: int, period_range: tuple[int, int, int] | None, default: int = 3000) -> int:
    """Map 0..100 slider (left=slow/max_ms, right=fast/min_ms) to firmware period ms."""
    if not period_range:
        return int(default)
    lo, _default, hi = period_range
    if hi <= lo:
        return int(lo)
    val = max(0, min(100, int(slider_0_100)))
    return int(round(hi - (hi - lo) * (val / 100.0)))


def period_to_slider(period_ms: int, period_range: tuple[int, int, int] | None) -> int:
    """Inverse of slider_to_period: map firmware period ms back to 0..100."""
    if not period_range:
        return 50
    lo, _default, hi = period_range
    if hi <= lo:
        return 50
    clamped = max(lo, min(hi, int(period_ms)))
    return int(round((hi - clamped) * 100.0 / (hi - lo)))
