"""Opt-in, bounded read-only BRB03 acceptance evidence recorder (v8 three-role & legacy)."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import threading
import time

from . import diagnostics
from .brb03_protocol import BLE_SERVICE_UUID

EVENTS = frozenset({
    'connect_attempt', 'ble_scan_result', 'ble_discovery', 'not_found',
    'ble_connect_started', 'ble_services_discovered', 'ble_ready', 'connected',
    'disconnect', 'ble_disconnected', 'auto_channel_switch', 'connect_cancelled',
    'manual_control_readback', 'error',
})
RECORDED_REPLY_COMMANDS = frozenset({'0x26', '0x14', '0x17', '0x29', '0x03'})
RECORDED_ACTIONS = frozenset({
    'fixed', 'curve', 'switches', 'rgb_switch', 'rgb_effect',
    'gear_light', 'decorative', 'logo_profile', 'refresh',
})
MAX_RECORDS = 7200


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def compact_event(kind, row):
    if kind == 'frame':
        if row.get('model') == 'BRB03' and row.get('direction') == 'tx' and row.get('command') == '0x07':
            return {
                'kind': 'host_temperature_packet',
                'at': row.get('at'),
                'session': row.get('session_id'),
                'hex': row.get('hex'),
            }
        return None
    if kind == 'error':
        fields = ('at', 'model', 'channel', 'session_id', 'stage', 'type', 'command', 'action')
        return {key: row[key] for key in fields if key in row} | {'kind': 'error'}
    if kind != 'event':
        return None
    stage = row.get('stage')
    if stage not in EVENTS and not (stage == 'matched_reply' and row.get('command') in RECORDED_REPLY_COMMANDS):
        return None
    if stage == 'manual_control_readback' and row.get('action') not in RECORDED_ACTIONS:
        return None
    fields = (
        'at', 'model', 'channel', 'stage', 'command', 'total_devices', 'matched_devices',
        'combined_candidates', 'remembered_address_seen', 'requested', 'phase',
        'verified', 'action', 'requested_temperature_source', 'readback_temperature_source',
        'error_stage', 'error_type', 'elapsed_ms', 'found_model', 'pairing_requested',
    )
    event = {key: row[key] for key in fields if key in row}
    event.update(kind='event', session=row.get('session_id'))
    if stage in ('manual_control_readback', 'matched_reply'):
        event.update({key: row[key] for key in ('payload', 'requested', 'readback') if key in row})
    if stage == 'ble_services_discovered':
        event['hasAe30'] = any(
            str(item.get('uuid', '')).lower() == BLE_SERVICE_UUID
            for item in (row.get('services') or [])
        )
    return event


def cached_sample(worker, now):
    device = worker.device
    model = getattr(device, 'model_id', '')
    online = bool(getattr(device, '_connection_live', False)) and model == 'BRB03'
    cooling = (getattr(device, 'last_cooling', None) or {}) if online else {}
    status = (getattr(worker, '_last_status', None) or {}) if online else {}
    last_ts = getattr(worker, '_last_status_ts', 0.0)
    age = round(now - last_ts, 3) if last_ts else None
    cpu, gpu = worker.temps.snapshot()
    return {
        'kind': 'sample', 'epoch': now, 'model': model, 'online': online,
        'channel': getattr(device, 'conn_type', ''),
        'firmware': getattr(device, 'firmware', None) if online else None,
        'gear': cooling.get('level'), 'form': cooling.get('mode'), 'source': cooling.get('temperature_source'),
        'targetRpm': cooling.get('rpm'), 'curve': cooling.get('curve'),
        'rpm': status.get('rpm') if age is not None and 0 <= age <= 3.5 and not status.get('stale') else None,
        'statusAgeS': age if online else None,
        'cpuC': cpu if getattr(worker.temps, 'cpu_ok', False) and cpu and cpu > 0 else None,
        'gpuC': gpu if gpu and gpu > 0 else None,
    }


def _resolve_retest_root(root_dir: Path | None = None) -> Path | None:
    if root_dir is not None:
        root = Path(root_dir)
    else:
        appdata = os.environ.get('APPDATA', '')
        if not appdata:
            return None
        root = Path(appdata).parent
    if not root.name.startswith('BRB03-Retest-') or not (root / 'retest.marker').is_file():
        return None
    return root


class RetestRecorder:
    """Thread-safe bounded JSONL recorder attached to Alp Cooler Engine / legacy window."""

    def __init__(self, parent, worker, path: Path, *, arch: str = 'three-role'):
        from PySide6.QtCore import QTimer
        from .logbuf import LOGBUF

        self._worker = worker
        self._path = path
        self._pending = deque(maxlen=240)
        self._lock = threading.Lock()
        self._dropped = 0
        self._reported_dropped = 0
        self._stopped = False

        existed = path.is_file() and path.stat().st_size > 0
        existing_lines = 0
        if existed:
            try:
                with path.open('r', encoding='utf-8', errors='replace') as existing_f:
                    existing_lines = sum(1 for _ in existing_f)
            except OSError:
                existing_lines = 0
        self._saved = existing_lines
        self._stream = path.open('a' if existed else 'x', encoding='utf-8', newline='\n', buffering=1)
        if existed:
            self._write_line({'kind': 'reopen', 'at': _iso_now(), 'buildId': diagnostics.BUILD_ID,
                              'version': diagnostics.APP_VERSION, 'arch': arch})
        else:
            self._write_line({
                'kind': 'header', 'schema': 2, 'buildId': diagnostics.BUILD_ID,
                'version': diagnostics.APP_VERSION, 'arch': arch,
                'logoWritesEnabled': bool(diagnostics.BRB03_LOGO_WRITES_ENABLED),
            })

        def observe(kind, row):
            item = compact_event(kind, row)
            if item is not None:
                with self._lock:
                    if len(self._pending) == self._pending.maxlen:
                        self._dropped += 1
                    self._pending.append(item)

        trace_obj = getattr(getattr(worker, 'device', None), 'trace', None)
        subscribe_fn = getattr(trace_obj, 'subscribe', None)
        self._detach = subscribe_fn(observe) if callable(subscribe_fn) else (lambda: None)
        self._timer = QTimer(parent)
        self._timer.timeout.connect(self.tick)
        self._timer.start(1000)
        self._logbuf = LOGBUF

    def _write_line(self, item: dict) -> bool:
        if self._stream.closed:
            return False
        if self._saved >= MAX_RECORDS - 1:
            self._stream.write(json.dumps({'kind': 'limit', 'dropped': self._dropped}, ensure_ascii=False) + '\n')
            self._saved += 1
            return False
        self._stream.write(json.dumps(item, ensure_ascii=False) + '\n')
        self._saved += 1
        return True

    def record_lifecycle(self, event_name: str, **extra):
        if self._stopped or self._stream.closed:
            return
        payload = {'kind': 'lifecycle', 'epoch': time.time(), 'at': _iso_now(), 'event': str(event_name)}
        for k, v in extra.items():
            if v is not None:
                payload[k] = v
        with self._lock:
            if len(self._pending) == self._pending.maxlen:
                self._dropped += 1
            self._pending.append(payload)

    def tick(self):
        if self._stopped or self._stream.closed:
            return
        with self._lock:
            events = list(self._pending)
            self._pending.clear()
            if self._dropped != self._reported_dropped:
                events.append({'kind': 'dropped', 'total': self._dropped})
                self._reported_dropped = self._dropped
        events.append(cached_sample(self._worker, time.time()))
        try:
            for item in events:
                if not self._write_line(item):
                    self.stop(flush=False)
                    return
        except OSError:
            self.stop(flush=False)
            self._logbuf.write('[BRB03 专测] 取证文件无法继续写入')

    def stop(self, *, flush: bool = True):
        if self._stopped:
            return
        if flush and not self._stream.closed:
            try:
                self.tick()
            except Exception:
                pass
        self._stopped = True
        self._timer.stop()
        try:
            self._detach()
        except Exception:
            pass
        if not self._stream.closed:
            try:
                self._stream.close()
            except OSError:
                pass


def install_engine(app, worker, *, root_dir: Path | None = None, arch: str = 'three-role') -> RetestRecorder | None:
    """Attach bounded BRB03 retest telemetry to the headless engine without QtWidgets."""
    from .logbuf import LOGBUF

    root = _resolve_retest_root(root_dir)
    if root is None:
        return None
    try:
        return RetestRecorder(app, worker, root / 'evidence.jsonl', arch=arch)
    except OSError:
        LOGBUF.write('[BRB03 专测] 无法打开取证文件，请返回向导查看提示')
        return None


def install(window, worker):
    """Legacy single-process entrypoint kept compatible with main.py."""
    if not diagnostics.BRB03_RETEST_ENABLED or diagnostics.BRB03_LOGO_WRITES_ENABLED:
        return None
    from PySide6.QtWidgets import QApplication

    recorder = install_engine(window, worker, arch='legacy-single')
    if recorder is not None:
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(recorder.stop)
    return recorder
