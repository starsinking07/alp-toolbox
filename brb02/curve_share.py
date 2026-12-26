"""Compact fan-curve share code (ALP1:) codec and resonance-band notch helper."""
from __future__ import annotations

import base64
import hashlib
import json

SHARE_PREFIX = 'ALP1:'
MIN_TEMP = 0
MAX_TEMP = 110
MIN_RPM = 0
MAX_RPM = 4800
VALID_SOURCES = ('auto', 'cpu', 'gpu')
VALID_MODELS = ('BRB02', 'BRB03')


def _is_int_like(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_points(points) -> list[list[int]]:
    if not isinstance(points, (list, tuple)) or not (2 <= len(points) <= 24):
        raise ValueError('曲线至少需要 2 个、最多 24 个温度点位')
    out: list[list[int]] = []
    prev_t = MIN_TEMP - 1
    prev_r = 0
    for idx, item in enumerate(points):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f'第 {idx + 1} 个点位格式无效')
        t, r = item[0], item[1]
        if not (_is_int_like(t) and _is_int_like(r)):
            raise ValueError(f'第 {idx + 1} 个点位必须为整数 [温度, 转速]')
        if not (MIN_TEMP <= t <= MAX_TEMP):
            raise ValueError(f'第 {idx + 1} 个点位温度 {t}°C 超出 {MIN_TEMP}..{MAX_TEMP}°C 范围')
        if not (MIN_RPM <= r <= MAX_RPM):
            raise ValueError(f'第 {idx + 1} 个点位转速 {r} RPM 超出 {MIN_RPM}..{MAX_RPM} RPM 范围')
        if t <= prev_t:
            raise ValueError(f'第 {idx + 1} 个点位温度 {t}°C 必须严格大于前一点 {prev_t}°C')
        if r < prev_r:
            raise ValueError(f'第 {idx + 1} 个点位转速 {r} RPM 不能低于前一点 {prev_r} RPM')
        out.append([t, r])
        prev_t = t
        prev_r = r
    return out


def _normalize_name(name: str) -> str:
    clean = str(name or '').strip()
    clean = ''.join(ch for ch in clean if ord(ch) >= 32)
    return (clean or '导入方案')[:24]


def encode_curve_code(
    name: str,
    points,
    *,
    source: str = 'auto',
    model: str = 'BRB02',
) -> str:
    """Encode a fan curve profile into a compact checksummed ALP1 share code."""
    valid_points = _validate_points(points)
    src = str(source or 'auto').strip().lower()
    if src not in VALID_SOURCES:
        src = 'auto'
    mdl = str(model or 'BRB02').strip().upper()
    if mdl not in VALID_MODELS:
        mdl = 'BRB02'
    payload = {
        'v': 1,
        'n': _normalize_name(name),
        'm': mdl,
        's': src,
        'p': valid_points,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    b64 = base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')
    digest = hashlib.sha256(b64.encode('ascii')).hexdigest()[:8]
    return f'{SHARE_PREFIX}{b64}.{digest}'


def decode_curve_code(code: str) -> dict:
    """Decode and strictly verify an ALP1 curve share code."""
    if not isinstance(code, str):
        raise ValueError('分享码必须为文本')
    cleaned = code.strip().strip('"\'`').strip()
    if not cleaned:
        raise ValueError('分享码不能为空')
    if not cleaned.startswith(SHARE_PREFIX):
        raise ValueError('分享码格式无效：必须以 ALP1: 开头')
    body = cleaned[len(SHARE_PREFIX):]
    if '.' not in body:
        raise ValueError('分享码不完整：缺少校验段')
    b64, digest = body.rsplit('.', 1)
    if not b64 or len(digest) != 8 or any(c not in '0123456789abcdefABCDEF' for c in digest):
        raise ValueError('分享码校验格式无效')
    expected = hashlib.sha256(b64.encode('ascii')).hexdigest()[:8]
    if digest.lower() != expected:
        raise ValueError('分享码校验失败：内容可能被截断或修改')
    pad = '=' * (-len(b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((b64 + pad).encode('ascii'))
        data = json.loads(raw.decode('utf-8'))
    except Exception as exc:
        raise ValueError('分享码解码失败：内容已损坏') from exc
    if not isinstance(data, dict) or data.get('v') != 1:
        raise ValueError('不支持的分享码版本')
    points = _validate_points(data.get('p'))
    src = str(data.get('s', 'auto')).strip().lower()
    if src not in VALID_SOURCES:
        src = 'auto'
    mdl = str(data.get('m', 'BRB02')).strip().upper()
    if mdl not in VALID_MODELS:
        mdl = 'BRB02'
    return {
        'version': 1,
        'name': _normalize_name(data.get('n', '')),
        'model': mdl,
        'source': src,
        'points': points,
    }


def avoid_resonance_band(
    points,
    low_rpm: int,
    high_rpm: int,
    *,
    min_rpm: int = MIN_RPM,
    max_rpm: int = MAX_RPM,
    margin: int = 50,
    step: int = 50,
) -> tuple[list[list[int]], int]:
    """Shift curve points out of [low_rpm, high_rpm] while preserving monotonicity."""
    copied = [[int(p[0]), int(p[1])] for p in (points or [])]
    if not copied:
        return copied, 0
    low = int(low_rpm)
    high = int(high_rpm)
    if low <= 0 or high <= 0 or low > high:
        return copied, 0
    step = max(1, int(step))
    margin = max(0, int(margin))

    down_raw = low - margin
    down_cand = (down_raw // step) * step
    if down_cand >= low:
        down_cand = ((low - 1) // step) * step
    if down_cand < min_rpm:
        down_cand = min_rpm if min_rpm < low else None

    up_raw = high + margin
    up_cand = ((up_raw + step - 1) // step) * step
    if up_cand <= high:
        up_cand = ((high + step) // step) * step
    up_cand = min(max_rpm, up_cand)
    if up_cand <= high:
        up_cand = max_rpm if max_rpm > high else None

    out: list[list[int]] = []
    changed = 0
    prev_r = min_rpm
    for t, r in copied:
        orig_r = max(min_rpm, min(max_rpm, r))
        target = orig_r
        if low <= orig_r <= high:
            cands = []
            if down_cand is not None and down_cand >= prev_r:
                cands.append((abs(orig_r - down_cand), 1, down_cand))
            if up_cand is not None and up_cand >= prev_r:
                cands.append((abs(orig_r - up_cand), 0, up_cand))
            if cands:
                cands.sort()
                target = cands[0][2]
            else:
                target = max(prev_r, orig_r)
        elif orig_r < prev_r:
            target = prev_r
            if low <= target <= high and up_cand is not None:
                target = up_cand
        target = max(min_rpm, min(max_rpm, max(prev_r, target)))
        if target != int(r):
            changed += 1
        out.append([t, target])
        prev_r = target
    return out, changed
