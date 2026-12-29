"""Main background controller process (Alp Cooler Engine).

Owns the sole DeviceWorker / UnifiedDevice USB+BLE session, bidirectional
user-access local IPC server, native Win32 tray icon, and idle working-set
trimming. Never imports QtWidgets, QtWebEngine, brb02.gui, or .NET CLR.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import ctypes
from dataclasses import asdict, fields
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from unittest.mock import patch
import uuid

from PySide6.QtCore import (
    QObject, QCoreApplication, QEventLoop, QLockFile, QProcess, QProcessEnvironment, Qt, QTimer, Signal, Slot,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from brb02.config import Config, DEFAULT_PRESETS
from brb02.brb03_light_stream import Brb03LightStreamController
from brb02.brb03_profiles import (
    record_brb03_fixed_preset, resolve_brb03_curve_profile, resolve_brb03_fixed_rpm,
)
from brb02.brb03_scene import Brb03SceneController
from brb02.device_models import is_manual_disconnect_cancel_error, model_info
from brb02.diagnostics import IS_PREVIEW_BUILD
from brb02.hotkeys import (
    HK_CYCLE_GEAR, HK_PROBE_FULLSCREEN, HK_TOGGLE_OVERLAY, HK_TOGGLE_SMART, HotkeyManager,
)
from brb02.logbuf import LOGBUF
from brb02.official_guard import OfficialStartupGuard
from brb02.overlay_extension import overlay_extension_binary
from brb02.temps import _PAWNIO_REPAIR_BUSY, _PAWNIO_REPAIR_LOCK, _pawnio_setup_path, _repair_pawnio_driver
from . import CHILD_ROLE_EXES, ROLE_ENGINE, ROLE_PANEL, ROLE_SENSOR, main_executable, query_process_memory_mb, trim_process_working_set
from .dgpu_guard import GPU_MODE_LABELS, next_gpu_read_mode, normalize_gpu_read_mode
from .sensor_monitor import ACTIVE_INTERVAL_MS, IDLE_INTERVAL_MS, MAX_SENSOR_PACKET, RemoteTelemetry
from .tray import NativeTray

ENGINE_ENDPOINT = re.compile(r'AlpEngine-[0-9a-f]{32}\Z')
MAX_SNAPSHOT = 262144
MAX_COMMAND = 262144
IDLE_TRIM_DELAY_MS = 1500
IDLE_TRIM_COOLDOWN_S = 30.0
PANEL_TITLE = 'Alp Toolbox - Control Panel'


def _open_running_engine(endpoint: str, *, capture: bool = False, collection: bool = False, page: str = '') -> bool:
    if not isinstance(endpoint, str) or not ENGINE_ENDPOINT.fullmatch(endpoint):
        return False
    socket = QLocalSocket()
    loop = QEventLoop()
    deadline = QTimer()
    deadline.setSingleShot(True)
    deadline.timeout.connect(loop.quit)
    accepted = False
    if collection:
        payload = {'cmd': 'open_collection', 'id': 1}
    elif capture:
        payload = {'cmd': 'open_capture', 'id': 1}
    elif page:
        payload = {'cmd': 'open_page', 'page': page, 'id': 1}
    else:
        payload = {'cmd': 'open_panel', 'id': 1}
    packet = (json.dumps(payload, ensure_ascii=True) + '\n').encode('ascii')

    def read_ack():
        nonlocal accepted
        while socket.canReadLine():
            reply = json.loads(bytes(socket.readLine(MAX_SNAPSHOT)))
            if reply.get('type') == 'ack' and reply.get('id') == 1:
                accepted = bool(reply.get('ok'))
                loop.quit()
                return

    socket.connected.connect(lambda: socket.write(packet))
    socket.readyRead.connect(read_ack)
    socket.disconnected.connect(loop.quit)
    socket.connectToServer(endpoint)
    if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
        deadline.start(1500)
        loop.exec()
    socket.abort()
    return accepted

SYNCABLE_CONFIG_KEYS = frozenset({
    f.name for f in fields(Config)
}) - frozenset({'_save_lock'})


def _json_safe(value):
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _reconcile_brb02_protection(worker, *, wall_enabled_before: bool, wall_temp_before: float,
                                start_stop_before: bool) -> None:
    if getattr(worker.device, 'model_id', '') == 'BRB03':
        return

    cfg = worker.config
    was_stopped = bool(getattr(worker, '_ss_stopped', False))
    was_wall_active = bool(getattr(worker, '_temp_wall_active', False))
    resume_after_stop = start_stop_before and not cfg.start_stop_enabled and was_stopped and not was_wall_active
    if not cfg.start_stop_enabled and was_stopped:
        if cfg.brb02_onboard_curve_enabled or cfg.button_follow_enabled:
            worker._resume_from_stop()
        else:
            worker._ss_stopped = False

    threshold_changed = float(cfg.temp_wall_temp) != wall_temp_before
    reset_wall = not cfg.temp_wall_enabled or threshold_changed
    if reset_wall:
        worker._temp_wall_active = False
    if (getattr(cfg, 'brb02_onboard_curve_enabled', False) or cfg.button_follow_enabled) and (
        was_wall_active and reset_wall and not (was_stopped and not cfg.start_stop_enabled)
    ):
        worker._forget_onboard()
    if resume_after_stop or (reset_wall and (
        was_wall_active or threshold_changed or (wall_enabled_before and not cfg.temp_wall_enabled)
    )):
        worker._last_sent_rpm = None
        worker._manual_until = 0.0

    resume_after_wall = was_wall_active and (
        not cfg.temp_wall_enabled or float(cfg.temp_wall_temp) > wall_temp_before
    )
    if not (resume_after_stop or resume_after_wall):
        return
    if (
        cfg.curve_enabled or cfg.button_follow_enabled or cfg.brb02_onboard_curve_enabled
        or (cfg.start_stop_enabled and was_stopped)
        or getattr(worker, '_uploading', False)
        or getattr(worker, '_paused', False)
        or getattr(cfg, 'protocol_collection_only', False)
        or getattr(worker, '_protocol_capture', None) is not None
        or not getattr(worker.device, 'connected', False)
        or not hasattr(worker, 'apply_fixed_rpm')
    ):
        return

    if cfg.temp_wall_enabled:
        try:
            cpu, gpu = worker.temps.snapshot()
            temperature = worker._pick_temp(cpu, gpu)
        except (AttributeError, OSError, TypeError, ValueError):
            temperature = None
        if temperature is not None and temperature >= cfg.temp_wall_temp:
            return
    worker.apply_fixed_rpm(int(cfg.fixed_rpm), manual=False, quiet=True)


def _is_admin() -> bool:
    if os.name != 'nt':
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def _write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False) + '\n', encoding='utf-8')
    pending.replace(path)


def _resolve_role_command(role: str, module_name: str, *args: str) -> tuple[str, list[str]]:
    if getattr(sys, 'frozen', False):
        return str(Path(sys.executable).with_name(CHILD_ROLE_EXES[role])), list(args)
    return sys.executable, ['-B', '-m', module_name, *args]


def _build_elevated_argv(argv: list[str] | None = None, *, drop_tray_only: bool = False) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    cleaned: list[str] = []
    idx = 0
    while idx < len(raw):
        token = raw[idx]
        if token == '--role':
            idx += 2
            continue
        if token in ('--panel', '--viewer', '--sensor', '--telemetry'):
            if idx + 1 < len(raw) and not raw[idx + 1].startswith('-'):
                idx += 2
            else:
                idx += 1
            continue
        if token.startswith(('--role=', '--panel=', '--viewer=', '--sensor=', '--telemetry=')):
            idx += 1
            continue
        if drop_tray_only and token in ('--tray-only', '--minimized', '--tray'):
            idx += 1
            continue
        cleaned.append(token)
        idx += 1
    return cleaned


class AlpEngine(QObject):
    """Sole owner of DeviceWorker, Alp Sensor Monitor, local IPC, and native tray."""

    _onboardChanged = Signal()
    _asyncReplyReady = Signal(object, int, bool, str, object)
    _pawnioActionFinished = Signal(object, str, bool, str)

    def __init__(
        self,
        app: QCoreApplication,
        worker,
        state_dir: Path,
        *,
        simulated: bool = False,
        spawn_sensor: bool = True,
        brb03_retest: bool = False,
    ):
        super().__init__(app)
        self._onboardChanged.connect(self._publish_onboard)
        self._asyncReplyReady.connect(self._deliver_async_reply)
        self._pawnioActionFinished.connect(self._on_pawnio_action_finished, Qt.ConnectionType.QueuedConnection)
        self._pawnio_thread: threading.Thread | None = None
        self.app = app
        self.worker = worker
        self.state_dir = state_dir
        self.simulated = bool(simulated)
        self._spawn_sensor = bool(spawn_sensor)
        self._stopping = False
        self._sensor_restarts = 0
        self.is_admin = _is_admin()
        self.restart_admin_requested = False
        self._last_conn_text = ''
        self._manual_disconnect_ts: float | None = None
        self.config_revision = 1
        self.idle_trims = 0
        self._last_trim_ts = 0.0
        self._last_metrics_ts = 0.0
        self._cached_metrics: dict = {}
        self._hotkeys = None
        self.overlay_installed = not self.simulated and overlay_extension_binary() is not None
        self._gear_index = -1
        self._panel_socket = None
        self._screen_request_ids: set[int] = set()
        self._brb03_refreshed_clients: set[QLocalSocket] = set()
        self._panel_actions = {}
        self._exit_requested = False
        self._tray_close_hint_shown = False
        self._last_log_version = -1
        self._last_device_rgb_on: bool | None = None
        self._lighting_ack_seqs: dict[str, int] = {}
        self._rgb_switch_ack_seqs: dict[str, int] = {}
        self._last_brb03_rgb_effect: dict | None = None
        self._last_brb03_scene_ts = 0.0
        self._power_suspended = False
        self._power_restore_rgb = False
        self._power_suspend_transport = None
        self._power_resume_attempts = 0
        self._power_resume_wait_deadline = 0.0
        self._power_resume_timer = QTimer(app)
        self._power_resume_timer.setInterval(800)
        self._power_resume_timer.timeout.connect(self._try_restore_power_rgb)
        self._retest_recorder = None
        if brb03_retest:
            from brb02.brb03_retest import install_engine
            self._retest_recorder = install_engine(app, worker)
        self._brb03_light_stream = Brb03LightStreamController(
            self._send_brb03_light_frame,
            sensitivity=getattr(worker.config, 'audio_sens', 'medium'),
            simulated=self.simulated,
            collecting=bool(getattr(worker.config, 'protocol_collection_only', False)),
            async_send=True,
            log=LOGBUF.write,
        )
        self._brb03_scene = Brb03SceneController(
            lambda: self.worker.config,
            lambda: {
                'cooling': getattr(self.worker.device, 'last_cooling', None),
                'rgb_effect': self._last_brb03_rgb_effect,
            },
            self._dispatch_brb03_scene_control,
            verify_restore=True,
            log=LOGBUF.write,
        )

        env = QProcessEnvironment.systemEnvironment()
        env.remove('PYINSTALLER_RESET_ENVIRONMENT')
        self.panel_proc = QProcess(app)
        self.panel_proc.setProcessEnvironment(env)
        self.panel_proc.finished.connect(self._panel_finished)
        self.panel_proc.errorOccurred.connect(self._panel_error)
        self.sensor_proc = QProcess(app)
        self.sensor_proc.setProcessEnvironment(env)
        self.sensor_proc.finished.connect(self._on_sensor_finished)
        self.sensor_sock = None
        self._sensor_buf = bytearray()

        self.clients: set[QLocalSocket] = set()
        self.buffers: dict[QLocalSocket, bytearray] = {}
        self.id = uuid.uuid4().hex
        self.endpoint = f'AlpEngine-{self.id}'
        self.sensor_endpoint = f'AlpSensor-{self.id}'

        self.server = QLocalServer(app)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.setMaxPendingConnections(4)
        if not self.server.listen(self.endpoint):
            raise RuntimeError(self.server.errorString())
        self.server.newConnection.connect(self.attach)

        self.sensor_server = QLocalServer(app)
        self.sensor_server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.sensor_server.setMaxPendingConnections(2)
        if not self.sensor_server.listen(self.sensor_endpoint):
            self.server.close()
            raise RuntimeError(self.sensor_server.errorString())
        self.sensor_server.newConnection.connect(self._attach_sensor)

        self.timer = QTimer(app)
        self.timer.setInterval(400)
        self.timer.timeout.connect(self.publish)

        self._tip_timer = QTimer(app)
        self._tip_timer.setInterval(2000)
        self._tip_timer.timeout.connect(self._update_tooltip)
        self._tip_timer.start()

        self._trim_timer = QTimer(app)
        self._trim_timer.setSingleShot(True)
        self._trim_timer.setInterval(IDLE_TRIM_DELAY_MS)
        self._trim_timer.timeout.connect(self._maybe_trim_memory)

        self.tray = NativeTray(
            self.open_panel,
            self.request_exit,
            on_toggle_curve=self.toggle_curve,
            on_toggle_mode=self.toggle_exclusive_mode,
            on_select_curve_profile=self.select_curve_profile,
            on_select_brb03_gear=self.select_brb03_gear,
            on_toggle_overlay=self.toggle_overlay if self.overlay_installed else None,
            overlay_enabled_fn=lambda: self.worker.config.overlay_enabled,
            on_open_capture=self.open_capture,
            on_restart_admin=self.relaunch_admin_from_tray,
            on_toggle_fast_mode=self.toggle_fast_mode,
            on_toggle_page_preview=self.toggle_page_preview,
            on_dev_preview=(self.open_dev_preview if IS_PREVIEW_BUILD else None),
            menu_state_fn=self._tray_menu_state,
            on_power_suspend=self._on_power_suspend,
            on_power_resume=self._on_power_resume,
        )
        self._connect_worker_signals(worker)
        _write_json(state_dir / 'ready.json', {
            'id': self.id,
            'pid': os.getpid(),
            'endpoint': self.endpoint,
            'sensor_endpoint': self.sensor_endpoint,
            'tray_hwnd': self.tray.hwnd,
            'process_group': 'Alp Toolbox',
            'role': ROLE_ENGINE,
            'simulated': self.simulated,
            'is_admin': self.is_admin,
        })
        if self._spawn_sensor:
            self._start_sensor()
        self._sync_hotkeys()
        if self.simulated:
            worker.start()
        else:
            self._startup_guard = OfficialStartupGuard(worker, worker.config, self)
            self._startup_guard.start()

    def _tray_menu_state(self) -> dict:
        dev = getattr(self.worker, 'device', None)
        temps = getattr(self.worker, 'temps', None)
        cfg = self.worker.config
        identity = model_info(dev) if dev is not None else {'model': '', 'device_name': '黑鲨风神Pro'}
        rpm = int((getattr(self.worker, '_last_status', None) or {}).get('rpm') or 0)
        cooling = getattr(dev, 'last_cooling', None) or {}
        return {
            'device_name': identity.get('device_name', '黑鲨风神Pro'),
            'model': identity.get('model', ''),
            'connected': bool(getattr(dev, 'connected', False)),
            'rpm': rpm,
            'cpu': getattr(temps, 'cpu', 0.0) if temps is not None else 0.0,
            'gpu': getattr(temps, 'gpu', 0.0) if temps is not None else 0.0,
            'cpu_power': getattr(temps, 'cpu_power', None) if temps is not None else None,
            'gpu_power': getattr(temps, 'gpu_power', None) if temps is not None else None,
            'gpu_source': getattr(temps, 'gpu_temp_source', None) if temps is not None else None,
            'brb02_smart_engine': cfg.brb02_smart_engine,
            'brb02_onboard_curve_profiles': list(cfg.brb02_onboard_curve_profiles),
            'brb02_onboard_curve_active': cfg.brb02_onboard_curve_active,
            'curve_profiles': list((getattr(cfg, 'curve_profiles', None) or {}).keys()),
            'curve_active': getattr(cfg, 'curve_active', '默认'),
            'brb03_curve_profiles': list((getattr(cfg, 'brb03_curve_profiles', None) or {}).keys()),
            'brb03_curve_active': getattr(cfg, 'brb03_curve_active', '默认'),
            'brb03_level': cooling.get('level'),
            'brb03_mode': cooling.get('mode', ''),
            'brb03_fixed_presets': dict(getattr(cfg, 'brb03_fixed_presets', None) or {}),
            'brb02_onboard_curve_enabled': bool(getattr(cfg, 'brb02_onboard_curve_enabled', False)),
            'curve_enabled': bool(getattr(cfg, 'curve_enabled', False)),
            'tec_auto_enabled': bool(getattr(cfg, 'tec_auto_enabled', False)),
            'button_follow_enabled': bool(getattr(cfg, 'button_follow_enabled', False)),
            'overlay_enabled': bool(getattr(cfg, 'overlay_enabled', False)),
            'motion_fast_mode': bool(getattr(cfg, 'motion_fast_mode', False)),
            'page_motion_preview': bool(getattr(cfg, 'page_motion_preview', False)),
        }

    def _tray_show_message(self, title: str, text: str, *, warning: bool = False):
        fn = getattr(self.tray, 'show_message', None)
        if callable(fn):
            try:
                fn(title, text, warning=warning)
            except TypeError:
                fn(title, text)

    def _connect_worker_signals(self, worker):
        if hasattr(worker, 'brb03ControlFinished'):
            worker.brb03ControlFinished.connect(self._on_brb03_result)
        if hasattr(worker, 'brb03QueryFinished'):
            worker.brb03QueryFinished.connect(
                lambda res: self._broadcast({'type': 'brb03_query', 'result': res}))
        if hasattr(worker, 'uploadCountChanged'):
            worker.uploadCountChanged.connect(
                lambda count: self._broadcast({'type': 'upload_count', 'count': int(count)}))
        if hasattr(worker, 'uploadProgress'):
            worker.uploadProgress.connect(
                lambda cur, tot, msg='': self._broadcast(
                    {'type': 'upload_progress', 'cur': int(cur), 'tot': int(tot), 'msg': str(msg)}))
        # 即使 worker 在受理时同步拒绝，也要等命令处理和 ACK 结束后再广播结果。
        if hasattr(worker, 'uploadFinished'):
            worker.uploadFinished.connect(self._on_upload_finished, Qt.ConnectionType.QueuedConnection)
        if hasattr(worker, 'screenReadFinished'):
            worker.screenReadFinished.connect(self._on_screen_read_finished, Qt.ConnectionType.QueuedConnection)
        if hasattr(worker, 'protocolCaptureProgress'):
            worker.protocolCaptureProgress.connect(
                lambda res: self._broadcast({'type': 'capture_progress', 'result': res}))
            worker.protocolCaptureFinished.connect(self._on_capture_finished)
        if hasattr(worker, 'deviceGearChanged'):
            worker.deviceGearChanged.connect(self._on_device_gear_changed)
        if hasattr(worker, 'deviceSwitchesChanged'):
            worker.deviceSwitchesChanged.connect(
                lambda sw: self._broadcast({'type': 'device_switches', 'switches': sw}))
        if hasattr(worker, 'connectionChanged'):
            worker.connectionChanged.connect(self._on_connection_changed)
        if hasattr(worker, 'infoChanged'):
            worker.infoChanged.connect(self._on_worker_info_changed)

    def _on_upload_finished(self, result):
        # 跨线程投递期间 last_upload_kind 可能已被下一项传输改写。
        if 'is_restore_info_card' in result or 'screen_key' in result:
            kind = 'screen'
        elif 'request_id' in result:
            kind = 'manual'
        else:
            kind = getattr(self.worker, 'last_upload_kind', 'manual')
        self._broadcast({'type': 'upload_finished', 'kind': kind, 'result': result})
        self._screen_request_ids.discard(result.get('request_id'))
        self._screen_request_ids.difference_update(result.get('request_ids', ()))

    def _on_screen_read_finished(self, result):
        self._broadcast({'type': 'screen_read_finished', 'result': result})
        self._screen_request_ids.discard(result.get('request_id'))

    def _on_worker_info_changed(self, info):
        if isinstance(info, dict) and info.get('rgb_on') is not None:
            self._last_device_rgb_on = bool(info['rgb_on'])

    def _on_device_gear_changed(self, gear: int, rpm: int):
        follow = bool(getattr(self.worker.config, 'button_follow_enabled', False))
        speed = '智能变频' if rpm < 0 else f'{int(rpm)} RPM'
        self._tray_show_message(
            '挡位切换',
            f'物理按键 LV{int(gear)} · {speed}' + ('（工具箱跟随）' if follow else '（已接管）'),
        )
        self._broadcast({'type': 'device_gear', 'gear': int(gear), 'rpm': int(rpm)})

    def _send_brb03_light_frame(self, packet: bytes, *, lock_timeout: float = 0.0) -> bool:
        dev = getattr(self.worker, 'device', None)
        fn = getattr(dev, 'send_brb03_stream', None)
        if not callable(fn):
            return False
        if lock_timeout > 0.0:
            try:
                return bool(fn(packet, lock_timeout=lock_timeout))
            except TypeError:
                pass
        return bool(fn(packet))

    def _on_capture_finished(self, result):
        stream = getattr(self, '_brb03_light_stream', None)
        if stream is not None:
            stream.set_capturing(False)
        self._broadcast({'type': 'capture_finished', 'result': result})

    @Slot(bool, str)
    def _on_connection_changed(self, ok: bool, text: str):
        now = time.monotonic()
        msg = str(text or '')
        if ok:
            self._manual_disconnect_ts = None
        else:
            if msg.startswith('已断开'):
                self._manual_disconnect_ts = now
            elif (
                getattr(self, '_manual_disconnect_ts', None) is not None
                and (now - self._manual_disconnect_ts) <= 3.0
                and is_manual_disconnect_cancel_error(msg)
            ):
                self.publish()
                return
        self._brb03_refreshed_clients.clear()
        if not ok:
            self._last_brb03_rgb_effect = None
            if getattr(self, '_brb03_scene', None) is not None:
                self._brb03_scene.reset()
        self._last_conn_text = msg
        worker = getattr(self, 'worker', None)
        if worker is not None:
            worker._temp_wall_active = False
            temp_state = getattr(worker, '_temp_state', None)
            if isinstance(temp_state, dict):
                temp_state.clear()
        stream = getattr(self, '_brb03_light_stream', None)
        if stream is not None:
            dev = getattr(self.worker, 'device', None)
            stream.update_connection(bool(ok), str(getattr(dev, 'model_id', '') or ''))
        self._broadcast({'type': 'connection_changed', 'connected': bool(ok), 'text': self._last_conn_text})
        if ok and self._power_restore_rgb and not self._power_suspended:
            self._try_restore_power_rgb()
        self.publish()

    def _detect_device_rgb_on(self, dev, cfg) -> bool:
        if self._last_device_rgb_on is not None:
            return bool(self._last_device_rgb_on)
        attr_val = getattr(dev, 'rgb_on', None)
        if attr_val is not None:
            return bool(attr_val)
        getter = getattr(dev, 'get_rgb_switch', None)
        if callable(getter):
            try:
                val = getter()
                if val is not None:
                    return bool(val)
            except Exception:
                pass
        return bool(getattr(cfg, 'rgb_on', True))

    def _record_retest(self, event_name: str, **extra):
        rec = getattr(self, '_retest_recorder', None)
        if rec is not None:
            rec.record_lifecycle(event_name, **extra)

    def _on_power_suspend(self):
        if self._stopping or self._exit_requested or self._power_suspended:
            return
        worker = getattr(self, 'worker', None)
        if worker is None or bool(getattr(worker, '_paused', False)):
            return
        cfg = getattr(worker, 'config', None)
        if cfg is not None and not bool(getattr(cfg, 'sleep_quiet_enabled', True)):
            return
        if bool(getattr(worker, '_uploading', False)):
            LOGBUF.write('[电源] 屏幕上传进行中，暂缓睡眠联动断开以避免传输中断')
            return
        dev = getattr(worker, 'device', None)
        model_id = str(getattr(dev, 'model_id', '') or '')
        connected = bool(getattr(dev, 'connected', False))
        self._power_resume_timer.stop()
        self._power_restore_rgb = False
        self._power_resume_attempts = 0
        self._power_suspend_transport = getattr(dev, '_t', None) if connected else None
        if model_id == 'BRB02' and connected:
            if cfg is None or bool(getattr(cfg, 'sleep_rgb_off', True)):
                if self._detect_device_rgb_on(dev, cfg):
                    try:
                        if worker.set_rgb(False) is not False:
                            self._last_device_rgb_on = False
                        self._power_restore_rgb = True
                    except Exception as exc:
                        LOGBUF.write(f'[电源] 睡眠前关闭灯效失败（已忽略）: {exc}')
            try:
                worker.apply_fixed_rpm(1000, manual=False, quiet=True)
            except Exception as exc:
                LOGBUF.write(f'[电源] 睡眠前降速失败（已忽略）: {exc}')
        try:
            self._manual_disconnect_ts = time.monotonic()
            paused = bool(worker.pause_connection())
        except Exception as exc:
            LOGBUF.write(f'[电源] 睡眠前释放连接失败: {exc}')
            return
        if not paused:
            self._power_restore_rgb = False
            self._power_suspend_transport = None
            return
        if not self._power_restore_rgb:
            self._power_suspend_transport = None
        self._power_suspended = True
        stream = getattr(self, '_brb03_light_stream', None)
        if stream is not None:
            stream.set_paused(True)
        self._record_retest('power_suspend', model=model_id, connected=connected)
        LOGBUF.write('[电源] 检测到系统即将睡眠/休眠，已释放设备连接并进入静音保护')

    def _on_power_resume(self):
        if self._stopping or self._exit_requested or not self._power_suspended:
            return
        self._power_suspended = False
        stream = getattr(self, '_brb03_light_stream', None)
        if stream is not None:
            stream.set_paused(False)
        worker = getattr(self, 'worker', None)
        if worker is None:
            self._power_restore_rgb = False
            self._power_suspend_transport = None
            return
        self._power_resume_attempts = 0
        self._power_resume_wait_deadline = time.monotonic() + 60.0
        try:
            worker.resume_connection()
        except Exception as exc:
            LOGBUF.write(f'[电源] 睡眠唤醒恢复连接失败: {exc}')
        dev = getattr(worker, 'device', None)
        self._record_retest('power_resume', model=str(getattr(dev, 'model_id', '') or ''))
        LOGBUF.write('[电源] 检测到系统从睡眠/休眠恢复，已请求重新连接散热器')
        if self._power_restore_rgb:
            self._try_restore_power_rgb()
            if self._power_restore_rgb and not self._stopping:
                self._power_resume_timer.start()

    def _try_restore_power_rgb(self):
        if not self._power_restore_rgb or self._stopping or self._exit_requested or self._power_suspended:
            self._power_resume_timer.stop()
            return
        worker = getattr(self, 'worker', None)
        dev = getattr(worker, 'device', None) if worker is not None else None
        model = getattr(dev, 'model_id', '')
        old_transport = getattr(self, '_power_suspend_transport', None)
        if (model == 'BRB02' and not getattr(worker, '_uploading', False) and not getattr(worker, '_paused', False)
                and not getattr(worker, '_disconnect_requested', False)
                and getattr(dev, 'connected', False)
                and (old_transport is None or getattr(dev, '_t', None) is not old_transport)):
            try:
                restored = worker.set_rgb(True) is not False
            except Exception as exc:
                restored = False
                LOGBUF.write(f'[电源] 唤醒恢复灯效失败: {exc}')
            if restored:
                self._last_device_rgb_on = True
                LOGBUF.write('[电源] 唤醒重连完成，已恢复散热器灯效')
            else:
                self._power_resume_attempts += 1
                if self._power_resume_attempts < 15:
                    return
        elif not (model and model != 'BRB02' and getattr(dev, 'connected', False)):
            if time.monotonic() < self._power_resume_wait_deadline:
                return
        self._power_restore_rgb = False
        self._power_suspend_transport = None
        self._power_resume_timer.stop()

    def _on_brb03_result(self, result):
        scene = getattr(self, '_brb03_scene', None)
        if scene is not None:
            scene.on_control_result(result)
        if result.get('action') == 'refresh':
            self._brb03_refreshed_clients.update(self.clients)
        snap = result.get('snapshot') if isinstance(result, dict) else None
        # A queued result may predate a physical push or a device reset.
        current_rgb = getattr(self.worker.device, 'last_rgb_effect', None)
        if current_rgb is None or (result.get('action') == 'rgb_effect' and result.get('uncertain_write')):
            self._last_brb03_rgb_effect = None
        elif isinstance(snap, dict) and 'rgb_effect' in snap:
            self._last_brb03_rgb_effect = dict(current_rgb)
        if isinstance(result, dict) and result.get('ok') and isinstance(snap, dict):
            cfg = self.worker.config
            cooling = snap.get('fixed_preset') or snap.get('cooling')
            if isinstance(cooling, dict) and cooling.get('mode') == 'fixed':
                lvl, rpm = cooling.get('level'), cooling.get('rpm')
                if isinstance(lvl, int) and 1 <= lvl <= 3 and isinstance(rpm, int) and rpm > 0:
                    record_brb03_fixed_preset(cfg, lvl, rpm, save=True)
            curve_data = snap.get('curve_preset') or (
                snap.get('cooling') if isinstance(snap.get('cooling'), dict) and snap['cooling'].get('mode') == 'curve' else None
            )
            if isinstance(curve_data, dict) and curve_data.get('mode') == 'curve' and curve_data.get('curve'):
                if getattr(cfg, 'brb03_curve_active', '默认') == '默认':
                    cfg.brb03_default_curve = [list(pt) for pt in curve_data['curve']]
                    cfg.brb03_default_curve_source = 1 if curve_data.get('index') == 1 else 0
                    cfg.save()
        stream = getattr(self, '_brb03_light_stream', None)
        if (
            stream is not None
            and isinstance(result, dict)
            and result.get('ok')
            and result.get('action') in ('refresh', 'rgb_switch', 'rgb_effect', 'logo_profile', 'decorative')
        ):
            if isinstance(snap, dict):
                stream.update_from_snapshot(snap)
        self._broadcast({'type': 'brb03_result', 'result': result})
        self.publish()

    def _dispatch_brb03_scene_control(self, action: str, values: dict) -> bool:
        worker = getattr(self, 'worker', None)
        dev = getattr(worker, 'device', None) if worker is not None else None
        if worker is None or dev is None or getattr(dev, 'model_id', '') != 'BRB03' or not getattr(dev, 'connected', False):
            return False
        if getattr(dev, 'allow_controls', False) is not True:
            worker.set_brb03_controls(True)
        return bool(worker.request_brb03_control(action, values))

    def _tick_brb03_scene(self):
        scene = getattr(self, '_brb03_scene', None)
        if scene is None:
            return
        now = time.monotonic()
        if now - self._last_brb03_scene_ts < 1.0:
            return
        self._last_brb03_scene_ts = now
        worker = self.worker
        dev = getattr(worker, 'device', None)
        model_id = str(getattr(dev, 'model_id', '') or '') if dev is not None else ''
        connected = bool(getattr(dev, 'connected', False)) if dev is not None else False
        active = connected and model_id == 'BRB03'
        with worker.brb03_scene_guard() if active else nullcontext():
            busy = active and worker.is_brb03_busy()
            if active and not busy:
                # The worker may have committed before Qt delivered its result.
                current_rgb = getattr(dev, 'last_rgb_effect', None)
                self._last_brb03_rgb_effect = dict(current_rgb) if current_rgb else None
            scene.tick(
                connected, model_id, busy=busy, simulated=self.simulated,
                paused=bool(getattr(worker, '_paused', False)),
                capturing=getattr(worker, '_protocol_capture', None) is not None,
            )

    def _prime_brb03_panel(self):
        # The worker may have delivered the first readback before the panel existed.
        # Use its existing read-only queue and retry on the normal snapshot cycle if busy.
        sock = self._panel_socket
        if sock is None or sock in self._brb03_refreshed_clients or self._exit_requested or self._stopping:
            return
        worker = self.worker
        device = worker.device
        if (device.model_id == 'BRB03' and device.connected
                and not getattr(worker.config, 'protocol_collection_only', False)
                and not getattr(worker, '_reconnect_req', None)
                and worker.request_brb03_control('refresh', {})):
            self._brb03_refreshed_clients.add(sock)

    def request_exit(self):
        if self._exit_requested:
            return
        self._exit_requested = True
        if self.panel_proc.state() == QProcess.ProcessState.NotRunning:
            self.app.quit()
        else:
            self._send_panel_action('panel_exit')
            fallback_ms = 25000 if self._panel_socket is not None else 4000
            QTimer.singleShot(fallback_ms, self.app.quit)

    @property
    def pawnio_busy(self) -> bool:
        return self._pawnio_thread is not None

    def _request_pawnio_action(self, action: str, *, requester_sock=None) -> tuple[bool, str]:
        if self.simulated:
            return False, '模拟模式下不执行系统驱动安装或重装。'
        if requester_sock is None or requester_sock is not self._panel_socket:
            return False, '仅允许已连接的主控制面板发起 PawnIO 操作。'
        if action not in ('install', 'repair'):
            return False, '未知的 PawnIO 操作。'
        if self.pawnio_busy or _PAWNIO_REPAIR_LOCK.locked():
            return False, _PAWNIO_REPAIR_BUSY
        if self._exit_requested or self._stopping:
            return False, '工具箱正在退出，请重开后再操作 PawnIO。'
        exe = _pawnio_setup_path()
        if not exe:
            return False, '工具箱未找到随包 PawnIO 安装器，请到 https://pawnio.eu 查看手动安装方式。'

        def run():
            try:
                ok, message = _repair_pawnio_driver(exe, action=action)
            except Exception as error:
                ok, message = False, f'PawnIO 操作失败（{error}）。'
            LOGBUF.write(f'[PawnIO] {message}')
            self._pawnioActionFinished.emit(requester_sock, action, ok, message)

        thread = threading.Thread(target=run, name='AlpEngine-PawnIO', daemon=False)
        self._pawnio_thread = thread
        try:
            thread.start()
        except RuntimeError:
            self._pawnio_thread = None
            raise
        return True, ''

    @Slot(object, str, bool, str)
    def _on_pawnio_action_finished(self, requester_sock, action: str, ok: bool, message: str):
        self._pawnio_thread = None
        if (not self._exit_requested and not self._stopping
                and requester_sock is not None
                and requester_sock is self._panel_socket
                and requester_sock in self.clients):
            self._write_packet(requester_sock, {
                'type': 'pawnio_result', 'action': action, 'ok': ok, 'message': message,
            })

    def request_admin_restart(self):
        self.restart_admin_requested = True
        self.request_exit()

    def relaunch_admin_from_tray(self):
        if not getattr(sys, 'frozen', False):
            LOGBUF.write('[浮窗] 源码模式不支持直接提权重启，请在管理员终端运行')
            self._tray_show_message(
                '源码模式请手动提权',
                '请在「以管理员身份运行」的终端里执行: py -3.14 alp_main_entry.py',
            )
            return
        LOGBUF.write('[浮窗] 已请求以管理员身份重启')
        self.request_admin_restart()

    def reload_extensions(self) -> dict:
        """Re-scan installed extensions and hot-update tray menu and hotkeys."""
        binary = None if self.simulated else overlay_extension_binary()
        installed = binary is not None
        self.overlay_installed = installed
        cfg = self.worker.config
        if not installed and bool(getattr(cfg, 'overlay_enabled', False)):
            cfg.overlay_enabled = False
            cfg.save()
            self.config_revision += 1
            self._send_config()
        if hasattr(self.tray, 'set_overlay_action'):
            self.tray.set_overlay_action(self.toggle_overlay if installed else None)
        if not self.simulated and bool(getattr(cfg, 'hotkeys_enabled', False)):
            self._stop_hotkeys()
            self._sync_hotkeys()
        result = {'overlay_installed': installed, 'binary': str(binary or '')}
        self._broadcast({'type': 'extensions_reloaded', **result})
        self.publish()
        LOGBUF.write(f'[扩展] 已热刷新扩展状态: overlay_installed={installed}')
        return result

    def _sync_hotkeys(self):
        enabled = not self.simulated and bool(self.worker.config.hotkeys_enabled)
        if enabled and self._hotkeys is None:
            self._hotkeys = HotkeyManager(self, overlay=self.overlay_installed)
            self._hotkeys.triggered.connect(self._on_hotkey)
            self._hotkeys.start()
        elif not enabled:
            self._stop_hotkeys()

    def _stop_hotkeys(self):
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys.join(1.0)
            self._hotkeys.deleteLater()
            self._hotkeys = None

    @Slot(int)
    def _on_hotkey(self, key: int):
        if self._exit_requested or not self.worker.config.hotkeys_enabled:
            return
        if key == HK_CYCLE_GEAR:
            self._cycle_fixed_gear()
        elif key == HK_TOGGLE_SMART:
            self.toggle_curve()
        elif key == HK_TOGGLE_OVERLAY:
            self.toggle_overlay()
        elif key == HK_PROBE_FULLSCREEN and self.overlay_installed:
            self._tray_show_message('全屏排障快照', '已记录现场并抓屏')
            self._send_panel_action('fullscreen_probe')
            self._start_panel()

    def _cycle_fixed_gear(self):
        cfg = self.worker.config
        model_id = getattr(self.worker.device, 'model_id', '')
        if model_id == 'BRB03':
            if getattr(self.worker, '_paused', False) or not getattr(self.worker.device, 'connected', False):
                return
            cooling = getattr(self.worker.device, 'last_cooling', None) or {}
            cur_level = cooling.get('level') if isinstance(cooling.get('level'), int) else int(getattr(cfg, 'brb03_last_fixed_gear', 2))
            next_gear = (cur_level % 4) + 1
            if self.select_brb03_gear(next_gear):
                from brb02.device_models import GEAR_NAMES
                label = GEAR_NAMES[next_gear - 1]
                detail = '温控曲线' if next_gear == 4 else f'{resolve_brb03_fixed_rpm(cfg, next_gear)} RPM'
                self._tray_show_message('挡位切换', f'{label} · {detail}')
            return
        if (model_id != 'BRB02'
                or cfg.button_follow_enabled or cfg.tec_auto_enabled
                or cfg.brb02_onboard_curve_enabled
                or getattr(self.worker, '_paused', False)
                or getattr(self.worker, '_uploading', False)):
            return
        keys = tuple(DEFAULT_PRESETS)
        self._gear_index = (self._gear_index + 1) % len(keys)
        key = keys[self._gear_index]
        rpm = int(cfg.presets.get(key, DEFAULT_PRESETS[key]))
        self._handle_command({'cmd': 'apply_fixed_rpm', 'rpm': rpm})
        self.worker.gear_light_hook(self._gear_index)
        self._tray_show_message('挡位切换', f'{key} · {rpm} RPM')
        self._broadcast({'type': 'hotkey_gear', 'gear': self._gear_index})

    def toggle_overlay(self):
        if self.simulated or self._exit_requested or not self.overlay_installed:
            return
        cfg = self.worker.config
        cfg.overlay_enabled = not cfg.overlay_enabled
        cfg.save()
        LOGBUF.write(f'[浮窗] 性能浮窗 = {"开启" if cfg.overlay_enabled else "关闭"}')
        self.config_revision += 1
        self._send_config()
        if cfg.overlay_enabled:
            self._start_panel()

    def open_dev_preview(self):
        if not IS_PREVIEW_BUILD:
            return
        if getattr(sys, 'frozen', False):
            QProcess.startDetached(sys.executable, ['--developer-preview'])
        else:
            QProcess.startDetached(sys.executable, ['-B', str(Path(__file__).resolve().parents[2] / 'main.py'), '--developer-preview'])

    def select_brb03_gear(self, gear: int) -> bool:
        dev = getattr(self.worker, 'device', None)
        if dev is None or getattr(dev, 'model_id', '') != 'BRB03' or not getattr(dev, 'connected', False):
            return False
        try:
            g = int(gear)
        except (TypeError, ValueError):
            return False
        if g not in (1, 2, 3, 4):
            return False
        cfg = self.worker.config
        if getattr(dev, 'allow_controls', False) is not True:
            self.worker.set_brb03_controls(True)
        if g == 4:
            points, source = resolve_brb03_curve_profile(cfg)
            ok = bool(self.worker.request_brb03_control('curve', {'points': points, 'temperature_source': source}))
        else:
            cfg.brb03_last_fixed_gear = g
            cfg.save()
            self.config_revision += 1
            self._send_config()
            rpm = resolve_brb03_fixed_rpm(cfg, g, getattr(dev, 'last_cooling', None))
            ok = bool(self.worker.request_brb03_control('fixed', {'gear': g, 'rpm': rpm}))
        if ok:
            self.publish()
            self._update_tooltip()
        return ok

    def toggle_brb03_smart(self, on: bool | None = None) -> bool:
        dev = getattr(self.worker, 'device', None)
        if dev is None or getattr(dev, 'model_id', '') != 'BRB03' or not getattr(dev, 'connected', False):
            return False
        cooling = getattr(dev, 'last_cooling', None) or {}
        is_curve = (cooling.get('mode') == 'curve')
        target_on = (not is_curve) if on is None else bool(on)
        target_gear = 4 if target_on else int(getattr(self.worker.config, 'brb03_last_fixed_gear', 2) or 2)
        if target_gear not in (1, 2, 3, 4):
            target_gear = 2
        return self.select_brb03_gear(target_gear)

    def set_exclusive_mode(self, mode: str):
        """Switch control modes. The worker reconciles the device on its next tick."""
        if getattr(self.worker.device, 'model_id', '') == 'BRB03':
            if mode in ('curve', 'manual'):
                self.toggle_brb03_smart(mode == 'curve')
            return
        cfg = self.worker.config
        if mode not in ('manual', 'curve', 'follow', 'tec', 'onboard'):
            return
        if mode == 'onboard':
            self._apply_onboard_profile()
            return
        if mode == 'curve':
            cfg.brb02_smart_engine = 'host'
        cfg.curve_enabled = mode == 'curve'
        cfg.button_follow_enabled = mode == 'follow'
        cfg.tec_auto_enabled = mode == 'tec'
        cfg.brb02_onboard_curve_enabled = mode == 'onboard'
        if mode != 'onboard' and hasattr(self.worker, '_forget_onboard'):
            self.worker._forget_onboard()
        cfg.save()
        self.config_revision += 1
        self._send_config()
        self._sync_sensor_mode(trim=False)
        self.publish()
        self._update_tooltip()

    def toggle_exclusive_mode(self, mode: str):
        if getattr(self.worker.device, 'model_id', '') == 'BRB03':
            if mode == 'curve':
                self.toggle_brb03_smart()
            return
        cfg = self.worker.config
        current = (
            'onboard' if cfg.brb02_onboard_curve_enabled else
            'curve' if cfg.curve_enabled else
            'tec' if cfg.tec_auto_enabled else
            'follow' if cfg.button_follow_enabled else None
        )
        if mode == 'curve' and (
                current == 'onboard'
                or (current != 'curve' and cfg.brb02_smart_engine == 'onboard')):
            mode = 'onboard'
        self.set_exclusive_mode('manual' if current == mode else mode)

    def _apply_onboard_profile(self, name=None):
        cfg = self.worker.config
        profile = cfg.onboard_profile(name)
        if not profile:
            return
        result = self.worker.apply_brb02_onboard_curve(**profile, enable=True)
        if result.get('ok'):
            if name is not None:
                cfg.brb02_onboard_curve_active = name
                cfg.save()
        else:
            self._tray_show_message('板载曲线未应用', result['message'], warning=True)
        self._publish_onboard()

    def select_curve_profile(self, name: str):
        name = str(name or '')
        if not name:
            return
        cfg = self.worker.config
        if getattr(self.worker.device, 'model_id', '') == 'BRB03':
            if name != '默认' and name not in (cfg.brb03_curve_profiles or {}):
                return
            cfg.brb03_curve_active = name
            cfg.save()
            self.config_revision += 1
            self._send_config()
            if getattr(self.worker.device, 'connected', False):
                self.select_brb03_gear(4)
            else:
                self.publish()
            return
        if cfg.use_onboard_profiles():
            self._apply_onboard_profile(name)
            return
        if name != '默认' and name not in (cfg.curve_profiles or {}):
            return
        cfg.curve_active = name
        if name != '默认':
            cfg.curve = [list(x) for x in cfg.curve_profiles.get(name, cfg.curve)]
        cfg.save()
        self.config_revision += 1
        self._send_config()
        self.publish()

    def toggle_fast_mode(self):
        cfg = self.worker.config
        cfg.motion_fast_mode = not bool(getattr(cfg, 'motion_fast_mode', False))
        cfg.save()
        LOGBUF.write(f'[动效] 流畅优先 = {cfg.motion_fast_mode}')
        self.config_revision += 1
        self._send_config()

    def toggle_page_preview(self):
        cfg = self.worker.config
        cfg.page_motion_preview = not bool(getattr(cfg, 'page_motion_preview', False))
        cfg.save()
        self.config_revision += 1
        self._send_config()

    def _current_gpu_read_mode(self) -> str:
        return normalize_gpu_read_mode(getattr(self.worker.config, 'gpu_read_mode', 'auto'))

    def _current_gpu_mode_label(self) -> str:
        return GPU_MODE_LABELS.get(self._current_gpu_read_mode(), '自动休眠保护')

    def _start_sensor(self):
        if self._stopping or self.sensor_proc.state() != QProcess.ProcessState.NotRunning:
            return
        extra = ['--sensor', self.sensor_endpoint, '--gpu-mode', self._current_gpu_read_mode()]
        if self.simulated:
            extra.append('--simulate')
        program, args = _resolve_role_command('sensor', 'brb02.runtime.sensor_monitor', *extra)
        self.sensor_proc.start(program, args)

    def _on_sensor_finished(self, _code, _status):
        if self._stopping or not self._spawn_sensor:
            return
        if self._sensor_restarts < 3:
            self._sensor_restarts += 1
            QTimer.singleShot(500, self._start_sensor)

    def _attach_sensor(self):
        while self.sensor_server.hasPendingConnections():
            sock = self.sensor_server.nextPendingConnection()
            if self.sensor_sock is not None:
                self.sensor_sock.abort()
                self.sensor_sock.deleteLater()
            self.sensor_sock = sock
            self._sensor_buf = bytearray()
            sock.setReadBufferSize(MAX_SENSOR_PACKET * 2)
            sock.readyRead.connect(lambda s=sock: self._on_sensor_data(s))
            sock.disconnected.connect(lambda s=sock: self._detach_sensor(s))
            self._sync_sensor_mode(trim=False)

    def _detach_sensor(self, sock):
        if self.sensor_sock is sock:
            self.sensor_sock = None
            self._sensor_buf = bytearray()
            if hasattr(self.worker.temps, 'sensor_connected'):
                self.worker.temps.sensor_connected = False
        sock.deleteLater()

    def _on_sensor_data(self, sock):
        if sock is not self.sensor_sock:
            return
        chunk = bytes(sock.read(MAX_SENSOR_PACKET - len(self._sensor_buf) + 1))
        if not chunk:
            return
        self._sensor_buf.extend(chunk)
        if len(self._sensor_buf) > MAX_SENSOR_PACKET:
            sock.abort()
            return
        while b'\n' in self._sensor_buf:
            idx = self._sensor_buf.index(b'\n')
            raw = bytes(self._sensor_buf[:idx])
            del self._sensor_buf[:idx + 1]
            if not raw.strip():
                continue
            try:
                msg = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                sock.abort()
                return
            if isinstance(msg, dict) and msg.get('type') == 'telemetry':
                if hasattr(self.worker.temps, 'apply_packet'):
                    self.worker.temps.apply_packet(msg)

    def _desired_sensor_interval_ms(self) -> int:
        if self.clients:
            return ACTIVE_INTERVAL_MS
        cfg = self.worker.config
        dev = self.worker.device
        needs_fast = (
            bool(cfg.curve_enabled)
            or (getattr(dev, "model_id", "") != "BRB03" and cfg.brb02_onboard_curve_enabled)
            or bool(cfg.temp_wall_enabled)
            or (getattr(dev, 'model_id', '') == 'BRB03' and bool(cfg.brb03_curve_temperature))
        )
        return ACTIVE_INTERVAL_MS if needs_fast else IDLE_INTERVAL_MS

    def _sync_sensor_mode(self, *, trim: bool = False):
        sock = self.sensor_sock
        if sock is None or sock.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return
        payload = {
            'cmd': 'set_mode',
            'interval_ms': self._desired_sensor_interval_ms(),
            'gpu_read_mode': self._current_gpu_read_mode(),
            'trim': bool(trim),
        }
        raw = (json.dumps(payload, separators=(',', ':')) + '\n').encode('ascii')
        if sock.bytesToWrite() < MAX_SENSOR_PACKET:
            sock.write(raw)

    def _send_panel_action(self, action: str, payload: dict | None = None):
        if self._panel_socket is None:
            self._panel_actions[action] = payload
        else:
            msg = {'type': action}
            if isinstance(payload, dict):
                msg.update(payload)
            self._write_packet(self._panel_socket, msg)

    def _start_panel(self):
        if not self._exit_requested and self.panel_proc.state() == QProcess.ProcessState.NotRunning:
            program, args = _resolve_role_command('panel', 'brb02.runtime.panel', '--panel', self.endpoint)
            self.panel_proc.start(program, args)

    def _panel_finished(self, *_):
        self._record_retest('panel_closed')
        if self._exit_requested:
            self.app.quit()

    def _panel_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            LOGBUF.write(f'[界面] 无法启动：{self.panel_proc.errorString()}')
            self._panel_finished()

    def open_panel(self):
        if not self._exit_requested:
            self._send_panel_action('show_panel')
            if self.panel_proc.state() != QProcess.ProcessState.NotRunning:
                NativeTray.foreground(int(self.panel_proc.processId() or 0))
            self._start_panel()

    def open_capture(self):
        if not self._exit_requested:
            self._send_panel_action('open_capture')
            self._start_panel()

    def open_collection(self):
        if not self._exit_requested:
            self._send_panel_action('open_collection')
            self._start_panel()

    def open_page(self, page: str):
        if not self._exit_requested:
            self._send_panel_action('show_panel')
            if page:
                self._send_panel_action('switch_page', {'page': str(page)})
            self._start_panel()

    def _update_tooltip(self):
        dev = self.worker.device
        rpm = int((self.worker._last_status or {}).get('rpm') or 0)
        cpu = getattr(self.worker.temps, 'cpu', 0) or 0
        gpu = getattr(self.worker.temps, 'gpu', 0) or 0
        cpu_text = f'{cpu:.0f}°C' if cpu else '—'
        gpu_text = f'{gpu:.0f}°C' if gpu else '—'
        model_id = getattr(dev, 'model_id', '')
        follow = model_id == 'BRB02' and self.worker.config.button_follow_enabled
        if model_id == 'BRB03':
            from brb02.brb03_cooling import mode_text
            mode = mode_text(getattr(dev, 'last_cooling', None))
        else:
            mode = (
                '板载四点曲线' if self.worker.config.brb02_onboard_curve_enabled else
                '物理按键跟随' if follow else
                '智能变频' if self.worker.config.curve_enabled else
                '档位自动切换' if self.worker.config.tec_auto_enabled else
                '手动模式'
            )
        self.tray.set_tooltip(
            f'Alp 工具箱 {mode}\n'
            f'风扇 {rpm} RPM\n'
            f'CPU {cpu_text} · GPU {gpu_text}'
        )

    def _maybe_trim_memory(self):
        if self.clients:
            return
        now = time.monotonic()
        if self._last_trim_ts and now - self._last_trim_ts < IDLE_TRIM_COOLDOWN_S:
            return
        self._sync_sensor_mode(trim=True)
        if trim_process_working_set():
            self._last_trim_ts = now
            self.idle_trims += 1

    def _write_packet(self, sock, payload: dict):
        packet = (json.dumps(_json_safe(payload), separators=(',', ':')) + '\n').encode('ascii')
        if len(packet) > MAX_SNAPSHOT:
            raise RuntimeError('消息超出边界')
        if sock.bytesToWrite() >= MAX_SNAPSHOT * 2:
            sock.abort()
        else:
            sock.write(packet)

    def _broadcast(self, payload: dict):
        if not self.clients:
            return
        packet = (json.dumps(_json_safe(payload), separators=(',', ':')) + '\n').encode('ascii')
        if len(packet) > MAX_SNAPSHOT:
            raise RuntimeError('消息超出边界')
        for sock in tuple(self.clients):
            if sock.bytesToWrite() >= MAX_SNAPSHOT * 2:
                sock.abort()
            else:
                sock.write(packet)

    def _export_config(self) -> dict:
        full = asdict(self.worker.config)
        return {k: full[k] for k in SYNCABLE_CONFIG_KEYS if k in full}

    def _send_config(self, sock=None):
        sync_target_mode = getattr(self.worker, '_sync_follow_target_mode', None)
        if callable(sync_target_mode):
            sync_target_mode()
        msg = {'type': 'config', 'revision': self.config_revision, 'config': self._export_config()}
        if sock is not None:
            self._write_packet(sock, msg)
        else:
            self._broadcast(msg)

    def _send_logs(self, sock=None, *, force: bool = False):
        ver = LOGBUF.version()
        if not force and ver == self._last_log_version:
            return
        self._last_log_version = ver
        text = LOGBUF.text()
        if len(text) > 120000:
            text = text[-120000:]
        budget = MAX_SNAPSHOT - 1024
        msg = {'type': 'engine_logs', 'version': ver, 'text': text}
        encoded_len = len(json.dumps(_json_safe(msg), separators=(',', ':')).encode('ascii'))
        while encoded_len > budget and text:
            keep = max(1, int(len(text) * budget / encoded_len * 0.9))
            if keep >= len(text):
                keep = max(0, len(text) - 512)
            text = text[-keep:] if keep else ''
            msg['text'] = text
            encoded_len = len(json.dumps(_json_safe(msg), separators=(',', ':')).encode('ascii'))
        if sock is not None:
            self._write_packet(sock, msg)
        else:
            self._broadcast(msg)

    def _send_history(self, sock):
        hist = list(getattr(self.worker, 'history', ()) or ())[-180:]
        if hist:
            self._write_packet(sock, {'type': 'history_sync', 'history': [list(row) for row in hist]})

    @Slot(object, int, bool, str, object)
    def _deliver_async_reply(self, sock, req_id: int, ok: bool, err: str, data):
        if sock in self.clients:
            self._write_packet(sock, {'type': 'ack', 'id': req_id, 'ok': ok, 'error': err, 'data': data})

    def _run_async_reply(self, sock, req_id: int, fn):
        def _job():
            try:
                data = fn()
                self._asyncReplyReady.emit(sock, req_id, True, '', data)
            except Exception as exc:
                self._asyncReplyReady.emit(sock, req_id, False, str(exc), None)
        threading.Thread(target=_job, name=f'AlpEngine-RPC-{req_id}', daemon=True).start()

    def toggle_curve(self):
        self.toggle_exclusive_mode('curve')

    def set_gpu_read_mode(self, mode: str) -> str:
        norm = normalize_gpu_read_mode(mode)
        cfg = self.worker.config
        cfg.gpu_read_mode = norm
        cfg._normalize()
        cfg.save()
        self.config_revision += 1
        self._send_config()
        self._sync_sensor_mode(trim=False)
        self.publish()
        return cfg.gpu_read_mode

    def cycle_gpu_read_mode(self) -> str:
        return self.set_gpu_read_mode(next_gpu_read_mode(self._current_gpu_read_mode()))

    def attach(self):
        self._trim_timer.stop()
        newly_added = []
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            if len(self.clients) >= 4:
                sock.abort()
                sock.deleteLater()
                continue
            self.clients.add(sock)
            self.buffers[sock] = bytearray()
            sock.setReadBufferSize(MAX_COMMAND)
            sock.readyRead.connect(lambda s=sock: self._on_client_data(s))
            sock.disconnected.connect(lambda s=sock: self.detach(s))
            newly_added.append(sock)
        if self.clients:
            self._sync_sensor_mode(trim=False)
            self.publish()
            for sock in newly_added:
                if sock in self.clients:
                    self._send_config(sock)
                    self._send_history(sock)
                    self._send_logs(sock, force=True)
                    if sock.bytesAvailable():
                        self._on_client_data(sock)
            self.timer.start()

    def detach(self, sock):
        if self._panel_socket is sock:
            self._panel_socket = None
        self.clients.discard(sock)
        self._brb03_refreshed_clients.discard(sock)
        self.buffers.pop(sock, None)
        sock.deleteLater()
        if not self.clients:
            self.timer.stop()
            self._sync_sensor_mode(trim=False)
            self._trim_timer.start()

    def _on_client_data(self, sock):
        buf = self.buffers.get(sock)
        if buf is None:
            return
        chunk = bytes(sock.read(MAX_COMMAND - len(buf) + 1))
        if not chunk:
            return
        buf.extend(chunk)
        if len(buf) > MAX_COMMAND:
            sock.abort()
            return
        while b'\n' in buf:
            idx = buf.index(b'\n')
            raw_line = bytes(buf[:idx])
            del buf[:idx + 1]
            if not raw_line.strip():
                continue
            try:
                msg = json.loads(raw_line.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                sock.abort()
                return
            if not isinstance(msg, dict) or not isinstance(msg.get('cmd'), str):
                sock.abort()
                return
            if msg['cmd'] == 'panel_ready' and self.panel_proc.processId() == msg.get('pid'):
                self._panel_socket = sock
                dev = getattr(self.worker, 'device', None)
                self._record_retest(
                    'panel_opened',
                    model=str(getattr(dev, 'model_id', '') or ''),
                    connected=bool(getattr(dev, 'connected', False)),
                )
                if self._exit_requested:
                    pending = [('panel_exit', None)]
                else:
                    pending = list(self._panel_actions.items())
                self._panel_actions.clear()
                for action, payload in pending:
                    self._send_panel_action(action, payload)
                self._prime_brb03_panel()
                continue
            req_id = msg.get('id')
            if self._maybe_handle_async_command(sock, req_id, msg):
                continue
            ok, err = self._handle_command(msg, sock=sock)
            if req_id is not None and sock in self.clients:
                ack = {'type': 'ack', 'id': req_id, 'ok': ok, 'error': err}
                if ok and msg['cmd'] == 'restore_info_card':
                    # 完成信号排队投递，ACK 时登记的 ID 精确对应已受理的上屏任务。
                    ack['data'] = {'uploaded': req_id in self._screen_request_ids}
                self._write_packet(sock, ack)

    def _publish_onboard(self):
        self.config_revision += 1
        self._send_config()
        self._sync_sensor_mode(trim=False)
        self.publish()
        self._update_tooltip()

    def _maybe_handle_async_command(self, sock, req_id, msg: dict) -> bool:
        cmd = msg['cmd']
        worker = self.worker
        if req_id is None:
            return False
        if cmd == 'reload_extensions':
            result = self.reload_extensions()
            if sock in self.clients:
                self._write_packet(sock, {'type': 'ack', 'id': int(req_id), 'ok': True, 'data': result, 'error': ''})
            return True
        if cmd in ('apply_brb02_onboard_curve', 'read_brb02_onboard_curve'):
            def _run():
                if cmd == 'read_brb02_onboard_curve':
                    return worker.read_brb02_onboard_curve(msg.get('level'))
                result = worker.apply_brb02_onboard_curve(
                    msg.get('points'), msg.get('source'), msg.get('level'), msg.get('enable', True))
                self._onboardChanged.emit()
                return result
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'apply_button_profiles':
            def _run():
                result = worker.apply_button_profiles(msg.get('profiles'), msg.get('only', 0))
                self._onboardChanged.emit()
                return result
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'read_device_button_profiles':
            def _run():
                count = int(worker.read_device_button_profiles()) if hasattr(worker, 'read_device_button_profiles') else 0
                return {'count': count, 'button_profiles': list(getattr(worker.config, 'button_profiles', []) or [])}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'read_param_page_layout':
            def _run():
                rb = worker.read_param_page_layout() if hasattr(worker, 'read_param_page_layout') else None
                return {'layout': rb}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'debug_send':
            hex_str = str(msg.get('hex_str', ''))
            def _run():
                res = worker.debug_send(hex_str) if hasattr(worker, 'debug_send') else '不支持调试发帧'
                return {'result': str(res)}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'set_lcd_switch':
            on = bool(msg.get('on', True))
            def _run():
                res = worker.set_lcd_switch(on) if hasattr(worker, 'set_lcd_switch') else None
                return {'state': res}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'get_lcd_switch_status':
            def _run():
                res = worker.get_lcd_switch_status() if hasattr(worker, 'get_lcd_switch_status') else None
                return {'state': res}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'get_firmware_version':
            def _run():
                dev = getattr(worker, 'device', None)
                fw = ''
                if dev is not None and hasattr(dev, 'get_firmware_version'):
                    fw = str(dev.get_firmware_version() or '')
                return {'firmware': fw}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        if cmd == 'export_diagnostics':
            out_path = str(msg.get('path', ''))
            panel_extra = msg.get('extra') if isinstance(msg.get('extra'), dict) else {}
            merged_extra = dict(panel_extra)
            merged_extra['runtimeRoles'] = {
                'multiProcess': True,
                'enginePid': os.getpid(),
                'sensorPid': int(self.sensor_proc.processId() or getattr(worker.temps, 'sensor_pid', 0)),
                'panelPid': int(self.panel_proc.processId() or 0),
                'gpuReadMode': self._current_gpu_read_mode(),
                'gpuReadState': str(getattr(worker.temps, 'gpu_read_state', 'active')),
                'processMetrics': self._process_metrics(),
            }
            def _run():
                from brb02.diagnostics import export_diagnostics
                saved = export_diagnostics(worker.config, worker, LOGBUF.text(), out_path, extra=merged_extra)
                LOGBUF.write(f'[诊断] 已导出: {saved}')
                return {'path': str(saved)}
            self._run_async_reply(sock, int(req_id), _run)
            return True
        return False

    @staticmethod
    def _record_light_write_ack(acks: dict[str, int], msg: dict):
        client_id = msg.get('client_id')
        seq = msg.get('write_seq')
        if isinstance(client_id, str) and 0 < len(client_id) <= 64 and type(seq) is int and seq > 0:
            acks[client_id] = max(acks.pop(client_id, 0), seq)
            # Bound the snapshot across repeated panel restarts.
            if len(acks) > 64:
                del acks[next(iter(acks))]

    def _handle_command(self, msg: dict, sock=None) -> tuple[bool, str]:
        cmd = msg['cmd']
        worker = self.worker
        cfg = worker.config
        try:
            if cmd == 'pawnio_action':
                if msg.keys() - {'cmd', 'id', 'action'}:
                    return False, 'PawnIO 请求只接受操作类型。'
                return self._request_pawnio_action(msg.get('action'), requester_sock=sock)
            if cmd == 'open_panel':
                self.open_panel()
                return True, ''
            if cmd == 'open_capture':
                self.open_capture()
                return True, ''
            if cmd == 'open_collection':
                self.open_collection()
                return True, ''
            if cmd == 'open_page':
                self.open_page(str(msg.get('page', '')))
                return True, ''
            if cmd == 'request_exit':
                QTimer.singleShot(0, self.request_exit)
                return True, ''
            if cmd == 'apply_fixed_rpm':
                rpm = max(0, min(4800, int(msg.get('rpm', cfg.fixed_rpm))))
                cfg.fixed_rpm = rpm
                cfg.save()
                self.config_revision += 1
                worker.apply_fixed_rpm(rpm, manual=bool(msg.get('manual', True)), quiet=bool(msg.get('quiet', False)))
                self._send_config()
                self.publish()
                self._update_tooltip()
                return True, ''
            if cmd == 'sync_config':
                patch_data = msg.get('patch')
                if not isinstance(patch_data, dict):
                    return False, 'invalid patch'
                changed = False
                push_blocked = False
                hotkeys_before = cfg.hotkeys_enabled
                start_stop_before = bool(cfg.start_stop_enabled)
                wall_enabled_before = bool(cfg.temp_wall_enabled)
                wall_temp_before = float(cfg.temp_wall_temp)
                for key, value in patch_data.items():
                    if key not in SYNCABLE_CONFIG_KEYS or not hasattr(cfg, key):
                        continue
                    # 与自动卡入队互斥，只锁检查和赋值，绝不持队列锁保存配置。
                    guard = nullcontext()
                    if key == 'screen_param_push':
                        guard = getattr(worker, '_screen_qlock', guard)
                    with guard:
                        if key == 'screen_param_push' and getattr(worker, 'screen_active', False):
                            push_blocked = True
                            continue
                        if getattr(cfg, key) != value:
                            setattr(cfg, key, value)
                            changed = True
                if push_blocked and not changed:
                    # 只有被拦截的字段时，无需等待磁盘写入或递增配置版本。
                    self._send_config()
                    self.publish()
                    return True, ''
                cfg._normalize()
                cfg.save()
                if changed:
                    _reconcile_brb02_protection(
                        worker, wall_enabled_before=wall_enabled_before,
                        wall_temp_before=wall_temp_before, start_stop_before=start_stop_before,
                    )
                    if cfg.hotkeys_enabled != hotkeys_before:
                        self._sync_hotkeys()
                    stream = getattr(self, '_brb03_light_stream', None)
                    if stream is not None and 'audio_sens' in patch_data:
                        stream.set_sensitivity(cfg.audio_sens)
                    self.config_revision += 1
                    self._send_config()
                    self._sync_sensor_mode(trim=False)
                    self.publish()
                    self._update_tooltip()
                return True, ''
            if cmd == 'set_brb03_controls':
                worker.set_brb03_controls(bool(msg.get('enabled', False)))
                return True, ''
            if cmd == 'set_brb03_fixed_experiment':
                if hasattr(worker, 'set_brb03_fixed_experiment'):
                    worker.set_brb03_fixed_experiment(bool(msg.get('enabled', False)))
                return True, ''
            if cmd == 'request_brb03_control':
                accepted = bool(worker.request_brb03_control(
                    str(msg.get('action', '')),
                    msg.get('values') if isinstance(msg.get('values'), dict) else {},
                ))
                return accepted, '' if accepted else 'busy or rejected'
            if cmd == 'set_rgb':
                rgb_state = bool(msg.get('on', False))
                if worker.set_rgb(rgb_state) is not False:
                    self._last_device_rgb_on = rgb_state
                    if getattr(self, '_power_restore_rgb', False):
                        self._power_restore_rgb = False
                        self._power_suspend_transport = None
                        timer = getattr(self, '_power_resume_timer', None)
                        if timer is not None:
                            timer.stop()
                self._record_light_write_ack(self._rgb_switch_ack_seqs, msg)
                self.publish()
                return True, ''
            if cmd == 'set_lighting':
                rgb = msg.get('rgb') or [0, 128, 255]
                worker.set_lighting(
                    int(msg.get('mode', 4)), int(msg.get('speed', 3000)),
                    int(msg.get('brightness', 80)), int(msg.get('color_mode', 1)),
                    tuple(int(c) for c in rgb[:3]),
                    color_option=msg.get('color_option'),
                )
                self._record_light_write_ack(self._lighting_ack_seqs, msg)
                self.publish()
                return True, ''
            if cmd == 'apply_light_mode_effects':
                if hasattr(worker, 'apply_light_mode_effects'):
                    worker.apply_light_mode_effects(int(msg.get('mode', 0)))
                return True, ''
            if cmd == 'set_audio_sensitivity':
                name = str(msg.get('name', 'medium'))
                if hasattr(worker, 'set_audio_sensitivity'):
                    worker.set_audio_sensitivity(name)
                stream = getattr(self, '_brb03_light_stream', None)
                if stream is not None:
                    stream.set_sensitivity(name)
                return True, ''
            if cmd == 'gear_light_hook':
                worker.gear_light_hook(int(msg.get('gear', 0)))
                self.publish()
                return True, ''
            if cmd == 'set_device_switches':
                worker.set_device_switches(bool(msg.get('smart_startstop', False)), bool(msg.get('power_on', False)))
                self.publish()
                return True, ''
            if cmd == 'set_lcd_switch':
                if hasattr(worker, 'set_lcd_switch'):
                    worker.set_lcd_switch(bool(msg.get('on', True)))
                self.publish()
                return True, ''
            if cmd == 'cancel_image_upload':
                if hasattr(worker, 'cancel_image_upload'):
                    worker.cancel_image_upload()
                return True, ''
            if cmd in ('start_image_upload', 'start_screen_read', 'restore_info_card'):
                request_id = msg.get('id')
                pending = vars(self).setdefault('_screen_request_ids', set())
                if request_id is not None and request_id in pending:
                    return False, 'duplicate screen request'
                if cmd == 'start_image_upload':
                    path = str(msg.get('path', ''))
                    if not path or not Path(path).is_file():
                        return False, 'image file not found'
                    worker.start_image_upload(
                        path,
                        flip_h=bool(msg.get('flip_h', False)),
                        flip_v=bool(msg.get('flip_v', False)),
                        fit=str(msg.get('fit', 'stretch')),
                        zoom=int(msg.get('zoom', 100)),
                        pan_x=int(msg.get('pan_x', 0)),
                        pan_y=int(msg.get('pan_y', 0)),
                        request_id=request_id,
                    )
                elif cmd == 'start_screen_read':
                    if not hasattr(worker, 'start_screen_read') or not worker.start_screen_read(request_id=request_id):
                        return False, 'screen read unavailable'
                else:
                    upload = msg.get('upload')
                    if not isinstance(upload, bool):
                        upload = None
                    uploaded = bool(worker.restore_info_card(request_id=request_id, upload=upload))
                    if not uploaded:
                        return True, ''  # 仅保存偏好时不等待上屏事件。
                # 异常统一走外层错误 ACK，只有实际受理的任务才登记。
                if request_id is not None:
                    pending.add(request_id)
                return True, ''
            if cmd == 'send_param_page_config':
                if hasattr(worker, 'send_param_page_config'):
                    worker.send_param_page_config()
                return True, ''
            if cmd == 'request_button_push':
                if hasattr(worker, 'request_button_push'):
                    worker.request_button_push(int(msg.get('level', 0)))
                return True, ''
            if cmd == 'request_brb03':
                raw_hex = str(msg.get('packet', '') or '').strip()
                allow_fixed = bool(msg.get('allow_fixed', False))
                method = getattr(worker, 'request_brb03', None)
                if not raw_hex or method is None:
                    return False, 'brb03 request unavailable'
                accepted = bool(method(bytes.fromhex(raw_hex), allow_fixed))
                return accepted, '' if accepted else 'busy or rejected'
            if cmd == 'request_protocol_capture':
                if self.simulated:
                    accepted = False
                else:
                    from PySide6.QtCore import QStandardPaths
                    target = Path(str(msg.get('path', ''))).resolve()
                    downloads = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
                    capture_root = (Path(downloads or Path.home()) / 'Alp协议采集').resolve()
                    comprehensive = bool(msg.get('comprehensive', False))
                    if comprehensive:
                        accepted = (target.parent == capture_root and target.suffix == '.zip'
                                    and not target.exists()
                                    and worker.request_protocol_capture(
                                        str(target), int(msg.get('seconds', 0)), comprehensive=True))
                    else:
                        accepted = (target.parent == capture_root and target.suffix == '.zip'
                                    and not target.exists()
                                    and worker.request_protocol_capture(str(target), int(msg.get('seconds', 0))))
                if accepted:
                    stream = getattr(self, '_brb03_light_stream', None)
                    if stream is not None:
                        stream.set_capturing(True)
                else:
                    self._broadcast({'type': 'capture_finished', 'result': {
                        'ok': False, 'message': '请先连接 BRB03，并等待正在处理的任务结束。'}})
                return accepted, '' if accepted else 'capture unavailable'
            if cmd == 'cancel_protocol_capture':
                worker.cancel_protocol_capture()
                return True, ''
            if cmd == 'mark_protocol_capture':
                capture = worker._protocol_capture
                if capture is not None:
                    capture.mark('用户标记：刚刚按键')
                return True, ''
            if cmd == 'pause_connection':
                self._manual_disconnect_ts = time.monotonic()
                ok = bool(worker.pause_connection())
                stream = getattr(self, '_brb03_light_stream', None)
                if ok and stream is not None:
                    stream.set_paused(True)
                self.publish()
                return ok, ''
            if cmd == 'resume_connection':
                stream = getattr(self, '_brb03_light_stream', None)
                if stream is not None:
                    stream.set_paused(False)
                worker.resume_connection()
                self.publish()
                return True, ''
            if cmd == 'request_reconnect':
                channel = str(msg.get('channel', 'usb'))
                if channel not in ('usb', 'ble'):
                    return False, 'invalid channel'
                cfg.conn_type = channel
                cfg.save()
                self.config_revision += 1
                stream = getattr(self, '_brb03_light_stream', None)
                if stream is not None:
                    stream.set_paused(False)
                worker.request_reconnect(channel)
                self.publish()
                return True, ''
            if cmd == 'reset_learning':
                worker.reset_learning()
                return True, ''
            if cmd == 'toggle_curve':
                self.toggle_curve()
                return True, ''
            if cmd == 'set_exclusive_mode':
                self.set_exclusive_mode(str(msg.get('mode', 'manual')))
                return True, ''
            if cmd == 'select_curve_profile':
                self.select_curve_profile(str(msg.get('name', '默认')))
                return True, ''
            if cmd == 'select_brb03_gear':
                ok = self.select_brb03_gear(int(msg.get('gear', 2)))
                return ok, '' if ok else 'brb03 gear unavailable'
            if cmd == 'toggle_brb03_smart':
                val = msg['on'] if 'on' in msg else None
                ok = self.toggle_brb03_smart(val)
                return ok, '' if ok else 'brb03 smart unavailable'
            if cmd == 'set_gpu_read_mode':
                self.set_gpu_read_mode(str(msg.get('mode', 'auto')))
                return True, ''
            if cmd == 'restart_as_admin':
                if not getattr(sys, 'frozen', False):
                    return False, '源码模式请手动在管理员终端重启'
                QTimer.singleShot(50, self.request_admin_restart)
                return True, ''
            if cmd == 'reload_extensions':
                self.reload_extensions()
                return True, ''
            if cmd == 'clear_logs':
                LOGBUF.clear()
                self._send_logs(force=True)
                return True, ''
            if cmd == 'panel_log':
                text = str(msg.get('text', '') or '').strip()
                if text:
                    LOGBUF.write(text)
                return True, ''
            if cmd == 'show_tray_notice':
                self._tray_show_message(
                    str(msg.get('title', 'Alp 工具箱')),
                    str(msg.get('text', '')),
                    warning=bool(msg.get('warning', False)),
                )
                return True, ''
            if cmd == 'tray_close_notice':
                if getattr(cfg, 'tray_close_notice', False) and not self._tray_close_hint_shown:
                    self._tray_close_hint_shown = True
                    self._tray_show_message(
                        'Alp 工具箱仍在运行',
                        '散热器控制持续后台运行。点托盘图标打开窗口，退出请右键托盘菜单选「退出」。',
                    )
                return True, ''
            return False, f'unknown command: {cmd}'
        except Exception as exc:
            return False, str(exc)

    def _process_metrics(self) -> dict:
        now = time.monotonic()
        if self._cached_metrics and now - self._last_metrics_ts < 1.5:
            return self._cached_metrics
        sensor_pid = int(self.sensor_proc.processId() or getattr(self.worker.temps, 'sensor_pid', 0))
        panel_pid = int(self.panel_proc.processId() or 0)
        self._cached_metrics = {
            'engine': {'name': ROLE_ENGINE, 'pid': os.getpid(), 'mem': query_process_memory_mb(os.getpid())},
            'sensor': {'name': ROLE_SENSOR, 'pid': sensor_pid, 'mem': query_process_memory_mb(sensor_pid)},
            'panel': {'name': ROLE_PANEL, 'pid': panel_pid, 'mem': query_process_memory_mb(panel_pid)},
        }
        self._last_metrics_ts = now
        return self._cached_metrics

    def build_snapshot(self) -> dict:
        dev = self.worker.device
        # worker 已释放设备时，Qt 队列中仍可能有尚未广播的完成事件。
        screen_ids = sorted(vars(self).get('_screen_request_ids', ()))
        status = self.worker._last_status or {}
        temps = self.worker.temps
        load = temps.load_snapshot() if hasattr(temps, 'load_snapshot') else {}
        counters = dev.counters() if hasattr(dev, 'counters') else {}
        cooling = getattr(dev, 'last_cooling', None)
        if self.simulated and hasattr(dev, 'get_cur_cooling'):
            cooling = dev.get_cur_cooling()
        sensor_pid = int(self.sensor_proc.processId() or getattr(temps, 'sensor_pid', 0))
        with getattr(self.worker, '_light_lock', nullcontext)():
            rgb_on = getattr(dev, 'rgb_on', None)
            rgb_switch_gen = getattr(self.worker, '_rgb_switch_gen', 0)
            lighting = getattr(dev, 'lighting', None)
            lighting_gen = getattr(self.worker, '_lighting_gen', 0)
        with getattr(self.worker, '_target_lock', nullcontext)():
            target_state = {
                'last_dev_level': getattr(self.worker, '_last_dev_level', None),
                'last_tec_sent': getattr(self.worker, '_last_tec_sent', None),
                'last_send_ts': float(getattr(self.worker, '_last_send_ts', 0.0) or 0.0),
                'target_rpm': self.worker._last_sent_rpm,
                'target_source': str(getattr(self.worker, '_last_send_source', '') or ''),
            }
        return {
            'type': 'snapshot',
            'process_group': 'Alp Toolbox',
            'roles': {'engine': ROLE_ENGINE, 'sensor': ROLE_SENSOR, 'panel': ROLE_PANEL},
            'process_metrics': self._process_metrics() if self.clients else {},
            'simulated': self.simulated,
            'is_admin': self.is_admin,
            'connection_text': self._last_conn_text,
            'session': self.id,
            'engine_pid': os.getpid(),
            'panel_pid': self.panel_proc.processId(),
            'sensor_pid': sensor_pid,
            'sensor_connected': bool(getattr(temps, 'sensor_connected', False)),
            'sensor_samples': int(getattr(temps, 'samples_received', 0)),
            'sensor_interval_ms': int(getattr(temps, 'sensor_interval_ms', 0)),
            'sensor_trims': int(getattr(temps, 'sensor_trims', 0)),
            'gpu_read_mode': self._current_gpu_read_mode(),
            'gpu_read_state': str(getattr(temps, 'gpu_read_state', 'active')),
            'model': getattr(dev, 'model_id', 'BRB02'),
            'channel': getattr(dev, 'conn_type', 'usb'),
            'connected': bool(getattr(dev, 'connected', False)),
            'connection_paused_released': bool(getattr(self.worker, '_paused', False)
                                               and getattr(dev, '_t', None) is None),
            'actual_rpm': status.get('rpm'),
            'power_good': status.get('power_good') if 'power_good' in status else getattr(dev, 'last_power_good', None),
            'last_status_ts': float(getattr(self.worker, '_last_status_ts', 0.0) or 0.0),
            **target_state,
            'screen_active': bool(screen_ids or getattr(self.worker, 'screen_active', False)),
            'screen_request_ids': screen_ids,
            'screen_param_push': bool(getattr(self.worker.config, 'screen_param_push', False)),
            'uploading': bool(getattr(self.worker, 'uploading', False)),
            'last_upload_kind': str(getattr(self.worker, 'last_upload_kind', 'manual') or 'manual'),
            'fixed_rpm': self.worker.config.fixed_rpm,
            'board_cpu_c': temps.cpu,
            'board_gpu_c': temps.gpu,
            'cpu_power': temps.cpu_power,
            'gpu_power': temps.gpu_power,
            'cpu_load': load.get('cpu_load'),
            'gpu_load': load.get('gpu_load'),
            'ram': load.get('ram'),
            'ram_used_gb': load.get('ram_used_gb'),
            'ram_total_gb': load.get('ram_total_gb'),
            'vram_used_gb': load.get('vram_used_gb'),
            'vram_total_gb': load.get('vram_total_gb'),
            'disk': load.get('disk'),
            'disk_active': load.get('disk_active'),
            'cpu_name': temps.cpu_name,
            'gpu_name': temps.gpu_name,
            'cpu_valid': temps.cpu_ok,
            'cpu_reason': getattr(temps, 'cpu_reason', None),
            'sensor_is_admin': getattr(temps, 'is_admin', self.is_admin),
            'pawnio_version': getattr(temps, 'pawnio_version', None),
            'pawnio_service': getattr(temps, 'pawnio_service', None),
            'pawnio_busy': getattr(self, 'pawnio_busy', False),
            'lhm_version': getattr(temps, 'lhm_version', ''),
            'lhm_error': getattr(temps, 'lhm_error', ''),
            'gpu_source': getattr(temps, 'gpu_temp_source', 'simulated' if self.simulated else 'init'),
            'gpu_temp_reason': getattr(temps, 'gpu_temp_reason', None),
            'cooling': cooling,
            'firmware': getattr(dev, 'firmware', ''),
            'firmware_version': getattr(self.worker, 'firmware_version', '') or getattr(dev, 'firmware', ''),
            'allow_controls': bool(getattr(dev, 'allow_controls', False)),
            'allow_fixed_experiment': bool(getattr(dev, 'allow_fixed_experiment', False)),
            'rgb_on': rgb_on,
            'rgb_switch_gen': rgb_switch_gen,
            'rgb_switch_ack_seqs': self._rgb_switch_ack_seqs.copy(),
            'lcd_on': getattr(dev, 'screen_on', None),
            'switches': getattr(dev, 'last_switches', None),
            'lighting': lighting,
            'lighting_gen': lighting_gen,
            'lighting_ack_seqs': self._lighting_ack_seqs.copy(),
            'curve_enabled': self.worker.config.curve_enabled,
            'config_revision': self.config_revision,
            'idle_trims': self.idle_trims,
            'overlay_installed': bool(self.overlay_installed),
            'gui_loaded_by_engine': 'PySide6.QtWidgets' in sys.modules,
            'window_modules_in_engine': any(k.startswith('brb02.gui.') for k in sys.modules),
            'webengine_loaded_by_engine': 'PySide6.QtWebEngineCore' in sys.modules,
            'clr_loaded_by_engine': 'clr' in sys.modules,
            **counters,
        }

    def publish(self):
        dev = getattr(self.worker, 'device', None)
        pop_fn = getattr(dev, 'pop_brb03_pushed_snapshot', None)
        if callable(pop_fn):
            pushed = pop_fn()
            if getattr(dev, 'last_rgb_effect', None) is None:
                self._last_brb03_rgb_effect = None
            if pushed:
                if 'rgb_effect' in pushed:
                    current_rgb = getattr(dev, 'last_rgb_effect', None)
                    self._last_brb03_rgb_effect = dict(current_rgb) if current_rgb else None
                stream = getattr(self, '_brb03_light_stream', None)
                if stream is not None:
                    stream.update_from_snapshot(pushed)
                self._broadcast({
                    'type': 'brb03_result',
                    'result': {
                        'ok': True,
                        'action': 'device_push',
                        'snapshot': pushed,
                        'message': '已同步机身物理按键切换',
                    },
                })
        self._prime_brb03_panel()
        self._tick_brb03_scene()
        self._broadcast(self.build_snapshot())
        if self.clients:
            self._send_logs()

    def stop(self) -> bool:
        self._stopping = True
        pawnio_thread = self._pawnio_thread
        if pawnio_thread is not None and pawnio_thread.is_alive():
            pawnio_thread.join(timeout=65.0)
            if pawnio_thread.is_alive():
                LOGBUF.write('[PawnIO] 操作仍在运行，完成后再退出工具箱。')
                pawnio_thread.join()
        self._pawnio_thread = None
        self._stop_hotkeys()
        self._power_resume_timer.stop()
        self.timer.stop()
        self._tip_timer.stop()
        self._trim_timer.stop()
        self.server.close()
        for sock in tuple(self.clients):
            sock.abort()
        if self.sensor_sock is not None:
            try:
                self.sensor_sock.write(b'{"cmd":"shutdown"}\n')
                self.sensor_sock.waitForBytesWritten(150)
            except Exception:
                pass
            self.sensor_sock.abort()
            self.sensor_sock = None
        self.sensor_server.close()
        for proc in (self.panel_proc, self.sensor_proc):
            if proc.state() != QProcess.ProcessState.NotRunning:
                if not proc.waitForFinished(2500):
                    proc.terminate()
                    if not proc.waitForFinished(1500):
                        proc.kill()
                        proc.waitForFinished(1500)
        self.tray.close()
        stream = getattr(self, '_brb03_light_stream', None)
        if stream is not None:
            stream.stop()
        if getattr(self, '_retest_recorder', None) is not None:
            self._retest_recorder.stop()
        self.worker.stop()
        return self.worker.wait(5000)


def _default_state_dir() -> Path:
    base = Path(os.environ.get('APPDATA', '.')) / 'Brb02Toolbox' / 'runtime'
    base.mkdir(parents=True, exist_ok=True)
    return base


def _make_simulated_worker(model: str, channel: str, temps: RemoteTelemetry, cfg_path: Path):
    from brb02.preview_device import PreviewCooler
    from brb02.service import DeviceWorker

    class _SimConfig(Config):
        _custom_path = cfg_path

        def save(self):
            try:
                self._custom_path.parent.mkdir(parents=True, exist_ok=True)
                with self._save_lock:
                    tmp = self._custom_path.with_suffix('.tmp')
                    tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding='utf-8')
                    os.replace(tmp, self._custom_path)
            except OSError:
                pass

    class _SimCooler(PreviewCooler):
        MAX_RPM = 4800
        unified = False

        def __init__(self):
            super().__init__(model, channel, 1700)
            self.connected = self._connection_live = False
            self.ble_address = ''
            self.rpm, self.level = 1700, 1
            self._writes = 0
            self._connects = 0

        def connect(self, **_kwargs):
            self._connects += 1
            self.connected = self._connection_live = True
            return True

        def disconnect(self):
            self.connected = self._connection_live = False

        def counters(self):
            return {'connections': self._connects, 'control_writes': self._writes}

        def poll_report(self, _timeout):
            time.sleep(0.10)
            return {'rpm': self.rpm, 'model': self.model_id} if self.connected else None

        def get_cur_cooling(self):
            if self.model_id == 'BRB03':
                return dict(self.last_cooling)
            src = getattr(self, '_curve_src', None)
            if src is not None:
                return dict(src=src, mode=src, level=self.level, on=self.level, form=1, rpm=None)
            return dict(src=1, mode=1, level=self.level, on=self.level, form=0, rpm=self.rpm)

        def get_curve(self, level):
            if self.model_id == 'BRB03':
                return None
            from brb02.config import ONBOARD_DEFAULT
            return list(getattr(self, '_curves', {}).get(level, ONBOARD_DEFAULT))

        def set_curve(self, pts, *, level, src):
            self._writes += 1
            self.level, self._curve_src = level, src
            self.__dict__.setdefault('_curve_sources', {})[level] = src
            self.__dict__.setdefault('_curves', {})[level] = list(map(tuple, pts))

        def get_rgb_switch(self):
            return self.rgb_on

        def get_cooling_source(self):
            return 1

        def mark_host_control(self):
            pass

        def push_host_info(self, _entries):
            pass

        def _send(self, frame, **_kwargs):
            if self.model_id == 'BRB02' and frame[2] == 0x26:
                from brb02 import protocol
                level = frame[4]
                pts = self.get_curve(level)
                if pts is None:
                    return []
                src = getattr(self, '_curve_sources', {}).get(level, 0)
                return [(0x26, protocol.set_cooling_curve(pts, level, src)[3:-1])]
            self._writes += 1
            return [(frame[2], b'\0')]

        def get_lcd_show_pos(self):
            return {'items': [(0, 0, 0), (1, 0, 0), (7, 0, 0)]}

        def set_fixed_rpm(self, rpm, *, level, **_kwargs):
            self._curve_src = None
            self._writes += 1
            self.rpm, self.level = rpm, level

    cfg = _SimConfig(
        device_model=model, conn_type=channel, auto_switch=False,
        fixed_rpm=2100, curve_enabled=(model == 'BRB02'),
        hotkeys_enabled=False, overlay_enabled=False,
        close_official_on_start=False, screen_cards=False, screen_card_auto=False,
    )
    cfg._normalize()
    dev = _SimCooler()
    with patch('brb02.service.UnifiedDevice', return_value=dev), patch('brb02.service.TempReader', return_value=temps):
        return DeviceWorker(cfg)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Alp Cooler Engine main daemon')
    parser.add_argument('--session', type=Path, help='Isolated runtime state directory')
    parser.add_argument('--tray-only', '--minimized', '--tray', dest='tray_only', action='store_true')
    parser.add_argument('--protocol-capture', '--capture-session', dest='protocol_capture', action='store_true')
    parser.add_argument('--brb03-collection', dest='brb03_collection', action='store_true')
    parser.add_argument('--brb03-retest', dest='brb03_retest', action='store_true')
    parser.add_argument('--page', default='', help='Initial page key')
    parser.add_argument('--simulate', action='store_true', help='Offline simulation mode (no physical hardware)')
    parser.add_argument('--model', choices=('BRB02', 'BRB03'), default='BRB02')
    parser.add_argument('--channel', choices=('usb', 'ble'), default='usb')
    parser.add_argument('--seconds', type=int, default=0)
    parser.add_argument('--no-elevate', action='store_true')
    parser.add_argument('--role', default='engine', help=argparse.SUPPRESS)
    args, _unknown = parser.parse_known_args(argv)
    if os.name != 'nt':
        parser.error('Alp Cooler Engine 仅支持 Windows')

    state_dir = args.session.resolve() if args.session else _default_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    app = QCoreApplication(['Alp Toolbox'])
    lock = QLockFile(str(state_dir / 'engine.lock'))
    if not lock.tryLock(0):
        try:
            data = json.loads((state_dir / 'ready.json').read_text(encoding='utf-8'))
            if not _open_running_engine(
                data.get('endpoint'),
                capture=args.protocol_capture,
                collection=args.brb03_collection,
                page=args.page,
            ):
                NativeTray.reopen(data['tray_hwnd'], data['pid'], capture=args.protocol_capture)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return 0 if getattr(sys, 'frozen', False) else 3

    # Match v0.2.1/v6 frozen behavior: request UAC elevation on fresh real startup
    # so PawnIO CPU temp and PresentMon FPS work out of the box. Because we checked
    # the lock first, waking an already-running instance never triggers UAC.
    if getattr(sys, 'frozen', False) and not args.simulate and not args.no_elevate and not _is_admin():
        lock.unlock()
        try:
            from brb02.process_lifecycle import restart_as_admin
            if restart_as_admin(executable=sys.executable, arguments=_build_elevated_argv()):
                return 0
        except Exception:
            pass
        if not lock.tryLock(500):
            return 0

    if not args.simulate:
        LOGBUF.enable_file()
        LOGBUF.write('Alp 工具箱 启动')
        LOGBUF.write(f'[环境] frozen={getattr(sys, "frozen", False)} admin={_is_admin()} arch=three-role')
        LOGBUF.install_stderr_tee()

    restart_admin = False
    try:
        if args.simulate:
            temps = RemoteTelemetry(live_sensors=False)
            worker = _make_simulated_worker(args.model, args.channel, temps, state_dir / 'config.json')
        else:
            from brb02.service import DeviceWorker
            cfg = Config.load()
            if args.brb03_collection:
                from brb02.brb03_collection import collection_config
                cfg = collection_config(cfg)
            temps = RemoteTelemetry(live_sensors=True, gpu_read_mode=cfg.gpu_read_mode)
            with patch('brb02.service.TempReader', return_value=temps):
                worker = DeviceWorker(cfg)

        engine = AlpEngine(
            app, worker, state_dir,
            simulated=args.simulate,
            spawn_sensor=True,
            brb03_retest=bool(args.brb03_retest),
        )
        if args.brb03_collection:
            QTimer.singleShot(0, engine.open_collection)
        elif args.protocol_capture:
            QTimer.singleShot(0, engine.open_capture)
        elif args.page:
            QTimer.singleShot(0, lambda p=args.page: engine.open_page(p))
        elif not args.tray_only:
            QTimer.singleShot(0, engine.open_panel)
        elif engine.overlay_installed and worker.config.overlay_enabled:
            QTimer.singleShot(0, engine._start_panel)
        else:
            QTimer.singleShot(2000, engine._maybe_trim_memory)
        if args.seconds:
            QTimer.singleShot(args.seconds * 1000, app.quit)
        result = app.exec()
        stopped = engine.stop()
        restart_admin = engine.restart_admin_requested
        exit_code = result if stopped else 4
    finally:
        lock.unlock()

    if restart_admin:
        from brb02.process_lifecycle import restart_as_admin
        if not restart_as_admin(executable=main_executable(), arguments=_build_elevated_argv(drop_tray_only=True)):
            LOGBUF.write('[浮窗] 以管理员身份重启未能拉起新进程（可能被 UAC 拒绝）')
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
