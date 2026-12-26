"""Alp Toolbox multi-role low-memory runtime architecture.

The engine keeps the launcher filename. Its child executables use their role names:
  - Alp Cooler Engine  (--role engine): USB/BLE device worker, curves, IPC, native tray
  - Alp Sensor Monitor (--role sensor): isolated LHM/.NET CLR telemetry + dGPU Sleep Guard
  - Alp Control Panel  (--role panel): on-demand v8 Qt/WebEngine GUI (exits cleanly on close)
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import gc
import os
from pathlib import Path
import sys

ROLE_ENGINE = 'Alp Cooler Engine'
ROLE_SENSOR = 'Alp Sensor Monitor'
ROLE_PANEL = 'Alp Control Panel'
ENGINE_EXE = 'Alp Toolbox.exe'
CHILD_ROLE_EXES = {'sensor': f'{ROLE_SENSOR}.exe', 'panel': f'{ROLE_PANEL}.exe'}
ROLE_DESCRIPTIONS = {
    ENGINE_EXE: ROLE_ENGINE,
    CHILD_ROLE_EXES['sensor']: ROLE_SENSOR,
    CHILD_ROLE_EXES['panel']: ROLE_PANEL,
}


def main_executable() -> str:
    """Use the main launcher for a new engine session, even from a companion."""
    exe = Path(sys.executable)
    if getattr(sys, 'frozen', False) and exe.name.lower() in {
        filename.lower() for filename in CHILD_ROLE_EXES.values()
    }:
        return str(exe.with_name(ENGINE_EXE))
    return sys.executable


def trim_process_working_set() -> bool:
    """Release unused heap and working-set pages on Windows."""
    gc.collect()
    if os.name != 'nt':
        return False
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        psapi = ctypes.WinDLL('psapi', use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.EmptyWorkingSet.argtypes = (wintypes.HANDLE,)
        psapi.EmptyWorkingSet.restype = wintypes.BOOL
        return bool(psapi.EmptyWorkingSet(kernel32.GetCurrentProcess()))
    except OSError:
        return False


def query_process_memory_mb(pid: int) -> dict | None:
    """Return {'working_mb': float, 'private_mb': float} for a Windows PID, or None."""
    if os.name != 'nt' or not pid:
        return None

    class _ProcessMemoryCountersEx(ctypes.Structure):
        _fields_ = [
            ('cb', wintypes.DWORD),
            ('PageFaultCount', wintypes.DWORD),
            ('PeakWorkingSetSize', ctypes.c_size_t),
            ('WorkingSetSize', ctypes.c_size_t),
            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPagedPoolUsage', ctypes.c_size_t),
            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
            ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
            ('PagefileUsage', ctypes.c_size_t),
            ('PeakPagefileUsage', ctypes.c_size_t),
            ('PrivateUsage', ctypes.c_size_t),
        ]

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    psapi.GetProcessMemoryInfo.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_ProcessMemoryCountersEx),
        wintypes.DWORD,
    )
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not handle:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        counters = _ProcessMemoryCountersEx()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return {
            'working_mb': round(counters.WorkingSetSize / (1024.0 * 1024.0), 1),
            'private_mb': round(counters.PrivateUsage / (1024.0 * 1024.0), 1),
        }
    except OSError:
        return None
    finally:
        kernel32.CloseHandle(handle)
