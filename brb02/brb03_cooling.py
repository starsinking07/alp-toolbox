"""BRB03 cooling shapes verified against official captures and 2026-11-10 diagnostics."""
from itertools import combinations
from math import ceil

from . import brb03_protocol as wire
from .device_models import gear_state


# Black Shark's cooling options copy the checked CPU/GPU button ID to
# payload byte 0. Retain the neutral 'index' key for existing callers.
CURVE_TEMPERATURE_SOURCES = {0: 'CPU', 1: 'GPU'}
PLAN_TEMPERATURES = tuple(range(20, 111, 5))


def decode(payload):
    p=bytes(payload)
    unknown={'raw_payload':p.hex(' '),'format':'unparsed','mode':'unknown','rpm':None,'level':None,'curve':None}
    if len(p) not in (5,15) or p[0] not in (0,1) or p[2] not in (1,2,3,4):return unknown
    common={'index':p[0],'reserved':p[1],'form':p[1],'level':p[2],'raw_payload':p.hex(' ')}
    if len(p)==5 and p[1]==0:
        rpm=int.from_bytes(p[3:5],'little')
        if rpm!=0 and not wire.MIN_RPM<=rpm<=wire.MAX_RPM:return unknown
        return dict(common,mode='fixed',format='fixed',rpm=rpm,curve=None)
    if len(p)==15 and p[1]==1:
        points=[[p[i],int.from_bytes(p[i+1:i+3],'little')] for i in range(3,15,3)]
        try:wire.cooling_curve(p[0],points,gear=p[2])
        except ValueError:return unknown
        return dict(common, mode='curve', format='curve', rpm=None, curve=points,
                    temperature_source=CURVE_TEMPERATURE_SOURCES[p[0]])
    return unknown


def estimate_rpm(points, temperature):
    """Evaluate the read-back curve for one valid host sensor reading."""
    if not points or type(temperature) not in (int, float) or not 0 < temperature <= 100:
        return None
    return _interpolate_rpm(points, temperature)


def _interpolate_rpm(points, temperature):
    if temperature <= points[0][0]:
        return points[0][1]
    for (left, low), (right, high) in zip(points, points[1:]):
        if temperature <= right:
            return round(low + (high - low) * (temperature - left) / (right - left))
    return points[-1][1]


def sample_curve_plan(device_points):
    """Turn a valid four point draft into the same temperature grid as Pro."""
    return [_interpolate_rpm(device_points, t) for t in PLAN_TEMPERATURES]


def is_curve_plan(rpms):
    return (
        isinstance(rpms, (list, tuple))
        and len(rpms) == len(PLAN_TEMPERATURES)
        and all(type(rpm) is int and wire.MIN_RPM <= rpm <= wire.MAX_RPM for rpm in rpms)
        and all(left <= right for left, right in zip(rpms, rpms[1:]))
    )


def fit_device_curve(rpms):
    """Choose four anchors to minimise the largest difference at the 19 plan points."""
    if not is_curve_plan(rpms):
        raise ValueError("预计转速须在标准版范围内且不得随温度降低")
    end = len(rpms) - 1
    # The device chart linearly interpolates between anchors and holds the ends.
    # With piecewise linear graphs the largest gap occurs at one of the sample points.
    segment_error = {}
    for left, right in combinations(range(len(rpms)), 2):
        slope = (rpms[right] - rpms[left]) / (right - left)
        segment_error[left, right] = max(
            (abs(rpms[i] - (rpms[left] + slope * (i - left))) for i in range(left + 1, right)),
            default=0.0,
        )

    def score(anchors):
        a, b, c, d = anchors
        error = max(rpms[a] - rpms[0], segment_error[a, b], segment_error[b, c],
                    segment_error[c, d], rpms[end] - rpms[d])
        # For equal fits prefer the whole temperature range and spread the points.
        return error, a + end - d, (b - a) ** 2 + (c - b) ** 2 + (d - c) ** 2

    chosen = min(combinations(range(len(rpms)), 4), key=score)
    return [[PLAN_TEMPERATURES[i], rpms[i]] for i in chosen], ceil(score(chosen)[0] - 1e-9)


def recognized(cooling):
    return (cooling or {}).get('mode') in ('fixed','curve')


def mode_text(cooling):
    c=cooling or {};name=gear_state(c.get('level'))['name']
    if c.get('mode')=='curve':return ('智享曲线' if c.get('level')==4 else name+' · 设备曲线')
    if c.get('mode')=='fixed':return name+' · 固定转速'
    return '正在读取设备模式'
