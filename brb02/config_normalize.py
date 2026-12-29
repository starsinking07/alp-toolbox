# -*- coding: utf-8 -*-
"""Config defaults, onboard curve validation, and Config._normalize() implementation."""
from __future__ import annotations

import math
import re

from .brb03_cooling import is_curve_plan

DEFAULT_PRESETS = {
    '低噪': 1100,
    '平衡': 1600,
    '强效': 2100,
    '超频': 4000,
    '极限': 4800,
}

DEFAULT_CURVE = [(40, 1000), (55, 1500), (70, 2100), (85, 2800)]

DEFAULT_OVERLAY_ITEMS = ['fps', 'cpu_load', 'cpu_temp', 'gpu_load', 'gpu_temp', 'fan_rpm']
ALL_OVERLAY_ITEMS = (
    'fps', 'cpu_load', 'cpu_temp', 'cpu_power',
    'gpu_load', 'gpu_temp', 'gpu_power',
    'ram', 'vram', 'fan_rpm',
)

_THEME_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')


def valid_theme_id(value: object) -> bool:
    return isinstance(value, str) and _THEME_ID.fullmatch(value) is not None


ONBOARD_DEFAULT = ((35, 1000), (55, 1800), (70, 3000), (85, 4200))


def onboard_points(points):
    if not isinstance(points, (list, tuple)) or len(points) != 4:
        raise ValueError('需要四个锚点')
    result = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError('锚点需要温度和转速')
        t, rpm = point
        if (type(t) is not int or type(rpm) is not int or
                not 0 <= t <= 110 or not 0 <= rpm <= 4800 or
                (result and (t <= result[-1][0] or rpm < result[-1][1]))):
            raise ValueError('温度须在 0–110°C 严格递增，转速须在 0–4800 RPM 非递减')
        result.append([t, rpm])
    return result


def estimate_onboard(points, temp):
    if temp <= points[0][0]:
        return points[0][1]
    for (a, x), (b, y) in zip(points, points[1:]):
        if temp <= b:
            return round(x + (y - x) * (temp - a) / (b - a))
    return points[-1][1]


def button_onboard_default(index):
    return [[t, rpm + index * 400] for t, rpm in DEFAULT_CURVE]


def _clamp(v, lo, hi, dflt):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError, OverflowError):
        return dflt


def _san_curve(c):
    pts = []
    for p in (c if isinstance(c, list) else []):
        if not isinstance(p, (list, tuple)) or len(p) < 2:
            continue
        try:
            pts.append([int(p[0]), int(p[1])])
        except (TypeError, ValueError, OverflowError):
            continue
    pts.sort(key=lambda p: p[0])
    out, last_r = [], 0
    for t, r in pts:
        t = max(0, min(110, t))
        r = max(0, min(4800, r))
        if r < last_r:
            r = last_r                      # 转速非递减 (曲线红线)
        if out and t == out[-1][0]:
            out[-1][1] = r
        else:
            out.append([t, r])
        last_r = r
    return out or [list(x) for x in DEFAULT_CURVE]


def _temperature(value, low, high, default):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, number)) if math.isfinite(number) else default


def normalize_config(cfg) -> None:
    """旧配置/手改 JSON 的容错归一: 非法值回默认, 结构修正 (防延迟爆炸)。"""
    try:
        cfg.brb02_onboard_curve = onboard_points(cfg.brb02_onboard_curve)
    except ValueError:
        cfg.brb02_onboard_curve = onboard_points(ONBOARD_DEFAULT)
    if cfg.brb02_onboard_curve_source not in ('cpu', 'gpu'):
        cfg.brb02_onboard_curve_source = 'cpu'
    if type(cfg.brb02_onboard_curve_level) is not int or cfg.brb02_onboard_curve_level not in range(1, 5):
        cfg.brb02_onboard_curve_level = 4
    if cfg.brb02_smart_engine not in ('host', 'onboard'):
        cfg.brb02_smart_engine = 'onboard'
    profiles = {}
    if isinstance(cfg.brb02_onboard_curve_profiles, dict):
        for name, data in cfg.brb02_onboard_curve_profiles.items():
            if (not isinstance(name, str) or not name or name != name.strip()
                    or not name.isprintable() or not isinstance(data, dict)):
                continue
            level, source = data.get('level'), data.get('source')
            if type(level) is not int or level not in range(1, 5) or source not in ('cpu', 'gpu'):
                continue
            try:
                points = onboard_points(data.get('points'))
            except ValueError:
                continue
            profiles[name] = dict(points=points, level=level, source=source)
    cfg.brb02_onboard_curve_profiles = profiles
    if (not isinstance(cfg.brb02_onboard_curve_active, str)
            or cfg.brb02_onboard_curve_active not in profiles):
        cfg.brb02_onboard_curve_active = '默认'
    cfg.brb02_onboard_curve_enabled = cfg.brb02_onboard_curve_enabled is True
    if cfg.brb02_onboard_curve_enabled:
        cfg.curve_enabled = cfg.button_follow_enabled = cfg.tec_auto_enabled = False

    cfg.fixed_rpm = _clamp(cfg.fixed_rpm, 0, 4800, 1200)
    cfg.pre_curve_rpm = _clamp(cfg.pre_curve_rpm, 0, 4800, 0)
    cfg.autostart_minimized = bool(cfg.autostart_minimized)
    cfg.tray_close_notice = cfg.tray_close_notice is True
    cfg.smooth_temperature_display = cfg.smooth_temperature_display is not False
    cfg.brb03_fan_percent = cfg.brb03_fan_percent is True
    if not is_curve_plan(cfg.brb03_curve_plan):
        cfg.brb03_curve_plan = []
    if cfg.appearance_accent not in ('default', 'blue', 'teal', 'violet', 'orange'):
        cfg.appearance_accent = 'default'
    if cfg.appearance_card_style not in ('solid', 'soft', 'liquid'):
        cfg.appearance_card_style = 'solid'
    if not isinstance(cfg.appearance_background, str):
        cfg.appearance_background = ''
    cfg.appearance_background_blur = _clamp(cfg.appearance_background_blur, 0, 24, 0)
    cfg.appearance_soft_opacity = _clamp(cfg.appearance_soft_opacity, 0, 100, 80)
    cfg.appearance_liquid_opacity = _clamp(cfg.appearance_liquid_opacity, 0, 100, 28)
    if not valid_theme_id(cfg.appearance_theme_id):
        cfg.appearance_theme_id = ''
    overrides = {}
    if isinstance(cfg.appearance_theme_overrides, dict):
        for theme_id, values in cfg.appearance_theme_overrides.items():
            if not valid_theme_id(theme_id) or not isinstance(values, dict):
                continue
            cleaned = {name: max(0, min(limit, values[name]))
                       for name, limit in (('blur', 24), ('opacity', 100))
                       if type(values.get(name)) is int}
            if cleaned:
                overrides[theme_id] = cleaned
    cfg.appearance_theme_overrides = overrides
    cfg.page_motion_preview = bool(cfg.page_motion_preview)
    cfg.motion_fast_mode = bool(cfg.motion_fast_mode)
    if cfg.rpm_trim_mode not in ('off', 'fixed', 'loop'):
        cfg.rpm_trim_mode = 'off'
    cfg.rpm_trim_offset = _clamp(cfg.rpm_trim_offset, -400, 400, -200)
    cfg.rpm_trim_limit = _clamp(cfg.rpm_trim_limit, 0, 800, 400)
    if cfg.audio_sens not in ('high', 'medium', 'low'):
        cfg.audio_sens = 'medium'

    cfg.curve = _san_curve(cfg.curve)
    if not isinstance(cfg.curve_profiles, dict):
        cfg.curve_profiles = {}
    cfg.curve_profiles = {str(k): _san_curve(v) for k, v in cfg.curve_profiles.items()}
    if not isinstance(cfg.curve_active, str) or not cfg.curve_active:
        cfg.curve_active = '默认'

    # 物理按键控制模式: 固定 4 档 (LV1-4); 曲线走 _san_curve ⇒ 转速非递减 (曲线红线,
    # 非法锚点会写坏设备 flash 导致开机循环, 这里必须拦)
    if not isinstance(cfg.button_profiles, list):
        cfg.button_profiles = []
    while len(cfg.button_profiles) < 4:
        cfg.button_profiles.append({})
    _bp = []
    for _p in cfg.button_profiles[:4]:
        _p = _p if isinstance(_p, dict) else {}
        _m = _p.get('mode')
        try:
            onboard = onboard_points(_p.get('onboard_curve'))
        except ValueError:
            onboard = button_onboard_default(len(_bp))
        _bp.append({
            'onboard_curve': onboard,
            'onboard_source': 'gpu' if _p.get('onboard_source') == 'gpu' else 'cpu',
            'mode': _m if _m in ('fixed', 'onboard_curve', 'curve') else 'fixed',
            'rpm': _clamp(_p.get('rpm'), 0, 4800, 1200),
            'curve': _san_curve(_p.get('curve')),
        })
    cfg.button_profiles = _bp
    if not isinstance(cfg.button_follow_enabled, bool):
        cfg.button_follow_enabled = bool(cfg.button_follow_enabled)

    raw_thr = cfg.tec_thresholds if isinstance(cfg.tec_thresholds, list) else []
    vals = [_clamp(v, 30, 100, d) for v, d in zip(raw_thr, (55, 65, 75))]
    while len(vals) < 3:
        vals.append(55 + 10 * len(vals))
    cfg.tec_thresholds = sorted(vals[:3])
    try:
        cfg.tec_hysteresis = max(0.5, min(10.0, float(cfg.tec_hysteresis)))
    except (TypeError, ValueError):
        cfg.tec_hysteresis = 2.0

    cfg.start_stop_off_below = _temperature(cfg.start_stop_off_below, 30, 80, 45.0)
    cfg.start_stop_on_above = max(
        cfg.start_stop_off_below + 2,
        _temperature(cfg.start_stop_on_above, 35, 90, 50.0),
    )
    cfg.temp_wall_enabled = bool(cfg.temp_wall_enabled)
    cfg.temp_wall_temp = _temperature(cfg.temp_wall_temp, 70.0, 100.0, 92.0)
    if cfg.temp_smoothing not in (1, 2, 3, 5, 10):
        cfg.temp_smoothing = 3
    if cfg.learning_bias not in ('balanced', 'cooling', 'quiet'):
        cfg.learning_bias = 'balanced'
    if not isinstance(cfg.learning_offsets, list):
        cfg.learning_offsets = []
    profiles_s = cfg.scene_profiles if isinstance(cfg.scene_profiles, list) else []
    cfg.scene_profiles = []
    for index in range(4):
        if index < len(profiles_s) and isinstance(profiles_s[index], dict):
            cfg.scene_profiles.append(profiles_s[index])
        else:
            cfg.scene_profiles.append({
                'name': f'配置{chr(65 + index)}',
                'enabled': False, 'rpm': 0, 'scheme': '', 'light_mode': -1,
                'processes': [],
            })
    # 灯效模式语义迁移 (v0.1.9): 旧配置里 0x06/0x08 的"响应/刷新"标反了,
    # 场景方案存的 light_mode 若是 6 或 8 需互换一次 (仅此一次, 用版本号兜住)。
    try:
        if int(getattr(cfg, 'light_mode_enc', 1) or 1) < 2:
            _swap = {6: 8, 8: 6}
            for _p in cfg.scene_profiles:
                if not isinstance(_p, dict):
                    continue
                try:
                    _lm = int(_p.get('light_mode', -1))
                except (TypeError, ValueError):
                    continue
                if _lm in _swap:
                    _p['light_mode'] = _swap[_lm]
            cfg.light_mode_enc = 2
    except Exception:
        pass
    if not isinstance(cfg.presets, dict):
        cfg.presets = {}
    if cfg.conn_type not in ('usb', 'ble'):
        cfg.conn_type = 'usb'
    grm = str(getattr(cfg, 'gpu_read_mode', 'auto')).strip().lower()
    cfg.gpu_read_mode = grm if grm in ('auto', 'always', 'never') else 'auto'
    csrc = str(getattr(cfg, 'curve_source', 'auto')).strip().lower()
    cfg.curve_source = csrc if csrc in ('auto', 'cpu', 'gpu') else 'auto'
    if cfg.gpu_read_mode == 'never' and cfg.curve_source == 'gpu':
        cfg.curve_source = 'cpu'
    if cfg.image_fit not in ('stretch', 'cover'):
        cfg.image_fit = 'stretch'
    if cfg.screen_mode not in ('card', 'custom'):
        cfg.screen_mode = 'card'
    cfg.screen_param_push = bool(getattr(cfg, 'screen_param_push', True))
    if cfg.titlebar_btn not in ('thin', 'normal'):
        cfg.titlebar_btn = 'thin'
    # 性能浮窗字段归一化
    cfg.overlay_enabled = bool(cfg.overlay_enabled)
    if cfg.overlay_preset not in ('top_left', 'top_right', 'bottom_left', 'bottom_right', 'custom'):
        cfg.overlay_preset = 'top_right'
    cfg.overlay_x_pct = _clamp(cfg.overlay_x_pct, 0, 100, 100)
    cfg.overlay_y_pct = _clamp(cfg.overlay_y_pct, 0, 100, 0)
    if cfg.overlay_layout not in ('linear', 'dual', 'compact'):
        cfg.overlay_layout = 'linear'
    cfg.overlay_bg_opacity = _clamp(cfg.overlay_bg_opacity, 0, 100, 50)
    if cfg.overlay_font_size not in ('small', 'normal', 'large'):
        cfg.overlay_font_size = 'normal'
    if cfg.overlay_font_color not in ('white', 'lightgray', 'green', 'blue', 'orange', 'custom'):
        cfg.overlay_font_color = 'white'
    if not isinstance(cfg.overlay_custom_color, str) or not cfg.overlay_custom_color.startswith('#'):
        cfg.overlay_custom_color = '#00ffcc'
    if not isinstance(cfg.overlay_items, list):
        cfg.overlay_items = list(DEFAULT_OVERLAY_ITEMS)
    else:
        valid_items = [str(k) for k in cfg.overlay_items if str(k) in ALL_OVERLAY_ITEMS]
        seen_it = set()
        ordered = []
        for k in ALL_OVERLAY_ITEMS:
            if k in valid_items and k not in seen_it:
                seen_it.add(k)
                ordered.append(k)
        cfg.overlay_items = ordered
    cfg.overlay_game_only = bool(cfg.overlay_game_only)
    cfg.fps_game_only = bool(cfg.fps_game_only)
    for attr in ('overlay_game_processes', 'fps_game_processes'):
        raw_names = getattr(cfg, attr, [])
        if not isinstance(raw_names, list):
            raw_names = []
        setattr(cfg, attr, list(dict.fromkeys(
            name.strip().lower() for name in raw_names
            if isinstance(name, str) and name.strip())))
    cfg.sleep_quiet_enabled = bool(cfg.sleep_quiet_enabled)
    cfg.sleep_rgb_off = bool(cfg.sleep_rgb_off)
    from brb02.github_mirror import normalize_mirror_mode, validate_mirror_prefix
    cfg.github_mirror = normalize_mirror_mode(getattr(cfg, 'github_mirror', 'direct'))
    cfg.github_mirror_custom = validate_mirror_prefix(getattr(cfg, 'github_mirror_custom', ''))
    r_min = _clamp(getattr(cfg, 'resonance_avoid_min', 0), 0, 4800, 0)
    r_max = _clamp(getattr(cfg, 'resonance_avoid_max', 0), 0, 4800, 0)
    if r_min <= 0 or r_max <= 0:
        cfg.resonance_avoid_min = 0
        cfg.resonance_avoid_max = 0
    else:
        r_min = max(1000, min(4750, r_min))
        r_max = max(r_min + 50, min(4800, r_max))
        cfg.resonance_avoid_min = r_min
        cfg.resonance_avoid_max = r_max
    from brb02.brb03_profiles import (
        normalize_brb03_fixed_presets, normalize_brb03_points,
        normalize_brb03_profiles, normalize_brb03_source,
    )
    cfg.brb03_curve_profiles = normalize_brb03_profiles(getattr(cfg, 'brb03_curve_profiles', {}))
    active_3 = str(getattr(cfg, 'brb03_curve_active', '默认') or '默认').strip()
    if active_3 != '默认' and active_3 not in cfg.brb03_curve_profiles:
        active_3 = '默认'
    cfg.brb03_curve_active = active_3
    cfg.brb03_default_curve = normalize_brb03_points(getattr(cfg, 'brb03_default_curve', None))
    cfg.brb03_default_curve_source = normalize_brb03_source(getattr(cfg, 'brb03_default_curve_source', 0))
    cfg.brb03_fixed_presets = normalize_brb03_fixed_presets(getattr(cfg, 'brb03_fixed_presets', None))
    cfg.brb03_last_fixed_gear = _clamp(getattr(cfg, 'brb03_last_fixed_gear', 2), 1, 3, 2)
