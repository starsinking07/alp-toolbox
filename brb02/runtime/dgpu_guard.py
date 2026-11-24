"""Original Alp Toolbox dGPU sleep guard for isolated hardware telemetry.

Keeps discrete GPUs in D3/RTD3 sleep when idle by gating sensor polling behind
a three-state policy ('auto' | 'always' | 'never') with throttled activity
probing that never invokes LHM/NVAPI sensor reads while sleeping.
"""
from __future__ import annotations

import ctypes
import os
import time
from typing import Callable

GPU_READ_MODES = ('auto', 'always', 'never')
GPU_STATE_ACTIVE = 'active'
GPU_STATE_NOT_POLLED = 'not_polled'
GPU_STATE_UNAVAILABLE = 'unavailable'

GPU_MODE_LABELS = {
    'auto': '自动休眠保护',
    'always': '始终读取',
    'never': '不读取独显',
}

ACTIVE_PROBE_INTERVAL_S = 10.0
SLEEP_PROBE_INTERVAL_S = 30.0


def normalize_gpu_read_mode(value) -> str:
    text = str(value or '').strip().lower()
    return text if text in GPU_READ_MODES else 'auto'


def next_gpu_read_mode(current: str) -> str:
    norm = normalize_gpu_read_mode(current)
    idx = GPU_READ_MODES.index(norm)
    return GPU_READ_MODES[(idx + 1) % len(GPU_READ_MODES)]


def _has_active_discrete_display() -> bool | None:
    """Lightweight display-adapter probe using EnumDisplayDevicesW (zero GPU wakeup)."""
    if os.name != 'nt':
        return None
    try:
        class DISPLAY_DEVICEW(ctypes.Structure):
            _fields_ = [
                ('cb', ctypes.c_uint32),
                ('DeviceName', ctypes.c_wchar * 32),
                ('DeviceString', ctypes.c_wchar * 128),
                ('StateFlags', ctypes.c_uint32),
                ('DeviceID', ctypes.c_wchar * 128),
                ('DeviceKey', ctypes.c_wchar * 128),
            ]

        user32 = ctypes.WinDLL('user32', use_last_error=True)
        enum_fn = user32.EnumDisplayDevicesW
        enum_fn.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(DISPLAY_DEVICEW), ctypes.c_uint32)
        enum_fn.restype = ctypes.c_int

        found_discrete = False
        active_discrete = False
        ATTACHED_TO_DESKTOP = 0x1
        for idx in range(32):
            dev = DISPLAY_DEVICEW()
            dev.cb = ctypes.sizeof(dev)
            if not enum_fn(None, idx, ctypes.byref(dev), 0):
                break
            dev_id = dev.DeviceID.upper()
            if 'VEN_10DE' in dev_id or 'VEN_1002' in dev_id:
                found_discrete = True
                if dev.StateFlags & ATTACHED_TO_DESKTOP:
                    active_discrete = True
        if not found_discrete:
            return False
        return active_discrete
    except OSError:
        return None


class DgpuSleepGuard:
    """Throttled three-state dGPU polling gate."""

    def __init__(
        self,
        probe_fn: Callable[[], bool | None] | None = None,
        *,
        active_interval_s: float = ACTIVE_PROBE_INTERVAL_S,
        sleep_interval_s: float = SLEEP_PROBE_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._probe_fn = probe_fn or _has_active_discrete_display
        self._active_interval_s = max(1.0, float(active_interval_s))
        self._sleep_interval_s = max(1.0, float(sleep_interval_s))
        self._clock = clock
        self._last_probe_ts: float = 0.0
        self._last_probe_result: bool | None = None
        self.probe_count: int = 0

    def evaluate(self, mode: str, *, force_probe: bool = False) -> tuple[bool, str]:
        """Return (should_poll_gpu, gpu_read_state)."""
        norm = normalize_gpu_read_mode(mode)
        if norm == 'always':
            return True, GPU_STATE_ACTIVE
        if norm == 'never':
            return False, GPU_STATE_NOT_POLLED

        now = self._clock()
        interval = self._active_interval_s if self._last_probe_result else self._sleep_interval_s
        if force_probe or self._last_probe_ts == 0.0 or (now - self._last_probe_ts) >= interval:
            self._last_probe_result = self._probe_fn()
            self._last_probe_ts = now
            self.probe_count += 1

        if self._last_probe_result is True:
            return True, GPU_STATE_ACTIVE
        if self._last_probe_result is False:
            return False, GPU_STATE_NOT_POLLED
        return False, GPU_STATE_UNAVAILABLE
