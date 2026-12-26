"""Foreground-process scene automation for BRB03 (independent of protected Pro core)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Callable

from .brb03_profiles import DEFAULT_BRB03_CURVE, resolve_brb03_curve_profile
from .brb03_protocol import MAX_RPM, MIN_RPM

_MAX_RESTORE_ATTEMPTS = 2

# Map Pro/config light_mode IDs (0x11=17 flow, 2=cycle, 3=breath, 4=steady, 5=blink, 6=reactive, 8=refresh)
# as well as native BRB03 presets (1..8) into valid BRB03 1..8 presets.
_LIGHT_MODE_TO_BRB03_PRESET = {
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    5: 5,
    6: 6,
    7: 7,
    8: 8,
    0x11: 1,
}


def foreground_process_name() -> str:
    """Best-effort lowercase foreground executable basename on Windows."""
    if os.name != 'nt':
        return ''
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ''
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ''
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ''
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ''
    return ''


def match_brb03_scene(profiles: list[dict], proc_name: str) -> tuple[int | None, dict | None]:
    proc = str(proc_name or '').strip().lower()
    if not proc or not isinstance(profiles, list):
        return None, None
    for idx, prof in enumerate(profiles):
        if not isinstance(prof, dict) or not prof.get('enabled'):
            continue
        tokens = [str(t or '').strip().lower() for t in (prof.get('processes') or ()) if str(t or '').strip()]
        if any(tok in proc for tok in tokens):
            return idx, prof
    return None, None


def _gear_for_rpm(rpm: int) -> tuple[int, int]:
    clamped = max(MIN_RPM, min(MAX_RPM, int(rpm)))
    if clamped <= 1800:
        return 1, clamped
    if clamped <= 2800:
        return 2, clamped
    return 3, clamped


def _preset_for_light_mode(mode: int) -> int | None:
    try:
        val = int(mode)
    except (TypeError, ValueError):
        return None
    if val < 0:
        return None
    return _LIGHT_MODE_TO_BRB03_PRESET.get(val)


def _resolve_brightness(rgb_dict: dict | None, default: int = 80) -> int:
    raw = (rgb_dict or {}).get('brightness')
    if raw is None:
        return default
    try:
        return max(0, min(100, int(raw)))
    except (TypeError, ValueError):
        return default


class Brb03SceneController:
    """Apply and restore BRB03 fan/curve/RGB configs on foreground process matches."""

    def __init__(
        self,
        get_config: Callable[[], object],
        get_device_state: Callable[[], dict],
        dispatch_control: Callable[[str, dict], bool],
        *,
        foreground_fn: Callable[[], str] = foreground_process_name,
        verify_restore: bool = False,
        log: Callable[[str], None] | None = None,
    ):
        self._get_config = get_config
        self._get_device_state = get_device_state
        self._dispatch = dispatch_control
        self._verify_restore = verify_restore
        self._foreground_fn = foreground_fn
        self._log = log or (lambda _msg: None)
        self._active_idx: int | None = None
        self._active_prof: dict | None = None
        self._saved_cooling: dict | None = None
        self._saved_rgb_effect: dict | None = None
        self._scene_applied: bool = False
        self._restoring: bool = False
        self._restore_attempts = 0
        self._restore_sequence = 0
        self._restore_request: int | None = None
        self._pending_steps: list[tuple[str, dict]] = []

    @property
    def active_index(self) -> int | None:
        return self._active_idx

    def reset(self) -> None:
        self._active_idx = None
        self._active_prof = None
        self._saved_cooling = None
        self._saved_rgb_effect = None
        self._scene_applied = False
        self._restoring = False
        self._restore_attempts = 0
        self._restore_request = None
        self._pending_steps.clear()

    def _capture_snapshot_if_missing(self, dev_state: dict) -> None:
        cooling = (dev_state or {}).get('cooling')
        if not self._saved_cooling and isinstance(cooling, dict) and cooling:
            self._saved_cooling = dict(cooling)
        rgb_eff = (dev_state or {}).get('rgb_effect')
        if not self._saved_rgb_effect and isinstance(rgb_eff, dict) and rgb_eff:
            self._saved_rgb_effect = dict(rgb_eff)

    def _enqueue_restore(self) -> None:
        self._restore_attempts = 0
        self._pending_steps.clear()
        saved_c = self._saved_cooling or {}
        if saved_c.get('mode') == 'curve':
            pts = saved_c.get('curve') or [list(x) for x in DEFAULT_BRB03_CURVE]
            src = 1 if saved_c.get('index') == 1 else 0
            self._pending_steps.append(('curve', {'points': [list(x) for x in pts], 'temperature_source': src}))
        elif saved_c.get('mode') == 'fixed':
            lvl = saved_c.get('level')
            rpm = saved_c.get('rpm')
            if isinstance(lvl, int) and 1 <= lvl <= 3 and isinstance(rpm, int) and MIN_RPM <= rpm <= MAX_RPM:
                self._pending_steps.append(('fixed', {'gear': lvl, 'rpm': rpm}))
        saved_rgb = self._saved_rgb_effect or {}
        eff = saved_rgb.get('effect')
        if isinstance(eff, int) and 1 <= eff <= 8:
            bright = _resolve_brightness(saved_rgb)
            rgb = saved_rgb.get('rgb') or [0, 255, 0]
            self._pending_steps.append(('rgb_effect', {
                'preset': eff,
                'brightness': bright,
                'rgb': tuple(int(c) for c in rgb[:3]),
            }))
        if self._pending_steps:
            self._restoring = True
        else:
            self._restoring = False
            self._scene_applied = False
            self._saved_cooling = None
            self._saved_rgb_effect = None

    def _enqueue_profile(self, cfg, prof: dict, dev_state: dict) -> None:
        self._restore_attempts = 0
        self._pending_steps.clear()
        scheme = str(prof.get('scheme') or '').strip()
        rpm = int(prof.get('rpm', 0) or 0)
        if scheme:
            pts, src = resolve_brb03_curve_profile(cfg, scheme)
            self._pending_steps.append(('curve', {'points': pts, 'temperature_source': src}))
        elif rpm > 0:
            gear, clamped = _gear_for_rpm(rpm)
            self._pending_steps.append(('fixed', {'gear': gear, 'rpm': clamped}))

        preset = _preset_for_light_mode(int(prof.get('light_mode', -1)))
        if preset is not None:
            cur_rgb = (dev_state or {}).get('rgb_effect') or {}
            bright = _resolve_brightness(cur_rgb)
            rgb = cur_rgb.get('rgb') or [0, 255, 0]
            self._pending_steps.append(('rgb_effect', {
                'preset': preset,
                'brightness': bright,
                'rgb': tuple(int(c) for c in rgb[:3]),
            }))

    def _finish_restore_step(self) -> None:
        self._pending_steps.pop(0)
        self._restore_attempts = 0
        if not self._pending_steps:
            self._restoring = False
            self._scene_applied = False
            self._saved_cooling = None
            self._saved_rgb_effect = None

    def on_control_result(self, result: dict) -> None:
        """Commit a restore step only after the worker verifies the device readback."""
        if self._restore_request is None:
            return
        values = result.get('request_values') or {}
        if values.get('_scene_restore_request') != self._restore_request:
            if result.get('ok') is False and not result.get('action'):
                # The worker clears its queue when the connection is released.
                self.reset()
            return
        if result.get('action') != self._pending_steps[0][0]:
            return
        self._restore_request = None
        if result.get('uncertain_write') is True:
            self._pending_steps.clear()
            self._restoring = False
            self._scene_applied = False
            self._restore_attempts = _MAX_RESTORE_ATTEMPTS
            self._log('[BRB03 情景] 恢复写入超时或异常，结果未确认，已停止自动重试，请刷新核对设备状态')
        elif result.get('verified') is True:
            self._finish_restore_step()
        elif self._restore_attempts < _MAX_RESTORE_ATTEMPTS:
            self._log('[BRB03 情景] 恢复回读未通过，保留原配置并等待重试')
        else:
            self._log('[BRB03 情景] 恢复失败，已保留原配置快照，请核对设备档位')

    def tick(
        self,
        connected: bool,
        model_id: str,
        *,
        busy: bool = False,
        paused: bool = False,
        capturing: bool = False,
        simulated: bool = False,
    ) -> str | None:
        if not connected or model_id != 'BRB03' or paused or capturing or simulated:
            if not connected or model_id != 'BRB03':
                self.reset()
            return None

        # A pending manual readback can supersede the last physical push.
        if busy or self._restore_request is not None:
            return None

        cfg = self._get_config()
        if cfg is None:
            return None

        if not bool(getattr(cfg, 'scene_enabled', False)):
            if self._active_idx is not None:
                self._active_idx = None
                self._active_prof = None
                if self._scene_applied:
                    self._enqueue_restore()
                    self._log('[BRB03 情景] 已关闭情景联动，准备恢复原配置')
                else:
                    self._pending_steps.clear()
                    self._saved_cooling = None
                    self._saved_rgb_effect = None
                    self._restoring = False
        else:
            proc = self._foreground_fn() or ''
            idx, prof = match_brb03_scene(getattr(cfg, 'scene_profiles', []) or [], proc)
            if idx != self._active_idx:
                dev_state = self._get_device_state() or {}
                if idx is not None and prof is not None:
                    if self._active_idx is None and not self._restoring and not self._scene_applied:
                        self._saved_cooling = dict(dev_state['cooling']) if isinstance(dev_state.get('cooling'), dict) and dev_state.get('cooling') else None
                        self._saved_rgb_effect = dict(dev_state['rgb_effect']) if isinstance(dev_state.get('rgb_effect'), dict) and dev_state.get('rgb_effect') else None
                    elif self._restoring:
                        # Overlapping transition into B cancels A's pending restore while preserving pre-A snapshot.
                        self._restoring = False
                    self._active_idx = idx
                    self._active_prof = dict(prof)
                    self._enqueue_profile(cfg, prof, dev_state)
                    self._log(f'[BRB03 情景] 命中「{prof.get("name", "")}」({proc})')
                elif self._active_idx is not None:
                    self._active_idx = None
                    self._active_prof = None
                    if self._scene_applied:
                        self._enqueue_restore()
                        self._log('[BRB03 情景] 已离开情景，恢复原配置')
                    else:
                        self._pending_steps.clear()
                        self._saved_cooling = None
                        self._saved_rgb_effect = None
                        self._restoring = False

        if not self._pending_steps:
            return None
        if self._restoring and self._restore_attempts >= _MAX_RESTORE_ATTEMPTS:
            return None
        action, values = self._pending_steps[0]
        if not self._restoring and not self._scene_applied:
            live_state = self._get_device_state() or {}
            self._capture_snapshot_if_missing(live_state)
            if action == 'rgb_effect' and isinstance(live_state.get('rgb_effect'), dict) and live_state['rgb_effect']:
                cur_rgb = live_state['rgb_effect']
                values = {
                    'preset': values['preset'],
                    'brightness': _resolve_brightness(cur_rgb),
                    'rgb': tuple(int(c) for c in (cur_rgb.get('rgb') or [0, 255, 0])[:3]),
                }
        if self._restoring and self._verify_restore:
            self._restore_sequence += 1
            request = self._restore_sequence
            if not self._dispatch(action, {**values, '_scene_restore_request': request}):
                return None
            self._restore_request = request
            self._restore_attempts += 1
            return action

        if not self._dispatch(action, values):
            return None
        if self._restoring:
            self._finish_restore_step()
        else:
            self._pending_steps.pop(0)
            self._scene_applied = True
        return action
