"""Isolated hardware sensor monitor process (Alp Sensor Monitor).

Runs as `Alp Sensor Monitor.exe` in the shared onedir bundle and keeps .NET CLR
and LibreHardwareMonitorLib out of Alp Cooler Engine memory.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time

from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtNetwork import QLocalSocket

from brb02.temps import _cached_driver_info
from . import ROLE_SENSOR, trim_process_working_set
from .dgpu_guard import (
    DgpuSleepGuard,
    GPU_STATE_ACTIVE,
    GPU_STATE_NOT_POLLED,
    normalize_gpu_read_mode,
)

SENSOR_ENDPOINT = re.compile(r'AlpSensor-[0-9a-f]{32}\Z')
MAX_SENSOR_PACKET = 16384
ACTIVE_INTERVAL_MS = 1000
IDLE_INTERVAL_MS = 3000
TRIM_COOLDOWN_S = 30.0


class RemoteTelemetry:
    """Engine-side thread-safe mirror updated by Alp Sensor Monitor over local IPC."""

    def __init__(self, live_sensors: bool = True, gpu_read_mode: str = 'auto'):
        self._lock = threading.Lock()
        self.live_sensors = bool(live_sensors)
        self.gpu_read_mode: str = normalize_gpu_read_mode(gpu_read_mode)
        self.gpu_read_state: str = GPU_STATE_ACTIVE if self.gpu_read_mode != 'never' else GPU_STATE_NOT_POLLED
        if live_sensors:
            self.cpu: float = 0.0
            self.gpu: float = 0.0
            self.cpu_power: float | None = None
            self.gpu_power: float | None = None
            self.cpu_ok: bool = False
            self.cpu_name: str = ''
            self.gpu_name: str = ''
            self.gpu_temp_source: str = 'init'
            self.cpu_reason: str | None = 'init'
        else:
            self.cpu = 64.0
            self.gpu = 49.0 if self.gpu_read_mode != 'never' else 0.0
            self.cpu_power = 39.0
            self.gpu_power = 22.0 if self.gpu_read_mode != 'never' else None
            self.cpu_ok = True
            self.cpu_name = '模拟 CPU'
            self.gpu_name = '模拟 GPU'
            self.gpu_temp_source = 'simulated' if self.gpu_read_mode != 'never' else GPU_STATE_NOT_POLLED
            self.cpu_reason = None
        self.gpu_hotspot: float | None = None
        self.gpu_temp_reason: str | None = None
        self.cpu_load: float | None = 20.0 if not live_sensors else None
        self.gpu_load: float | None = 15.0 if not live_sensors else None
        self.ram_used: float | None = 25.0 if not live_sensors else None
        self.ram_used_gb: float | None = 4.0 if not live_sensors else None
        self.ram_total_gb: float | None = 16.0 if not live_sensors else None
        self.disk_percent: float | None = 0.0 if not live_sensors else None
        self.disk_active: float | None = 0.0 if not live_sensors else None
        self.vram_used_gb: float | None = None
        self.vram_total_gb: float | None = None
        self.is_admin: bool = False
        self.pawnio_version: str | None = None
        self.pawnio_service: dict | None = None
        self.lhm_version: str = ''
        self.lhm_error: str = ''
        self.runtime_file_status: dict = {}
        self.runtime_traceback: str = ''
        self.samples_received: int = 0
        self.sensor_pid: int = 0
        self.sensor_interval_ms: int = ACTIVE_INTERVAL_MS
        self.sensor_trims: int = 0
        self.sensor_connected: bool = False

    def start(self):
        """Lifecycle is owned by Alp Cooler Engine."""

    def stop(self):
        """Lifecycle is owned by Alp Cooler Engine."""

    def snapshot(self):
        with self._lock:
            return self.cpu, self.gpu

    def _disk_percent(self) -> float | None:
        with self._lock:
            return self.disk_percent

    def _ram_percent(self) -> float | None:
        with self._lock:
            return self.ram_used

    def load_snapshot(self) -> dict:
        with self._lock:
            return {
                'cpu_load': self.cpu_load,
                'gpu_load': self.gpu_load,
                'ram': self.ram_used,
                'ram_used_gb': self.ram_used_gb,
                'ram_total_gb': self.ram_total_gb,
                'vram_used_gb': self.vram_used_gb,
                'vram_total_gb': self.vram_total_gb,
                'disk': self.disk_percent,
                'disk_active': self.disk_active,
            }

    def driver_info(self) -> dict:
        with self._lock:
            return {
                **_cached_driver_info(self),
                'runtimeFiles': self.runtime_file_status,
                'runtimeTraceback': self.runtime_traceback or None,
            }

    def apply_packet(self, data: dict):
        if not isinstance(data, dict):
            return
        with self._lock:
            self.cpu = float(data.get('cpu', self.cpu) or 0.0)
            self.gpu = float(data.get('gpu', 0.0) or 0.0)
            self.cpu_power = data.get('cpu_power', self.cpu_power)
            self.gpu_power = data.get('gpu_power')
            self.cpu_ok = bool(data.get('cpu_ok', self.cpu_ok))
            self.cpu_name = str(data.get('cpu_name', self.cpu_name) or '')
            self.gpu_name = str(data.get('gpu_name', self.gpu_name) or '')
            self.gpu_read_mode = normalize_gpu_read_mode(data.get('gpu_read_mode', self.gpu_read_mode))
            self.gpu_read_state = str(data.get('gpu_read_state', self.gpu_read_state) or GPU_STATE_ACTIVE)
            self.gpu_temp_source = str(data.get('gpu_source', self.gpu_temp_source) or 'simulated')
            self.gpu_temp_reason = data.get('gpu_temp_reason', self.gpu_temp_reason)
            self.cpu_reason = data.get('cpu_reason', self.cpu_reason)
            self.cpu_load = data.get('cpu_load', self.cpu_load)
            self.gpu_load = data.get('gpu_load')
            self.ram_used = data.get('ram', self.ram_used)
            self.ram_used_gb = data.get('ram_used_gb', self.ram_used_gb)
            self.ram_total_gb = data.get('ram_total_gb', self.ram_total_gb)
            self.disk_percent = data.get('disk', self.disk_percent)
            self.disk_active = data.get('disk_active', self.disk_active)
            self.vram_used_gb = data.get('vram_used_gb', self.vram_used_gb)
            self.vram_total_gb = data.get('vram_total_gb', self.vram_total_gb)
            if 'is_admin' in data:
                self.is_admin = bool(data.get('is_admin'))
            if 'pawnio_version' in data:
                self.pawnio_version = data.get('pawnio_version')
            if 'pawnio_service' in data:
                service = data['pawnio_service']
                self.pawnio_service = service.copy() if isinstance(service, dict) else None
            if 'lhm_version' in data:
                self.lhm_version = str(data.get('lhm_version') or '')
            if 'lhm_error' in data:
                self.lhm_error = str(data.get('lhm_error') or '')
            if isinstance(data.get('runtime_file_status'), dict):
                self.runtime_file_status = dict(data['runtime_file_status'])
            if 'runtime_traceback' in data:
                self.runtime_traceback = str(data.get('runtime_traceback') or '')
            self.sensor_pid = int(data.get('pid', self.sensor_pid) or 0)
            self.sensor_interval_ms = int(data.get('interval_ms', self.sensor_interval_ms) or ACTIVE_INTERVAL_MS)
            self.sensor_trims = int(data.get('trims', self.sensor_trims) or 0)
            self.sensor_connected = True
            self.samples_received += 1


class _SimSensorSource:
    """Zero-hardware simulated stream for offline automated tests."""

    def __init__(self, *, poll_gpu: bool = True):
        self.poll_gpu = bool(poll_gpu)

    def start(self):
        pass

    def stop(self):
        pass

    def set_poll_gpu(self, enabled: bool):
        self.poll_gpu = bool(enabled)

    def read_payload(self, *, poll_gpu: bool, gpu_state: str) -> dict:
        self.set_poll_gpu(poll_gpu)
        return {
            'cpu': 64.0,
            'gpu': 49.0 if poll_gpu else 0.0,
            'cpu_power': 39.0,
            'gpu_power': 22.0 if poll_gpu else None,
            'cpu_ok': True,
            'cpu_name': '模拟 CPU',
            'gpu_name': '模拟 GPU',
            'gpu_source': 'simulated' if poll_gpu else gpu_state,
            'gpu_read_state': gpu_state,
            'cpu_reason': None,
            'pawnio_service': None,
            'cpu_load': 20.0,
            'gpu_load': 15.0 if poll_gpu else None,
            'ram': 25.0,
            'ram_used_gb': 4.0,
            'ram_total_gb': 16.0,
            'disk': 0.0,
            'disk_active': 0.0,
            'vram_used_gb': None,
            'vram_total_gb': None,
        }


class _LiveSensorSource:
    """Real LibreHardwareMonitor TempReader isolated inside Alp Sensor Monitor."""

    def __init__(self, *, poll_gpu: bool = True):
        from brb02.temps import TempReader
        self._reader = TempReader(interval=1.0, poll_gpu=bool(poll_gpu))

    def start(self):
        self._reader.start()

    def stop(self):
        self._reader.stop()

    def set_interval(self, interval_s: float):
        self._reader.interval = max(0.8, min(10.0, float(interval_s)))

    def set_poll_gpu(self, enabled: bool):
        self._reader.set_poll_gpu(enabled)

    def read_payload(self, *, poll_gpu: bool, gpu_state: str) -> dict:
        r = self._reader
        r.set_poll_gpu(poll_gpu)
        cpu, gpu = r.snapshot()
        load = r.load_snapshot()
        return {
            'cpu': cpu,
            'gpu': gpu if poll_gpu else 0.0,
            'cpu_power': r.cpu_power,
            'gpu_power': r.gpu_power if poll_gpu else None,
            'cpu_ok': bool(r.cpu_ok),
            'cpu_name': r.cpu_name,
            'gpu_name': r.gpu_name,
            'gpu_source': getattr(r, 'gpu_temp_source', 'init') if poll_gpu else gpu_state,
            'gpu_temp_reason': getattr(r, 'gpu_temp_reason', None) if poll_gpu else gpu_state,
            'gpu_read_state': gpu_state,
            'cpu_reason': getattr(r, 'cpu_reason', None),
            'cpu_load': load.get('cpu_load'),
            'gpu_load': load.get('gpu_load') if poll_gpu else None,
            'ram': load.get('ram'),
            'ram_used_gb': load.get('ram_used_gb'),
            'ram_total_gb': load.get('ram_total_gb'),
            'disk': load.get('disk'),
            'disk_active': load.get('disk_active'),
            'vram_used_gb': load.get('vram_used_gb') if poll_gpu else None,
            'vram_total_gb': load.get('vram_total_gb') if poll_gpu else None,
            'is_admin': bool(getattr(r, 'is_admin', False)),
            'pawnio_version': getattr(r, 'pawnio_version', None),
            'pawnio_service': getattr(r, 'pawnio_service', None),
            'lhm_version': str(getattr(r, 'lhm_version', '') or ''),
            'lhm_error': str(getattr(r, 'lhm_error', '') or ''),
            'runtime_file_status': getattr(r, 'runtime_file_status', {}) or {},
            'runtime_traceback': str(getattr(r, 'runtime_traceback', '') or '')[:2048],
        }


def run_sensor_monitor(endpoint: str, *, live_sensors: bool = True, gpu_read_mode: str = 'auto') -> int:
    if not SENSOR_ENDPOINT.fullmatch(endpoint):
        raise ValueError('仅支持由 Alp Cooler Engine 创建的传感器通道')
    app = QCoreApplication(['Alp Toolbox'])
    sock = QLocalSocket(app)
    sock.setReadBufferSize(MAX_SENSOR_PACKET * 2)
    sock.connectToServer(endpoint)
    if not sock.waitForConnected(2500):
        return 2

    initial_mode = normalize_gpu_read_mode(gpu_read_mode)
    guard = DgpuSleepGuard(probe_fn=(None if live_sensors else (lambda: True)))
    initial_poll_gpu, _ = guard.evaluate(initial_mode)
    source = (
        _LiveSensorSource(poll_gpu=initial_poll_gpu)
        if live_sensors else _SimSensorSource(poll_gpu=initial_poll_gpu)
    )
    source.start()

    state = {
        'interval_ms': ACTIVE_INTERVAL_MS,
        'gpu_read_mode': initial_mode,
        'trims': 0,
        'last_trim': 0.0,
    }
    buf = bytearray()

    def maybe_trim(force: bool = False):
        now = time.monotonic()
        if not force and state['last_trim'] and now - state['last_trim'] < TRIM_COOLDOWN_S:
            return
        if trim_process_working_set():
            state['last_trim'] = now
            state['trims'] += 1

    def send_sample(*, force_probe: bool = False):
        if sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return
        poll_gpu, gpu_state = guard.evaluate(state['gpu_read_mode'], force_probe=force_probe)
        source.set_poll_gpu(poll_gpu)
        payload = {
            'type': 'telemetry',
            'role': ROLE_SENSOR,
            'pid': os.getpid(),
            'live_sensors': bool(live_sensors),
            'interval_ms': state['interval_ms'],
            'gpu_read_mode': state['gpu_read_mode'],
            'trims': state['trims'],
            **source.read_payload(poll_gpu=poll_gpu, gpu_state=gpu_state),
        }
        raw = (json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8')
        if len(raw) <= MAX_SENSOR_PACKET and sock.bytesToWrite() < MAX_SENSOR_PACKET * 2:
            sock.write(raw)

    timer = QTimer(app)
    timer.setInterval(ACTIVE_INTERVAL_MS)
    timer.timeout.connect(send_sample)

    def on_command():
        chunk = bytes(sock.read(MAX_SENSOR_PACKET - len(buf) + 1))
        if not chunk:
            return
        buf.extend(chunk)
        if len(buf) > MAX_SENSOR_PACKET:
            app.quit()
            return
        while b'\n' in buf:
            idx = buf.index(b'\n')
            line = bytes(buf[:idx])
            del buf[:idx + 1]
            if not line.strip():
                continue
            try:
                msg = json.loads(line.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                app.quit()
                return
            if not isinstance(msg, dict):
                continue
            cmd = msg.get('cmd')
            if cmd == 'set_mode':
                interval_ms = max(500, min(10000, int(msg.get('interval_ms', state['interval_ms']))))
                if interval_ms != state['interval_ms']:
                    state['interval_ms'] = interval_ms
                    timer.setInterval(interval_ms)
                    if hasattr(source, 'set_interval'):
                        source.set_interval(interval_ms / 1000.0)
                force_probe = False
                if 'gpu_read_mode' in msg:
                    state['gpu_read_mode'] = normalize_gpu_read_mode(msg.get('gpu_read_mode'))
                    force_probe = True
                if msg.get('trim'):
                    maybe_trim()
                send_sample(force_probe=force_probe)
            elif cmd == 'shutdown':
                app.quit()
                return

    sock.readyRead.connect(on_command)
    sock.disconnected.connect(app.quit)
    sock.errorOccurred.connect(lambda _err: app.quit())

    send_sample()
    timer.start()
    QTimer.singleShot(1500, lambda: (maybe_trim(force=True), send_sample()))
    try:
        return app.exec()
    finally:
        timer.stop()
        source.stop()
        sock.abort()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Alp Sensor Monitor isolated process')
    parser.add_argument('--sensor', dest='sensor', help='Engine sensor local pipe endpoint')
    parser.add_argument('--telemetry', dest='sensor', help=argparse.SUPPRESS)
    parser.add_argument('--simulate', action='store_true', help='Use simulated thermal readings')
    parser.add_argument('--gpu-mode', default='auto', help='dGPU Sleep Guard mode (auto|always|never)')
    args, _unknown = parser.parse_known_args(argv)
    if os.name != 'nt':
        parser.error('Alp Sensor Monitor 仅支持 Windows')
    if not args.sensor:
        parser.error('缺少 --sensor 通道参数')
    return run_sensor_monitor(args.sensor, live_sensors=not args.simulate, gpu_read_mode=args.gpu_mode)


if __name__ == '__main__':
    raise SystemExit(main())
