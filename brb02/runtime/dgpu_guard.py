"""Original Alp Toolbox dGPU sleep guard for isolated hardware telemetry.

Keeps discrete GPUs in D3/RTD3 sleep when idle by gating sensor polling behind
a three-state policy ('auto' | 'always' | 'never') with throttled activity
probing that never invokes LHM/NVAPI sensor reads while sleeping.
"""
from __future__ import annotations

import ctypes
from functools import lru_cache
import os
import re
import struct
import time
from typing import Callable, Iterable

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
_ATTACHED_TO_DESKTOP = 0x1
POWER_DEVICE_D0 = 1
_POWER_SLEEP_STATES = (2, 3, 4)
_DISPLAY_CLASS_GUID = '{4d36e968-e325-11ce-bfc1-08002be10318}'
_CM_GETIDLIST_FILTER_CLASS = 0x00000200
_CM_GETIDLIST_FILTER_PRESENT = 0x00000100


class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', ctypes.c_uint32),
        ('Data2', ctypes.c_uint16),
        ('Data3', ctypes.c_uint16),
        ('Data4', ctypes.c_ubyte * 8),
    ]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [('fmtid', _GUID), ('pid', ctypes.c_uint32)]


_DEVPKEY_FMTID_BASE = _GUID(
    0xA45C254E, 0xDF1C, 0x4EFD,
    (ctypes.c_ubyte * 8)(0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0),
)
_DEVPKEY_DEVICE_DEVICEDESC = _DEVPROPKEY(_DEVPKEY_FMTID_BASE, 2)
_DEVPKEY_DEVICE_FRIENDLYNAME = _DEVPROPKEY(_DEVPKEY_FMTID_BASE, 14)
_DEVPKEY_DEVICE_POWERDATA = _DEVPROPKEY(_DEVPKEY_FMTID_BASE, 32)


@lru_cache(maxsize=1)
def _cfgmgr32():
    """Load cfgmgr32 once with explicit ctypes signatures for cached PnP device/power queries."""
    cm = ctypes.WinDLL('cfgmgr32', use_last_error=True)
    cm.CM_Get_Device_ID_List_SizeW.argtypes = (
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p, ctypes.c_ulong,
    )
    cm.CM_Get_Device_ID_List_SizeW.restype = ctypes.c_ulong
    cm.CM_Get_Device_ID_ListW.argtypes = (
        ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
    )
    cm.CM_Get_Device_ID_ListW.restype = ctypes.c_ulong
    cm.CM_Locate_DevNodeW.argtypes = (
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_wchar_p, ctypes.c_ulong,
    )
    cm.CM_Locate_DevNodeW.restype = ctypes.c_ulong
    cm.CM_Get_DevNode_PropertyW.argtypes = (
        ctypes.c_ulong, ctypes.POINTER(_DEVPROPKEY), ctypes.POINTER(ctypes.c_ulong),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong,
    )
    cm.CM_Get_DevNode_PropertyW.restype = ctypes.c_ulong
    return cm

_PCI_DEV_RE = re.compile(r'DEV_([0-9A-F]{4})')
# Common AMD Ryzen APU integrated GPU PCI Device IDs (Raphael 610M, Phoenix 780M/760M/740M,
# Rembrandt 680M/660M, Strix 890M/880M, Mendocino, Renoir/Cezanne/Barcelo/Lucienne/Picasso).
_AMD_IGPU_PCI_DEVS = frozenset({
    '1506', '1507', '150E', '15B7', '15B8', '15B9', '15BF', '15C8',
    '15D8', '15DD', '15E7', '1636', '1638', '164C', '164D', '164E', '1681',
})
_AMD_DISCRETE_RE = re.compile(
    r'\b(?:radeon(?:\s*\(tm\))?\s+(?:rx|pro|vii|hd|r9)|rx\s+vega|firepro|instinct|vega\s+frontier)\b',
    re.IGNORECASE,
)
_AMD_IGPU_NAME_RE = re.compile(
    r'\b(?:radeon(?:\s*\(tm\))?\s+(?:graphics|[6-9]\d0m|vega(?:\s+\d+)?(?:\s+graphics)?|r[2-7]\s+graphics))\b',
    re.IGNORECASE,
)
_INTEL_DISCRETE_RE = re.compile(
    r'\barc(?:\s*\(tm\))?\s+(?:pro\s+)?[ab]\d{3}',
    re.IGNORECASE,
)


def is_discrete_gpu_adapter(device_id: str, device_string: str = '') -> bool:
    """Classify whether a Windows display adapter is a discrete GPU (not an APU iGPU or virtual display)."""
    dev_id = str(device_id or '').upper()
    if not dev_id.startswith('PCI\\') or 'VEN_' not in dev_id:
        return False
    if 'VEN_10DE' in dev_id:
        return True
    name = str(device_string or '').strip()
    if 'VEN_1002' in dev_id:
        if _AMD_DISCRETE_RE.search(name):
            return True
        if _AMD_IGPU_NAME_RE.search(name):
            return False
        m = _PCI_DEV_RE.search(dev_id)
        if m and m.group(1) in _AMD_IGPU_PCI_DEVS:
            return False
        return True
    if 'VEN_8086' in dev_id:
        return bool(_INTEL_DISCRETE_RE.search(name))
    return False


def evaluate_display_adapters(adapters: Iterable[tuple[str, str, int]]) -> bool:
    """Return True if at least one discrete GPU display adapter is attached to the desktop."""
    found_discrete = False
    active_discrete = False
    for dev_id, dev_string, flags in adapters:
        if not is_discrete_gpu_adapter(dev_id, dev_string):
            continue
        found_discrete = True
        if int(flags or 0) & _ATTACHED_TO_DESKTOP:
            active_discrete = True
    return found_discrete and active_discrete


def normalize_gpu_read_mode(value) -> str:
    text = str(value or '').strip().lower()
    return text if text in GPU_READ_MODES else 'auto'


def next_gpu_read_mode(current: str) -> str:
    norm = normalize_gpu_read_mode(current)
    idx = GPU_READ_MODES.index(norm)
    return GPU_READ_MODES[(idx + 1) % len(GPU_READ_MODES)]


def evaluate_pnp_power_states(devices: Iterable[tuple[str, str, int | None]]) -> bool | None:
    """Classify discrete GPU sleep state from cached Windows PnP DEVICE_POWER_STATE values.

    Returns True if any discrete GPU is in D0 (active), False if there are no discrete GPUs
    or all detected discrete GPUs with valid states are in D1/D2/D3 sleep, or None if
    discrete GPUs were present without readable power states (caller may fall back).
    """
    found_discrete = False
    has_sleep_state = False
    for dev_id, desc, state in devices:
        if not is_discrete_gpu_adapter(dev_id, desc):
            continue
        found_discrete = True
        if state == POWER_DEVICE_D0:
            return True
        if state in _POWER_SLEEP_STATES:
            has_sleep_state = True
    if not found_discrete:
        return False
    return False if has_sleep_state else None


def _probe_pnp_discrete_gpu_power() -> bool | None:
    """Zero-wakeup query of cached kernel PnP power states (DEVPKEY_Device_PowerData) via cfgmgr32."""
    if os.name != 'nt':
        return None
    try:
        cm = _cfgmgr32()
        flags = _CM_GETIDLIST_FILTER_CLASS | _CM_GETIDLIST_FILTER_PRESENT
        size = ctypes.c_ulong(0)
        if cm.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), _DISPLAY_CLASS_GUID, flags) != 0 or size.value <= 1:
            return None
        buf = ctypes.create_unicode_buffer(size.value)
        if cm.CM_Get_Device_ID_ListW(_DISPLAY_CLASS_GUID, buf, size.value, flags) != 0:
            return None
        raw = ctypes.wstring_at(buf, size.value)
        dev_ids = [item for item in raw.split('\x00') if item]

        records: list[tuple[str, str, int | None]] = []
        ptype = ctypes.c_ulong(0)
        for dev_id in dev_ids:
            devinst = ctypes.c_ulong(0)
            if cm.CM_Locate_DevNodeW(ctypes.byref(devinst), dev_id, 0) != 0:
                continue
            desc = ''
            for pkey in (_DEVPKEY_DEVICE_FRIENDLYNAME, _DEVPKEY_DEVICE_DEVICEDESC):
                dsize = ctypes.c_ulong(512)
                dbuf = ctypes.create_unicode_buffer(256)
                if cm.CM_Get_DevNode_PropertyW(
                    devinst, ctypes.byref(pkey), ctypes.byref(ptype), dbuf, ctypes.byref(dsize), 0
                ) == 0 and dbuf.value:
                    desc = dbuf.value
                    break
            psize = ctypes.c_ulong(128)
            pbuf = (ctypes.c_ubyte * 128)()
            power_state: int | None = None
            if cm.CM_Get_DevNode_PropertyW(
                devinst, ctypes.byref(_DEVPKEY_DEVICE_POWERDATA), ctypes.byref(ptype), pbuf, ctypes.byref(psize), 0
            ) == 0 and psize.value >= 8:
                _, state_val = struct.unpack_from('<II', bytes(pbuf[:8]))
                power_state = int(state_val)
            records.append((dev_id, desc, power_state))
        return evaluate_pnp_power_states(records)
    except (OSError, ctypes.ArgumentError, struct.error):
        return None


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

        adapters = []
        for idx in range(32):
            dev = DISPLAY_DEVICEW()
            dev.cb = ctypes.sizeof(dev)
            if not enum_fn(None, idx, ctypes.byref(dev), 0):
                break
            adapters.append((dev.DeviceID, dev.DeviceString, dev.StateFlags))
        return evaluate_display_adapters(adapters)
    except OSError:
        return None


def _probe_discrete_gpu_active() -> bool | None:
    """Prefer kernel PnP D0/D3 power state (covers MSHybrid/Optimus internal panel); fall back to display."""
    pnp_state = _probe_pnp_discrete_gpu_power()
    if pnp_state is not None:
        return pnp_state
    return _has_active_discrete_display()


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
        self._probe_fn = probe_fn or _probe_discrete_gpu_active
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
