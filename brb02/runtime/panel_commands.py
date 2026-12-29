"""Panel-side temperature/config mirrors and IPC command mixin for PanelWorkerProxy."""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
import time

from PySide6.QtCore import QThread

from brb02.config import Config
from brb02.preview_device import PreviewTemperatures
from brb02.service import DeviceWorker
from brb02.temps import _PAWNIO_REPAIR_BUSY, _cached_driver_info
from .engine import SYNCABLE_CONFIG_KEYS


@dataclass
class PanelTemperatures(PreviewTemperatures):
    """Panel-side temperature & load mirror synchronized from Alp Cooler Engine."""

    cpu_load: float | None = None
    gpu_load: float | None = None
    ram: float | None = None
    ram_used_gb: float | None = None
    ram_total_gb: float | None = None
    vram_used_gb: float | None = None
    vram_total_gb: float | None = None
    disk: float | None = None
    disk_active: float | None = None
    cpu_reason: str | None = None
    is_admin: bool = False
    pawnio_version: str | None = None
    pawnio_service: dict | None = None
    lhm_version: str = ''
    lhm_error: str = ''
    gpu_temp_source: str = 'init'
    gpu_temp_reason: str | None = None

    def driver_info(self) -> dict:
        return _cached_driver_info(self)

    def load_snapshot(self) -> dict:
        return {
            'cpu_load': self.cpu_load,
            'gpu_load': self.gpu_load,
            'ram': self.ram,
            'ram_used_gb': self.ram_used_gb,
            'ram_total_gb': self.ram_total_gb,
            'vram_used_gb': self.vram_used_gb,
            'vram_total_gb': self.vram_total_gb,
            'disk': self.disk,
            'disk_active': self.disk_active,
        }


class RemoteEngineConfig(Config):
    """Panel-side config mirror; save() syncs only changed keys back to Alp Cooler Engine."""

    _sync_callback = None
    _suppress_sync = False
    _last_synced = None

    def apply_remote(self, patch_data: dict) -> bool:
        if not isinstance(patch_data, dict):
            return False
        changed = False
        object.__setattr__(self, '_suppress_sync', True)
        try:
            for key, value in patch_data.items():
                if key in SYNCABLE_CONFIG_KEYS and hasattr(self, key) and getattr(self, key) != value:
                    setattr(self, key, value)
                    changed = True
            self._normalize()
            object.__setattr__(self, '_last_synced', self.export_syncable())
        finally:
            object.__setattr__(self, '_suppress_sync', False)
        return changed

    def export_syncable(self) -> dict:
        full = asdict(self)
        return {k: full[k] for k in SYNCABLE_CONFIG_KEYS if k in full}

    def save(self):
        if getattr(self, '_suppress_sync', False):
            return
        cb = getattr(self, '_sync_callback', None)
        if cb is None:
            return
        current = self.export_syncable()
        baseline = getattr(self, '_last_synced', None) or {}
        delta = {k: v for k, v in current.items() if baseline.get(k) != v}
        if not delta:
            return
        object.__setattr__(self, '_last_synced', current)
        cb(delta)


@dataclass
class _PendingLightWrite:
    target: object
    base_gen: int | None
    min_gen: int | None
    seq: int
    deadline: float


@dataclass
class _AcceptedScreen:
    cmd: str
    ack_ts: float
    poll_floor: float | None = None


class _PanelProxyCommandsMixin:
    """RPC and fire-and-forget command forwarding methods for PanelWorkerProxy."""

    def apply_fixed_rpm(self, rpm: int, manual: bool = True, quiet: bool = False):
        self._last_sent_rpm = int(rpm)
        self._last_send_source = 'manual'
        self._send('apply_fixed_rpm', rpm=int(rpm), manual=bool(manual), quiet=bool(quiet))

    def request_protocol_capture(self, path, observe_seconds=0, *, comprehensive=False):
        return self.device.connected and self.device.model_id == 'BRB03' and self._send(
            'request_protocol_capture',
            path=str(path),
            seconds=int(observe_seconds),
            comprehensive=bool(comprehensive),
        )

    def cancel_protocol_capture(self):
        self._send('cancel_protocol_capture')

    def mark_protocol_capture(self):
        self._send('mark_protocol_capture')

    def is_transport_released(self):
        return self.connection_paused_released

    def pause_connection(self):
        self.connection_paused_released = False
        return self._send('pause_connection')

    def resume_connection(self):
        self._send('resume_connection')

    def request_reconnect(self, channel):
        self._send('request_reconnect', channel=str(channel))

    def set_brb03_controls(self, enabled):
        self.device.allow_controls = bool(enabled)
        self._send('set_brb03_controls', enabled=bool(enabled))

    def set_brb03_fixed_experiment(self, enabled):
        self.device.allow_fixed_experiment = bool(enabled)
        self._send('set_brb03_fixed_experiment', enabled=bool(enabled))

    def request_brb03_control(self, action, values=None):
        return self._send('request_brb03_control', action=str(action), values=values or {})

    def request_brb03(self, packet, allow_fixed=False):
        raw = bytes(packet).hex() if isinstance(packet, (bytes, bytearray)) else str(packet or '')
        return bool(raw) and self._send('request_brb03', packet=raw, allow_fixed=bool(allow_fixed))

    def read_device_button_profiles(self) -> int:
        ok, data, _err = self._call('read_device_button_profiles', timeout_ms=8000)
        if not ok or not isinstance(data, dict):
            return 0
        profs = data.get('button_profiles')
        if isinstance(profs, list) and isinstance(self.config, RemoteEngineConfig):
            self.config.apply_remote({'button_profiles': profs})
        return int(data.get('count', 0) or 0)

    def read_param_page_layout(self):
        ok, data, _err = self._call('read_param_page_layout', timeout_ms=4000)
        if not ok or not isinstance(data, dict):
            return None
        return data.get('layout')

    def debug_send(self, hex_str: str) -> str:
        ok, data, err = self._call('debug_send', hex_str=str(hex_str or ''), timeout_ms=4000)
        if not ok or not isinstance(data, dict):
            return f'发送失败: {err or "未响应"}'
        return str(data.get('result', ''))

    def export_diagnostics(self, out_path: str, extra: dict | None = None) -> str:
        ok, data, err = self._call('export_diagnostics', path=str(out_path), extra=extra or {}, timeout_ms=10000)
        if not ok or not isinstance(data, dict) or not data.get('path'):
            raise RuntimeError(err or '诊断导出失败')
        return str(data['path'])

    def clear_engine_logs(self):
        self._send('clear_logs')

    def forward_panel_log(self, text: str):
        if self._send_fn is None:
            return
        if QThread.currentThread() == self.thread():
            self._send('panel_log', text=str(text))
        else:
            self._dispatchLog.emit(str(text))

    def show_tray_notice(self, title: str, text: str, *, warning: bool = False):
        self._send('show_tray_notice', title=str(title), text=str(text), warning=bool(warning))

    def notify_tray_close(self):
        self._send('tray_close_notice')

    def request_engine_exit(self):
        self._send('request_exit')

    def request_pawnio_action(self, action: str) -> tuple[bool, str]:
        if action not in ('install', 'repair'):
            return False, '未知的 PawnIO 操作。'
        if self.pawnio_busy:
            return False, _PAWNIO_REPAIR_BUSY
        self.pawnio_busy = True
        ok, _, error = self._call('pawnio_action', action=action)
        if not ok and error != _PAWNIO_REPAIR_BUSY:
            self.pawnio_busy = False
        return ok, error

    def request_app_restart(self):
        self._send('restart_as_admin')

    def _send_light(self, cmd, field, value, **payload):
        old, info = getattr(self.device, field), self._info
        pending = self._pending_light.get(field)
        base_gen = self._light_generations.get(field)
        if pending is not None:
            base_gen = pending.base_gen
            min_gen = pending.min_gen + 1 if pending.min_gen is not None else None
        else:
            min_gen = base_gen + 1 if base_gen is not None else None
        seq = self._light_write_seqs.get(field, 0) + 1
        self._light_write_seqs[field] = seq
        self._pending_light[field] = _PendingLightWrite(
            target=value, base_gen=base_gen, min_gen=min_gen, seq=seq, deadline=time.monotonic() + 2.0)
        setattr(self.device, field, value)
        self._info = None
        sent = False
        try:
            sent = self._send(cmd, client_id=self._light_client_id, write_seq=seq, **payload)
            return sent
        finally:
            if not sent:
                setattr(self.device, field, old)
                self._info = info
                if pending is None:
                    self._pending_light.pop(field, None)
                else:
                    self._pending_light[field] = pending

    def set_rgb(self, on: bool):
        return self._send_light('set_rgb', 'rgb_on', bool(on), on=bool(on))

    def get_rgb_switch(self):
        return self.device.rgb_on

    def set_lighting(self, mode, speed, brightness, color_mode, rgb, color_option=None):
        mode_b = (int(mode) & 0xFF) if color_option is None else (
            ((int(color_option) & 0x0F) << 4) | (int(mode) & 0x0F)
        )
        lighting = DeviceWorker._json_safe_lighting({
            'mode': mode_b, 'speed': speed, 'brightness': brightness,
            'color_mode': color_mode, 'rgb': rgb,
        })
        return self._send_light('set_lighting', 'lighting', lighting, mode=int(mode), speed=int(speed),
                                brightness=int(brightness), color_mode=int(color_mode),
                                rgb=[int(c) for c in rgb[:3]], color_option=color_option)

    def get_lighting(self):
        return dict(self.device.lighting) if getattr(self.device, 'lighting', None) else None

    def apply_light_mode_effects(self, mode: int):
        self._send('apply_light_mode_effects', mode=int(mode))

    def set_audio_sensitivity(self, name: str):
        self._send('set_audio_sensitivity', name=str(name))

    def gear_light_hook(self, gear: int):
        self._send('gear_light_hook', gear=int(gear))

    def set_device_switches(self, smart_startstop: bool, power_on: bool):
        self._send('set_device_switches', smart_startstop=bool(smart_startstop), power_on=bool(power_on))

    def get_lcd_switch_status(self):
        if not self.device.connected or self.device.model_id != 'BRB02':
            return None
        if self._send_fn is not None:
            generation = self._lcd_generation
            ok, data, _err = self._call('get_lcd_switch_status', timeout_ms=3000)
            if (generation != self._lcd_generation or not ok
                    or not isinstance(data, dict) or data.get('state') is None):
                return None
            self.device.screen_on = bool(data['state'])
            return self.device.screen_on
        return getattr(self.device, 'screen_on', None)

    def set_lcd_switch(self, enabled: bool):
        if self._send_fn is not None:
            ok, data, _err = self._call('set_lcd_switch', on=bool(enabled), timeout_ms=4000)
            if ok and isinstance(data, dict):
                state = data.get('state')
                if state is not None:
                    self.device.screen_on = bool(state)
                return state
            return None
        self.device.screen_on = bool(enabled)
        return self.device.screen_on

    def start_image_upload(self, path, flip_h=False, flip_v=False, fit='stretch', zoom=100, pan_x=0, pan_y=0):
        ok = self._send('start_image_upload', path=str(path), flip_h=bool(flip_h), flip_v=bool(flip_v),
                        fit=str(fit), zoom=int(zoom), pan_x=int(pan_x), pan_y=int(pan_y))
        if ok:
            self.screen_active = True
        return ok

    def cancel_image_upload(self):
        self._send('cancel_image_upload')

    def start_screen_read(self):
        ok = self._send('start_screen_read')
        if ok:
            self.screen_active = True
        return ok

    def restore_info_card(self):
        will_upload = bool(self.device.connected and self.device.conn_type == 'usb')
        if not self._send('restore_info_card', upload=will_upload):
            return False
        if will_upload and self._has_pending_screen_upload():
            self.screen_active = True
        return True

    def apply_brb02_onboard_curve(self, points=None, source=None, level=None, enable=True):
        self.flush_config()
        ok, data, error = self._call('apply_brb02_onboard_curve', points=points, source=source,
                                     level=level, enable=enable, timeout_ms=12000)
        return data if ok else dict(ok=False, applied=False, points=points, source=source,
                                    level=level, readback=None, message=error)

    def read_brb02_onboard_curve(self, level=None):
        ok, data, error = self._call('read_brb02_onboard_curve', level=level, timeout_ms=6000)
        return data if ok else dict(ok=False, message=error)

    def send_param_page_config(self):
        self.flush_config()
        self._send('send_param_page_config')

    def apply_button_profiles(self, profiles, only=0):
        self.flush_config()
        ok, data, error = self._call('apply_button_profiles', profiles=profiles, only=only, timeout_ms=15000)
        if not ok or not isinstance(data, dict):
            return dict(ok=False, written=0, failed=[only] if only else list(range(1, 5)),
                        button_profiles=copy.deepcopy(self.config.button_profiles),
                        message=f'写槽结果未确认 · {error}')
        if isinstance(data.get('button_profiles'), list):
            self.config.apply_remote({'button_profiles': data['button_profiles']})
        return data

    def request_button_push(self, level: int = 0):
        self.flush_config()
        self._send('request_button_push', level=int(level))

    def reset_learning(self):
        self._send('reset_learning')

    def set_gpu_read_mode(self, mode: str):
        self._send('set_gpu_read_mode', mode=str(mode))

    def request_admin_restart(self):
        self._send('restart_as_admin')

    def reload_extensions(self):
        if self._send_fn is not None:
            ok, data, _err = self._call('reload_extensions', timeout_ms=3000)
            return data if ok and isinstance(data, dict) else None
        return None

    def select_brb03_gear(self, gear: int) -> bool:
        return bool(self._send('select_brb03_gear', gear=int(gear)))

    def toggle_brb03_smart(self, on: bool | None = None) -> bool:
        if on is None:
            return bool(self._send('toggle_brb03_smart'))
        return bool(self._send('toggle_brb03_smart', on=bool(on)))

    def sync_config_patch(self, patch_data: dict) -> bool:
        if not isinstance(patch_data, dict):
            return False
        return bool(self._send('sync_config', patch=patch_data))
