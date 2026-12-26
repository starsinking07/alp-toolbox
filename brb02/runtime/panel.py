"""On-demand GUI process (Alp Control Panel) synchronized with Alp Cooler Engine."""
from __future__ import annotations

import argparse
from collections import deque
import copy
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from PySide6.QtCore import QEventLoop, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QFontDatabase
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from brb02.config import Config
from brb02.device_models import model_info
from brb02.diagnostics import IS_PREVIEW_BUILD
from brb02.gui.main_window import MainWindow, _make_app_icon
from brb02.gui.theme import build_palette, build_qss
from brb02.logbuf import LOGBUF
from brb02.preview_device import PreviewTemperatures, PreviewWorker
from brb02.service import DeviceWorker
from brb02.temps import _PAWNIO_REPAIR_BUSY, _cached_driver_info
from . import ROLE_ENGINE, ROLE_PANEL, ROLE_SENSOR, main_executable, query_process_memory_mb
from .engine import ENGINE_ENDPOINT, MAX_SNAPSHOT, PANEL_TITLE, SYNCABLE_CONFIG_KEYS, _json_safe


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


class PanelWorkerProxy(PreviewWorker):
    """IPC-backed worker proxy; Alp Cooler Engine owns the sole device session and config."""

    protocolCaptureProgress = Signal(dict)
    protocolCaptureFinished = Signal(dict)
    pawnioActionFinished = Signal(bool, str)
    _dispatchCall = Signal(int, dict)
    _dispatchLog = Signal(str)

    def __init__(self, cfg, send_fn=None):
        super().__init__(cfg)
        self.temps = PanelTemperatures()
        self.pawnio_busy = False
        self.connection_paused_released = False
        self._timer.stop()
        self._send_fn = send_fn
        self._req_seq = 0
        # 引擎可跨面板重启继续广播旧任务，屏幕请求号不能从 1 重新复用。
        self._screen_id_prefix = (uuid.uuid4().int & 0x7fffffff) << 32
        self._rpc_lock = threading.Lock()
        self._pending_calls: dict[int, dict] = {}
        self._pending_brb03: dict[int, dict] = {}
        self._pending_screen: dict[int, tuple[str, bool]] = {}
        self._accepted_screen: dict[int, _AcceptedScreen] = {}
        self._dispatchCall.connect(self._send_queued_call)
        self._dispatchLog.connect(self._send_queued_log)
        self.device.connected = False
        self.device.lighting = None
        self.device.rgb_on = None
        self._identity = None
        self._lcd_generation = 0
        self._engine_session = None
        self._light_client_id = uuid.uuid4().hex
        self._light_write_seqs: dict[str, int] = {}
        self._light_generations: dict[str, int] = {}
        self._pending_light: dict[str, _PendingLightWrite] = {}
        self._info = None
        self._last_status_ts = 0.0
        self._last_send_source = ''
        self.last_upload_kind = 'manual'
        self.history = deque(maxlen=180)
        self.runtime_status: dict = {}
        self._pending_config = None
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.setInterval(40)
        self._sync_timer.timeout.connect(self.flush_config)
        if isinstance(cfg, RemoteEngineConfig):
            object.__setattr__(cfg, '_sync_callback', self._schedule_config_sync)

    def isRunning(self) -> bool:
        return not self._stopped

    def stop(self):
        self._reset_screen_requests('面板已停止')
        super().stop()

    def _next_req_id(self) -> int:
        with self._rpc_lock:
            self._req_seq += 1
            return self._req_seq

    def _send(self, cmd: str, **payload) -> bool:
        if self._send_fn is None:
            return False
        req_id = self._next_req_id()
        packet = {'cmd': cmd, 'id': req_id, **payload}
        if cmd in ('request_brb03_control', 'request_brb03'):
            with self._rpc_lock:
                self._pending_brb03[req_id] = packet
        elif cmd in ('start_image_upload', 'restore_info_card', 'start_screen_read'):
            req_id |= self._screen_id_prefix
            packet['id'] = req_id
            expects_result = cmd != 'restore_info_card' or bool(payload.get('upload'))
            with self._rpc_lock:
                self._pending_screen[req_id] = (cmd, expects_result)
        try:
            sent = bool(self._send_fn(packet))
        except Exception:
            with self._rpc_lock:
                self._pending_brb03.pop(req_id, None)
                self._pending_screen.pop(req_id, None)
            raise
        if sent:
            return True
        with self._rpc_lock:
            self._pending_brb03.pop(req_id, None)
            self._pending_screen.pop(req_id, None)
        return False

    @Slot(int, dict)
    def _send_queued_call(self, req_id: int, payload: dict):
        if self._send_fn is None or not self._send_fn(payload):
            self.resolve_ack({'id': req_id, 'ok': False, 'error': 'disconnected', 'data': None})

    @Slot(str)
    def _send_queued_log(self, text: str):
        self._send('panel_log', text=text)

    def _call(self, cmd: str, *, timeout_ms: int = 4000, **payload) -> tuple[bool, object, str]:
        if self._send_fn is None:
            return False, None, 'offline'
        req_id = self._next_req_id()
        packet = {'cmd': cmd, 'id': req_id, **payload}
        on_main = (QThread.currentThread() == self.thread())
        if on_main:
            loop = QEventLoop(self)
            slot = {'loop': loop, 'done': False, 'ok': False, 'data': None, 'error': 'timeout'}
            with self._rpc_lock:
                self._pending_calls[req_id] = slot
            if not self._send_fn(packet):
                with self._rpc_lock:
                    self._pending_calls.pop(req_id, None)
                return False, None, 'send failed'
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            timer.start(timeout_ms)
            loop.exec()
            timer.stop()
            with self._rpc_lock:
                self._pending_calls.pop(req_id, None)
            return bool(slot['ok']), slot['data'], str(slot['error'])

        ev = threading.Event()
        slot = {'event': ev, 'done': False, 'ok': False, 'data': None, 'error': 'timeout'}
        with self._rpc_lock:
            self._pending_calls[req_id] = slot
        self._dispatchCall.emit(req_id, packet)
        ev.wait(timeout_ms / 1000.0)
        with self._rpc_lock:
            self._pending_calls.pop(req_id, None)
        return bool(slot['ok']), slot['data'], str(slot['error'])

    def resolve_ack(self, msg: dict):
        req_id = msg.get('id')
        if req_id is None:
            return
        with self._rpc_lock:
            slot = self._pending_calls.get(int(req_id))
            brb03 = self._pending_brb03.pop(int(req_id), None)
            screen_entry = self._pending_screen.pop(int(req_id), None)
            if screen_entry and msg.get('ok'):
                cmd, expects_result = screen_entry
                data = msg.get('data')
                if cmd == 'restore_info_card' and isinstance(data, dict):
                    expects_result = data.get('uploaded', expects_result) is True
                if expects_result:
                    self._accepted_screen[int(req_id)] = _AcceptedScreen(cmd, time.time())
                    self.screen_active = True
        if brb03 is not None and not msg.get('ok'):
            self._reject_brb03_request(brb03, msg.get('error'))
        if screen_entry is not None and not msg.get('ok'):
            # 拒绝当前请求不代表快照中的自动上屏已经完成。
            self._sync_screen_requests(keep_uploading=True)
            if (screen_entry[0] == 'start_screen_read' and msg.get('error') == 'screen read unavailable'
                    and self.device.connected and self.device.conn_type == 'usb'):
                # 警报可能刚入队，首份忙态快照尚未到。等上屏结果或下一份快照确认。
                self.screen_active = True
            self._reject_screen_request(screen_entry[0], msg.get('error'), request_id=req_id)
        elif screen_entry is not None and screen_entry[0] == 'restore_info_card':
            if screen_entry[1] and not expects_result:
                self._sync_screen_requests(keep_uploading=True)
            # USB 排队和离线/蓝牙仅保存偏好都以成功 ACK 为准。
            self._discard_pending_config_keys('screen_mode')
            self.config.apply_remote({'screen_mode': 'card'})
        if slot is None:
            return
        slot['ok'] = bool(msg.get('ok', False))
        slot['data'] = msg.get('data')
        slot['error'] = str(msg.get('error') or '')
        slot['done'] = True
        if 'loop' in slot:
            slot['loop'].quit()
        if 'event' in slot:
            slot['event'].set()

    def _reject_brb03_request(self, packet: dict, error):
        message = '暂不能操作：请确认设备连接，或等待当前读写／采集结束。'
        if error and error != 'busy or rejected':
            message += f'（{error}）'
        if packet['cmd'] == 'request_brb03_control':
            self.brb03ControlFinished.emit({
                'ok': False, 'action': packet['action'], 'request_values': packet['values'],
                'snapshot': {}, 'message': message,
            })
        else:
            self.brb03QueryFinished.emit({
                'ok': False, 'action': 'request', 'connected': self.device.connected, 'message': message,
            })

    def _has_pending_screen_upload(self) -> bool:
        with self._rpc_lock:
            return bool(self._accepted_screen) or any(expects for _cmd, expects in self._pending_screen.values())

    def _sync_screen_requests(self, completed: str | None = None, result=None, *, keep_uploading=False):
        result = result or {}
        ids = set(result.get('request_ids') or ())
        if result.get('request_id') is not None:
            ids.add(result['request_id'])
        with self._rpc_lock:
            if ids:
                # 已断连结清、重复投递或属于另一面板的结果不能影响新请求和页面。
                matches = [rid for rid in ids if rid in self._accepted_screen
                           and self._accepted_screen[rid].cmd == completed]
                if not matches:
                    return False
                for rid in matches:
                    del self._accepted_screen[rid]
            elif completed:
                # 兼容没有请求号的旧引擎和模拟事件。
                for rid, request in self._accepted_screen.items():
                    if request.cmd == completed:
                        del self._accepted_screen[rid]
                        break
            self.uploading = (keep_uploading and self.uploading) or bool(self._accepted_screen)
            self.screen_active = self.uploading or any(expects for _, expects in self._pending_screen.values())
        return True

    def _reset_screen_requests(self, reason: str, *, idle_poll_ts: float | None = None, keep_preferences=False):
        with self._rpc_lock:
            # ACK 可能落在上一轮 poll_report 中间。以执行中的快照或 ACK 后
            # 首份明确空闲快照为界，必须再跨过一次设备轮询，重复快照不算。
            lost = []
            for rid, request in self._accepted_screen.items():
                if idle_poll_ts is None:
                    lost.append(rid)
                elif request.poll_floor is None:
                    request.poll_floor = max(request.ack_ts, idle_poll_ts, time.time())
                elif idle_poll_ts > request.poll_floor:
                    lost.append(rid)
            commands = [(rid, self._accepted_screen.pop(rid).cmd) for rid in lost]
            if idle_poll_ts is None:
                for rid, (cmd, expects) in list(self._pending_screen.items()):
                    if expects:
                        commands.append((rid, cmd))
                    if expects or not keep_preferences:
                        del self._pending_screen[rid]
        if idle_poll_ts is not None and not commands:
            return
        self._sync_screen_requests()
        for rid, cmd in commands:
            self._reject_screen_request(cmd, reason, interrupted=True, request_id=rid)

    def _reject_screen_request(self, cmd: str, error, *, interrupted=False, request_id=None):
        reason = str(error or '').strip() or '屏幕操作请求被拒绝'
        if cmd == 'start_screen_read':
            self.screenReadFinished.emit({'ok': False, 'canceled': False, 'reason': reason, 'request_id': request_id})
            return
        self.last_upload_kind = 'manual' if cmd == 'start_image_upload' else 'screen'
        res = {
            'request_id': request_id,
            'ok': False,
            'canceled': False,
            'reason': reason,
            'c6_total': 0,
            'c6_bad': 0,
        }
        if cmd == 'restore_info_card':
            res['restore_rejected'] = not interrupted
            res['is_restore_info_card'] = True
        self.uploadFinished.emit(res)

    def _discard_pending_config_keys(self, *keys: str) -> None:
        if not self._pending_config:
            return
        for key in keys:
            self._pending_config.pop(key, None)
        if not self._pending_config:
            self._pending_config = None
            self._sync_timer.stop()

    def _schedule_config_sync(self, patch_data: dict):
        if self._pending_config is None:
            self._pending_config = dict(patch_data)
        else:
            self._pending_config.update(patch_data)
        self._sync_timer.start()

    def flush_config(self):
        self._sync_timer.stop()
        if self._pending_config and self._send('sync_config', patch=self._pending_config) is False:
            return False
        self._pending_config = None
        return True

    def ingest_history(self, rows: list):
        if not isinstance(rows, list):
            return
        self.history.clear()
        for row in rows[-180:]:
            if isinstance(row, (list, tuple)) and len(row) >= 6:
                self.history.append(tuple(row[:6]))

    def _ingest_light_field(self, field, value, generation, ack_seq=None):
        latest = self._light_generations.get(field)
        if generation is not None:
            if latest is not None and generation < latest:
                return
            self._light_generations[field] = generation
        pending = self._pending_light.get(field)
        if pending is not None:
            if ack_seq is not None:
                confirmed = ack_seq >= pending.seq
            elif generation is not None:
                confirmed = pending.base_gen is None or generation >= pending.min_gen
            else:
                confirmed = value == pending.target
            if not confirmed and time.monotonic() < pending.deadline:
                return
            self._pending_light.pop(field)
        setattr(self.device, field, value)

    def ingest(self, row: dict):
        identity = row['model'], row['channel'], row['connected']
        device = self.device
        session = row.get('session', self._engine_session)
        if self._engine_session is not None and session != self._engine_session:
            self._reset_screen_requests('引擎会话已切换')
        elif not identity[2]:
            self._reset_screen_requests('设备连接已断开', keep_preferences=True)
        elif self._accepted_screen and (row.get('screen_request_ids') or row.get('screen_active') or row.get('uploading')):
            # 仅排队时尚未执行，不能沿用之前的空闲证据。
            with self._rpc_lock:
                for request in self._accepted_screen.values():
                    request.poll_floor = (max(request.ack_ts, float(row.get('last_status_ts') or 0), time.time())
                                          if row.get('uploading') else None)
        elif (self._accepted_screen and row.get('screen_active') is False
              and row.get('uploading') is False and row.get('last_status_ts')):
            self._reset_screen_requests('设备已恢复空闲，未收到上屏结果', idle_poll_ts=float(row['last_status_ts']))
        if identity != self._identity or session != self._engine_session or not identity[2]:
            self._lcd_generation += 1
            device.screen_on = None
            self._pending_light.clear()
            self._light_generations.clear()
            device.lighting = device.rgb_on = None
        self._engine_session = session
        device.model_id, device.conn_type, device.connected = identity
        self.connection_paused_released = bool(row.get('connection_paused_released', False))
        device.last_cooling = row['cooling']
        device.firmware = row['firmware']
        self.firmware_version = str(row.get('firmware_version') or row.get('firmware') or '')
        device.allow_controls = bool(row.get('allow_controls', device.allow_controls))
        device.allow_fixed_experiment = bool(row.get('allow_fixed_experiment', device.allow_fixed_experiment))
        if 'rgb_on' in row:
            acks = row.get('rgb_switch_ack_seqs') or {}
            self._ingest_light_field('rgb_on', row['rgb_on'], row.get('rgb_switch_gen'),
                                     acks.get(self._light_client_id))
        if device.connected and row.get('lcd_on') is not None:
            device.screen_on = bool(row.get('lcd_on'))
        if row.get('switches'):
            device.last_switches = dict(row['switches'])
        if 'lighting' in row:
            acks = row.get('lighting_ack_seqs') or {}
            self._ingest_light_field('lighting', DeviceWorker._json_safe_lighting(row['lighting']),
                                     row.get('lighting_gen'), acks.get(self._light_client_id))
        self.config.device_model, self.config.conn_type = identity[:2]
        if isinstance(self.config, RemoteEngineConfig):
            if row.get('screen_active') or row.get('uploading'):
                self._discard_pending_config_keys('screen_param_push')
            self.config.apply_remote({
                'screen_param_push': bool(row.get('screen_param_push', self.config.screen_param_push)),
                'curve_enabled': bool(row['curve_enabled']),
                'fixed_rpm': int(row.get('fixed_rpm', self.config.fixed_rpm)),
                'gpu_read_mode': str(row.get('gpu_read_mode', self.config.gpu_read_mode)),
            })
        else:
            self.config.curve_enabled = bool(row['curve_enabled'])
        self._last_sent_rpm = row['target_rpm']
        self._last_status_ts = float(row.get('last_status_ts', self._last_status_ts) or 0.0)
        self._last_dev_level = row.get('last_dev_level', self._last_dev_level)
        self._last_tec_sent = row.get('last_tec_sent', self._last_tec_sent)
        self._last_send_ts = float(row.get('last_send_ts', self._last_send_ts) or 0.0)
        self._last_send_source = str(row.get('target_source') or '')
        self.uploading = device.connected and bool(row.get('uploading', False))
        self.screen_active = (self.uploading or (device.connected and bool(row.get('screen_active')))
                              or self._has_pending_screen_upload())
        self.last_upload_kind = str(row.get('last_upload_kind', self.last_upload_kind) or 'manual')

        status = {'rpm': row.get('actual_rpm'), 'model': device.model_id,
                  'power_good': row.get('power_good')}
        if status['rpm'] is None:
            if device.connected:
                status['pending'] = True
            else:
                status['rpm'] = 0
        self._last_status = status
        temps = self.temps
        temps.cpu, temps.gpu = row['board_cpu_c'] or 0, row['board_gpu_c'] or 0
        temps.cpu_power, temps.gpu_power = row['cpu_power'], row['gpu_power']
        temps.cpu_load = row.get('cpu_load', temps.cpu_load)
        temps.gpu_load = row.get('gpu_load')
        temps.ram = row.get('ram', temps.ram)
        temps.ram_used_gb = row.get('ram_used_gb', temps.ram_used_gb)
        temps.ram_total_gb = row.get('ram_total_gb', temps.ram_total_gb)
        temps.vram_used_gb = row.get('vram_used_gb')
        temps.vram_total_gb = row.get('vram_total_gb')
        temps.disk = row.get('disk', temps.disk)
        temps.disk_active = row.get('disk_active', temps.disk_active)
        temps.cpu_name, temps.gpu_name = row['cpu_name'], row['gpu_name']
        temps.cpu_ok = bool(row['cpu_valid'])
        temps.cpu_reason = row.get('cpu_reason')
        temps.is_admin = bool(row.get('sensor_is_admin', row.get('is_admin', False)))
        temps.pawnio_version = row.get('pawnio_version')
        service = row.get('pawnio_service')
        temps.pawnio_service = service.copy() if isinstance(service, dict) else None
        self.pawnio_busy = bool(row.get('pawnio_busy', False))
        temps.lhm_version = str(row.get('lhm_version') or '')
        temps.lhm_error = str(row.get('lhm_error') or '')
        temps.gpu_temp_source = row['gpu_source']
        temps.gpu_temp_reason = row.get('gpu_temp_reason')

        metrics = dict(row.get('process_metrics') or {})
        metrics['panel'] = {
            'name': ROLE_PANEL,
            'pid': os.getpid(),
            'mem': query_process_memory_mb(os.getpid()),
        }
        self.runtime_status = {
            'multi_process': True,
            'simulated': bool(row.get('simulated', False)),
            'is_admin': bool(row.get('is_admin', False)),
            'engine_pid': int(row.get('engine_pid', 0) or 0),
            'sensor_pid': int(row.get('sensor_pid', 0) or 0),
            'panel_pid': os.getpid(),
            'sensor_interval_ms': int(row.get('sensor_interval_ms', 1000) or 1000),
            'gpu_read_mode': str(row.get('gpu_read_mode', 'auto')),
            'gpu_read_state': str(row.get('gpu_read_state', 'active')),
            'roles': row.get('roles') or {'engine': ROLE_ENGINE, 'sensor': ROLE_SENSOR, 'panel': ROLE_PANEL},
            'process_metrics': metrics,
        }

        if identity != self._identity:
            self._identity = identity
            conn_text = str(row.get('connection_text') or '')
            if not conn_text and device.connected:
                prefix = '模拟' if row.get('simulated') else '已连接'
                suffix = ' / '.join(part for part in (device.model_id, (device.conn_type or '').upper()) if part)
                conn_text = f'{prefix} · {suffix}' if suffix else prefix
            self.connectionChanged.emit(device.connected, conn_text)
        info = {**model_info(device), 'firmware': device.firmware, 'rgb_on': device.rgb_on,
                'cooling': device.last_cooling,
                'lighting': dict(device.lighting) if device.lighting else None}
        if info != self._info:
            self._info = info
            self.infoChanged.emit(info)
        self.statusChanged.emit(status)
        self.tempsChanged.emit(*temps.snapshot())
        if not self.history or time.time() - self.history[-1][0] >= 1:
            self.history.append((time.time(), temps.cpu, temps.gpu, status['rpm'], temps.cpu_power, temps.gpu_power))

    def ingest_event(self, msg: dict):
        kind = msg.get('type')
        if kind == 'brb03_result':
            res = msg.get('result')
            if isinstance(res, dict):
                self.brb03ControlFinished.emit(res)
        elif kind == 'brb03_query':
            self.brb03QueryFinished.emit(msg.get('result') or {})
        elif kind == 'capture_progress':
            self.protocolCaptureProgress.emit(msg.get('result') or {})
        elif kind == 'capture_finished':
            self.protocolCaptureFinished.emit(msg.get('result') or {})
        elif kind == 'pawnio_result':
            self.pawnio_busy = False
            self.pawnioActionFinished.emit(bool(msg.get('ok')), str(msg.get('message') or ''))
        elif kind == 'upload_count':
            self.uploadCountChanged.emit(int(msg.get('count', 0)))
        elif kind == 'upload_progress':
            self.uploadProgress.emit(int(msg.get('cur', 0)), int(msg.get('tot', 1)))
        elif kind == 'upload_finished':
            self.last_upload_kind = str(msg.get('kind', self.last_upload_kind) or 'manual')
            res = dict(msg.get('result') or {})
            # 普通情境卡不结清用户请求。
            if res.get('is_restore_info_card') or 'screen_key' in res:
                self.last_upload_kind = 'screen'
            completed = None
            if self.last_upload_kind == 'manual':
                completed = 'start_image_upload'
            elif res.get('is_restore_info_card', res.get('disable_param_push')):
                completed = 'restore_info_card'
            if not self._sync_screen_requests(completed, res):
                return
            if res.get('ok') and not res.get('canceled') and completed:
                self._discard_pending_config_keys('screen_mode')
                self.config.apply_remote({'screen_mode': 'custom' if completed == 'start_image_upload' else 'card'})
            hist = res.get('status_hist')
            if isinstance(hist, dict):
                norm_hist = {}
                for k, v in hist.items():
                    if isinstance(k, int):
                        norm_hist[k] = v
                    else:
                        try:
                            norm_hist[int(str(k), 0)] = v
                        except (TypeError, ValueError):
                            norm_hist[k] = v
                res['status_hist'] = norm_hist
            self.uploadFinished.emit(res)
        elif kind == 'screen_read_finished':
            res = msg.get('result') or {}
            if self._sync_screen_requests('start_screen_read', res):
                self.screenReadFinished.emit(res)
        elif kind == 'device_gear':
            gear = int(msg.get('gear', 0))
            rpm = int(msg.get('rpm', 0))
            if self.config.button_follow_enabled and 1 <= gear <= 4:
                # 档位事件到达时就同步已确认的档位，清除上一份快照的目标。
                self._last_dev_level = self._last_tec_sent = gear
                self._last_sent_rpm = None
                self._last_send_source = ''
            self.deviceGearChanged.emit(gear, rpm)
        elif kind == 'device_switches':
            sw = msg.get('switches')
            if isinstance(sw, dict):
                self.device.last_switches = dict(sw)
                self.deviceSwitchesChanged.emit(sw)
        elif kind == 'connection_changed':
            connected = bool(msg.get('connected', False))
            if not connected:
                self.device.connected = False
                self._lcd_generation += 1
                self.device.screen_on = None
                self._reset_screen_requests('设备连接已断开', keep_preferences=True)
                self._pending_light.clear()
                self._last_send_source = ''
            self.connectionChanged.emit(connected, str(msg.get('text', '')))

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


class PanelWindow(MainWindow):
    """MainWindow hosted inside the on-demand Alp Control Panel process."""

    def __init__(self, cfg, worker, on_flush=None, *, simulated: bool = False):
        self._on_flush = on_flush
        self._force_exit = False
        self._waiting_for_capture = False
        super().__init__(cfg, worker, simulated=simulated, own_tray=False)
        self.setWindowTitle(PANEL_TITLE)
        self.tray.showMessage = self._forward_tray_message
        if hasattr(self, '_tray_timer'):
            self._tray_timer.stop()

    def _forward_tray_message(self, title, msg, icon=QSystemTrayIcon.Information, _ms=3000):
        if hasattr(self.worker, 'show_tray_notice'):
            warning = (icon == QSystemTrayIcon.Warning)
            self.worker.show_tray_notice(str(title), str(msg), warning=warning)

    def apply_hotkey_setting(self, on: bool):
        # The engine registers global hotkeys for the whole session.
        pass

    def relaunch_as_admin(self):
        if not getattr(sys, 'frozen', False):
            self._forward_tray_message(
                '源码模式请手动提权',
                '请在「以管理员身份运行」的终端里执行: py -3.14 main.py',
            )
            return
        if hasattr(self.worker, 'request_admin_restart'):
            self.worker.request_admin_restart()

    def real_quit(self):
        if hasattr(self.worker, 'request_engine_exit'):
            self.worker.request_engine_exit()
        self.exit_panel()

    def hide_to_tray(self):
        self.close()

    def exit_panel(self):
        self._force_exit = True
        self.close()

    def open_protocol_capture(self):
        self._show()
        if not self.simulated:
            self.switch_page('control')
            self.pages['control'].brb03_panel.open_capture()

    def open_protocol_collection(self):
        self._show()
        if not self.simulated:
            self.switch_page('control')
            self.pages['control'].brb03_panel.open_collection()

    @staticmethod
    def _appearance_snapshot(cfg) -> tuple:
        return (
            bool(cfg.dark),
            str(cfg.appearance_theme_id),
            copy.deepcopy(cfg.appearance_theme_overrides),
            str(cfg.appearance_accent),
            str(cfg.appearance_card_style),
            str(cfg.appearance_background),
            int(cfg.appearance_background_blur),
            int(cfg.appearance_soft_opacity),
            int(cfg.appearance_liquid_opacity),
        )

    def sync_remote_config(self, patch_data: dict):
        if not isinstance(self.cfg, RemoteEngineConfig):
            return
        prev_appearance = self._appearance_snapshot(self.cfg)
        prev_modes = (self.cfg.curve_enabled, self.cfg.button_follow_enabled, self.cfg.tec_auto_enabled, self.cfg.brb02_onboard_curve_enabled)
        prev_overlay = self.cfg.overlay_enabled
        prev_fast = self.cfg.motion_fast_mode
        prev_preview = self.cfg.page_motion_preview
        prev_wall = (bool(self.cfg.temp_wall_enabled), float(self.cfg.temp_wall_temp))
        prev_param_push = bool(getattr(self.cfg, 'screen_param_push', False))
        def onboard_key():
            return (self.cfg.brb02_smart_engine, self.cfg.brb02_onboard_curve_active,
                    copy.deepcopy(self.cfg.brb02_onboard_curve_profiles), self.cfg.brb02_onboard_curve,
                    self.cfg.brb02_onboard_curve_level, self.cfg.brb02_onboard_curve_source)
        def curve_key():
            return (self.cfg.curve_active, list(self.cfg.curve), dict(self.cfg.curve_profiles),
                    self.cfg.curve_source, self.cfg.gpu_read_mode)
        prev_onboard, prev_curve_key, prev_gpu_mode = onboard_key(), curve_key(), self.cfg.gpu_read_mode
        if self.cfg.apply_remote(patch_data):
            remote_theme_state = (
                str(self.cfg.appearance_theme_id),
                copy.deepcopy(self.cfg.appearance_theme_overrides),
            )
            object.__setattr__(self.cfg, '_suppress_sync', True)
            try:
                if self._appearance_snapshot(self.cfg) != prev_appearance:
                    self.apply_theme(self.cfg.dark)
                modes = (self.cfg.curve_enabled, self.cfg.button_follow_enabled, self.cfg.tec_auto_enabled, self.cfg.brb02_onboard_curve_enabled)
                onboard_now, onboard = onboard_key(), getattr(self.pages.get('curve'), 'onboard', None)
                if onboard is not None:
                    if onboard_now[1:3] != prev_onboard[1:3] and '未应用' not in getattr(getattr(onboard, 'note', None), 'text', lambda: '')():
                        onboard.reload_profiles()
                    if (modes != prev_modes or onboard_now != prev_onboard) and callable(getattr(onboard, '_sync_toggle', None)):
                        onboard._sync_toggle()
                    if self.cfg.gpu_read_mode != prev_gpu_mode and getattr(onboard, 'temps', None) is not None and callable(getattr(onboard, 'on_temps', None)):
                        onboard.on_temps(*onboard.temps)
                if modes != prev_modes or onboard_now != prev_onboard:
                    self.sync_mode_exclusivity()
                if (bool(self.cfg.temp_wall_enabled), float(self.cfg.temp_wall_temp)) != prev_wall:
                    ctrl = self.pages.get('control')
                    if ctrl is not None:
                        if hasattr(ctrl, 'tgl_wall'):
                            ctrl.tgl_wall.setChecked(bool(self.cfg.temp_wall_enabled))
                        if hasattr(ctrl, 'spin_wall'):
                            ctrl.spin_wall.blockSignals(True)
                            ctrl.spin_wall.setValue(int(round(self.cfg.temp_wall_temp)))
                            ctrl.spin_wall.blockSignals(False)
                if bool(getattr(self.cfg, 'screen_param_push', False)) != prev_param_push:
                    self.sync_screen_param_push()
                if self.cfg.motion_fast_mode != prev_fast:
                    self._set_fast_mode(self.cfg.motion_fast_mode)
                if self.cfg.page_motion_preview != prev_preview:
                    self._set_page_preview(self.cfg.page_motion_preview)
                if curve_key() != prev_curve_key:
                    self.refresh_curve_cache()
                    curve_page = self.pages.get('curve')
                    if curve_page is not None:
                        try:
                            curve_page.curve.set_curve(self.cfg.curve)
                            curve_page._reload_profiles()
                            if hasattr(curve_page, 'source_bar'):
                                curve_page.source_bar.sync_from_config()
                        except Exception:
                            pass
                if self.cfg.gpu_read_mode != prev_gpu_mode:
                    about_page = self.pages.get('about')
                    cmb = getattr(about_page, 'cmb_gpu_guard', None)
                    if cmb is not None:
                        idx = cmb.findData(self.cfg.gpu_read_mode)
                        if idx >= 0:
                            cmb.blockSignals(True)
                            cmb.setCurrentIndex(idx)
                            cmb.blockSignals(False)
                if self.overlay is not None and self.cfg.overlay_enabled != prev_overlay and not self.simulated:
                    self.overlay.set_overlay_enabled(self.cfg.overlay_enabled, persist=False)
                    self._sync_overlay_ui(self.cfg.overlay_enabled)
                    if not self.cfg.overlay_enabled and not self.isVisible():
                        QTimer.singleShot(0, self.close)
            finally:
                object.__setattr__(self.cfg, '_suppress_sync', False)
            if (str(self.cfg.appearance_theme_id), self.cfg.appearance_theme_overrides) != remote_theme_state:
                self.cfg.save()

    def refresh_runtime_status(self, status: dict):
        about = self.pages.get('about')
        if about is not None and hasattr(about, 'update_runtime_status'):
            about.update_runtime_status(status)

    def closeEvent(self, event):
        ctrl_page = self.pages.get('control')
        capture = getattr(getattr(ctrl_page, 'brb03_panel', None), 'capture_dialog', None)
        if capture is not None and capture.shutdown_pending():
            if not self._waiting_for_capture:
                self._waiting_for_capture = True
                capture.begin_shutdown()
            event.ignore()
            QTimer.singleShot(150, self.close)
            return
        self._waiting_for_capture = False
        if not self._force_exit and not self.simulated and getattr(self.cfg, 'tray_close_notice', False):
            if hasattr(self.worker, 'notify_tray_close'):
                self.worker.notify_tray_close()
        if self.overlay is not None and self.cfg.overlay_enabled and not self._force_exit and not self.simulated:
            self.hide()
            self._set_ui_suspended(True)
            event.ignore()
            return
        from brb02.ai_assistant.host import shutdown_ai_assistant
        shutdown_ai_assistant(self)
        if hasattr(self.worker, 'flush_config'):
            self.worker.flush_config()
        if self._on_flush is not None:
            self._on_flush()
        if hasattr(self, 'ui_timer'):
            self.ui_timer.stop()
        if hasattr(self, '_tray_timer'):
            self._tray_timer.stop()
        if ctrl_page is not None and hasattr(ctrl_page, 'brb03_panel'):
            try:
                ctrl_page.brb03_panel.shutdown()
            except Exception:
                pass
        if not self.simulated and self.overlay is not None:
            try:
                self.overlay.shutdown(wait=False)
            except Exception:
                pass
        self._shutdown_ready = True
        self._really_quit = True
        event.accept()
        QTimer.singleShot(0, QApplication.instance().quit)


def _sync_log_buffer(text: str):
    lines = text.splitlines() if text else []
    with LOGBUF._lock:
        LOGBUF._buf.clear()
        for line in lines[-LOGBUF._buf.maxlen:]:
            LOGBUF._buf.append(line)
        LOGBUF._version += 1


def run_panel(endpoint: str) -> int:
    if not ENGINE_ENDPOINT.fullmatch(endpoint):
        raise ValueError('仅支持由 Alp Cooler Engine 创建的本地管道')
    app = QApplication(['Alp Toolbox'])
    app.setApplicationName('Alp Toolbox')
    app.setStyle('Fusion')
    app.setWindowIcon(_make_app_icon())
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[2]))
    fonts = base / 'brb02' / 'gui' / 'fonts'
    if fonts.is_dir():
        for font in sorted(fonts.glob('*.ttf')):
            QFontDatabase.addApplicationFont(str(font))

    sock = QLocalSocket(app)
    sock.setReadBufferSize(MAX_SNAPSHOT * 4)
    sock.connectToServer(endpoint)
    if not sock.waitForConnected(2500):
        return 2

    initial_rows = []
    initial_cfg = {}
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline and not initial_cfg:
        while sock.canReadLine():
            msg = json.loads(bytes(sock.readLine(MAX_SNAPSHOT)))
            if msg.get('type') == 'config':
                initial_cfg = msg.get('config') or {}
            else:
                initial_rows.append(msg)
        if not initial_cfg:
            sock.waitForReadyRead(80)

    cfg = RemoteEngineConfig()
    cfg.apply_remote(initial_cfg)
    app.setStyleSheet(build_qss(cfg.dark))
    app.setPalette(build_palette(cfg.dark))

    def send_cmd(payload: dict) -> bool:
        if sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return False
        raw = (json.dumps(_json_safe(payload), separators=(',', ':')) + '\n').encode('utf-8')
        return sock.write(raw) == len(raw)

    def flush_socket():
        if sock.state() == QLocalSocket.LocalSocketState.ConnectedState and sock.bytesToWrite() > 0:
            sock.waitForBytesWritten(300)

    is_sim = any(bool(r.get('simulated')) for r in initial_rows if isinstance(r, dict))
    worker = PanelWorkerProxy(cfg, send_fn=send_cmd)

    # Mirror panel-local LOGBUF writes to Engine so app.log stays unified.
    orig_log_write = LOGBUF.write
    def _bridged_log_write(text: str):
        orig_log_write(text)
        worker.forward_panel_log(str(text))
    LOGBUF.write = _bridged_log_write

    window = PanelWindow(cfg, worker, on_flush=flush_socket, simulated=is_sim)
    if IS_PREVIEW_BUILD and not is_sim:
        from brb02.gui.developer_preview import add_preview_entry
        add_preview_entry(window)

    def handle_message(msg: dict):
        kind = msg.get('type', 'snapshot')
        if kind == 'ack':
            worker.resolve_ack(msg)
        elif kind == 'config':
            window.sync_remote_config(msg.get('config') or {})
        elif kind == 'history_sync':
            worker.ingest_history(msg.get('history') or [])
        elif kind == 'engine_logs':
            _sync_log_buffer(str(msg.get('text', '') or ''))
        elif kind == 'show_panel':
            window._show()
        elif kind == 'switch_page':
            page_key = str(msg.get('page', '') or '')
            if page_key:
                window.switch_page(page_key)
        elif kind == 'open_capture':
            window.open_protocol_capture()
        elif kind == 'open_collection':
            window.open_protocol_collection()
        elif kind == 'panel_exit':
            window.exit_panel()
        elif kind == 'extensions_reloaded':
            window.reload_extensions(notify_engine=False)
        elif kind == 'fullscreen_probe':
            window.pages['control']._ov_fullscreen_probe(quiet=True)
            if not window.isVisible() and not (window.overlay is not None and cfg.overlay_enabled):
                window.close()
        elif kind == 'hotkey_gear':
            gear = int(msg['gear'])
            curve = window.pages['curve']
            curve.slider12.set_level(gear * 3 + 2)
            curve.gear_btns[gear].setChecked(True)
            window.pages['status'].refresh_mode_labels()
        elif kind in ('brb03_result', 'brb03_query', 'upload_count', 'upload_progress', 'upload_finished',
                      'screen_read_finished', 'device_gear', 'device_switches', 'connection_changed',
                      'capture_progress', 'capture_finished', 'pawnio_result'):
            worker.ingest_event(msg)
        elif kind == 'snapshot':
            worker.ingest(msg)
            window.refresh_runtime_status(worker.runtime_status)

    for row in initial_rows:
        handle_message(row)

    def receive():
        while sock.canReadLine():
            msg = json.loads(bytes(sock.readLine(MAX_SNAPSHOT)))
            handle_message(msg)

    sock.readyRead.connect(receive)
    sock.disconnected.connect(app.quit)
    sock.errorOccurred.connect(lambda _err: app.exit(2))
    app.setQuitOnLastWindowClosed(False)
    send_cmd({'cmd': 'panel_ready', 'pid': os.getpid()})
    try:
        return app.exec()
    finally:
        LOGBUF.write = orig_log_write


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Alp Control Panel process')
    parser.add_argument('--panel', dest='panel', help='Alp Cooler Engine local pipe endpoint')
    parser.add_argument('--viewer', dest='panel', help=argparse.SUPPRESS)
    args, rest = parser.parse_known_args(argv)
    if args.panel:
        return run_panel(args.panel)
    if getattr(sys, 'frozen', False):
        subprocess.Popen([main_executable(), *rest])
        return 0
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
