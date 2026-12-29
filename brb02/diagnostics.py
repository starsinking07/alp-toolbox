# -*- coding: utf-8 -*-
"""Cached evidence export: no scanning, firmware requests or other device IO."""
from __future__ import annotations
import hashlib
import importlib.metadata
import json
import os
import platform
import sys
import time
import zipfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from .device_models import model_info

def is_preview_version(version: str) -> bool:
    """Return True only for developer Preview channels (e.g. 0.2.2-beta-v6-Preview)."""
    return version.endswith('-Preview')


APP_VERSION = '0.2.3-beta-1229'
IS_PREVIEW_BUILD = is_preview_version(APP_VERSION)
BUILD_ID = '20261229-v0.2.3-beta-1229-autostart-hardening-and-temps-stop'
# Only the dedicated BRB03 candidate overrides these two build flags.
BRB03_LOGO_WRITES_ENABLED = True
BRB03_RETEST_ENABLED = False
BUILD_LABEL = 'v0.2.3-beta-1229 测试版'

# On Windows, platform.win32_ver() can fall back to a registry read.
_OS_INFO = {
    'os': platform.system(), 'osBuild': f'{platform.release()} {platform.version()}',
    'machine': platform.machine(), 'windowsVersion': list(platform.win32_ver()),
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def export_diagnostics(cfg, worker, log_text: str, out_path: str,
                       extra: dict | None = None) -> str:
    """Snapshot existing evidence. Export must not disturb the fault being diagnosed."""
    device = worker.device
    t = worker.temps
    collection_errors = []
    details = {}
    if getattr(device, 'unified', False) is True:
        try: details = device.diagnostic_snapshot()
        except Exception as error:
            collection_errors.append({'section': 'device', 'error': repr(error)})
    trace = details.pop('trace', {'frames': [], 'events': [], 'errors': [], 'counts': {}})
    identity = model_info(device)
    connected = details.get('connected_cached', False)
    # Legacy test doubles/older callers have no trace; use only their stored bool.
    if not details:
        connected = vars(device).get('connected', False) is True
    manifest = {
        'schemaVersion': 2, 'appName': 'Alp 工具箱', 'version': APP_VERSION,
        'buildId': BUILD_ID, 'buildLabel': BUILD_LABEL,
        'generatedAt': datetime.now().astimezone().isoformat(timespec='seconds'),
        **_OS_INFO, 'pythonBits': 64 if sys.maxsize>2**32 else 32,
        'python': sys.version,
        'installType': 'exe' if getattr(sys, 'frozen', False) else 'source',
        'deviceModel': identity['model'], 'deviceName': identity['device_name'],
        'privacyNote': '包含设备蓝牙地址、原始协议记录、配置及本机文件路径；公开分享前请检查。',
        'collectionPolicy': 'cached-only; no scan, firmware query, GATT read or control command',
    }
    dependencies = {}
    for name in ('PySide6', 'shiboken6', 'bleak', 'pyusb', 'libusb-package', 'pythonnet', 'PyInstaller'):
        try: dependencies[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError: dependencies[name] = None
    fingerprints = {}
    # Source fingerprints distinguish code changes that still carry the same beta version.
    for name in ('diagnostics.py','service.py','unified_device.py','device_models.py','paired_ble.py','device.py','protocol.py',
                 'brb03_protocol.py','brb03_connection.py','brb03_ble.py','device_trace.py',
                 'protocol_capture.py','official_capture.py','capture_watchdog.py','brb03_actions.py','official_guard.py',
                 'temps.py','intel_gpu_temperature.py','autostart.py','config.py'):
        path = Path(__file__).with_name(name)
        if path.is_file(): fingerprints[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    executable = Path(sys.executable)
    environment = {'dependencies': dependencies, 'sourceSha256': fingerprints,
                   'executable': str(executable), 'executableBytes': executable.stat().st_size,
                   'executableModified': executable.stat().st_mtime,
                   'processId': os.getpid(), 'collectionErrors': collection_errors}
    last_status = dict(getattr(worker, '_last_status', {}) or {})
    last_ts = getattr(worker, '_last_status_ts', 0)
    runtime = {
        **identity, 'connected': bool(connected), 'channel': device.conn_type,
        'bleAddress': getattr(device, 'ble_address', None),
        'firmware': details.get('firmware') or getattr(device, 'firmware', None),
        'tecAutoEnabled': cfg.tec_auto_enabled, 'tecLevel': worker._tec_level,
        'lastSentRpm': worker._last_sent_rpm, 'lastCmdRpm': getattr(worker, '_last_cmd_rpm', None),
        'rpmTrimMode': getattr(cfg, 'rpm_trim_mode', 'off'),
        'rpmTrim': (getattr(cfg, 'rpm_trim_offset', 0) if getattr(cfg, 'rpm_trim_mode', 'off')=='fixed'
                    else getattr(worker, '_rpm_trim', 0)),
        'deviceRpm': last_status.get('rpm'), 'lastStatus': last_status,
        'statusAgeS': round(time.time()-last_ts, 3) if last_ts else None,
        'gpuTempSource': getattr(t, 'gpu_temp_source', None),
        'gpuTempReason': getattr(t, 'gpu_temp_reason', None),
        'cpuTemp': t.cpu, 'gpuTemp': t.gpu, 'cpuPower': t.cpu_power, 'gpuPower': t.gpu_power,
        'cpuName': t.cpu_name, 'gpuName': t.gpu_name, 'isAdmin': getattr(t, 'is_admin', None),
        'pawnioVersion': getattr(t, 'pawnio_version', None),
        'pawnioService': getattr(t, 'pawnio_service', None), 'lhmVersion': getattr(t, 'lhm_version', ''),
        'cpuReason': getattr(t, 'cpu_reason', None), 'lhmError': getattr(t, 'lhm_error', '') or None,
        'officialStartupCleanup':getattr(worker,'official_cleanup_report',None),
        'historySamples': len(worker.history),
        'runtimeFiles': getattr(t, 'runtime_file_status', {}),
        'runtimeLoadTraceback': getattr(t, 'runtime_traceback', ''),
        'extractionDirectory': getattr(sys, '_MEIPASS', None),
    }
    if extra: runtime.update(extra)
    work = {name: getattr(worker, name, None) for name in
            ('_stop','_paused','_reconnect_req','_user_connect','_uploading','_connect_ts',
             '_last_send_ts','_last_0x25_poll','_last_brb03_info','_last_dev_level','_last_dev_rpm',
             '_cooling_src','_temp_wall_active','_miss_streak')}
    work['screenQueueLength'] = len(getattr(worker, '_screen_queue', ()))
    work['brb03QueueLength'] = len(getattr(worker, '_brb03_requests', ()))
    recent = list(worker.history)[-120:]
    errors = list(trace.get('errors', []))
    sensor_error = getattr(t, 'lhm_error', '')
    if isinstance(sensor_error, str) and sensor_error:
        errors.append({'stage': 'sensor_runtime', 'type': 'RuntimeInitializationError',
                       'message': sensor_error, 'traceback': getattr(t, 'runtime_traceback', ''),
                       'files': getattr(t, 'runtime_file_status', {}), 'source': 'cached_sensor_state'})
    last_error = errors[-1] if errors else None
    scan = details.get('ble_scan', {})
    summary = (
        f'Alp 工具箱 {APP_VERSION}（{BUILD_LABEL} / {BUILD_ID}）诊断报告\n'
        f'生成时间：{manifest["generatedAt"]}\n'
        f'设备：{identity["device_name"]} ({identity["model"] or "未识别"})\n'
        f'连接：{"已连接" if connected else "未连接"} / {device.conn_type}\n'
        f'最近蓝牙扫描：{scan.get("status", "尚未扫描")}；发现 {scan.get("total_devices", "未知")} 台；候选 {scan.get("matched_devices", "未知")} 台；记忆地址出现：{scan.get("remembered_address_seen", "未知")}\n'
        f'固件缓存：{runtime["firmware"] or "尚未读到"}\n'
        f'转速：{runtime["deviceRpm"]} RPM；状态年龄：{runtime["statusAgeS"]} 秒\n'
        f'最后错误：{last_error["stage"]+" / "+last_error["type"]+": "+last_error["message"] if last_error else "无已记录异常"}\n'
        f'最近收发记录：{len(trace.get("frames", []))}；总记录数：{trace.get("total_frames", 0)}\n'
        'device.json 的 ble_scan 包含最近一次扫描数量、散热器广播名、RSSI、服务 UUID 和记忆地址可见性。\n'
        'connection-history.json 查看发现机型、连接尝试、切换和耗时。\n'
        'protocol-trace.jsonl 查看有时间戳的原始收发、方向、长度和命令。\n'
        'errors.json 包含错误类型、上下文和 traceback；environment.json 包含依赖版本及源码指纹。\n'
        '本次导出仅复制缓存，没有为导出而扫描或发送查询；没有记录不代表设备没有故障。\n'
    )
    files = {
        'manifest.json': _json(manifest), 'runtime-snapshot.json': _json(runtime),
        'device.json': _json({**identity, **details}), 'environment.json': _json(environment),
        'connection-history.json': _json(trace.get('events', [])),
        'protocol-trace.jsonl': '\n'.join(json.dumps(row,ensure_ascii=False) for row in trace.get('frames', [])),
        'protocol-summary.json': _json({k:v for k,v in trace.items() if k not in ('frames','events','errors')}),
        'errors.json': _json(errors), 'worker.json': _json(work), 'recent-samples.json': _json(recent),
        'report.txt': summary, 'config.json': _json({**asdict(cfg), 'appearance_background':
                              '(configured)' if getattr(cfg, 'appearance_background', '') else ''}), 'logs/app.log': log_text or '(空)',
    }
    # Include bounded tails from persisted logs, useful after a restart/crash.
    try:
        from .logbuf import LOGBUF
        log_path = getattr(LOGBUF, '_file_path', None)
        if log_path:
            for label, path in [('persistent.log', Path(log_path)), ('previous.log', Path(str(log_path)+'.1'))]:
                if path.is_file():
                    with path.open('rb') as stream:
                        stream.seek(0, 2)
                        stream.seek(max(0, stream.tell()-256*1024))
                        files['logs/'+label] = stream.read().decode('utf-8', 'replace')
    except OSError as error:
        files['log-collection-error.txt'] = repr(error)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items(): archive.writestr(name, text)
    return out_path
