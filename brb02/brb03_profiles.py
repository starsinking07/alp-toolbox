"""Pure BRB03 profile, fixed-preset, resonance-band and ALP1 share-code helpers."""
from __future__ import annotations

from .brb03_cooling import PLAN_TEMPERATURES, _interpolate_rpm, fit_device_curve, is_curve_plan
from .brb03_protocol import MAX_RPM, MIN_RPM, cooling_curve
from .curve_share import avoid_resonance_band, decode_curve_code, encode_curve_code

DEFAULT_BRB03_CURVE = [[20, 1400], [45, 2000], [65, 2800], [80, 3600]]
DEFAULT_BRB03_CURVE_SOURCE = 0
DEFAULT_BRB03_FIXED_PRESETS = {'1': 1600, '2': 2400, '3': 3400}
MAX_TEMP = 110


def normalize_brb03_source(source) -> int:
    try:
        return 1 if int(source) == 1 else 0
    except (TypeError, ValueError):
        return 0


def _clean_pairs(points) -> list[list[int]]:
    cleaned: list[list[int]] = []
    for pt in points or ():
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            continue
        try:
            t = max(0, min(MAX_TEMP, int(round(float(pt[0])))))
            r = max(MIN_RPM, min(MAX_RPM, int(round(float(pt[1])))))
        except (TypeError, ValueError):
            continue
        cleaned.append([t, r])
    if not cleaned:
        return []
    cleaned.sort(key=lambda item: (item[0], item[1]))
    dedup: list[list[int]] = []
    for t, r in cleaned:
        if dedup and t <= dedup[-1][0]:
            dedup[-1][1] = max(dedup[-1][1], r)
        else:
            dedup.append([t, r])
    for idx in range(1, len(dedup)):
        if dedup[idx][1] < dedup[idx - 1][1]:
            dedup[idx][1] = dedup[idx - 1][1]
    return dedup


def normalize_brb03_points(points) -> list[list[int]]:
    """Normalize arbitrary curve points into 4 valid monotonic BRB03 anchors."""
    cleaned = _clean_pairs(points)
    if len(cleaned) == 4:
        try:
            cooling_curve(0, cleaned, gear=4)
            return cleaned
        except ValueError:
            pass
    if len(cleaned) >= 2:
        sampled = [_interpolate_rpm(cleaned, t) for t in PLAN_TEMPERATURES]
        try:
            fitted, _err = fit_device_curve(sampled)
            cooling_curve(0, fitted, gear=4)
            return [[int(t), int(r)] for t, r in fitted]
        except ValueError:
            pass
    elif len(cleaned) == 1:
        r = cleaned[0][1]
        return [[20, r], [45, r], [65, r], [80, r]]
    return [list(pt) for pt in DEFAULT_BRB03_CURVE]


def normalize_brb03_profiles(raw) -> dict[str, dict]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for name, entry in raw.items():
        clean_name = str(name or '').strip()
        if not clean_name or clean_name == '默认' or not isinstance(entry, dict):
            continue
        pts = normalize_brb03_points(entry.get('points'))
        src = normalize_brb03_source(entry.get('source', 0))
        plan = entry.get('plan')
        clean_plan = [int(x) for x in plan] if isinstance(plan, list) else []
        out[clean_name[:24]] = {
            'points': pts,
            'source': src,
            'plan': clean_plan,
        }
    return out


def normalize_brb03_fixed_presets(raw) -> dict[str, int]:
    out = dict(DEFAULT_BRB03_FIXED_PRESETS)
    if not isinstance(raw, dict):
        return out
    for gear in ('1', '2', '3'):
        val = raw.get(gear)
        if val is None and gear.isdigit():
            val = raw.get(int(gear))
        try:
            rpm = int(val)
        except (TypeError, ValueError):
            continue
        if MIN_RPM <= rpm <= MAX_RPM:
            out[gear] = rpm
    return out


def list_brb03_profile_names(cfg) -> list[str]:
    profiles = getattr(cfg, 'brb03_curve_profiles', None) or {}
    custom = sorted(str(k) for k in profiles.keys() if str(k).strip() and str(k) != '默认')
    return ['默认', *custom]


def resolve_brb03_curve_profile(cfg, name: str | None = None) -> tuple[list[list[int]], int]:
    active = str(name if name is not None else getattr(cfg, 'brb03_curve_active', '默认') or '默认')
    profiles = getattr(cfg, 'brb03_curve_profiles', None) or {}
    if active != '默认' and active in profiles:
        entry = profiles[active]
        return (
            normalize_brb03_points(entry.get('points')),
            normalize_brb03_source(entry.get('source', 0)),
        )
    return (
        normalize_brb03_points(getattr(cfg, 'brb03_default_curve', DEFAULT_BRB03_CURVE)),
        normalize_brb03_source(getattr(cfg, 'brb03_default_curve_source', 0)),
    )


def resolve_brb03_curve_plan(cfg, name: str | None = None) -> list[int]:
    active = str(name if name is not None else getattr(cfg, 'brb03_curve_active', '默认') or '默认')
    profiles = getattr(cfg, 'brb03_curve_profiles', None) or {}
    if active != '默认' and active in profiles:
        plan = profiles[active].get('plan')
        return [int(x) for x in plan] if is_curve_plan(plan) else []
    plan = getattr(cfg, 'brb03_curve_plan', None)
    return [int(x) for x in plan] if is_curve_plan(plan) else []


def save_brb03_profile(cfg, name: str, points, source: int, plan=None) -> str:
    clean_name = str(name or '').strip()[:24] or '默认'
    pts = normalize_brb03_points(points)
    src = normalize_brb03_source(source)
    if clean_name == '默认':
        cfg.brb03_default_curve = [list(pt) for pt in pts]
        cfg.brb03_default_curve_source = src
        if plan is not None:
            cfg.brb03_curve_plan = [int(x) for x in plan] if is_curve_plan(plan) else []
        cfg.brb03_curve_active = '默认'
    else:
        profiles = dict(getattr(cfg, 'brb03_curve_profiles', None) or {})
        profiles[clean_name] = {
            'points': [list(pt) for pt in pts],
            'source': src,
            'plan': [int(x) for x in plan] if is_curve_plan(plan) else [],
        }
        cfg.brb03_curve_profiles = profiles
        cfg.brb03_curve_active = clean_name
    if hasattr(cfg, 'save'):
        cfg.save()
    return clean_name


def delete_brb03_profile(cfg, name: str) -> bool:
    clean_name = str(name or '').strip()
    if not clean_name or clean_name == '默认':
        return False
    profiles = dict(getattr(cfg, 'brb03_curve_profiles', None) or {})
    if clean_name not in profiles:
        return False
    del profiles[clean_name]
    cfg.brb03_curve_profiles = profiles
    if getattr(cfg, 'brb03_curve_active', '默认') == clean_name:
        cfg.brb03_curve_active = '默认'
    if hasattr(cfg, 'save'):
        cfg.save()
    return True


def resolve_brb03_fixed_rpm(cfg, gear: int, last_cooling: dict | None = None) -> int:
    try:
        g = int(gear)
    except (TypeError, ValueError):
        g = 2
    if g not in (1, 2, 3):
        g = 2
    cooling = last_cooling or {}
    if cooling.get('mode') == 'fixed' and cooling.get('level') == g:
        raw_rpm = cooling.get('rpm')
        if isinstance(raw_rpm, int) and MIN_RPM <= raw_rpm <= MAX_RPM:
            return raw_rpm
    presets = normalize_brb03_fixed_presets(getattr(cfg, 'brb03_fixed_presets', None))
    return presets.get(str(g), DEFAULT_BRB03_FIXED_PRESETS[str(g)])


def record_brb03_fixed_preset(cfg, gear: int, rpm: int, *, save: bool = True) -> None:
    try:
        g = int(gear)
        r = int(rpm)
    except (TypeError, ValueError):
        return
    if g not in (1, 2, 3) or not (MIN_RPM <= r <= MAX_RPM):
        return
    presets = normalize_brb03_fixed_presets(getattr(cfg, 'brb03_fixed_presets', None))
    if presets.get(str(g)) == r and getattr(cfg, 'brb03_last_fixed_gear', 2) == g:
        return
    presets[str(g)] = r
    cfg.brb03_fixed_presets = presets
    cfg.brb03_last_fixed_gear = g
    if save and hasattr(cfg, 'save'):
        cfg.save()


def apply_resonance_to_brb03_points(points, low_rpm: int, high_rpm: int) -> tuple[list[list[int]], int]:
    pts = normalize_brb03_points(points)
    shifted, changed = avoid_resonance_band(
        pts, low_rpm, high_rpm, min_rpm=MIN_RPM, max_rpm=MAX_RPM,
    )
    return normalize_brb03_points(shifted), changed


def encode_brb03_share_code(name: str, points, source: int = 0) -> str:
    pts = normalize_brb03_points(points)
    src = 'gpu' if normalize_brb03_source(source) == 1 else 'cpu'
    return encode_curve_code(name or '风神曲线', pts, source=src, model='BRB03')


def decode_brb03_share_code(code: str) -> dict:
    decoded = decode_curve_code(code)
    pts = normalize_brb03_points(decoded['points'])
    src = 1 if decoded.get('source') == 'gpu' else 0
    return {
        'name': decoded['name'],
        'source': src,
        'points': pts,
        'origin_model': decoded.get('model', 'BRB02'),
    }
