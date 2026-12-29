"""IPC-backed PanelWorkerProxy synchronized with Alp Cooler Engine."""
from __future__ import annotations

from collections import deque
import os
import threading
import time
import uuid

from PySide6.QtCore import QEventLoop, QThread, QTimer, Signal, Slot

from brb02.device_models import model_info
from brb02.preview_device import PreviewWorker
from brb02.service import DeviceWorker
from . import ROLE_ENGINE, ROLE_PANEL, ROLE_SENSOR, query_process_memory_mb
from .panel_commands import (
    PanelTemperatures,
    RemoteEngineConfig,
    _AcceptedScreen,
    _PanelProxyCommandsMixin,
    _PendingLightWrite,
)

__all__ = [
    'PanelTemperatures',
    'RemoteEngineConfig',
    'PanelWorkerProxy',
    '_PendingLightWrite',
    '_AcceptedScreen',
]


class PanelWorkerProxy(_PanelProxyCommandsMixin, PreviewWorker):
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
