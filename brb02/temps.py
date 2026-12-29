# -*- coding: utf-8 -*-
"""温度/功耗读取: pythonnet + LibreHardwareMonitorLib (与官方同源)。

笔记本双显卡策略: 有 NVIDIA/AMD 独显时优先独显, 否则取核显;
GPU 名字/温度/功耗都取选中的那块。

⚠️ 2026-10-22 (v0.1.16): LHM 0.9.4 → 0.9.6。
0.9.4 用 WinRing0 内核驱动读 AMD SMU, 而 WinRing0x64.sys 已被微软列入
"易受攻击驱动"黑名单, Win11 24H2+ 默认拦截 → CPU 温度/功耗恒为 0,
GPU 走 NVAPI 不受影响 (用户反馈"CPU 温度不显示"的真因)。
0.9.5 起 LHM 改用 PawnIO 驱动, 因此 **PawnIO 成为 CPU 温度的硬依赖**。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import ntpath
import os
import subprocess
import sys
import threading
import time
from typing import Optional

LHM_DIR = ''   # 可选: 手动指定 LibreHardwareMonitorLib.dll 所在目录; 留空则按顺序自动搜索

# CPU 温度不可用的原因 (供 UI 给出可操作提示 / 诊断包定位)
REASON_OK = None
REASON_INIT = 'init'                  # 尚未完成首轮扫描 (占位, 不应据此报错)
REASON_NO_ADMIN = 'no_admin'          # 未提权
REASON_NO_PAWNIO = 'no_pawnio'        # PawnIO 驱动未安装
REASON_DRIVER = 'driver'              # 驱动已装但读不到 (被拦截 / 未生效)
REASON_LHM = 'lhm_load'               # LHM 程序集加载失败

_PAWNIO_PROBE_INTERVAL = 5.0
_SERVICE_STATES = {1: 'stopped', 2: 'start_pending', 3: 'stop_pending', 4: 'running', 7: 'paused'}
_SERVICE_START_TYPES = {0: 'boot', 1: 'system', 2: 'auto', 3: 'demand', 4: 'disabled'}
_PAWNIO_REPAIR_LOCK = threading.Lock()
_PAWNIO_REPAIR_BUSY = '正在安装/重装 PawnIO，请等待本次完成。'
_PAWNIO_MUTEX_NAME = 'Local\\AlpToolboxPawnIOAction'
_ERROR_SUCCESS_REBOOT_REQUIRED = 3010
_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102


class _ServiceStatus(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        'dwServiceType', 'dwCurrentState', 'dwControlsAccepted', 'dwWin32ExitCode',
        'dwServiceSpecificExitCode', 'dwCheckPoint', 'dwWaitHint',
    )]


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _pawnio_setup_path() -> str | None:
    """Locate the installer shipped with the bundle or source tree."""
    candidates = []
    base = getattr(sys, '_MEIPASS', None)
    if base:
        candidates.append(os.path.join(base, 'assets', 'PawnIO_setup.exe'))
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(root, 'installer', 'pawnio', 'PawnIO_setup.exe'))
    return next((path for path in candidates if os.path.isfile(path)), None)


def _acquire_pawnio_mutex():
    """Acquire a non-blocking cross-process mutex on Windows; returns (acquired, handle)."""
    if os.name != 'nt':
        return True, None
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.CreateMutexW(None, False, _PAWNIO_MUTEX_NAME)
        if not handle:
            return True, None
        wait = kernel32.WaitForSingleObject(handle, 0)
        if wait in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            return True, handle
        kernel32.CloseHandle(handle)
        if wait == _WAIT_TIMEOUT:
            return False, None
        return True, None
    except Exception:
        return True, None


def _release_pawnio_mutex(handle) -> None:
    if not handle or os.name != 'nt':
        return
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        try:
            kernel32.ReleaseMutex(handle)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass


def _repair_pawnio_driver(exe: str, *, action: str = 'repair', runner=None,
                          is_admin_fn=None) -> tuple[bool, str]:
    """Run one PawnIO action under the shared install and repair lock."""
    from .logbuf import LOGBUF

    if action not in ('install', 'repair'):
        return False, '未知的 PawnIO 操作。'
    if not _PAWNIO_REPAIR_LOCK.acquire(blocking=False):
        return False, _PAWNIO_REPAIR_BUSY
    mutex_handle = None
    try:
        acquired, mutex_handle = _acquire_pawnio_mutex()
        if not acquired:
            return False, _PAWNIO_REPAIR_BUSY
        if not (is_admin_fn or _is_admin)():
            return False, '请以管理员身份重启工具箱，再安装或重装 PawnIO。'
        run = runner or subprocess.run
        hint = '请检查杀毒软件、Windows 安全中心或内核反作弊是否拦截了 PawnIO。'
        steps = [('安装', '-install')]
        if action == 'repair':
            steps.insert(0, ('卸载', '-uninstall'))
        for step, option in steps:
            try:
                result = run([exe, option, '-silent'], timeout=30,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            except subprocess.TimeoutExpired:
                failure = f'{step}超时（30 秒）'
            except OSError as error:
                failure = f'{step}无法启动（{error}）'
            else:
                LOGBUF.write(f'[PawnIO] {step}退出码={result.returncode}')
                if result.returncode == 0:
                    continue
                if result.returncode == _ERROR_SUCCESS_REBOOT_REQUIRED:
                    if option == '-uninstall':
                        return True, '旧版 PawnIO 已标记卸载，需要重启电脑释放占用。重启后请再次打开工具箱，点击顶部提示完成重新安装。'
                    return True, 'PawnIO 已安装完成，需要重启电脑后生效。'
                return False, f'{step}失败（退出码 {result.returncode}）。{hint}'
            LOGBUF.write(f'[PawnIO] {failure}')
            return False, f'{failure}。{hint}'
        operation = '重装' if action == 'repair' else '安装'
        return True, f'PawnIO 已{operation}完成，请完全退出工具箱再重开。若仍无读数，请重启电脑。'
    finally:
        _release_pawnio_mutex(mutex_handle)
        _PAWNIO_REPAIR_LOCK.release()


def _pawnio_version() -> str | None:
    """无卸载登记返回 None，已登记但没有可读版本返回空字符串。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO') as k:
            try:
                return str(winreg.QueryValueEx(k, 'DisplayVersion')[0] or '').strip()
            except OSError:
                return ''
    except Exception:
        return None


def _query_pawnio_scm(result: dict) -> None:
    advapi = ctypes.windll.advapi32
    advapi.OpenSCManagerW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    advapi.OpenSCManagerW.restype = wintypes.HANDLE
    advapi.OpenServiceW.argtypes = (wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD)
    advapi.OpenServiceW.restype = wintypes.HANDLE
    advapi.QueryServiceStatus.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ServiceStatus))
    advapi.QueryServiceStatus.restype = wintypes.BOOL
    advapi.CloseServiceHandle.argtypes = (wintypes.HANDLE,)
    advapi.CloseServiceHandle.restype = wintypes.BOOL

    scm = advapi.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT
    if not scm:
        raise OSError(f'OpenSCManagerW (WinError {ctypes.GetLastError()})')
    try:
        service = advapi.OpenServiceW(scm, 'PawnIO', 0x0004)  # SERVICE_QUERY_STATUS
        if not service:
            code = ctypes.GetLastError()
            if code == 1060:  # ERROR_SERVICE_DOES_NOT_EXIST
                result['state'] = 'missing'
                return
            raise OSError(f'OpenServiceW (WinError {code})')
        try:
            result['serviceExists'] = True
            status = _ServiceStatus()
            if not advapi.QueryServiceStatus(service, ctypes.byref(status)):
                raise OSError(f'QueryServiceStatus (WinError {ctypes.GetLastError()})')
            result['state'] = _SERVICE_STATES.get(status.dwCurrentState, 'unknown')
        finally:
            advapi.CloseServiceHandle(service)
    finally:
        advapi.CloseServiceHandle(scm)


def _pawnio_driver_path(value) -> str | None:
    if not isinstance(value, str):
        return None
    path = ntpath.expandvars(value.strip().strip('"')).replace('/', '\\')
    if path.startswith(('\\??\\', '\\\\?\\')):
        path = path[4:]
    relative = path.lstrip('\\')
    if relative.lower().startswith(('systemroot\\', 'system32\\')):
        root = os.environ.get('SystemRoot') or os.environ.get('windir')
        if not root:
            return None
        if relative.lower().startswith('systemroot\\'):
            relative = relative.split('\\', 1)[1]
        path = ntpath.join(root, relative)
    return ntpath.normpath(path) if ntpath.isabs(path) else None


def _registry_value(winreg, key, name):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return None


def _pawnio_service_status() -> dict:
    """Read PawnIO status and driver metadata using query-only access."""
    result = {'state': 'unknown', 'startType': 'unknown', 'serviceExists': False,
              'driverExists': None, 'error': None}
    if os.name != 'nt':
        return result

    errors = []
    try:
        _query_pawnio_scm(result)
    except Exception as error:
        result['state'] = 'error'
        errors.append(f'SCM: {error}')

    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SYSTEM\CurrentControlSet\Services\PawnIO') as key:
            result['serviceExists'] = True
            start = _registry_value(winreg, key, 'Start')
            result['startType'] = _SERVICE_START_TYPES.get(start, 'unknown')
            path = _pawnio_driver_path(_registry_value(winreg, key, 'ImagePath'))
            if path:
                result['driverExists'] = os.path.isfile(path)
    except FileNotFoundError:
        result['startType'] = 'missing'
    except Exception as error:
        errors.append(f'Registry: {error}')
    result['error'] = ' | '.join(errors) or None
    return result


def _cached_driver_info(t) -> dict:
    """Driver fields shared by the local reader and cached runtime mirrors."""
    service = getattr(t, 'pawnio_service', None)
    return {
        'isAdmin': getattr(t, 'is_admin', None),
        'pawnioVersion': getattr(t, 'pawnio_version', None),
        'pawnioService': service.copy() if service is not None else None,
        'lhmVersion': getattr(t, 'lhm_version', ''),
        'cpuOk': getattr(t, 'cpu_ok', False),
        'cpuReason': getattr(t, 'cpu_reason', None),
        'gpuTempSource': getattr(t, 'gpu_temp_source', None),
        'gpuTempReason': getattr(t, 'gpu_temp_reason', None),
        'lhmError': getattr(t, 'lhm_error', '') or None,
    }


def _default_lhm_dir() -> str:
    """定位 LibreHardwareMonitorLib.dll: 手动指定 → 打包资源 → 项目 LHM/ → 上一级目录。"""
    cands = []
    if LHM_DIR:
        cands.append(LHM_DIR)
    base = getattr(sys, '_MEIPASS', None)              # PyInstaller 解包目录
    if base:
        cands.append(os.path.join(base, 'LHM'))
    here = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.join(os.path.dirname(here), 'LHM'))
    cands.append(os.path.dirname(here))
    for c in cands:
        if os.path.isfile(os.path.join(c, 'LibreHardwareMonitorLib.dll')):
            return c
    return here

_sensor_names_cpu = ('Tctl', 'Tdie', 'Core (Tctl', 'CPU Package', 'Core')
_sensor_names_gpu = ('GPU Core', 'GPU Temperature')


def display_temperature(previous: float, sample: float) -> float:
    """Average ordinary display readings and show high temperatures immediately."""
    if not isinstance(sample, (int, float)) or not 1 < sample < 120:
        return 0.0
    if not previous or sample >= 90:
        return sample
    return previous + (sample - previous) / 3


class TempReader:
    """后台线程更新温度/功耗, 属性线程安全读取。"""

    def __init__(self, interval: float = 1.0, lhm_dir: str | None = None, *, poll_gpu: bool = True):
        self.interval = interval
        self.cpu: float = 0.0
        self.gpu: float = 0.0
        self.gpu_hotspot: float | None = None   # NVIDIA 热点温度 (屏幕 ID06 疑似来源)
        self.cpu_name: str = ''
        self.gpu_name: str = ''
        self._poll_gpu: bool = bool(poll_gpu)
        self.gpu_temp_source = 'init' if self._poll_gpu else 'not_polled'
        self.gpu_temp_reason = None if self._poll_gpu else 'not_polled'
        self.cpu_power: float | None = None    # W
        self.gpu_power: float | None = None    # W
        self.cpu_ok = False
        # 诊断 (v0.1.16): CPU 温度读不到时给出确定原因, 不再用"非管理员或驱动未就绪"糊过去
        # ⚠️ 初值必须是 init 而不是 no_admin —— 首轮扫描前就报 no_admin 会误导排查
        # (v0.1.16 实机日志出现过"管理员=True | 原因=no_admin"的自相矛盾行)。
        self.cpu_reason: str | None = REASON_INIT
        self.is_admin = _is_admin()
        self.pawnio_version: str | None = None
        self.pawnio_service: dict | None = None
        self._pawnio_registered = False
        self._pawnio_probe_due = 0.0
        self._refresh_pawnio()
        self.lhm_version = ''
        self.lhm_error = ''
        self.runtime_file_status = {}
        self.runtime_traceback = ''
        # 负载体 (0.1.8 参数页 + 0.2.1 性能浮窗): CPU/GPU 负载% / 内存 / 显存 / 磁盘活动%
        self.cpu_load: float | None = None
        self.gpu_load: float | None = None
        self.ram_used: float | None = None
        self.disk_active: float | None = None
        self.vram_used_gb: float | None = None
        self.vram_total_gb: float | None = None
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop = threading.Event()
        self._t: Optional[threading.Thread] = None
        self._lhm_dir = lhm_dir or _default_lhm_dir()

    @property
    def poll_gpu(self) -> bool:
        with self._lock:
            return self._poll_gpu

    def _clear_gpu_fields_locked(self, *, gpu_source: str = 'not_polled',
                                 gpu_reason: str | None = 'not_polled') -> None:
        self.gpu = 0.0
        self.gpu_hotspot = None
        self.gpu_power = None
        self.gpu_load = None
        self.vram_used_gb = None
        self.vram_total_gb = None
        self.gpu_temp_source = gpu_source
        self.gpu_temp_reason = gpu_reason

    def set_poll_gpu(self, enabled: bool) -> None:
        """动态开启或关闭 LHM GPU 轮询, 关闭时立即停止调用 GPU 硬件 Update() 并清空缓存。"""
        flag = bool(enabled)
        with self._lock:
            self._poll_gpu = flag
            if not flag:
                self._clear_gpu_fields_locked()

    def start(self, *, restart: bool = False):
        # 幂等: 重复 start 会起两个 LHM 读者; 未显式 restart 时不得覆盖已成立的 stop()
        with self._lifecycle_lock:
            if getattr(self, '_t', None) is not None and self._t.is_alive(): return
            if self._stop.is_set():
                if not restart: return
                self._stop.clear()
            self._t = threading.Thread(target=self._run, daemon=True)
            self._t.start()

    def stop(self, timeout: float = 2.0) -> bool:
        wait_s = max(0.0, float(timeout))
        deadline = time.monotonic() + wait_s
        self._stop.set()
        if not self._lifecycle_lock.acquire(timeout=wait_s):
            self._stop_timed_out = True
            return False
        try:
            self._stop.set()
            t = getattr(self, '_t', None)
        finally:
            self._lifecycle_lock.release()
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try: t.join(timeout=max(0.0, deadline - time.monotonic()))
            except RuntimeError: pass
            if t.is_alive():
                self._stop_timed_out = True
                return False
        self._stop_timed_out = False
        return True

    def snapshot(self) -> tuple[float, float]:
        with self._lock:
            return self.cpu, self.gpu

    def _refresh_pawnio(self) -> None:
        if self.pawnio_service is None or time.monotonic() >= self._pawnio_probe_due:
            version = _pawnio_version()
            self.pawnio_version = version or None
            self._pawnio_registered = version is not None
            self.pawnio_service = _pawnio_service_status()
            self._pawnio_probe_due = time.monotonic() + _PAWNIO_PROBE_INTERVAL

    def _cpu_fail_reason(self) -> str:
        """CPU 温度读不到时，按权限、卸载登记和服务状态归类。"""
        self.is_admin = _is_admin()
        self._refresh_pawnio()
        if not self.is_admin:
            return REASON_NO_ADMIN
        if self._pawnio_registered or self.pawnio_service['serviceExists'] or self.pawnio_service.get('error'):
            return REASON_DRIVER
        return REASON_NO_PAWNIO

    def driver_info(self) -> dict:
        """驱动层状态 (诊断包用): 一眼看出是权限、驱动还是程序集的问题。"""
        with self._lock:
            return {
                **_cached_driver_info(self),
                'runtimeFiles': self.runtime_file_status,
                'runtimeTraceback': self.runtime_traceback or None,
            }

    # ---- 内部 ----
    def _run(self):
        """LHM 初始化失败不再一次性退出: LOGBUF 记录后每 15s 重试,
        直到成功或 self._stop (审计 G4) —— 免管理员启动等场景稍后自愈。"""
        from .logbuf import LOGBUF
        while not self._stop.is_set():
            try:
                self._loop()
                return                       # _loop 仅在 _stop 置位后正常返回
            except Exception as e:
                if self._stop.is_set():
                    return
                import traceback
                from contextlib import suppress
                from .runtime_health import describe_load_failure
                with suppress(Exception):
                    self.is_admin = _is_admin()
                with suppress(Exception):
                    self._pawnio_probe_due = 0.0
                    self._refresh_pawnio()
                files, detail, hint = describe_load_failure(self._lhm_dir, e)
                with self._lock:
                    self.runtime_file_status = files
                    self.runtime_traceback = traceback.format_exc()
                    self.cpu_ok = False
                    self.cpu_reason = REASON_LHM
                    self.lhm_error = detail
                    self.cpu = self.gpu = 0.0
                    self.gpu_temp_source = 'unavailable'
                    self.gpu_temp_reason = 'lhm_load'
                LOGBUF.write(f'[temps] LibreHardwareMonitor 初始化失败{hint}: {detail} (15s 后重试)')
                if self._stop.wait(15.0):
                    return

    def _loop(self):
        from .logbuf import LOGBUF
        t_start = time.time()
        import clr
        try:
            os.add_dll_directory(self._lhm_dir)
        except Exception:
            pass
        if self._lhm_dir not in sys.path:
            sys.path.append(self._lhm_dir)
        clr.AddReference('LibreHardwareMonitorLib')
        from LibreHardwareMonitor import Hardware
        t_clr = time.time() - t_start
        try:                                  # 版本进诊断包, 便于确认驱动层能力
            from System.Reflection import Assembly
            self.lhm_version = str(Assembly.LoadFrom(
                os.path.join(self._lhm_dir, 'LibreHardwareMonitorLib.dll')
            ).GetName().Version)
        except Exception:
            self.lhm_version = '?'

        computer = Hardware.Computer()
        computer.IsCpuEnabled = True
        gpu_enabled = self.poll_gpu
        computer.IsGpuEnabled = gpu_enabled
        try:                                  # 参数页 (0.1.8): 内存占用 + 磁盘活动
            computer.IsMemoryEnabled = True
            computer.IsStorageEnabled = True
        except Exception:
            pass
        if self._stop.is_set(): return
        t_open = time.time()
        computer.Open()
        # 启动耗时可见化 (2026-10-23): 用户看到"--°C"时, 到底慢在 CLR 冷启动还是
        # Open 里的硬件枚举, 看这一行日志即可判断, 不必再靠截图猜。
        LOGBUF.write(f'[温度] LHM {self.lhm_version} 就绪: '
                     f'CLR {t_clr:.1f}s + Open {time.time() - t_open:.1f}s '
                     f'= 合计 {time.time() - t_start:.1f}s (GPU初始轮询={gpu_enabled})')

        try:
            while not self._stop.is_set():
                want_gpu = self.poll_gpu
                if want_gpu != gpu_enabled:
                    try:
                        computer.IsGpuEnabled = want_gpu
                        gpu_enabled = want_gpu
                    except Exception as e:
                        LOGBUF.write(f'[温度] 切换 GPU 轮询={want_gpu} 失败: {e}')
                self._poll_once(computer, poll_gpu=want_gpu)
                self._stop.wait(self.interval)
        finally:
            try:
                computer.Close()
            except Exception:
                pass

    def _poll_once(self, computer, *, poll_gpu: bool = True) -> None:
        """执行单轮 LHM 扫描; 当 poll_gpu=False 时彻底跳过 GPU 硬件的 Update() 调用。"""
        cpu = 0.0
        gpu = 0.0
        gpu_hs = None
        cpu_p = None
        gpu_p = None
        gpus = []
        cpu_l = gpu_l = ram_u = disk_a = None
        gpu_temp_source = 'unavailable' if poll_gpu else 'not_polled'
        gpu_temp_reason = 'no_adapter' if poll_gpu else 'not_polled'
        cpu_name = ''
        gpu_name = ''
        try:
            cpu_hits = {}
            for hw in computer.Hardware:
                if self._stop.is_set(): return
                ht = str(hw.HardwareType)
                if 'Gpu' in ht and not poll_gpu:
                    continue
                if self._stop.is_set(): return
                hw.Update()
                if self._stop.is_set(): return
                hw_name = str(hw.Name)
                if 'Cpu' in ht:
                    if not cpu_name: cpu_name = hw_name
                    self._scan_cpu(hw, cpu_hits)
                if 'Gpu' in ht:
                    g_temp, g_hs, g_power = self._scan_gpu(hw)
                    gpus.append((hw_name, g_temp, g_hs, g_power, hw))
                if self._stop.is_set(): return
            # CPU (Package 优先; 不再把所有传感器混起来取 max, 见 _pick_cpu)
            cpu = self._pick_cpu(cpu_hits)
            # GPU 选择: NVIDIA 优先, 其次 AMD, 再 Intel; 同厂商取温度高的
            def _prio(name: str) -> int:
                n = name.lower()
                if 'nvidia' in n or 'geforce' in n or 'rtx' in n or 'gtx' in n: return 0
                return 1 if ('radeon' in n or 'amd' in n) else 2
            if self._stop.is_set(): return
            if poll_gpu and gpus:
                gpus.sort(key=lambda x: (_prio(x[0]), -(x[1] or -1)))
                gpu_name, gpu_temp, gpu_hs, gpu_p, selected = gpus[0]
                if gpu_temp is not None:
                    gpu_temp_source, gpu_temp_reason = 'lhm', None
                elif str(selected.HardwareType) == 'GpuIntel':
                    ident = str(selected.Identifier)
                    if self._stop.is_set(): return
                    from .intel_gpu_temperature import read_temperature
                    gpu_temp, result = read_temperature(ident)
                    gpu_temp_source, gpu_temp_reason = ('wddm', None) if gpu_temp is not None else (gpu_temp_source, result)
                else:
                    gpu_temp_reason = 'no_lhm_temperature'
                gpu = gpu_temp or 0.0
            if self._stop.is_set(): return
            cpu_p = self._scan_cpu_power(computer)
            if self._stop.is_set(): return
            cpu_l, gpu_l, ram_u, disk_a = self._scan_extra(computer, include_gpu=poll_gpu)
        except Exception:
            if self._stop.is_set(): return
            import traceback
            traceback.print_exc()
        if self._stop.is_set(): return
        cpu_ok = cpu > 0
        cpu_reason = REASON_OK if cpu_ok else self._cpu_fail_reason()
        if self._stop.is_set(): return
        with self._lock:
            self.cpu, self.cpu_ok, self.cpu_reason = cpu, cpu_ok, cpu_reason
            if cpu_name: self.cpu_name = cpu_name
            self.cpu_load, self.ram_used, self.disk_active = cpu_l, ram_u, disk_a
            self.cpu_power = cpu_p
            if poll_gpu and self._poll_gpu:
                self.gpu, self.gpu_hotspot = gpu, gpu_hs
                self.gpu_temp_source, self.gpu_temp_reason = gpu_temp_source, gpu_temp_reason
                if gpu_name: self.gpu_name = gpu_name
                self.gpu_load, self.gpu_power = gpu_l, gpu_p
            else:
                self._clear_gpu_fields_locked()

    def _valid(self, v) -> bool:
        return v is not None and 1.0 < float(v) < 120.0

    def _scan_cpu(self, hw, cpu_out: dict):
        """收集 CPU 温度候选, **按类型分类** (由 `_pick_cpu` 决定用哪个)。

        ⚠️ 2026-10-18 用户反馈"CPU 温度一直偏高一些"(工具箱 64°C vs AIDA64 Package 51°C):
        旧版把所有匹配项 (Package / Tctl/Tdie / Core #N (SMU)) 混在一个列表里取 **max**,
        而 AMD 的 SMU 单核读数与 Tctl 可能带偏移 ⇒ 最大值比真实封装温度高 10°C+。
        """
        if self._stop.is_set(): return
        for s in hw.Sensors:
            if 'Temperature' not in str(s.SensorType) or not self._valid(s.Value):
                continue
            n = str(s.Name)
            v = float(s.Value)
            if 'Package' in n:
                cpu_out.setdefault('package', []).append(v)
            elif 'Tdie' in n:
                cpu_out.setdefault('tdie', []).append(v)
            elif 'Tctl' in n:
                cpu_out.setdefault('tctl', []).append(v)
            elif 'Core' in n:
                cpu_out.setdefault('core', []).append(v)
        for sub in hw.SubHardware:
            if self._stop.is_set(): return
            try: sub.Update()
            except Exception: pass
            if not self._stop.is_set(): self._scan_cpu(sub, cpu_out)

    @staticmethod
    def _pick_cpu(out: dict) -> float:
        """CPU 温度取值优先级: **Package > Tdie > Tctl > 各核中位数**。

        Package 是 AMD/Intel 都标准的封装温度, 与 AIDA64 / HWiNFO 的 "CPU Package" 口径一致。
        各核中位数作为兜底 (抗单核尖刺)。绝不把不同量纲的传感器混在一起取最大值。
        """
        for key in ('package', 'tdie', 'tctl'):
            vals = out.get(key) or []
            if vals:
                return max(vals)
        cores = sorted(out.get('core') or [])
        if cores:
            return cores[len(cores) // 2]
        return 0.0

    def _scan_gpu(self, hw) -> tuple[float | None, float | None, float | None]:
        """返回 (温度, 热点温度, 功耗W)"""
        temp = hotspot = power = None
        if self._stop.is_set(): return temp, hotspot, power
        for s in hw.Sensors:
            st = str(s.SensorType)
            if st == 'Temperature' and self._valid(s.Value):
                n = str(s.Name)
                if 'GPU Core' in n or 'GPU Temperature' in n:
                    temp = float(s.Value)
                if 'Hot Spot' in n:
                    hotspot = float(s.Value)
            if st == 'Power':
                try:
                    v = float(s.Value)
                    if v > 0:
                        power = max(power or 0.0, v)
                except (TypeError, ValueError):
                    pass
        for sub in hw.SubHardware:
            if self._stop.is_set(): break
            try: sub.Update()
            except Exception: pass
            if self._stop.is_set(): break
            t2, h2, p2 = self._scan_gpu(sub)
            if temp is None: temp = t2
            if hotspot is None: hotspot = h2
            if power is None: power = p2
        return temp, hotspot, power

    def _scan_extra(self, computer, *, include_gpu: bool = True):
        """负载体 (0.1.8 参数页 + 0.2.1 浮窗): 返回 (CPU负载%, GPU负载%, 内存占用%, 磁盘活动%)。
        同时更新显存用量 (vram_used_gb / vram_total_gb, 独显优先)。"""
        cpu_l = gpu_l = ram_u = disk_a = None
        vram_cands = []   # (prio, total_mb, used_mb)
        for hw in computer.Hardware:
            if self._stop.is_set(): return cpu_l, gpu_l, ram_u, disk_a
            ht = str(hw.HardwareType)
            if 'Cpu' in ht:
                for s in hw.Sensors:
                    if str(s.SensorType) == 'Load' and s.Value is not None:
                        n = str(s.Name).lower()
                        if n in ('cpu total', 'total', 'core #1 - total') or 'total' in n:
                            try:
                                cpu_l = float(s.Value)
                            except (TypeError, ValueError):
                                pass
            elif 'Gpu' in ht:
                if not include_gpu:
                    continue
                hw_name = str(hw.Name).lower()
                prio = 0 if ('nvidia' in hw_name or 'geforce' in hw_name or 'rtx' in hw_name or 'gtx' in hw_name) else (
                    1 if ('radeon' in hw_name or 'amd' in hw_name) else 2)
                g_used_mb = None
                g_total_mb = None
                for s in hw.Sensors:
                    st = str(s.SensorType)
                    if st == 'Load' and s.Value is not None:
                        n = str(s.Name).lower()
                        if 'core' in n or 'gpu total' in n or n == 'load':
                            try:
                                v = float(s.Value)
                                gpu_l = v if gpu_l is None else max(gpu_l, v)
                            except (TypeError, ValueError):
                                pass
                    elif st == 'SmallData' and s.Value is not None:
                        n = str(s.Name).lower()
                        try:
                            v = float(s.Value)
                        except (TypeError, ValueError):
                            continue
                        if v <= 0:
                            continue
                        if n == 'gpu memory used' or (g_used_mb is None and 'dedicated memory used' in n):
                            g_used_mb = v
                        elif n == 'gpu memory total' or (g_total_mb is None and 'dedicated memory total' in n):
                            g_total_mb = v
                if g_used_mb is not None or g_total_mb is not None:
                    vram_cands.append((prio, -(g_total_mb or 0.0), g_used_mb, g_total_mb))
            elif 'Storage' in ht:
                for s in hw.Sensors:
                    if str(s.SensorType) == 'Load' and s.Value is not None:
                        try:
                            v = float(s.Value)
                            disk_a = v if disk_a is None else max(disk_a, v)
                        except (TypeError, ValueError):
                            pass
        if not include_gpu:
            with self._lock:
                self.vram_used_gb = None
                self.vram_total_gb = None
        elif vram_cands:
            vram_cands.sort(key=lambda x: (x[0], x[1]))
            _, _, u_mb, t_mb = vram_cands[0]
            with self._lock:
                self.vram_used_gb = round(u_mb / 1024.0, 1) if u_mb is not None else None
                self.vram_total_gb = round(t_mb / 1024.0, 1) if t_mb is not None else None
        return cpu_l, gpu_l, ram_u, disk_a

    @staticmethod
    def _disk_percent() -> float | None:
        """系统盘空间占用% (ctypes GetDiskFreeSpaceEx, 对齐官方"磁盘占用率"语义)。"""
        import ctypes
        try:
            total = ctypes.c_ulonglong()
            free = ctypes.c_ulonglong()
            r = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
                os.environ.get('SystemDrive', 'C:') + os.sep,
                None, ctypes.byref(total), ctypes.byref(free))
            if r and total.value > 0:
                return round((total.value - free.value) * 100.0 / total.value, 1)
        except Exception:
            pass
        return None

    @staticmethod
    def _ram_info() -> tuple[float | None, float | None, float | None]:
        """物理内存状态 (ctypes GlobalMemoryStatusEx, 零依赖):
        返回 (占用百分比, 已用GB, 总量GB)。"""
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                        ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                        ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
        try:
            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(st)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                pct = float(st.dwMemoryLoad)
                tot_gb = round(st.ullTotalPhys / (1024.0 ** 3), 1)
                used_gb = round((st.ullTotalPhys - st.ullAvailPhys) / (1024.0 ** 3), 1)
                return pct, used_gb, tot_gb
        except Exception:
            pass
        return None, None, None

    @staticmethod
    def _ram_percent() -> float | None:
        """内存占用% (ctypes GlobalMemoryStatusEx, 零依赖)。"""
        pct, _, _ = TempReader._ram_info()
        return pct

    def load_snapshot(self) -> dict:
        """负载体快照 (0.1.8 参数页 + 0.2.1 性能浮窗):
        {'cpu_load','gpu_load','ram','ram_used_gb','ram_total_gb','vram_used_gb','vram_total_gb','disk','disk_active'}。
        内存走 GlobalMemoryStatusEx (零依赖); CPU/GPU 负载与显存/磁盘活动走 LHM。"""
        pct, used_gb, tot_gb = self._ram_info()
        with self._lock:
            return {'cpu_load': self.cpu_load, 'gpu_load': self.gpu_load,
                    'ram': pct, 'ram_used_gb': used_gb, 'ram_total_gb': tot_gb,
                    'vram_used_gb': self.vram_used_gb, 'vram_total_gb': self.vram_total_gb,
                    'disk': self._disk_percent(),
                    'disk_active': self.disk_active}

    def _scan_cpu_power(self, computer) -> float | None:
        for hw in computer.Hardware:
            if self._stop.is_set(): return None
            if 'Cpu' not in str(hw.HardwareType):
                continue
            # 主循环已对顶层硬件做过 Update(), 此处不再重复 (审计 G9)
            for s in hw.Sensors:
                if str(s.SensorType) == 'Power' and s.Value is not None and 'package' in str(s.Name).lower():
                    return float(s.Value)
            for sub in hw.SubHardware:
                if self._stop.is_set(): return None
                try: sub.Update()
                except Exception: pass
                if self._stop.is_set(): return None
                for s in sub.Sensors:
                    if str(s.SensorType) == 'Power' and s.Value is not None: return float(s.Value)
        return None


if __name__ == '__main__':
    r = TempReader(interval=0.8)
    r.start()
    for _ in range(8):
        time.sleep(1)
        print(f"CPU={r.cpu:.1f} ({r.cpu_name}) {r.cpu_power}W | "
              f"GPU={r.gpu:.1f} ({r.gpu_name}) {r.gpu_power}W")
    r.stop()
