"""Opt-in, bounded read-only BRB03 acceptance evidence. No device calls."""
from collections import deque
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
FAN_ACTIONS = frozenset({'fixed', 'curve'})
MAX_RECORDS = 3600


def compact_event(kind, row):
    if kind == 'frame':
        if row.get('model') == 'BRB03' and row.get('direction') == 'tx' and row.get('command') == '0x07':
            return {'kind': 'host_temperature_packet', 'at': row['at'],
                    'session': row.get('session_id'), 'hex': row['hex']}
        return None
    if kind == 'error':
        return {key: row[key] for key in ('at', 'model', 'channel', 'session_id', 'stage', 'type', 'command', 'action') if key in row} | {'kind': 'error'}
    if kind != 'event':
        return None
    stage = row.get('stage')
    if stage not in EVENTS and not (stage == 'matched_reply' and row.get('command') == '0x26'):
        return None
    if stage == 'manual_control_readback' and row.get('action') not in FAN_ACTIONS:
        return None
    fields = ('at', 'model', 'channel', 'stage', 'command', 'total_devices', 'matched_devices',
              'combined_candidates', 'remembered_address_seen', 'requested', 'phase',
              'verified', 'action', 'requested_temperature_source', 'readback_temperature_source',
              'error_stage', 'error_type', 'elapsed_ms', 'found_model', 'pairing_requested')
    event = {key: row[key] for key in fields if key in row}
    event.update(kind='event', session=row.get('session_id'))
    if stage in ('manual_control_readback', 'matched_reply'):
        event.update({key: row[key] for key in ('payload', 'requested', 'readback') if key in row})
    if stage == 'ble_services_discovered':
        event['hasAe30'] = any(item.get('uuid', '').lower() == BLE_SERVICE_UUID
                               for item in row.get('services', []))
    return event


def cached_sample(worker, now):
    device = worker.device
    model = device.model_id
    online = device._connection_live and model == 'BRB03'
    cooling = (device.last_cooling or {}) if online else {}
    status = (worker._last_status or {}) if online else {}
    age = round(now - worker._last_status_ts, 3) if worker._last_status_ts else None
    cpu, gpu = worker.temps.snapshot()
    return {
        'kind': 'sample', 'epoch': now, 'model': model, 'online': online,
        'channel': device.conn_type, 'firmware': device.firmware if online else None,
        'gear': cooling.get('level'), 'form': cooling.get('mode'), 'source': cooling.get('temperature_source'),
        'targetRpm': cooling.get('rpm'), 'curve': cooling.get('curve'),
        'rpm': status.get('rpm') if age is not None and 0 <= age <= 3.5 and not status.get('stale') else None,
        'statusAgeS': age if online else None,
        'cpuC': cpu if getattr(worker.temps, 'cpu_ok', False) and cpu > 0 else None,
        'gpuC': gpu if gpu > 0 else None,
    }


def install(window, worker):
    if not diagnostics.BRB03_RETEST_ENABLED or diagnostics.BRB03_LOGO_WRITES_ENABLED:
        return
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from .logbuf import LOGBUF

    root = Path(os.environ['APPDATA']).parent
    if not root.name.startswith('BRB03-Retest-') or not (root / 'retest.marker').is_file():
        return
    pending = deque(maxlen=160)
    lock = threading.Lock()
    dropped = 0
    saved = 1
    reported_dropped = 0
    path = root / 'evidence.jsonl'
    try:
        stream = path.open('x', encoding='utf-8', newline='\n', buffering=1)
    except OSError:
        LOGBUF.write('[BRB03 复测] 无法新建取证文件，请返回向导查看提示')
        return
    stream.write(json.dumps({'kind': 'header', 'schema': 1, 'buildId': diagnostics.BUILD_ID,
                             'logoWritesEnabled': False}) + '\n')

    def observe(kind, row):
        nonlocal dropped
        item = compact_event(kind, row)
        if item is not None:
            with lock:
                if len(pending) == pending.maxlen:
                    dropped += 1
                pending.append(item)

    detach = worker.device.trace.subscribe(observe)
    timer = QTimer(window)

    def stop():
        timer.stop()
        detach()
        stream.close()

    def tick():
        nonlocal saved, reported_dropped
        with lock:
            events = list(pending)
            pending.clear()
            if dropped != reported_dropped:
                events.append({'kind': 'dropped', 'total': dropped})
                reported_dropped = dropped
        events.append(cached_sample(worker, time.time()))
        try:
            for item in events:
                if saved >= MAX_RECORDS - 1:
                    stream.write(json.dumps({'kind': 'limit', 'dropped': dropped}) + '\n')
                    stop()
                    return
                stream.write(json.dumps(item, ensure_ascii=False) + '\n')
                saved += 1

        except OSError:
            stop()
            LOGBUF.write('[BRB03 复测] 取证文件无法继续写入')

    def quit_retest():
        if not stream.closed:
            tick()
            if not stream.closed:
                stop()

    timer.timeout.connect(tick)
    QApplication.instance().aboutToQuit.connect(quit_retest)
    timer.start(1000)
