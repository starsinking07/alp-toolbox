# -*- coding: utf-8 -*-
"""设备服务线程: 状态轮询 + 温度处理链 + 智能启停 + 曲线/学习/温升预判引擎 + 历史记录 + 情景联动。"""
from __future__ import annotations

import asyncio
import collections
import copy
import ctypes
import os
import threading
import time
from ctypes import wintypes
from typing import Optional

from PySide6.QtCore import QThread, Signal

from . import protocol
from .config import Config
from .device import Brb02Device
from .unified_device import UnifiedDevice
from .device_models import model_info,gear_state
from .temps import TempReader

TEMPS_ANCHORS = list(range(20, 111, 5))     # 19 锚点, 与曲线编辑器对齐
MAX_RPM = 4800


# ---- 前台进程名 (ctypes, 免 psutil 依赖) ----
_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_psapi = ctypes.windll.psapi


def match_scene_profile(profiles: list, proc: str):
    """场景匹配纯函数: 返回 (index, profile) 或 (None, None)。
    只看 enabled 且 processes 非空的槽; 子串大小写不敏感; 空子串跳过 (防命中一切)。"""
    pl = (proc or '').lower()
    if not pl:
        return None, None
    for i, p in enumerate(profiles or []):
        if not isinstance(p, dict) or not p.get('enabled'):
            continue
        for sub in (p.get('processes') or []):
            s = (sub or '').strip().lower()
            if s and s in pl:
                return i, p
    return None, None


def foreground_process() -> str:
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return ''
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ''
        h = _kernel32.OpenProcess(0x1000, False, pid.value)
        if not h:
            return ''
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(512)
            if not _psapi.GetModuleFileNameExW(h, None, buf, size):
                return ''
            return buf.value.replace('/', '\\').split('\\')[-1].lower()
        finally:
            _kernel32.CloseHandle(h)
    except Exception:
        return ''


class DeviceWorker(QThread):
    brb03QueryFinished = Signal(dict)
    protocolCaptureProgress = Signal(dict)
    protocolCaptureFinished = Signal(dict)
    statusChanged = Signal(dict)
    tempsChanged = Signal(float, float)
    connectionChanged = Signal(bool, str)
    infoChanged = Signal(dict)
    historyChanged = Signal()
    uploadProgress = Signal(int, int)      # 屏幕上传进度 (已发数据帧, 总 2096)
    uploadFinished = Signal(dict)          # 上传结束 (结果 dict, 见 device.upload_canvas)
    uploadCountChanged = Signal(int)       # 磨损计数变化 (累计成功上屏次数, 0.1.9)
    screenReadFinished = Signal(dict)      # 屏图读回结束 (0.1.8 历史图片备份)
    audioSyncError = Signal(str)           # 音频同步异常提示 (0.1.8)
    deviceSwitchesChanged = Signal(dict)   # 设备端开关回读确认 (智能启停/通电自启)
    deviceGearChanged = Signal(int, int)   # 散热器实体按钮换档 (level, rpm) — 0x25 轮询检测

    def __init__(self, config: Config, parent=None):
        super().__init__(parent)
        self.config = config
        # 档位记忆 (v3.52): 开启智能变频前的手动转速, 关闭后自动恢复
        self._curve_was_on = bool(config.curve_enabled)
        self._pre_curve_rpm = config.pre_curve_rpm
        self.device = UnifiedDevice(config.conn_type, config=config)
        if config.ble_address:
            self.device.ble_address = config.ble_address   # 记忆地址, 启动可蓝牙直连
        self.temps = TempReader()
        self._stop = False
        self._stop_event = threading.Event()
        self._brb03_requests = collections.deque(maxlen=4)
        self._brb03_lock = threading.Lock()
        self._brb03_controls = collections.deque(maxlen=1)
        self._brb03_control_busy = False
        self._protocol_capture = None
        self._protocol_capture_starting = False
        self._protocol_capture_request = None
        self._protocol_capture_cancel = threading.Event()
        self._last_brb03_info = 0.0
        self._last_brb03_hostinfo=0.0
        self._paused = False
        self._reconnect_req: str | None = None
        self._auto_probe_ts = 0.0
        self._switch_cooldown_until = 0.0
        self._direct_try_ts = 0.0
        self._tec_level = 1                 # 当前档位 (1-4)
        self._last_status = {}              # 最近一次 0x06/0x25 状态
        self._last_tec_sent = 0             # 最后下发的档位 (0=未知)
        self._last_sent_rpm: int | None = None
        self._last_send_ts = 0.0
        self._last_scene_key = None
        self._temp_wall_active = False        # 温度墙激活态 (0.1.9)
        self._read_req = False                # 屏图读回请求 (0.1.8)
        self._cooling_src = None              # 0x24 参照源缓存 (0x25 byte[0] 原样保留)
        self._audio_pusher = None             # 音频同步电平源 (0.1.8)
        self._keypress_pusher = None          # 按键事件源 (0.1.8)
        self._button_push_req = 0             # 物理按键档位配置写设备请求 (0=无, 1-4=该档, -1=全档)
        self._scene_applied_key = None        # 场景应用态 (('p',idx)/('none',proc))
        self._scene_saved = None              # 进入场景前快照 (0.1.9)
        self._scene_rpm_pending = None        # 情景意图由控制引擎经过保护判断后下发
        self._scene_rpm_applied = False     # 情景转速已下发 (规则清空后需恢复, 审计 G11)
        # 温度处理链状态
        self._temp_state = {}    # 每通道 (cpu/gpu) 独立的 EMA/尖峰状态
        # 智能启停状态
        self._ss_stopped = False
        # 学习状态
        self._last_learn_ts = 0.0
        self._learn_prev_temp = None
        # 温升预判
        self._temp_hist = collections.deque(maxlen=90)
        # 历史记录 (t, cpu, gpu, rpm)
        self.history = collections.deque(maxlen=7200)
        self._last_hist_ts = 0.0
        # 手动目标 (GUI 手动设定后 5s 内引擎不覆盖)
        self._manual_until = 0.0
        # 0x07 主机参数推送节流
        self._last_07_ts = 0.0
        # 屏幕图片上传 (整程 ~16.3s 在 worker 线程内独占设备)
        self._upload_req = None              # (path, flip_h, flip_v, fit) | None
        self._upload_cancel = threading.Event()
        self._uploading = False
        # 屏幕内容 (v3.35: 队列化 — 未完成任务完成后再执行下一个, 不丢弃)
        self._screen_queue = collections.deque(maxlen=4)   # [{'key','want'}] 串行上屏队列
        self._screen_qlock = threading.Lock()              # 队列跨线程访问锁 (审计 G6)
        self._screen_last_key = None         # 上次成功上屏的内容 key
        self._screen_last_upload_ts = 0.0    # 上次上屏时刻 (磨损预算)
        self._screen_cancel = threading.Event()
        self._connect_ts = 0.0
        self._screen_fail_until = 0.0
        self._last_tec_change_ts = 0.0
        self._screen_tec_block_since = 0.0   # 换档平静窗开始阻塞的时刻 (超 120s 强制放行)
        self._last_0x25_poll = 0.0           # 0x25 档位轮询节流
        self._last_dev_level = None          # 设备侧最近档位 (0x25 'on')
        self._last_dev_rpm = None            # 设备侧最近目标转速 (0x25 'rpm')
        self._last_host_0x24_ts = 0.0        # 主机最近一次发 0x24 的时刻 (区分按钮/主机变更)
        # 转速补偿 (2026-10-21 真机标定: 设备实测比目标高 ~200 rpm, 与保活周期无关)
        self._rpm_trim = 0                   # loop 模式的当前补偿量 (rpm)
        self._last_cmd_rpm = None            # 最近一次**实际下发**的转速 (含补偿)
        self._last_trim_ts = 0.0             # loop 模式上次调整时刻
        self._last_status_ts = 0.0           # 最近一次 0x06 上报时刻 (判数据新鲜度)
        # GUI 主动连接 (点"连接"/换通道): 蓝牙允许等满 45s; 自动重连走短扫描
        self._user_connect = False
        self._user_connect_deadline = 0.0

    brb03ControlFinished = Signal(dict)

    def set_brb03_controls(self,enabled):
        with self._brb03_lock:
            allowed=not getattr(self.config,'protocol_collection_only',False) and not (self._protocol_capture or self._protocol_capture_request or self._protocol_capture_starting or self._paused or self._stop)
            self.device.allow_controls=bool(enabled) and allowed and self.device.model_id=='BRB03'
        self.device.trace.event('manual_controls_enabled',enabled=self.device.allow_controls)

    def request_brb03_control(self,action,values=None):
        from .brb03_actions import ACTIONS,READ_ACTIONS
        if action not in ACTIONS:return False
        with self._brb03_lock:
            if self._stop or self._paused or self.device.model_id!='BRB03' or not self.device._connection_live:return False
            if self._protocol_capture or self._protocol_capture_request or self._protocol_capture_starting or self._brb03_control_busy or self._brb03_controls or self._brb03_requests:return False
            if action not in READ_ACTIONS and not self.device.allow_controls:return False
            self._brb03_controls.append((action,copy.deepcopy(values or {})))
        return True

    def _publish_brb03_info(self):
        self.infoChanged.emit({**model_info(self.device), 'firmware': self.device.firmware,
                               'cooling': self.device.last_cooling, 'curve': None, 'rgb_on': None,
                               'fixed_experiment': self.device.allow_fixed_experiment,
                               'gear_state': gear_state((self.device.last_cooling or {}).get('level'))})

    def set_brb03_fixed_experiment(self, enabled):
        if getattr(self.config,'protocol_collection_only',False):enabled=False
        if self._protocol_capture is not None or self._protocol_capture_request is not None:
            enabled = False
        self.device.allow_fixed_experiment = bool(enabled) and self.device.model_id == 'BRB03'
        self.device.trace.event('fixed_experiment', enabled=self.device.allow_fixed_experiment)
        self._publish_brb03_info()

    def _cancel_brb03_requests(self, reason):
        self._protocol_capture_cancel.set()
        self.device.allow_controls=False
        with self._brb03_lock:
            control_pending=bool(self._brb03_controls)
            self._brb03_controls.clear()
            pending = bool(self._brb03_requests)
            self._brb03_requests.clear()
        if control_pending:self.brb03ControlFinished.emit({'ok':False,'message':reason,'snapshot':{}})
        if pending:
            self.brb03QueryFinished.emit({'ok': False, 'connected': False, 'message': reason})

    def request_protocol_capture(self, path, observe_seconds=0, *, comprehensive=False):
        if (self._stop or self._paused or self.device.model_id != 'BRB03'
                or not self.device._connection_live or not 0 <= observe_seconds <= 120): return False
        with self._brb03_lock:
            if self._protocol_capture_starting or self._protocol_capture is not None or self._protocol_capture_request is not None or self._brb03_requests or self._brb03_controls or self._brb03_control_busy:
                return False
            self._protocol_capture_cancel.clear()
            self._protocol_capture_request = (str(path),int(observe_seconds)) + ((True,) if comprehensive else ())
        return True

    def cancel_protocol_capture(self):
        self._protocol_capture_cancel.set()

    def _finish_protocol_capture(self, outcome=None, message='采集结束'):
        capture = self._protocol_capture
        if capture is None: return
        try:
            if outcome: capture.finish(outcome,message)
            path = capture.save(self.config,self)
            self.protocolCaptureFinished.emit({'ok':True,'outcome':capture.outcome,'path':path,'message':capture.message})
        except Exception as error:
            capture.finish('export_failed',str(error))
            self.protocolCaptureFinished.emit({'ok':False,'message':str(error)})
        finally:
            with self._brb03_lock: self._protocol_capture = None

    def _protocol_capture_tick(self):
        from .protocol_capture import KnownCapture
        with self._brb03_lock:
            request, self._protocol_capture_request = self._protocol_capture_request,None
            if request is not None: self._protocol_capture_starting = True
        if request is not None:
            try:
                self._protocol_capture = KnownCapture(self.device,*request[:2],**({'comprehensive':True} if len(request)>2 else {}))
                self.device.allow_fixed_experiment = False
                self.device.allow_controls = False
                self._publish_brb03_info()
            except Exception as error:
                self.protocolCaptureFinished.emit({'ok':False,'message':str(error)})
            finally:
                with self._brb03_lock: self._protocol_capture_starting = False
        capture = self._protocol_capture
        if capture is None: return
        if self._protocol_capture_cancel.is_set(): capture.cancel.set()
        if capture.step():
            self.protocolCaptureProgress.emit({'count':len(capture.results),'message':
                capture.results[-1]['description'] if capture.results else capture.message})
        if capture.done: self._finish_protocol_capture()

    def request_brb03(self, packet, allow_fixed=False):
        from .brb03_connection import Brb03Session
        Brb03Session.validate(packet, allow_fixed)
        if self._protocol_capture is not None or self._protocol_capture_request is not None: return False
        if allow_fixed and not self.device.allow_fixed_experiment: return False
        if self._stop or self._paused or self.device.model_id != 'BRB03' or not self.device._connection_live:
            return False
        with self._brb03_lock:
            if self._brb03_controls or self._brb03_control_busy or self._protocol_capture_starting: return False
            if len(self._brb03_requests) >= self._brb03_requests.maxlen: return False
            self._brb03_requests.append((bytes(packet), bool(allow_fixed)))
        return True

    def _tick_brb03(self):
        # Only this worker owns BRB03 IO. No Pro startup writes/keepalive/Flash.
        try:
            self._protocol_capture_tick()
            if not self.device._connection_live:
                self.connectionChanged.emit(False,'BRB03连接已释放，等待重新连接')
                return
            with self._brb03_lock:
                control=self._brb03_controls.popleft() if self._brb03_controls else None
                self._brb03_control_busy=control is not None
            if control:
                try:
                    from .brb03_actions import execute
                    result=execute(self.device,*control)
                    self.brb03ControlFinished.emit({'action':control[0],'request_values':control[1],**result})
                except Exception as error:
                    self.device.trace.error('manual_control',error,action=control[0],parameters=control[1])
                    from .logbuf import LOGBUF
                    LOGBUF.write(f'[BRB03 控制] {control[0]}失败：{type(error).__name__}: {error}')
                    self.brb03ControlFinished.emit({'action':control[0],'request_values':control[1],'ok':False,'message':str(error),'snapshot':{}})
                    if not self.device._connection_live:raise
                finally:
                    with self._brb03_lock:self._brb03_control_busy=False
            with self._brb03_lock:
                pending = self._brb03_requests.popleft() if self._brb03_requests else None
            if pending is not None:
                packet, allow = pending
                try:
                    reply = self.device.brb03_request(packet, allow)
                    if allow and packet[2] == 0x24:
                        self._last_sent_rpm = self._last_cmd_rpm = int.from_bytes(packet[6:8], 'little')
                        self._last_send_ts = time.time()
                        self.device.trace.event('fixed_request_ack', requested_rpm=self._last_cmd_rpm, verified_effect=False)
                    from .protocol_capture import describe_reply
                    self.brb03QueryFinished.emit({'ok': True, 'action': 'request', 'connected': True,
                        'message': describe_reply(packet,reply)+'\n'+f'收到 0x{reply.command:02X} 应答：{reply.payload.hex(" ")}\n接收原帧：{reply.raw.hex(" ")}'
                                   + ('\n仅收到 ACK，请读取散热配置核对实际行为' if allow else '')})
                except Exception as error:
                    self.brb03QueryFinished.emit({'ok': False, 'connected': self.device._connection_live, 'message': str(error)})
                    if not self.device._connection_live: raise
            status = self.device.poll_report(.25)
            now = time.time()
            if status is not None:
                self._last_status, self._last_status_ts = status, now
                self.statusChanged.emit(status)
            elif self._last_status and now-self._last_status_ts > 3.5:
                self._last_status = {}
                self.statusChanged.emit({'rpm': 0, 'stale': True, 'model': 'BRB03'})
            curve_active=(self.device.last_cooling or {}).get('mode')=='curve' and getattr(self.config,'brb03_curve_temperature',True)
            if (self.device.brb03_temperature_sync or curve_active) and self.device.allow_controls and not self._protocol_capture and now-self._last_brb03_hostinfo>=1:
                from .brb03_actions import temperature_packet
                cpu,gpu=self.temps.snapshot()
                cpu=cpu if getattr(self.temps,'cpu_ok',False) and isinstance(cpu,(int,float)) and cpu>0 else None
                gpu=gpu if isinstance(gpu,(int,float)) and gpu>0 else None
                packet=temperature_packet(cpu,gpu)
                if packet:self.device.brb03_request(packet,allow_control=True)
                self._last_brb03_hostinfo=now
            if now-self._last_brb03_info >= 1.0:
                self._last_brb03_info = now
                self.device.get_cur_cooling()
                self._publish_brb03_info()
            if not self.device.connected:
                raise ConnectionError('黑鲨风神连接已断开')
            if now-self._last_hist_ts >= 1:
                self._last_hist_ts = now
                cpu, gpu = self.temps.snapshot()
                self.history.append((now, cpu, gpu, (status or {}).get('rpm', 0),
                                     self.temps.cpu_power, self.temps.gpu_power))
                if len(self.history) % 5 == 0: self.historyChanged.emit()
            if self.config.auto_switch: self._unified_auto_switch(now)
        except Exception as error:
            self.device.trace.error('worker_brb03', error)
            self._finish_protocol_capture('partial',str(error))
            self.device.disconnect()
            self._cancel_brb03_requests('BRB03 会话已断开，请重新连接')
            self._last_status = {}
            self.statusChanged.emit({'rpm': 0, 'stale': True, 'model': 'BRB03'})
            self.connectionChanged.emit(False, f'黑鲨风神连接异常：{error}')
        self.msleep(100)

    def _unified_auto_switch(self, now):
        if now < self._switch_cooldown_until or now-self._auto_probe_ts < 5:
            return
        self._auto_probe_ts = now
        try:
            if self.device.conn_type == 'ble':
                candidate = self.device.probe_usb(same_model=self.device._connection_live)
                target = 'usb'
            elif not self.device._connection_live:
                candidate = self.device.probe_ble(timeout=4)
                target = 'ble'
            else: return
            if candidate:
                self._switch_cooldown_until = now+10
                self._reconnect_req = target
                self.device.trace.event('auto_channel_switch', channel=target, model=candidate[0])
        except Exception as error:
            self.device.trace.error('auto_discovery', error)

    # ---- 转速补偿 (2026-10-21) ----
    TRIM_TICK_S = 5.0          # loop 模式调整周期
    TRIM_DEADBAND = 60         # 死区 (0x06 分辨率 30 rpm, 取 2 步)
    TRIM_STEP = 60             # 单次最大调整量
    TRIM_STALE_S = 3.0         # 上报超过这么久就不参与计算

    def _trim_rpm(self, rpm: int) -> int:
        """用户目标 → 实际下发值。设备实测比目标高约 +200 rpm (1400~2600 实测),
        这是设备端偏移 (与保活周期无关, 三组周期实测值逐项相同)。"""
        rpm = int(rpm)
        if rpm <= 0:
            return rpm
        mode = getattr(self.config, 'rpm_trim_mode', 'off')
        if mode == 'off':
            return rpm
        limit = max(0, int(getattr(self.config, 'rpm_trim_limit', 400) or 0))
        if mode == 'fixed':
            off = int(getattr(self.config, 'rpm_trim_offset', -200) or 0)
        else:
            off = int(getattr(self, '_rpm_trim', 0) or 0)
        off = max(-limit, min(limit, off))
        return max(0, min(self.device.MAX_RPM, rpm + off))

    def _push_fixed(self, rpm: int, level: int, src=None,
                    wait_s: float = 0.3, max_rx: int = 6):
        """下发固定转速 (含补偿)。保活路径传 wait_s=0.05/max_rx=1, 不阻塞读循环。"""
        cmd = self._trim_rpm(rpm)
        self.device.set_fixed_rpm(cmd, level=level, src=src,
                                  wait_s=wait_s, max_rx=max_rx)
        self._last_cmd_rpm = cmd
        return cmd

    def _update_rpm_trim(self, now: float):
        """loop 模式: 用 0x06 实测值闭环微调下发量 (死区 ±60, 每次最多 ±60)。"""
        if getattr(self.config, 'rpm_trim_mode', 'off') != 'loop':
            return
        if not self.device.connected or not self._last_sent_rpm:
            return
        st = self._last_status or {}
        measured = st.get('rpm')
        if not measured or now - self._last_status_ts > self.TRIM_STALE_S:
            return
        if now - self._last_trim_ts < self.TRIM_TICK_S:
            return
        self._last_trim_ts = now
        err = int(self._last_sent_rpm) - int(measured)   # 正 = 实测偏低, 需要加大
        if abs(err) <= self.TRIM_DEADBAND:
            return
        step = max(-self.TRIM_STEP, min(self.TRIM_STEP, err))
        limit = max(0, int(getattr(self.config, 'rpm_trim_limit', 400) or 0))
        new = max(-limit, min(limit, int(getattr(self, '_rpm_trim', 0) or 0) + step))
        if new == self._rpm_trim:
            return
        self._rpm_trim = new
        self._last_sent_rpm = None        # 触发下一 tick 立即重发 (带新补偿)
        try:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[补偿] 实测 {measured} vs 目标 {self._last_cmd_rpm} '
                         f'(误差 {err:+d}) → 补偿量 {new:+d} rpm')
        except Exception:
            pass

    # ============ 主循环 ============
    def stop(self):
        self._stop = True
        self._stop_event.set()
        if getattr(self.device, 'unified', False) is True:
            self.device.cancel_pending('shutdown')
            self._cancel_brb03_requests('程序正在退出')
        self._upload_cancel.set()            # 退出时终止在跑的上传/等待 (审计 G8)
        self._screen_cancel.set()
        self.temps.stop()

    # ---- 0x24 快速保活 (2026-10-19) ----
    KEEPALIVE_S = 0.4

    def _start_keepalive(self):
        """每 0.4s 重发一次当前固定转速/档位。

        ⚠️ **这是"目标转速与实际不符"的根因修复** (2026-10-19 用户反馈: 目标 1700 实际
        2000+，1550~1800 区间怎么都稳不住)。PROTOCOL.md §4.2 明确:
        控制源=00(设备自控)时, 单次 0x24 固定转速会在 **~1 秒内被设备自动曲线夺回**,
        要持续保持**需以 ~0.4s 周期重发**。旧版保活是 5 秒 (`due > 5.0`), 中间 4 秒设备
        一直跑自己的曲线 ⇒ 实际转速跟着温度走, 与设定值无关 (1500→1590 是曲线恰好在
        该温度的值, 1700→2000+ 同理)。
        """
        if getattr(self, '_ka_thread', None) is not None:
            return

        def _loop():
            ticks = 0
            # ⚠️ `DeviceWorker._stop` 是 **bool 标志** (见 __init__: self._stop = False),
            # 不是 threading.Event —— 旧实现按 Event 写了 .is_set()/.wait(), 线程一启动就
            # AttributeError: 'bool' object has no attribute 'is_set' (2026-10-19 用户实测崩溃)。
            while not self._stop:
                try:
                    if not self._paused and self.device.connected and getattr(self.device, "model_id", "") != "BRB03":
                        # 每 ~10s 复核一次控制源=01 (主机托管): 官方开场只发一次, 但实测
                        # 设备在部分路径 (屏操作/重连) 后会回落到自控。
                        # 2026-10-24: 改为**先读 0x23 再决定** —— 旧实现是无条件盲发 0x22,
                        # 既不知道有没有掉控制, 又每 10s 多一次写操作。
                        if ticks % 25 == 0:
                            self._ensure_host_control()
                        if (not self._uploading
                                and not self.config.button_follow_enabled
                                and self._last_sent_rpm is not None
                                and self._last_tec_sent):
                            # ⚠️ 2026-10-24 (用户实拍视频): **跟随物理按键模式下彻底停发 0x24 保活**。
                            # 以前只是把档位换成"设备当前档位"再发, 但那解决不了本质问题 ——
                            # 0x24 一落地就等于"主机重新设定档位+转速", 设备刚按下的按键状态被
                            # 立刻覆盖; 而 `_dev_level()` 来自 0x25 轮询 (主循环 ~1s 一次),
                            # 按键到轮询之间的窗口里发的还是**旧档位**, 于是"有概率切换成功、
                            # 多数时候抽风"。
                            # 现在: 跟随模式只在 `_gear_sync_tick` 检测到换档时下发一次该档配置,
                            # 其余时间一个字节都不发, 设备自己管自己。
                            # 走到这里必然不是跟随模式 (条件里已排除), 档位用主机自己的意图
                            lvl = self._last_tec_sent
                            # ⚠️ 必须短等待: set_fixed_rpm 默认 wait_s=0.3, 而这里 0.4s 一轮,
                            # 0.3s 攥着设备锁 ⇒ 主循环 poll_report 抢不到锁, 0x06 上报被吞
                            # (2026-10-21 实测: 4s 窗口一个 0x06 都没收到)。
                            self._push_fixed(self._last_sent_rpm, lvl,
                                             src=getattr(self, '_cooling_src', None),
                                             wait_s=0.05, max_rx=1)
                            # ⚠️ 2026-10-24: 这里**不能**写 _last_host_0x24_ts。
                            # 保活是 0.4s 周期的**重发**, 不是"改主意"; 写了会让
                            # `_gear_sync_tick` 的回声闸 (`now - ts < 6`) 永久为真,
                            # 物理按键换档就再也检测不到了 (用户反馈"切换不了了")。
                            # 回声由 _gear_sync_tick 里的 same_as_sent 兜住。
                except Exception:
                    pass
                ticks += 1
                time.sleep(self.KEEPALIVE_S)

        self._ka_thread = threading.Thread(target=_loop, name='0x24-keepalive', daemon=True)
        self._ka_thread.start()

    def run(self):
        self.temps.start()
        self._start_keepalive()
        info_timer = 0.0
        while not self._stop:
            try:
                self._tick(info_timer)
                info_timer = getattr(self, '_info_timer', info_timer)
            except Exception as e:
                if getattr(self.device, 'unified', False) is True:
                    self.device.trace.error('worker_tick', e)
                try:
                    self.connectionChanged.emit(False, f'内部错误: {e} (已重试)')
                except Exception:
                    pass
                self.msleep(1000)
        self._finish_protocol_capture('cancelled','程序退出，保存已采集数据')
        try:
            self.stop_light_effects()
        except Exception:
            pass
        try:
            self.device.disconnect()
        except Exception:
            pass

    def _ensure_host_control(self):
        """控制源复核 (2026-10-24): 读 0x23 判断是否还在主机托管, 只有掉回自控才重申。

        旧实现每 10s **无条件盲发** 0x22=01 —— 既不知道控制权有没有被夺回, 又白白多一次
        写操作。0x23 是 0x22 的读回对 (真机判决实验: 0x22=01→0x23=1, =00→0x23=0, 改回→1)。
        读失败 (设备忙/瞬断) 时保守照发, 不能因为读不到就不管。
        """
        src = self.device.get_cooling_source()
        if src == 1:
            return                                  # 仍由主机托管, 什么都不用做
        self.device.mark_host_control()
        if src == 0:
            from .logbuf import LOGBUF
            LOGBUF.write('[连接] 控制源被设备夺回 (0x23=0), 已重新声明主机托管')

    def _push_temps(self):
        """1Hz 把温度推给界面。

        温度是**主机侧**数据, 与设备会话无关 —— 旧实现把 tempsChanged 放在 `_tick`
        的设备轮询之后, 而 `_tick` 在"未连接/暂停/图传中"都会提前 return, 结果:
          ① 启动后要等连接 + 首轮 poll_report 才显示温度 (实测 ~10s 都是 "--");
          ② 风扇没连时界面永远 "--", 可主机温度其实读得到 (2026-10-23 实测确认)。
        这里独立推送, 与设备状态解耦。
        """
        now = time.time()
        if now - getattr(self, '_last_temp_emit', 0.0) < 0.9:
            return
        self._last_temp_emit = now
        cpu_raw, gpu_raw = self.temps.snapshot()
        self.tempsChanged.emit(self._spike_filtered(cpu_raw, 'cpu'),
                               self._spike_filtered(gpu_raw, 'gpu'))

    def _tick(self, info_timer):
        if self._protocol_capture_cancel.is_set():
            with self._brb03_lock:
                pending_capture = self._protocol_capture_request is not None
                self._protocol_capture_request = None
            if pending_capture:
                self.protocolCaptureFinished.emit({'ok':False,'outcome':'cancelled','message':'采集尚未开始，已取消'})
            self._finish_protocol_capture('cancelled','连接切换或采集已停止，保存已有数据')
        if self._stop:
            return
        if getattr(self, '_disconnect_requested', False):
            self._disconnect_requested = False
            self.device.disconnect()
        self._push_temps()          # 温度先行: 不依赖设备是否连上
        # 手动断开: 暂停轮询与重连
        if self._paused:
            self.msleep(300)
            return
        # GUI 的重连/换通道请求
        if self._reconnect_req is not None:
            self.device.conn_type = self._reconnect_req
            self.config.conn_type = self._reconnect_req    # 通道切换持久化
            self.config.save()
            self._reconnect_req = None
            self.device.disconnect()
            self._last_sent_rpm = None
        if not self.device.connected:
            if not self._connect():
                if self._stop:
                    return
                # 配置通道上没有设备: 启动/重连失败同样做双向探测 (双通道识别)
                if self.config.auto_switch:
                    self._auto_switch_tick(time.time(), False)
                self.msleep(1500)
                return
        if getattr(self.device, 'model_id', '') == 'BRB03':
            self._tick_brb03()
            return
        # 手动图片上传: 在 worker 线程内独占执行 (~16.3s), 期间不轮询/不下发/不切换
        if self._upload_req is not None:
            path, fh, fv, fit, zoom, px, py = self._upload_req
            self._upload_req = None
            self._run_image_upload(path, fh, fv, fit, zoom, px, py)
            return
        # 屏图读回 (0.1.8): 独占执行 (~30-60s), 期间同样独占
        if getattr(self, '_read_req', False):
            self._read_req = False
            self._run_screen_read()
            return
        # 屏幕上屏队列: 串行执行 —— 未完成任务完成后再取下一个 (用户原则)
        if self._screen_queue and not self._uploading and self._upload_req is None:
            with self._screen_qlock:         # 消费与 GUI 侧 clear 竞争 (审计 G6)
                req = self._screen_queue.popleft() if self._screen_queue else None
            if req is not None:
                self._run_screen_upload(req)
                return
        # ⚠️ 2026-10-11 修复: 旧值 0.45 远短于设备**实际**上报周期 ⇒ 每轮 poll 约有
        # 1/3 概率整段漏掉上报, 返回 None 后被当成"瞬断"去走重连 + 自动切换探测
        # (假重连 / 假自动切换探测)。
        # **实测设备上报周期 = 1000ms**(每周期连发 2 帧, 帧间隔 ~1ms), 不是旧文档写的 500ms
        # —— 所以窗口必须 > 1 个周期; 取 1.1s 保证每轮都收到 (旧值 0.45/0.6 都必然漏)。
        # 物理按键档位配置写设备: 在 worker 线程执行 (GUI 线程直接写会卡 ~1.5s)
        if self._button_push_req:
            req, self._button_push_req = self._button_push_req, 0
            try:
                self.push_button_profiles(only=(0 if req < 0 else req))
            except Exception as e:
                from .logbuf import LOGBUF
                LOGBUF.write(f'[按键] 档位配置写设备失败: {e}')
        st = self.device.poll_report(1.1)
        if st is None:
            # 单次漏帧不判断: 连续 2 轮都收不到才认定"可能真断"(防假重连/假自动切换探测)
            self._miss_streak = getattr(self, '_miss_streak', 0) + 1
            if self._miss_streak < 2:
                return
            # 瞬断重连
            if self.device.connect(cancel_event=self._stop_event):
                self._miss_streak = 0
                self._last_sent_rpm = None   # 重连后强制重发当前目标 (防假成功残留, v3.61)
                return
            # 确认断线: 双向自动切换探测
            now2 = time.time()
            if self.config.auto_switch and now2 >= self._switch_cooldown_until \
                    and now2 - self._auto_probe_ts >= 3.0:
                self._auto_probe_ts = now2
                if self.device.conn_type == 'usb':
                    # 拔线: 探测蓝牙广播, 在则切蓝牙
                    from .transport_ble import scan_for_cooler
                    addr = asyncio.run(scan_for_cooler(4.0))
                    if addr:
                        self.device.ble_address = addr
                        self._switch_cooldown_until = now2 + 12
                        self.connectionChanged.emit(
                            False, 'USB 已断开, 发现蓝牙广播 —— 自动切换到蓝牙模式...')
                        self._reconnect_req = 'ble'
                        return
                else:
                    # 蓝牙断线: 探测 USB, 插线即切回有线
                    from .transport_usb import find_device
                    if find_device() is not None:
                        self._switch_cooldown_until = now2 + 12
                        self.connectionChanged.emit(
                            False, '检测到 USB 接入, 自动切换到有线模式...')
                        self._reconnect_req = 'usb'
                        return
            self.connectionChanged.emit(
                False, '蓝牙连接丢失 (重连中, 失败请长按配对键)' if self.device.conn_type == 'ble'
                else '设备连接丢失, 重连中...')
            return
        else:
            self._miss_streak = 0
            self._last_status = st
            self._last_status_ts = time.time()
            self.statusChanged.emit(st)

        cpu_raw, gpu_raw = self.temps.snapshot()
        # ⚠️ 显示 / 历史 / 屏幕推送用**仅尖峰过滤**的原始值; EMA 平滑只服务风扇控制。
        # 2026-10-17 用户反馈"CPU/GPU 温度都不准确": 旧版把平滑后的值同时用于显示, 温度一变
        # 界面读数就滞后真实值 (对比 AIDA64 自然觉得不准)。平滑的目的是防曲线抖动, 不该
        # 影响"我看到的温度是多少"。
        cpu, gpu = self._spike_filtered(cpu_raw, 'cpu'), self._spike_filtered(gpu_raw, 'gpu')
        cpu_ctl, gpu_ctl = self._process_temp(cpu_raw, 'cpu'), self._process_temp(gpu_raw, 'gpu')
        # tempsChanged 已在 _tick 开头 1Hz 推送 (见 _push_temps), 这里不再重复发。
        self._temp_hist.append((time.time(), cpu or gpu or 0))

        rpm_now = st.get('rpm', self._last_sent_rpm or 0) if st else (self._last_sent_rpm or 0)

        # 历史记录 (1Hz): (t, cpu温, gpu温, rpm, cpu功耗, gpu功耗)
        now = time.time()
        if now - self._last_hist_ts >= 1.0:
            self._last_hist_ts = now
            self.history.append((now, cpu, gpu, rpm_now,
                                 self.temps.cpu_power, self.temps.gpu_power))
            if len(self.history) % 5 == 0:
                self.historyChanged.emit()

        # 0x07 主机参数推送 (1Hz): 屏幕参数页的唯一数据源, 不推则参数页纯白
        if now - self._last_07_ts >= 1.0:
            self._last_07_ts = now
            self._push_host_info07(cpu, gpu)

        # ⚠️ 物理按键控制模式: **必须先读档再下发** —— 0x24 帧强制带档位, 若用上一轮的旧档位
        # 下发, 就会把用户刚按的档位覆盖回去 (2026-10-11 用户反馈"物理按钮切换还是被覆盖":
        # 旧顺序是 line300 先下发、line306 才读档, 于是按键永远追不上, 读到的也永远是主机
        # 自己改回去的档位)。跟随模式下每 tick 都读 (不再 4s 节流), 保证下发用的是新鲜档位。
        if self.config.button_follow_enabled:
            self._gear_sync_tick(now, force=True)
        # 转速闭环补偿 (loop 模式): 用刚收到的 0x06 实测值微调下发量
        self._update_rpm_trim(now)
        # 控制引擎
        self._scene_tick()                    # 包含关闭开关后的恢复，不直接改转速
        self._control_tick(cpu_ctl, gpu_ctl, now)   # 控制用平滑值 (显示用的是上面未平滑的)

        # 屏幕信息卡维持 (连接恢复 + 情境卡片决策)
        self._screen_tick(now, cpu, gpu)

        # 档位双向同步 (0x25 轮询: 散热器实体按钮 → 工具箱)
        self._gear_sync_tick(now)

        # USB / 蓝牙自动切换 (拔线切蓝牙, 插线切回 USB)
        if self.config.auto_switch:
            self._auto_switch_tick(now, st is not None)

        # 信息刷新 (15s)
        if now - info_timer > 15:
            self._info_timer = now
            try:
                self.emit_info()
            except Exception:
                pass
        self.msleep(60)

    # ============ 温度处理链 ============
    def _spike_filtered(self, raw: float, channel: str) -> float:
        """**仅尖峰过滤** (不做 EMA): 供显示 / 历史 / 屏幕推送使用。

        与 `_process_temp` 的分工:
        - `_process_temp` = 尖峰过滤 + EMA 平滑 → **风扇控制** (防曲线抖动)
        - `_spike_filtered` = 尖峰过滤 → **给人看的温度** (保持真实、不滞后)
        2026-10-17 用户反馈"温度不准": 旧版把 EMA 值也拿去显示, 温度变化时界面滞后。
        """
        st = self._temp_state.setdefault(channel + ':disp',
                                         {'last_raw': None, 'rejects': 0, 'last_ok': None})
        if not raw or raw <= 1:
            return st['last_ok'] or 0.0
        if self.config.spike_filter and st['last_raw'] is not None:
            if abs(raw - st['last_raw']) > 12.0:
                st['rejects'] = st.get('rejects', 0) + 1
                if st['rejects'] < 3:          # 连续 3 次才接受 (与 _process_temp 同规则)
                    return st['last_ok'] if st['last_ok'] is not None else raw
            else:
                st['rejects'] = 0
        st['last_raw'] = raw
        st['last_ok'] = raw
        return raw

    def _process_temp(self, raw: float, channel: str) -> float:
        """尖峰过滤 + EMA 平滑 (功能 #4)。每个通道独立状态, 无数据时保持自身上次值。"""
        st = self._temp_state.setdefault(channel, {'ema': None, 'last_raw': None})
        if not raw or raw <= 1:
            return st['ema'] if st['ema'] is not None else 0.0
        # 尖峰过滤: 与上次原始值偏差 > 12° 视为单次跳温丢弃。
        # 连续 3 次拒收后强制接受 —— 否则真实温升阶跃 (烤机/游戏启动) 会把基准永久
        # 冻结在旧值: 温度读数锁死、风扇永不升速, 直到温度回落旧值 ±12° (v3.47 审计 P0)。
        if self.config.spike_filter and st['last_raw'] is not None:
            if abs(raw - st['last_raw']) > 12.0:
                st['rejects'] = st.get('rejects', 0) + 1
                if st['rejects'] < 3:
                    return st['ema'] if st['ema'] is not None else raw
            else:
                st['rejects'] = 0
        st['last_raw'] = raw
        level = max(1, int(self.config.temp_smoothing or 1))
        alpha = 1.0 / level
        if st['ema'] is None:
            st['ema'] = raw
        else:
            st['ema'] += alpha * (raw - st['ema'])
        return st['ema']

    # ============ 控制引擎 ============
    def _control_tick(self, cpu: float, gpu: float, now: float):
        cfg = self.config
        temp = self._pick_temp(cpu, gpu)
        if temp is None or temp <= 1:
            return
        self._tec_tick(temp, now)   # 档位自动切换 (功能 #10)

        # --- 温度墙 (0.1.9): 过热保护, 优先级高于一切 (含智能启停) ---
        if cfg.temp_wall_enabled:
            wall = float(cfg.temp_wall_temp)
            if self._temp_wall_active:
                if temp < wall - 3.0:         # 滞回解除
                    self._temp_wall_active = False
                    self._last_sent_rpm = None  # 强制下一 tick 恢复正常控制
                    self._manual_until = 0.0    # 清手动保持窗, 防 4800 残留 (自检①)
                    from .logbuf import LOGBUF
                    LOGBUF.write(f'[温度墙] 已解除 ({temp:.0f}°C), 恢复正常控制')
                else:
                    self._apply_target(4800, now, 'tempwall')
                    return
            elif temp >= wall:
                self._temp_wall_active = True
                from .logbuf import LOGBUF
                LOGBUF.write(f'[温度墙] 触发 ({temp:.0f}°C ≥ {wall:.0f}°C), 拉满 4800 RPM')
                self._apply_target(4800, now, 'tempwall')
                return

        # --- 智能启停 (功能 #1): 迟滞门, 优先级最高 ---
        if cfg.start_stop_enabled:
            if self._ss_stopped:
                if temp > cfg.start_stop_on_above:
                    self._ss_stopped = False
                else:
                    self._apply_target(0, now, 'startstop')
                    return
            elif temp < cfg.start_stop_off_below:
                self._ss_stopped = True
                self._apply_target(0, now, 'startstop')
                return

        # --- 物理按键控制模式 (0.1.10): 档位归设备物理按键, 工具箱「跟随」---
        # 目标转速按**当前档位**的配置取: mode='fixed' 用该档 rpm; mode='curve' 用该档**自己**的曲线。
        # 优先级放在温度墙/智能启停之后 (那两者是过热保护与省电, 应压过档位选择)。
        if cfg.button_follow_enabled:
            lvl = self._dev_level()
            prof = self._button_profile(lvl)
            if prof.get('mode') == 'curve':
                target = self._curve_target(temp, curve=prof.get('curve'))
                if cfg.learning_enabled:
                    self._learning_tick(temp, now)
                if cfg.prediction_enabled:
                    target = self._prediction_boost(target, now)
                self._apply_target(target, now, 'button-curve')
            else:
                self._apply_target(int(prof.get('rpm') or 0), now, 'button-fixed')
            return

        # 情景只请求一次目标，经过温度墙、启停和物理按键模式之后才能落地。
        # 被温度墙暂缓的意图留到保护解除；保留原有的十秒手动保持语义。
        scene_rpm = getattr(self, '_scene_rpm_pending', None)
        if cfg.scene_enabled and scene_rpm is not None:
            self._apply_target(scene_rpm, now, 'scene')
            self._scene_rpm_pending = None
            self._manual_until = now + 10
            return

        # --- 手动模式: GUI 手动设定后的保持期内不动 ---
        if not cfg.curve_enabled:
            if getattr(self, '_curve_was_on', False):
                self._curve_was_on = False
                self._restore_pre_curve(now)   # 档位记忆: 恢复开启智能变频前的档位
                return
            if now < self._manual_until:
                return
            # 恢复配置的固定转速 (仅在未下发过或掉线重连后)
            if self._last_sent_rpm is None:
                self._apply_target(cfg.fixed_rpm, now, 'manual')
            return

        # --- 智能变频曲线 ---
        if not getattr(self, '_curve_was_on', False):
            # 开启曲线瞬间记住当前手动转速 (档位记忆), 关闭后恢复
            self._curve_was_on = True
            self._pre_curve_rpm = self._last_sent_rpm or cfg.fixed_rpm or 0
            cfg.pre_curve_rpm = self._pre_curve_rpm
            cfg.save()
        if now < self._manual_until:         # 手动保持窗在曲线模式同样生效 (审计 G2)
            return
        target = self._curve_target(temp)
        # --- 自适应学习 (功能 #2) ---
        if cfg.learning_enabled:
            self._learning_tick(temp, now)
        # --- 温升预判 (功能 #9) ---
        if cfg.prediction_enabled:
            target = self._prediction_boost(target, now)
        self._apply_target(target, now, 'curve')

    def _pick_temp(self, cpu, gpu) -> float | None:
        src = self.config.curve_source
        if src == 'cpu':
            return cpu if cpu > 1 else None
        if src == 'gpu':
            return gpu if gpu > 1 else None
        cands = [t for t in (cpu, gpu) if t and t > 1]
        return max(cands) if cands else None

    def _curve_target(self, temp: float, curve=None) -> int:
        """按曲线锚点插值出目标 RPM, 含学习偏移。
        curve=None 用全局曲线; 物理按键控制模式传**该档自己的曲线**。"""
        pts = sorted((float(t), float(r)) for t, r in (curve or self.config.curve)) or [(40, 1000)]
        # 学习偏移 (按温度换算到锚点区间)
        offsets = self.config.learning_offsets or []
        lo, hi = pts[0][0], pts[-1][0]
        t = max(lo, min(hi, temp))
        target = pts[-1][1]
        for (t0, r0), (t1, r1) in zip(pts, pts[1:]):
            if t0 <= t <= t1:
                target = r0 + (r1 - r0) * (t - t0) / max(t1 - t0, 0.1)
                break
        if offsets:
            # 找当前温度两侧锚点的偏移做线性插值
            idx = min(range(len(TEMPS_ANCHORS)),
                      key=lambda i: abs(TEMPS_ANCHORS[i] - t))
            off = 0.0
            if 0 <= idx < len(offsets):
                off = offsets[idx]
            target = target * (1 + off / 100.0)
        return int(max(0, min(MAX_RPM, target)))

    def _dev_level(self) -> int:
        """设备当前档位 (物理按键决定; 每 4s 轮询 0x25 更新)。未知/越界时保守取 1。"""
        lvl = getattr(self, '_last_dev_level', None)
        return lvl if isinstance(lvl, int) and 1 <= lvl <= 4 else 1

    def _button_profile(self, level: int) -> dict:
        """取某档 (1-4) 在物理按键控制模式下的配置; 越界/缺失时回落到固定转速。"""
        profs = getattr(self.config, 'button_profiles', None) or []
        p = profs[level - 1] if 1 <= level <= len(profs) else None
        if not isinstance(p, dict):
            return {'mode': 'fixed', 'rpm': int(self.config.fixed_rpm or 1200), 'curve': []}
        return p

    def _apply_target(self, rpm: int, now: float, source: str):
        hyst = max(20, int(self.config.curve_hysteresis or 80))
        if self.config.button_follow_enabled:
            # 物理按键控制模式: **档位归设备**, 这里只能原样回读的档位, 绝不按转速反推
            # (旧逻辑 `rpm>=3800→L4` 正是覆盖按键的根源)。
            level = self._dev_level()
            # ⚠️ 2026-10-24 (用户实拍视频 "被一直下发数据覆盖"): 档位没对齐时**一律不发**。
            # 场景: 用户按下 L2, 设备已是 L2, 但我们上次下发记的还是 L1 —— 此时若因为曲线
            # 目标变化而发一帧 (新转速 + 旧档位), 等于把 L2 又改回 L1。
            # 交给 `_gear_sync_tick` 先确认换档、算出该档配置, 之后 `_last_tec_sent` 与设备
            # 档位对齐, 才允许继续下发。
            # 0 = 尚未下发过 (初值), 不能拿它当"档位不一致"
            if self._last_tec_sent and level != self._last_tec_sent:
                return
            # 档位信息不新鲜时也不发: 0x25 轮询约 1s 一次, 按键按下到下次轮询之间
            # `_dev_level()` 还是旧值 —— 此时发帧 = 用旧档位覆盖刚按下的档位。
            if now - getattr(self, '_last_0x25_poll', 0) > 2.0:
                return
        elif self.config.tec_auto_enabled:
            level = self._tec_level
        elif rpm >= 3800:
            level = 4
        elif rpm >= 3000:
            level = 3
        elif rpm >= 2400:
            level = 2
        else:
            level = 1
        # 档位映射 (v3.35): 手动模式按转速渐进 L1→L4 (散热器屏 FAN LV 平滑跟随)
        # 5s 周期重发: 普通模式用来防止目标被设备夺回。
        # ⚠️ 跟随物理按键模式下必须关掉 —— 周期性 0x24 会把设备刚按下的档位覆盖回去
        # (用户实拍视频: "用物理按钮切换时会被一直下发数据覆盖, 有概率才成功")。
        # 跟随模式改为纯事件驱动: 只有 _gear_sync_tick 检测到换档才下发该档配置。
        due = (not self.config.button_follow_enabled) and (now - self._last_send_ts > 5.0)
        # 停转 (rpm=0) 只在切换瞬间立即下发, 之后靠 due 5s 保活一次, 不再每 tick 重发 (审计 G1)
        stop_now = rpm == 0 and self._last_sent_rpm != 0
        # 「改主意」= 目标/档位真的变了 (区别于 due 的周期性重发)
        # ⚠️ 2026-10-24: 回声时间戳只能在这里置位。旧实现连**周期重发**也记账, 而 0x24 保活
        # 每 0.4s 一轮 ⇒ `_last_host_0x24_ts` 永远是新的, `_gear_sync_tick` 的
        # `now - ts < 6` 回声闸永久为真 ⇒ **物理按键换档从此再没被检测到**
        # (用户反馈"切换不了了/抽风"; 日志里只剩启动时那一次 L1, 之后 7 分钟空白)。
        intent_changed = (self._last_sent_rpm is None or stop_now
                          or abs(rpm - self._last_sent_rpm) >= hyst
                          or (self.config.tec_auto_enabled and level != self._last_tec_sent))
        if intent_changed or due:
            self._push_fixed(rpm, level, src=getattr(self, '_cooling_src', None))
            if intent_changed:
                self._last_host_0x24_ts = time.time()   # 主机"改主意"才记账 (区分设备按钮)
            self._last_sent_rpm = rpm
            self._last_send_ts = now
            self._last_tec_sent = level

    def _restore_pre_curve(self, now: float):
        """档位记忆 (v3.52): 关闭智能变频 → 恢复开启前记住的手动转速/档位。"""
        from .logbuf import LOGBUF
        mem = max(0, min(4800, int(getattr(self, '_pre_curve_rpm', 0)
                                or self.config.fixed_rpm or 0)))
        level = 4 if mem >= 3800 else 3 if mem >= 3000 else 2 if mem >= 2400 else 1
        self.config.fixed_rpm = mem
        self.config.save()
        if not self.device.connected:
            # 断线/未连接: _send 会静默吞掉下发, 记"已恢复"是假成功 ——
            # 置 None 让引擎重连后按 fixed_rpm 自动重发 (v3.61 修复)
            self._last_sent_rpm = None
            LOGBUF.write(f'[档位] 设备未连接, 已记忆目标 {mem} RPM (L{level}) —— 重连后自动恢复')
            return
        try:
            self._push_fixed(mem, level, src=getattr(self, '_cooling_src', None))
            self._last_sent_rpm = mem
            self._last_tec_sent = level
            self._last_host_0x24_ts = now
            self._last_send_ts = now
            self.deviceGearChanged.emit(level, mem)   # GUI 同步 (日志/托盘/标签)
            LOGBUF.write(f'[档位] 已退出智能变频, 恢复之前的档位: {mem} RPM (L{level})')
        except Exception as e:
            LOGBUF.write(f'[档位] 恢复失败: {e!r} —— 引擎将按 fixed_rpm 重发')
            self._last_sent_rpm = None

    # ============ 档位自动切换 (功能 #10) ============
    def _tec_tick(self, temp: float, now: float):
        """风扇档位随温度自动升/降档 (进入阈值 + 回落滞回)。
        档位与风扇目标转速合并到同一帧下发, 三种控制模式通用。"""
        cfg = self.config
        if cfg.button_follow_enabled:
            # 物理按键控制模式: **档位归设备物理按键**, 不做任何自动化 (否则与按键打架)
            return
        if not cfg.tec_auto_enabled:
            self._tec_level = 1
            return
        thr = sorted(cfg.tec_thresholds or [55, 65, 75]) + [999]
        entry = {1: 0, 2: thr[0], 3: thr[1], 4: thr[2]}
        lvl = self._tec_level
        while lvl < 4 and temp >= entry[lvl + 1]:          # 升档: 立即
            lvl += 1
        while lvl > 1 and temp < entry[lvl] - cfg.tec_hysteresis:   # 降档: 滞回
            lvl -= 1
        if lvl != self._tec_level:
            self._tec_level = lvl
            self._last_tec_change_ts = now   # 换档 = 设备写曲线 flash; 屏幕上屏需避让
            rpm_now = self._last_sent_rpm or cfg.fixed_rpm or 0
            try:
                self._push_fixed(rpm_now, lvl, src=getattr(self, '_cooling_src', None))
                self._last_tec_sent = lvl
                self._last_host_0x24_ts = now   # 主机直发换档, 防 0x25 轮询误判成设备按钮 (审计 G5)
            except Exception as e:
                from .logbuf import LOGBUF
                LOGBUF.write(f'[档位] 下发失败: {e}')
                return
            from .logbuf import LOGBUF
            LOGBUF.write(f'[档位] → L{lvl} ({temp:.0f}°C)')

    # ============ 自适应学习 (功能 #2) ============
    def _learning_tick(self, temp: float, now: float):
        cfg = self.config
        if now - self._last_learn_ts < 60:
            return
        steady = (self._learn_prev_temp is not None and
                  abs(temp - self._learn_prev_temp) < 2.0)
        self._learn_prev_temp = temp
        self._last_learn_ts = now
        if not steady:
            return
        err = temp - cfg.learning_target
        if abs(err) < 1.5:
            return
        offsets = cfg.learning_offsets or [0.0] * len(TEMPS_ANCHORS)
        while len(offsets) < len(TEMPS_ANCHORS):
            offsets.append(0.0)
        idx = min(range(len(TEMPS_ANCHORS)), key=lambda i: abs(TEMPS_ANCHORS[i] - temp))
        step = 1.0 if err > 0 else -1.0
        # 倾向约束
        if cfg.learning_bias == 'cooling' and step < 0:
            return
        if cfg.learning_bias == 'quiet' and step > 0:
            return
        # 误差越大步长越大
        step *= 1 if abs(err) < 4 else 2
        for d_i, w in ((0, 1.0), (-1, 0.5), (1, 0.5)):
            i = idx + d_i
            if 0 <= i < len(offsets):
                offsets[i] = max(-20.0, min(20.0, offsets[i] + step * w))
        cfg.learning_offsets = offsets
        cfg.save()

    def reset_learning(self):
        self.config.learning_offsets = []
        self.config.save()

    # ============ 温升预判 (功能 #9) ============
    def _prediction_boost(self, target: int, now: float) -> int:
        h = [x for x in self._temp_hist if now - x[0] <= 45]
        if len(h) < 20:
            return target
        dt = h[-1][1] - h[0][1]
        span = h[-1][0] - h[0][0]
        if span <= 0:
            return target
        slope = dt / span                     # °C/s
        if slope > 0.04:                      # ≈2.4°C/分钟以上
            boost_pct = min(15.0, slope * 260)
            target = int(min(MAX_RPM, target * (1 + boost_pct / 100.0)))
        return target

    # ============ 0x07 主机参数推送 (屏幕参数页数据源) ============
    def _host_info_entries(self, cpu: float, gpu: float):
        """构造 0x07 的 7 项 (ID, 值) —— 参数页推送与图片上传尾部心跳共用。

        **ID 语义 2026-10-06 定案 (采纳 FanControlPortable/PIut02 的 DLL 静态
        分析表, 与 cap6 实测值全部吻合)**:
          ID00=CPU温 ID01=GPU温 ID02=CPU负载% ID03=GPU负载% ID04=风扇转速
          (设备本地, 官方不推) ID05=磁盘占用率%(系统盘空间) ID06=内存占用率%
          ID07=时间 (时*60+分, 屏幕按 值/60:值%60 渲染)。
        旧表 (02=GPU 功/负载, 03=磁盘, 05=恒74, 06=GPU 热点) 系误判, 作废。
        历史记录: 03=GPU 负载 (v3.2 抓包 0-13=待机), 06=内存 (cap6 50-54 恒), 均吻合。"""
        tp = self.temps
        lt = time.localtime()
        gt = int(round(gpu)) if gpu and gpu > 1 else 0
        return [
            (0x00, int(round(cpu)) if cpu and cpu > 1 else 0),
            (0x01, gt),                                # GPU 温度
            (0x02, int(round(tp.cpu_load)) if tp.cpu_load is not None else 0),   # CPU 负载%
            (0x03, int(round(tp.gpu_load)) if tp.gpu_load is not None else 0),   # GPU 负载%
            (0x05, int(tp._disk_percent() or 0)),      # 磁盘占用率% (系统盘空间)
            (0x06, int(round(tp._ram_percent() or 0))),  # 内存占用率%
            (0x07, lt.tm_hour * 60 + lt.tm_min),
        ]

    # ---- 物理按键控制模式 (0.1.10) ----
    def request_button_push(self, level: int = 0):
        """GUI 请求把按键档位配置写进设备 —— **只置标志**, 由 worker 线程在下一 tick 执行。

        ⚠️ 不能在 GUI 线程直接写: 每档一次 USB 事务 (wait 0.3s) + 间隔, 4 档约 1.5s,
        会明显卡界面 (2026-10-11 实测反馈)。level=1-4 只写该档, 其他值/0 = 全 4 档。
        """
        lvl = int(level or 0)
        self._button_push_req = lvl if 1 <= lvl <= 4 else -1      # -1 = 全 4 档

    def push_button_profiles(self, only: int = 0) -> int:
        """把档位的**固定转速**配置写进设备档位槽 (0x24 带 level)。`only`=0 写全 4 档。

        写进去之后 **不开工具箱时设备自己也能按每档的固定转速工作**。返回成功写入的档位数。

        ⚠️ `mode='curve'` (智能变频) 的档位**跳过不写**: 它的目标转速由**主机**按该档曲线
        实时算 (设备读不到 CPU/GPU 温度), 设备侧那一档保持自己的出厂行为即可 ——
        同时也彻底避开了"往设备 flash 写曲线"的风险 (非法锚点会导致开机循环)。
        """
        from .logbuf import LOGBUF
        if not self.device.connected:
            return 0
        src = getattr(self, '_cooling_src', None)
        levels = [int(only)] if 1 <= int(only or 0) <= 4 else [1, 2, 3, 4]
        ok = skipped = 0
        for lvl in levels:
            prof = self._button_profile(lvl)
            if prof.get('mode') == 'curve':
                skipped += 1
                continue
            try:
                self._push_fixed(int(prof.get('rpm') or 0), lvl, src=src)
                ok += 1
            except Exception as e:
                LOGBUF.write(f'[按键] L{lvl} 固定转速写入设备失败 (已跳过): {e}')
            time.sleep(0.08)
        LOGBUF.write(f'[按键] 固定转速已写入设备档位槽: {ok}/{len(levels)} 档'
                     + (f'（{skipped} 档为智能变频, 由主机实时驱动, 未写设备）' if skipped else '')
                     + ('；不开工具箱设备也能保持' if ok else ''))
        # ⚠️ 2026-10-24: 写槽用的是**带 level 的 0x24**, 每写一档就把设备切到那一档。
        # 写完全 4 档后设备会停在 L4 —— 用户只是改了个配置, 档位却被改掉了。
        # 这里把设备恢复到当前档位 (跟随模式下尤其重要: 档位归设备, 不能被写槽带跑)。
        if ok:
            try:
                cur = self._dev_level()
                prof = self._button_profile(cur)
                if prof.get('mode') == 'curve':
                    self._last_sent_rpm = None      # 交给引擎按该档曲线重发
                else:
                    self._push_fixed(int(prof.get('rpm') or 0), cur, src=src)
                    self._last_sent_rpm = int(prof.get('rpm') or 0)
                    self._last_tec_sent = cur
                    self._last_host_0x24_ts = time.time()
                LOGBUF.write(f'[按键] 写槽后已恢复到当前档位 L{cur}')
            except Exception as e:
                self._last_sent_rpm = None
                LOGBUF.write(f'[按键] 写槽后恢复档位失败 (交引擎重发): {e}')
        return ok

    def read_device_button_profiles(self) -> int:
        """从设备读回 4 档**曲线槽** (0x26 form=1) 作为按键模式的初始配置。

        设备出厂时四档曲线各不相同 (LV1 低噪 → LV4 超频, 实测逐档递增), 而配置默认值是
        四档都 1200 固定 ⇒ 直接开启会把出厂差异压平。先点这个按钮读回, 初始配置就等于
        设备原生行为, 再按需微调。返回成功读取的档位数。
        """
        from .logbuf import LOGBUF
        if not self.device.connected:
            return 0
        ok = 0
        for lvl in range(1, 5):
            pts = None
            try:
                for c, x in self.device._send(protocol.get_any_cooling(lvl, 1),
                                              wait_s=0.4, max_rx=4):
                    if c == 0x26 and len(x) >= 16:      # [src][form][level] + 4×[t][rpm16]
                        pts = [(x[3 + i * 3], x[4 + i * 3] | (x[5 + i * 3] << 8))
                               for i in range(4)]
                        break
            except Exception as e:
                LOGBUF.write(f'[按键] 读 L{lvl} 曲线槽失败: {e}')
            if pts:
                old = self._button_profile(lvl)
                self.config.button_profiles[lvl - 1] = {
                    'mode': 'curve',
                    'rpm': int(old.get('rpm') or 1200),
                    'curve': [list(p) for p in pts],
                }
                ok += 1
            time.sleep(0.08)
        if ok:
            self.config.save()
        LOGBUF.write(f'[按键] 已从设备读回 {ok}/4 档曲线作为初始配置'
                     + ('（= 设备出厂行为, 可在此基础上微调）' if ok == 4 else '（部分失败）'))
        return ok

    def push_device_switches(self):
        """下发设备端开关向量 (0x02: 智能启停 + 通电自启) 并 0x03 回读确认,
        结果经 deviceSwitchesChanged 信号刷新 UI。"""
        if getattr(self.device, 'model_id', '') == 'BRB03': return
        from .logbuf import LOGBUF
        cfg = self.config
        res = self.device.set_on_off_vector(
            bool(getattr(cfg, 'device_smart_startstop', False)),
            bool(getattr(cfg, 'device_power_on', True)))
        if res:
            LOGBUF.write(f"[设备] 开关向量已生效: 智能启停={'开' if res['smart_startstop'] else '关'} "
                         f"通电自启={'开' if res['power_on'] else '关'} (回读确认)")
            self.deviceSwitchesChanged.emit(res)
        else:
            LOGBUF.write('[设备] 开关向量写入/回读失败 (设备未就绪?)')

    def set_device_switches(self, smart_startstop: bool, power_on: bool):
        """UI 设置设备端开关: 保存偏好 + 立即下发。"""
        from .logbuf import LOGBUF
        cfg = self.config
        cfg.device_smart_startstop = bool(smart_startstop)
        cfg.device_power_on = bool(power_on)
        cfg.save()
        self.push_device_switches()

    # ---- 灯效联动流 (0.1.8): 音频同步 0x15 / 响应按键 0x16 ----
    def apply_light_mode_effects(self, mode: int):
        """按灯效模式起停联动流: 音频同步 (槽位 7) → 0x15 电平推送;
        响应 (槽位 6) → 0x16 按键事件。其他模式两者皆停。"""
        from .protocol import RGB_MODE_AUDIO, RGB_MODE_REACTIVE
        if mode == RGB_MODE_AUDIO:
            self._stop_keypress()
            self._start_audio()
        elif mode == RGB_MODE_REACTIVE:
            self._stop_audio()
            self._start_keypress()
        else:
            self._stop_audio()
            self._stop_keypress()

    def _start_audio(self):
        from .logbuf import LOGBUF
        if self._audio_pusher is not None:
            return
        from .audio_sync import AudioLevelPusher

        def cb(level):
            if self.device.connected and not self._uploading:
                self.device._send(protocol.build_frame(0x15, bytes([level & 0xFF])))

        self._audio_pusher = AudioLevelPusher(
            cb, log=lambda s: LOGBUF.write(s),
            sensitivity=getattr(self.config, 'audio_sens', 'medium'))
        self._audio_pusher.start()
        LOGBUF.write('[灯效] 音频同步电平推送已启动 (0x15)')

    def set_audio_sensitivity(self, name: str):
        """参数页改灵敏度: 落配置 + 运行中的推送器立即生效。"""
        self.config.audio_sens = str(name or 'medium').lower()
        self.config.save()
        if self._audio_pusher is not None:
            self._audio_pusher.set_sensitivity(self.config.audio_sens)

    def _stop_audio(self):
        if self._audio_pusher is not None:
            self._audio_pusher.stop()
            self._audio_pusher = None
            from .logbuf import LOGBUF
            LOGBUF.write('[灯效] 音频同步电平推送已停止')

    def _start_keypress(self):
        from .logbuf import LOGBUF
        if self._keypress_pusher is not None:
            return
        from .keypress_sync import KeyPressPusher

        def cb():
            if self.device.connected and not self._uploading:
                self.device._send(protocol.build_frame(0x16))

        self._keypress_pusher = KeyPressPusher(cb, log=lambda s: LOGBUF.write(s))
        self._keypress_pusher.start()
        LOGBUF.write('[灯效] 按键事件推送已启动 (0x16, 响应灯效)')

    def _stop_keypress(self):
        if self._keypress_pusher is not None:
            self._keypress_pusher.stop()
            self._keypress_pusher = None
            from .logbuf import LOGBUF
            LOGBUF.write('[灯效] 按键事件推送已停止')

    def stop_light_effects(self):
        """断开/退出时停止全部联动流。"""
        self._stop_audio()
        self._stop_keypress()

    def send_param_page_config(self):
        """下发 0xC2 SetLcdShowPos (参数页三格显示配置), 等 ACK, 再读 0xC3 回读校验。
        时机: 用户在设置里修改后 + 每次连接成功后 (设备端无掉电保存证据,
        官方每次会话开场也会重推配置类命令)。
        0xC3 = 0xC2 的读回对 (固件 FUN_1b496 从 0x18860+1 拷 15B 实证) —— 写后回读,
        **只比 id** (读回几何由设备侧重算, 与写帧默认几何 10/143/276 不同, 勿逐字节比)。"""
        from .logbuf import LOGBUF
        try:
            ids = [int(i) for i in (getattr(self.config, 'param_page_ids', None) or [0, 1, 7])][:3]
            f = protocol.set_lcd_show_pos(ids)
            acks = self.device._send(f)
            ok = any(c == 0xC2 for c, _ in acks)
            msg = (f'[参数页] 显示配置已下发 (id={ids}) '
                   + ('设备已确认 ✓' if ok else '未收到 ACK (设备可能未就绪)'))
            try:
                rb = self.device.get_lcd_show_pos()
            except Exception:
                rb = None
            if rb is not None:
                rb_ids = [it[0] for it in rb['items']]
                match = rb_ids[:len(ids)] == ids
                msg += f'; 0xC3 回读 id={rb_ids} ' + ('一致 ✓' if match else '不一致 ⚠')
            else:
                msg += '; 0xC3 回读无应答'
            LOGBUF.write(msg)
        except Exception as e:
            LOGBUF.write(f'[参数页] 配置下发失败: {e}')

    def read_param_page_layout(self):
        """读设备当前参数页布局 (0xC3 = 0xC2 的读回对; GUI 对话框用, 阻塞 ~0.5s)。
        → {'pos','count','items':[(id,x,y)]} 或 None (未连接/无应答)。"""
        try:
            return self.device.get_lcd_show_pos()
        except Exception:
            return None

    def _push_host_info07(self, cpu: float, gpu: float):
        """屏幕参数页推送 (1Hz), 格式/ID 语义见 protocol.build_host_info。"""
        self.device.push_host_info(self._host_info_entries(cpu, gpu))

    def _live_heartbeats(self):
        """图片上传尾部 16 条 0x07 心跳 (生产路径: 用实时主机参数, 非 cap8 实录)。"""
        cpu_raw, gpu_raw = self.temps.snapshot()
        frame = protocol.build_host_info(self._host_info_entries(cpu_raw, gpu_raw))
        return [frame] * 16

    # ============ 屏幕图片上传 ============
    def start_image_upload(self, path: str, flip_h: bool = False, flip_v: bool = False,
                           fit: str = 'stretch', zoom: int = 100,
                           pan_x: int = 0, pan_y: int = 0):
        """请求上传图片到屏幕 (GUI 调用, 立即返回; 实际在 worker 线程内执行)。

        手动上传优先于自动信息卡: 清掉待执行的自动上屏请求; 成功后模式转 custom。

        ⚠️ 2026-10-11 修复 (GitHub issue #1): 本方法此前在元组里引用了**未定义**的
        zoom/pan_x/pan_y ⇒ 一调用就抛 NameError, 而 GUI 已置 _busy=True ⇒ **上传按钮
        永久卡死**。zoom/pan 现作为正式参数传入 (预览与上传同源, 兑现 v0.1.9 承诺)。
        """
        if getattr(self.device, 'model_id', '') == 'BRB03':
            self.uploadFinished.emit({'ok': False, 'error': '黑鲨风神 BRB03 没有屏幕'})
            return
        self._upload_cancel.clear()
        with self._screen_qlock:             # 队列操作持锁 (审计 G6)
            self._screen_queue.clear()       # 手动图片优先: 清掉待执行的自动上屏
        self._upload_req = (path, flip_h, flip_v, fit,
                            int(zoom or 100), int(pan_x or 0), int(pan_y or 0))
        self._screen_cancel.clear()   # 新上传不应继承上一次取消的残留状态

    def cancel_image_upload(self):
        """请求取消正在进行的上传 (手动/自动上屏一律生效, 尽力而为)。"""
        self._upload_cancel.set()
        self._screen_cancel.set()

    @property
    def uploading(self) -> bool:
        return self._uploading

    @property
    def screen_active(self) -> bool:
        """手动/自动上屏任一在执行或排队 (GUI 忙态判定, 防误复位/重复排队)。"""
        return (self._uploading or self._upload_req is not None
                or bool(self._screen_queue))

    def start_screen_read(self) -> bool:
        """请求读回当前屏图 (0xC7/0xC8, 约几十秒); 返回 False = 忙/未连接。"""
        if self._uploading or self._upload_req is not None or self._read_req:
            return False
        if getattr(self.device, 'model_id', '') == 'BRB03': return False
        if not self.device.connected or self.device.conn_type != 'usb':
            return False
        self._read_req = True
        return True

    def _run_screen_read(self):
        """worker 线程内独占执行屏图读回; 结束后恢复引擎 (同上传路径)。"""
        import datetime
        from .logbuf import LOGBUF
        LOGBUF.write('[屏幕] 开始读回当前屏图 (0xC7/0xC8, 约几十秒)...')
        self._uploading = True
        try:
            res = self.device.read_screen_image(
                progress_cb=lambda s, t: self.uploadProgress.emit(s, t),
                cancel_event=self._upload_cancel)
        except Exception as e:
            import traceback
            traceback.print_exc()
            res = {'ok': False, 'reason': f'异常: {e}', 'canvas': None,
                   'frames': 0, 'elapsed_ms': 0.0, 'canceled': False}
        finally:
            self._uploading = False
            self._upload_cancel.clear()
            self._screen_cancel.clear()
            self._last_sent_rpm = None
            self._last_07_ts = 0.0
        saved_path = ''
        if res.get('ok') and res.get('canvas'):
            try:
                out_dir = os.path.join(os.path.expanduser('~'), 'Pictures', 'Alp工具箱')
                os.makedirs(out_dir, exist_ok=True)
                saved_path = os.path.join(
                    out_dir, f'screen_{datetime.datetime.now():%Y%m%d_%H%M%S}.png')
                from .screen_upload import qimage_to_rgb565_be  # noqa: F401  (确认模块可用)
                self._save_canvas_png(res['canvas'], saved_path)
                LOGBUF.write(f'[屏幕] 屏图已备份: {saved_path}')
            except Exception as e:
                LOGBUF.write(f'[屏幕] PNG 落盘失败: {e}')
        LOGBUF.write(f'[屏幕] 读回结束: {res.get("reason", "")} '
                     f'({res.get("frames", 0)} 帧)')
        res = dict(res, saved_path=saved_path)
        self.uploadProgress.emit(2096, 2096)
        self.screenReadFinished.emit(res)

    def _save_canvas_png(self, canvas: bytes, path: str):
        """121,552B RGB565BE 画布 → PNG (RGB565BE→RGB32 逐像素)。"""
        from PySide6.QtGui import QImage, QPixmap
        import array
        W, H = 428, 142
        a = array.array('H', canvas)
        a.byteswap()                          # BE → LE
        buf = a.tobytes()                     # 保活至 copy (悬挂指针教训)
        img = QImage(buf, W, H, W * 2, QImage.Format_RGB16).copy()
        img.save(path)

    def _run_image_upload(self, path, flip_h, flip_v, fit,
                          zoom: int = 100, pan_x: int = 0, pan_y: int = 0):
        """在 worker 线程内独占执行上传; 结束/失败/取消后一律恢复引擎。

        zoom/pan (0.1.10, GitHub issue #1): 「缩放与位置」的值随请求传入,
        保证**预览与上传同源** (此前签名漏了这三个参数导致 NameError 卡死上传)。"""
        from .logbuf import LOGBUF
        if self.device.conn_type != 'usb':   # 红线 (审计 G13): 图片上传仅支持 USB
            LOGBUF.write('[屏幕] 上传拒绝: 图片上传仅支持 USB 通道')
            self.uploadFinished.emit(self.device._upload_fail('图片上传仅支持 USB'))
            return
        LOGBUF.write(f'[屏幕] 开始上传图片: {path} (翻转 H={flip_h} V={flip_v} '
                     f'fit={fit} zoom={zoom}% pan=({pan_x},{pan_y}))')
        self._uploading = True

        base_ms = 4.0 if path.lower().endswith('.bin') else None   # 历史画布 = 预验证, 走 4ms 快传

        def _once(slow=False):
            """上传一次 —— **固定节拍模式**。

            2026-10-24 实机定案: 0xC6 流控模式在本设备上不可用。设备会在传到任意位置
            (实测 333/948/953/992/1077/1376 块) 突然停止回 C6, 而流控必须等 C6 才能发
            下一块 ⇒ 每次都在半途死等, 一次都没成功过。节拍模式不等应答, 同一台机器上
            连续 3 次成功 (19~21s/张)。⇒ 删除「稳定模式」, 一律节拍。
            slow=True: 失败重传用, 拉长块间隔以降低 0x0C 级联概率 (不再切流控)。"""
            try:
                return self.device.upload_image(
                    path, heartbeats=self._live_heartbeats(),
                    progress_cb=lambda s, t: self.uploadProgress.emit(s, t),
                    cancel_event=self._upload_cancel, flip_h=flip_h, flip_v=flip_v, fit=fit,
                    zoom=zoom, pan_x=pan_x, pan_y=pan_y,
                    base_ms=(9.0 if slow else base_ms), flow_control=False)
            except Exception as e:
                import traceback
                tb = traceback.format_exc()
                traceback.print_exc()
                LOGBUF.write(f'[屏幕] 上传异常: {e} | ' + tb)
                return {'ok': False, 'reason': f'异常: {e}', 'c6_total': 0, 'c6_bad': 0,
                        'first_bad': None, 'status_hist': {}, 'c4_ack_ms': 0.0,
                        'elapsed_ms': 0.0, 'canceled': False, 'sent': 0}
        try:
            res = _once()
            # 整流重传兜底 (2026-10-06 诊断包案): 页边界 0x0C 级联失败后重传即愈
            # (8 次上传 4 败, 手动重传全部成功)。只重传 1 次防循环; 取消/握手失败不重传。
            # 2026-10-24: 重传不再切 0xC6 流控 (该模式在本设备必卡死), 改为**放慢节拍**。
            if not res.get('ok') and not res.get('canceled') and res.get('c6_bad', 0) > 0:
                LOGBUF.write(f'[屏幕] 首次上传失败 ({res.get("c6_bad", 0)} 非00) —— '
                             f'自动重传一次 (节拍放慢到 9ms/块)')
                res = _once(slow=True)
        finally:
            self._uploading = False
            self._upload_cancel.clear()
            self._screen_cancel.clear()   # 取消按钮双事件置位, 两个都要清 (否则自动上屏永久秒取消)
            # 恢复引擎: 强制重发当前转速 (0x07 补推挪到下方按结果决定, 见 issue #1 第三点)
            self._last_sent_rpm = None
        self.last_upload_kind = 'manual'
        LOGBUF.write(f'[屏幕] 上传结束: {res.get("reason", "")} '
                     f'(C6={res.get("c6_total", 0)} 非00={res.get("c6_bad", 0)})')
        if res.get('ok') and not res.get('canceled'):
            # 用户手动上传成功 → 切到自定义图片模式并持久化 (信息卡不再自动覆盖)
            # ⚠️ 0x07 抑制 (issue #1 第三点): 1Hz 的 0x07 参数推送会让设备**强制刷新屏幕图层**,
            # 把刚传好的图片顶回参数页 → 用户看到"图片无法常驻, 和参数卡反复争抢"。
            # 成功时把 _last_07_ts 顶到当前时刻 (本 tick 的 1Hz 判断不再触发补推),
            # 设备停留在用户图片上; 只有失败/取消时才立即补推 0x07 恢复参数页。
            self.config.screen_mode = 'custom'
            self._last_07_ts = time.time()
            try:                                    # 磨损计数 (0.1.9)
                self.config.screen_upload_count = int(getattr(self.config, 'screen_upload_count', 0)) + 1
                self.uploadCountChanged.emit(self.config.screen_upload_count)
            except Exception:
                pass
            self.config.save()
        else:
            self._last_07_ts = 0.0
        self.uploadFinished.emit(res)

    # ============ 屏幕信息卡 (v3.21: 默认卡 / 自定义图片) ============
    def restore_info_card(self):
        """GUI「恢复信息卡」: 切回 card 模式; 已连接 (USB) 时立即上当日卡。"""
        self.config.screen_mode = 'card'
        self.config.save()
        self._screen_cancel.clear()
        if (self.device.connected and self.device.conn_type == 'usb'
                and not self._uploading and self._upload_req is None):
            today = time.strftime('%Y-%m-%d')
            req = {'key': f'info:{today}', 'want': ('info', today)}
            with self._screen_qlock:         # 队列迭代/追加持锁 (审计 G6)
                if not self._screen_queue and \
                        not any(q['key'] == req['key'] for q in self._screen_queue):
                    self._screen_queue.append(req)

    def _fullscreen_now(self) -> bool:
        """前台窗口是否全屏覆盖其所在显示器 (排除自身进程) —— 情境卡片的游戏判定。
        按窗口最近显示器矩形判定 (而非固定主屏): 修复多屏/副屏游戏误判, 以及
        自动隐藏任务栏时"工作区≠显示器矩形"导致的漏判 (审计 G10)。"""
        try:
            u = ctypes.windll.user32
            hwnd = u.GetForegroundWindow()
            if not hwnd:
                return False
            pid = ctypes.wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == os.getpid():
                return False                    # 自己的前台窗口不算游戏
            class RECT(ctypes.Structure):
                _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                            ('right', ctypes.c_long), ('bottom', ctypes.c_long)]
            class MONITORINFO(ctypes.Structure):
                _fields_ = [('cbSize', ctypes.c_ulong), ('rcMonitor', RECT),
                            ('rcWork', RECT), ('dwFlags', ctypes.c_ulong)]
            wr = RECT()
            if not u.GetWindowRect(hwnd, ctypes.byref(wr)):
                return False
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            mon = u.MonitorFromWindow(hwnd, 2)   # 2 = MONITOR_DEFAULTTONEAREST
            if not mon or not u.GetMonitorInfoW(mon, ctypes.byref(mi)):
                return False
            m = mi.rcMonitor
            mw, mh = m.right - m.left, m.bottom - m.top
            if mw <= 0 or mh <= 0:
                return False
            # 窗口矩形覆盖所在显示器 ≥98% (宽高双维) 判为全屏
            return ((wr.right - wr.left) >= 0.98 * mw
                    and (wr.bottom - wr.top) >= 0.98 * mh)
        except Exception:
            return False

    def _screen_tick(self, now, cpu=None, gpu=None):
        """屏幕内容维持 (每 tick 调用): 连接恢复 + 情境卡片决策 (v3.32)。

        触发只看"内容 key"变化 (警报 > 游戏 > 信息卡), 三重防护照旧:
        换档 30s 平静窗 / 失败 10min 冷却 / 任意两次上屏 ≥120s (flash 磨损预算)。
        """
        from . import screen_card as sc
        with self._screen_qlock:             # 队列可被 GUI 线程 clear (审计 G6)
            q_pending = bool(self._screen_queue)
        st = {
            'mode': getattr(self.config, 'screen_mode', 'card'),
            'usb': self.device.conn_type == 'usb',
            'busy': self._uploading or self._upload_req is not None,
            'pending': q_pending,
            'since_tec': now - self._last_tec_change_ts,
            'fail_active': now < self._screen_fail_until,
            'restore_done': self._screen_last_key is not None,
            'names_ready': bool(self.temps.cpu_name or self.temps.gpu_name),
            'since_connect': now - self._connect_ts,
            'custom_path': self.config.last_image_path,
            'custom_ok': bool(self.config.last_image_path)
                         and os.path.exists(self.config.last_image_path),
            'cards_enabled': getattr(self.config, 'screen_cards', True),
            'card_auto': getattr(self.config, 'screen_card_auto', True),
            'cpu': cpu or 0, 'gpu': gpu or 0,
            'fullscreen': self._fullscreen_now(),
            'proc': '',
            'today': time.strftime('%Y-%m-%d'),
            'last_key': self._screen_last_key,
            'since_upload': now - self._screen_last_upload_ts,
        }
        if st['fullscreen']:
            fg = (foreground_process() or '').lower()
            if fg:
                st['proc'] = os.path.splitext(fg)[0]
        # 换档平静窗死锁保险: 阻塞超过 120s 强制放行 (失败仍有 10min 重试兜底)
        if st['since_tec'] < 30:
            if self._screen_tec_block_since == 0.0:
                self._screen_tec_block_since = now
            elif now - self._screen_tec_block_since > 120:
                st['since_tec'] = 999                # 平静窗等太久, 强制放行
        else:
            self._screen_tec_block_since = 0.0
        try:
            decided = sc.decide_card(st)
        except Exception as e:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[屏幕] 情境决策异常: {e}')
            return
        if decided is None:
            return
        key, want = decided
        with self._screen_qlock:             # 队列迭代/追加持锁 (审计 G6)
            if any(q['key'] == key for q in self._screen_queue):
                return                           # 同 key 已在队列, 去重
            self._screen_queue.append({'key': key, 'want': want})
        # 磨损预算时间戳改由 _run_screen_upload 成功后记账 (审计 G19)

    def _gear_sync_tick(self, now, force: bool = False):
        """0x25 轮询: 检测散热器物理按钮换档。

        - **普通模式** (每 ~4s): v3.69 简化模型 —— 工具箱是唯一权威, 物理按钮的变更一律被
          当前模式的输出覆盖回去 (智能变频=曲线目标, 手动=fixed_rpm), 不做双向同步。
        - **物理按键控制模式** (force=True, 每 tick): 反过来 —— 档位归设备, 工具箱**跟随**。
          必须在 `_control_tick` **之前**调用, 否则本 tick 会用旧档位下发而覆盖按键。
        """
        if self._uploading or self._upload_req is not None or self._screen_queue:
            return
        if not force and now - self._last_0x25_poll < 4.0:
            return
        self._last_0x25_poll = now
        try:
            cur = self.device.get_cur_cooling()
        except Exception:
            return
        if not cur:
            return
        lvl, rpm = cur.get('on'), cur.get('rpm')
        if lvl is None or rpm is None:
            return
        self._cooling_src = cur.get('mode')     # 0x24 byte[0] 参照源原样保留 (PIut02 实践)
        # 回读与工具箱意图一致 (= 刚下发的回声) → 不是按钮变更
        same_as_sent = (self._last_sent_rpm is not None
                        and abs((rpm or 0) - self._last_sent_rpm) <= 60)
        changed = (not same_as_sent
                   and (self._last_dev_level is None
                        or lvl != self._last_dev_level
                        or abs((rpm or 0) - (self._last_dev_rpm or 0)) > 60))
        self._last_dev_level, self._last_dev_rpm = lvl, rpm
        if not changed:
            return
        # 回声窗口: 主机刚发过 0x24, 设备可能还没生效, 这期间读到的差异不算按键。
        # ⚠️ 2026-10-24: 原来是 6 秒 —— 太长了。按键换档会被压住 6 秒才被发现, 而这 6 秒里
        # 引擎按曲线算出的新转速照发、档位却还是旧的 ⇒ 直接把用户按下的档位覆盖回去
        # (用户实拍视频: "有概率会切换成功")。1.5s 足够吸收 USB 往返 + 设备生效延迟。
        if now - self._last_host_0x24_ts < 1.5:
            return
        # 物理按钮换档 → 清空下发记忆, 引擎下一 tick 立即生效
        from .logbuf import LOGBUF
        self._last_sent_rpm = None
        self._last_host_0x24_ts = 0
        if self.config.button_follow_enabled:
            # 物理按键控制模式: **跟随** —— 不动档位, 按该档的配置执行, 并通知 UI
            prof = self._button_profile(lvl)
            desc = (f'固定 {prof.get("rpm")} RPM' if prof.get('mode') != 'curve'
                    else '智能变频 (该档自己的曲线)')
            LOGBUF.write(f'[按键] 物理按键换到 L{lvl} (设备 {rpm} RPM) —— 跟随该档配置: {desc}')
            try:
                self.deviceGearChanged.emit(lvl, rpm)   # GUI 同步 (标签/托盘)
            except Exception:
                pass
            return
        LOGBUF.write(f'[档位] 物理按钮换档 (L{lvl} · {rpm} RPM) —— 已按当前模式接管')

    def _run_screen_upload(self, req):
        """在 worker 线程内独占执行屏幕内容上屏; 结束/失败后一律恢复引擎。

        req = {'key': str, 'want': tuple}; want 形态:
          ('info', today) | ('game', proc) | ('alarm', cpu, gpu) | ('custom', path)。
        走 device.upload_canvas 同一管道, **官方 7ms 档** —— 自动上屏低频且要稳
        (4ms 在设备忙/档位换档背景下会 0x0C 级联, 见 01:40 案例), 不省这 5 秒。
        """
        import datetime
        from .logbuf import LOGBUF
        from . import screen_upload as su
        from . import screen_card as sc
        if self.device.conn_type != 'usb':   # 红线 (审计 G13): 图片上传仅支持 USB
            LOGBUF.write('[屏幕] 自动上屏跳过: 图片上传仅支持 USB 通道')
            self.uploadFinished.emit(self.device._upload_fail('图片上传仅支持 USB'))
            return
        try:
            key, want = req['key'], req['want']
        except Exception as e:
            # req 格式防御 (v3.21 旧元组误入也不允许炸掉 worker 线程)
            LOGBUF.write(f'[屏幕] 自动上屏 req 格式错误: {req!r} ({e})')
            res = self.device._upload_fail(f'内部错误: req 格式 {type(req).__name__}')
            self.uploadFinished.emit(res)
            return
        kind = want[0]
        LOGBUF.write(f'[屏幕] 自动上屏: {key}')
        self._uploading = True

        def _once(slow=False):
            """上屏一次 —— **固定节拍模式** (0xC6 流控已废, 见 _run_image_upload 的说明)。
            slow=True: 失败重传用, 7ms → 9ms/块。"""
            try:
                if kind == 'info':
                    img = sc.render_card(
                        date_str=want[1],
                        weekday_idx=datetime.datetime.strptime(want[1], '%Y-%m-%d').weekday(),
                        cpu_model=sc.clean_model_name(self.temps.cpu_name, 'cpu'),
                        gpu_model=sc.clean_model_name(self.temps.gpu_name, 'gpu'))
                    data = su.qimage_to_rgb565_be(img)
                elif kind == 'game':
                    rpm = int((self._last_status or {}).get('rpm', 0) or 0)
                    img = sc.render_game(proc=want[1], rpm=rpm, level=self._tec_level)
                    data = su.qimage_to_rgb565_be(img)
                elif kind == 'alarm':
                    img = sc.render_alarm(cpu=want[1], gpu=want[2])
                    data = su.qimage_to_rgb565_be(img)
                elif kind == 'custom':
                    p = want[1]
                    if not p or not os.path.exists(p):
                        raise ValueError(f'自定义图片路径无效: {p!r}')
                    data = su.image_to_rgb565_be(p, fit=getattr(self.config, 'image_fit', 'stretch'))
                else:                            # want 只可能是以上四种 (防御)
                    raise ValueError(f'未知上屏类型: {kind!r}')
                return self.device.upload_canvas(
                    data, heartbeats=self._live_heartbeats(),
                    progress_cb=lambda s, t: self.uploadProgress.emit(s, t),
                    cancel_event=self._screen_cancel,
                    base_ms=(9.0 if slow else 7.0), flow_control=False)
            except Exception as e:
                import traceback
                tb = traceback.format_exc()
                traceback.print_exc()
                LOGBUF.write(f'[屏幕] 自动上屏异常: {e}\n{tb}')
                return self.device._upload_fail(f'异常: {e}')

        try:
            res = _once()
            # 失败重传兜底: 只重传 1 次防循环; 取消/握手失败不重传。
            # 2026-10-24: 不再切 0xC6 流控 (该模式在本设备必卡死), 改为放慢节拍重传。
            if not res.get('ok') and not res.get('canceled'):
                reason = res.get('reason') or ''
                if 'C4 握手失败' not in reason:
                    LOGBUF.write(f'[屏幕] 首次上屏失败 ({reason}) —— '
                                 f'自动重传一次 (节拍放慢到 9ms/块)')
                    res = _once(slow=True)
        finally:
            self._uploading = False
            self._screen_cancel.clear()   # 取消意图已消化, 不残留给下次自动上屏 (否则恢复卡永久秒取消)
            # 恢复引擎: 强制重发当前转速 + 立即补推 0x07 参数页
            self._last_sent_rpm = None
            self._last_07_ts = 0.0
        LOGBUF.write(f'[屏幕] 自动上屏结束: {res.get("reason", "")} '
                     f'(C6={res.get("c6_total", 0)} 非00={res.get("c6_bad", 0)})')
        if res.get('ok'):
            self._screen_last_key = key          # 成功才记账 (失败冷却后重试)
            self._screen_last_upload_ts = time.time()   # 成功后记账磨损预算 (审计 G19)
            try:                                        # 磨损计数 (0.1.9): 累计成功上屏次数
                cfg = self.config
                cfg.screen_upload_count = int(getattr(cfg, 'screen_upload_count', 0)) + 1
                cfg.save()
                self.uploadCountChanged.emit(cfg.screen_upload_count)
            except Exception:
                pass
        elif not res.get('canceled'):
            self._screen_fail_until = time.time() + 600   # 10min 冷却后自动重传治愈残图
        self.last_upload_kind = 'screen'
        self.uploadFinished.emit(res)

    # ============ USB / 蓝牙自动切换 ============
    def _auto_switch_tick(self, now: float, usb_ok: bool):
        if getattr(self.device, 'unified', False) is True:
            return self._unified_auto_switch(now)
        if now < self._switch_cooldown_until:
            return
        from .transport_usb import find_device

        if self.device.conn_type == 'ble':
            # 蓝牙已连接: 每 3 秒探测 USB, 插上即切回有线
            if now - self._auto_probe_ts >= 3.0:
                self._auto_probe_ts = now
                if find_device() is not None:
                    self._switch_cooldown_until = now + 10
                    self.connectionChanged.emit(False, '检测到 USB 接入, 切换到有线模式...')
                    self._reconnect_req = 'usb'
        else:
            # USB 模式: 已连接则不动; 断线时先按记忆地址蓝牙直连, 再每 5 秒扫描广播
            if self.device.connected:
                return
            # ① 记忆地址直连 (设备断链后短时间内仍可连, 无需广播; 15 秒最多试一次)
            if self.config.ble_address and now - self._direct_try_ts >= 15.0:
                self._direct_try_ts = now
                self.device.conn_type = 'ble'
                self.device.ble_address = self.config.ble_address
                self.connectionChanged.emit(False, 'USB 未发现散热器, 尝试蓝牙直连 (记忆地址)...')
                try:
                    if self.device.connect(timeout=6):   # 短超时直连, 不阻塞自动探测 (审计 G3)
                        self._switch_cooldown_until = now + 12
                        self.config.conn_type = 'ble'
                        self.config.save()
                        self.connectionChanged.emit(True, 'USB 不在线, 已通过蓝牙直连散热器')
                        return
                except Exception:
                    pass
                self.device.conn_type = 'usb'
                self.connectionChanged.emit(False, '蓝牙直连未成功, 继续 USB 探测...')
            # ② 每 5 秒扫描一次蓝牙广播
            if now - self._auto_probe_ts >= 5.0:
                self._auto_probe_ts = now
                from .transport_ble import scan_for_cooler
                addr = asyncio.run(scan_for_cooler(4.0))
                if addr:
                    self._switch_cooldown_until = now + 12
                    self.device.ble_address = addr
                    self.config.ble_address = addr
                    self.config.conn_type = 'ble'
                    self.config.save()
                    self.connectionChanged.emit(
                        False, 'USB 已断开, 发现蓝牙广播 —— 自动切换到蓝牙模式...')
                    self._reconnect_req = 'ble'

    # ============ 情景联动 ============
    def _scene_tick(self):
        """场景配置 (0.1.9): 前台进程命中 profile → 应用 [固定转速/曲线方案/灯效模式];
        离开场景 → 恢复进入前快照。修复旧版"离开有规则进程后 RPM 残留" (P2)。"""
        if not self.config.scene_enabled:
            if self._scene_saved is not None:
                self._restore_scene()
            self._scene_applied_key = None
            self._scene_rpm_pending = None
            return
        proc = foreground_process()
        if not proc:
            return
        idx, prof = match_scene_profile(getattr(self.config, 'scene_profiles', []) or [], proc)
        key = ('p', idx) if prof else ('none', proc)
        if key == self._scene_applied_key:
            return
        prev = self._scene_applied_key
        self._scene_applied_key = key
        if prof:
            if prev is None or prev[0] != 'p':
                self._scene_snapshot()       # 进入第一个场景前快照 (A→B 不重复快照)
            self._apply_scene_profile(prof)
        elif prev is not None and prev[0] == 'p':
            self._restore_scene()            # 离开场景 → 恢复快照 (P2 修复)

    def _scene_snapshot(self):
        """记录进入场景前的状态 (曲线方案 + 灯效参数), 供离开时恢复。"""
        cfg = self.config
        self._scene_saved = {
            'curve_active': cfg.curve_active,
            'curve': [list(x) for x in (cfg.curve or [])],
        }
        try:
            r = self.device._send(protocol.get_cur_rgb())
            for cmd, data in r:
                if cmd == 0x13 and len(data) >= 9:
                    self._scene_saved['rgb9'] = bytes(data[:9])   # 完整 0x13 应答 (9B)
        except Exception:
            pass                              # 读不到灯效就不恢复灯效 (rpm/曲线照常)

    def _apply_scene_profile(self, prof: dict):
        from .logbuf import LOGBUF
        try:
            rpm = int(prof.get('rpm', 0) or 0)
            self._scene_rpm_pending = max(0, min(MAX_RPM, rpm)) if rpm > 0 else None
            scheme = prof.get('scheme') or ''
            if scheme and scheme in (self.config.curve_profiles or {}):
                self.config.curve_active = scheme
                self.config.curve = [list(x) for x in self.config.curve_profiles[scheme]]
                self.config.save()
                self._last_sent_rpm = None    # 引擎下 tick 按新曲线重发
            lm = prof.get('light_mode', -1)
            if lm is not None and int(lm) >= 0:
                saved = self._scene_saved or {}
                rgb9 = saved.get('rgb9')
                if rgb9 and len(rgb9) >= 8:
                    # 0x12 params = [mode][speed16][亮][彩][R][G][B] —— 原参数只换模式位
                    params = bytes([int(lm) & 0xFF]) + rgb9[1:8]
                    self.device._send(protocol.build_frame(0x12, params))
            LOGBUF.write(f"[场景] 应用 {prof.get('name', '?')} "
                         f"(rpm={rpm or '-'} 方案={scheme or '-'} 灯效={lm})")
        except Exception as e:
            LOGBUF.write(f'[场景] 应用失败: {e}')

    def _restore_scene(self):
        from .logbuf import LOGBUF
        self._scene_rpm_pending = None
        saved = self._scene_saved or {}
        self._scene_saved = None
        self._manual_until = 0.0
        self._last_sent_rpm = None            # 即使灯效恢复失败也要交还转速控制
        try:
            if 'curve_active' in saved:
                self.config.curve_active = saved['curve_active']
                self.config.curve = [list(x) for x in saved['curve']]
                self.config.save()
            if 'rgb9' in saved:
                self.device._send(protocol.build_frame(0x12, bytes(saved['rgb9'][:8])))
            LOGBUF.write('[场景] 已恢复进入前状态')
        except Exception as e:
            LOGBUF.write(f'[场景] 恢复失败: {e}')

    # ============ 连接 ============
    def _connect(self) -> bool:
        user = self._user_connect or time.monotonic() < getattr(self, '_user_connect_deadline', 0)
        self._user_connect = False
        ble_timeout = None
        if self.device.conn_type == 'ble':
            # GUI 主动连接: 12s 发现窗口并允许配对; 自动重连: 6s 短扫描快速失败,
            # 让双通道探测尽早接管 (否则配置为蓝牙而设备在 USB 时启动卡死 45s)。
            ble_timeout = 45.0 if user else 6.0
            hint = '请让设备进入蓝牙广播状态，配对提示出现时按提示操作' if user else '正在发现在线设备'
            self.connectionChanged.emit(False, f'蓝牙扫描/连接中 ({hint})...')
        try:
            options = {'timeout': ble_timeout, 'cancel_event': self._stop_event}
            if getattr(self.device, 'unified', False) is True:
                options['allow_pairing'] = user
                self.device.preferred_model = getattr(self.config, 'device_model', 'auto')
            ok = self.device.connect(**options)
        except InterruptedError as e:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[连接] 本次连接尝试已取消：{e}')
            if not self._stop and not self._paused and self._reconnect_req is None:
                self.connectionChanged.emit(False, '连接尝试已取消')
            return False
        except Exception as e:
            import traceback
            from .logbuf import LOGBUF
            tb = traceback.format_exc()
            traceback.print_exc()
            LOGBUF.write(f'[连接异常] {e}\n{tb}')
            self.connectionChanged.emit(False, f'连接异常: {e}')
            return False
        if self._stop:
            return False
        if ok:
            self._user_connect_deadline = 0.0
            ch = '蓝牙 BLE' if self.device.conn_type == 'ble' else 'USB'
            identity = model_info(self.device)
            self._last_status = {}
            self._last_status_ts = 0.0
            self._last_sent_rpm = self._last_cmd_rpm = None
            self._last_tec_sent = 0
            if getattr(self.device, 'unified', False) is True:
                self.config.last_device_model = self.device.model_id
                if self.device.conn_type == 'ble':
                    if self.device.model_id == 'BRB03': self.config.brb03_ble_address = self.device.ble_address
                    else: self.config.ble_address = self.device.ble_address
                self.config.save()
            self.connectionChanged.emit(True, f'{identity["device_name"]}已连接 ({ch})')
            if getattr(self.device, 'model_id', '') == 'BRB03':
                self.stop_light_effects()
                self._last_brb03_info = 0.0
                self._upload_req = None
                self._read_req = False
                with self._screen_qlock: self._screen_queue.clear()
                self._connect_ts = time.time()
                self.device.allow_controls=not getattr(self.config,'protocol_collection_only',False)
                with self._brb03_lock:self._brb03_controls.append(('refresh',{}))
                self._publish_brb03_info()
                return True
            self.device.mark_host_control()     # 0x22 控制源=01, 官方会话开场前置
            self._last_07_ts = 0.0              # 连上即推首帧 0x07, 参数页尽快出数据
            self._screen_last_key = None        # 新连接: 屏幕内容重新恢复一次 (v3.21)
            self._last_dev_level = None         # 重连后 0x25 基线重建, 防误报按钮换档 (审计 G5)
            self._last_dev_rpm = None
            self._scene_applied_key = None      # 重连后场景重新评估, 快照作废 (自检②)
            self._scene_saved = None
            self._scene_rpm_pending = None
            try:
                self.send_param_page_config()   # 重连后重推参数页显示配置 (0xC2)
            except Exception:
                pass
            try:
                self.push_device_switches()     # 重连后重推智能启停/通电自启 (0x02, 同官方开场)
            except Exception:
                pass
            self._connect_ts = time.time()
            try:
                self.emit_info()
            except Exception:
                pass
        else:
            self.connectionChanged.emit(
                False, getattr(self.device, 'last_connection_hint', '') or
                ('本轮蓝牙未发现散热器，请确认设备处于蓝牙广播状态后重试'
                 if self.device.conn_type == 'ble' else '本轮 USB 未发现散热器，正在等待连接或切换通道'))
        return ok

    def request_reconnect(self, conn_type: str):
        if getattr(self.device, 'unified', False) is True:
            self.device.cancel_pending('reconnect_or_channel_change')
            self._cancel_brb03_requests('连接正在切换')
        self._reconnect_req = conn_type
        self._paused = False
        self._user_connect = True
        self._user_connect_deadline = time.monotonic()+45

    def pause_connection(self) -> bool:
        """状态页'断开'按钮: 停止轮询并断开, 直到'连接'按下"""
        if self._uploading:                  # 上传中断开会 dispose 设备句柄, 上传必失败 (审计 G20)
            from .logbuf import LOGBUF
            LOGBUF.write('[连接] 上传进行中, 已暂缓断开 (请等待上传完成)')
            return False
        self._paused = True
        self._user_connect_deadline = 0.0
        self._last_sent_rpm = None
        if getattr(self.device, 'unified', False) is True:
            self.device.cancel_pending('manual_disconnect')
            self._cancel_brb03_requests('已手动断开')
            self._disconnect_requested = True
            self.device._connection_live = False
            self.connectionChanged.emit(False, '已断开 (点击"连接"重新接入)')
            return True
        try:
            self.device.disconnect()
        except Exception:
            pass
        self.connectionChanged.emit(False, '已断开 (点击"连接"重新接入)')
        return True

    def resume_connection(self):
        self._paused = False
        self._last_sent_rpm = None
        self._user_connect = True
        self._user_connect_deadline = time.monotonic()+45

    def emit_info(self):
        if getattr(self.device, 'model_id', '') == 'BRB03':
            self._publish_brb03_info()
            return
        cur = self.device.get_cur_cooling()
        # 曲线按**当前档位**读 (0x26 的档位参数): 旧代码恒传 1 → 档位≠1 时读到的是 L1 的曲线。
        lvl = (cur or {}).get('level') or 1
        info = {
            **model_info(self.device),
            'firmware': self.device.get_firmware_version(),
            'cooling': cur,
            'curve': self.device.get_curve(lvl),
            'rgb_on': self.device.get_rgb_switch(),
        }
        self.infoChanged.emit(info)

    # ============ GUI 控制接口 ============
    def apply_fixed_rpm(self, rpm: int, manual: bool = True, quiet: bool = False):
        """quiet=True 用于启动期自动还原 (未连接时静默跳过, 不刷错误);
        GUI 手动操作保持原报错路径。未连接时引擎连上后也会自行恢复固定转速。"""
        if getattr(self.device, 'model_id', '') == 'BRB03':
            if quiet or not self.device.allow_fixed_experiment:
                return
            from . import brb03_protocol as wire
            try: self.request_brb03(wire.cooling_fixed(1, int(rpm), gear=min(3,max(1,(self.device.last_cooling or {}).get('level') or 1))), allow_fixed=True)
            except ValueError as error:
                from .logbuf import LOGBUF
                LOGBUF.write(f'[BRB03] {error}')
            return
        if self._uploading:      # 上传期间设备独占, 忽略一切下发 (结束后引擎自会恢复)
            return
        # 档位与引擎平滑映射一致 (2400/3000/3800): 滑条/挡位卡才能逐级到达 L1-L4
        # (此前 level=None 走设备层二值映射 >2800→L4, L2/L3 永远发不出来, v3.65)
        level = 4 if rpm >= 3800 else 3 if rpm >= 3000 else 2 if rpm >= 2400 else 1
        try:
            self._push_fixed(rpm, level, src=getattr(self, '_cooling_src', None))
        except Exception as e:
            if quiet:
                return
            from .logbuf import LOGBUF
            LOGBUF.write(f'[下发失败] {rpm} RPM: {e}')
            self.connectionChanged.emit(False, f'转速下发失败: {e} (等待重连...)')
            return
        self._last_sent_rpm = rpm
        self._last_send_ts = time.time()
        if manual:
            self._manual_until = time.time() + 5

    def set_rgb(self, on: bool):
        if getattr(self.device, 'model_id', '') == 'BRB03':
            return 'BRB03 请使用设备设置中的机型查询；未验证写入保持关闭'
        if self._uploading:
            return
        body = bytes([0x04, 0x10, 0x01 if on else 0x00])
        f = bytes([protocol.HEADER]) + body + bytes([protocol.checksum(bytes([protocol.HEADER]) + body)])
        self.device._send(f, wait_s=0.3)

    # ---- 屏幕开关 (0xC0/0xC1, 2026-10-08 固件全解) ----
    def set_lcd_switch(self, on: bool) -> bool | None:
        """0xC0 屏开关 (0=关/1=开), 写后用 0xC1 回读确认。
        返回回读值 (True/False); None = 未执行 (上传中) 或写/回读未确认。
        上传期间禁用: 图传路径会往屏上画, 中途关屏会打断。"""
        if self._uploading:
            return None
        return self.device.set_lcd_switch(bool(on))

    def get_lcd_switch_status(self) -> bool | None:
        """0xC1 读屏开关状态 (True=屏开); 未连接/无应答返回 None。"""
        try:
            return self.device.get_lcd_switch_status()
        except Exception:
            return None

    def get_lighting(self):
        """读当前灯效 (GUI 灯效面板初始化用), 未连接/失败返回 None 不刷错误"""
        if self._uploading:                  # 上传期防插帧 (审计 G7)
            return None
        t = self.device._t
        if t is None or not getattr(t, 'is_connected', True):
            return None
        try:
            return self.device.get_rgb_effect()
        except Exception as e:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[灯效] 读取失败: {e}')
            return None

    def get_rgb_switch(self) -> Optional[bool]:
        if self._uploading:                  # 上传期防插帧 (审计 G7)
            return None
        try:
            return self.device.get_rgb_switch()
        except Exception:
            return None

    def set_lighting(self, mode: int, speed: int, brightness: int,
                     color_mode: int, rgb, color_option: int | None = None):
        """写完整灯效 (GUI 灯效面板)。color_option: 彩色流动配色序号 0-4 (None=不变)。"""
        if self._uploading:
            return
        try:
            self.device.set_rgb_effect(mode, speed, brightness, color_mode, rgb,
                                       color_option=color_option)
        except Exception as e:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[灯效] 写入失败: {e}')

    GEAR_RGB = [(16, 185, 129), (59, 130, 246), (168, 85, 247), (249, 115, 22), (239, 68, 68)]

    def gear_light_hook(self, gear: int):
        """挡位灯联动 (功能 #8): 换挡时把灯色调成对应挡位色
        (静音绿 / 标准蓝 / 强劲紫 / 超频橙 / 极限红, 与曲线页 GEARS 配色一致)。
        写入格式 2026-10-02 USBPcap 实测, 见 protocol.set_rgb_color。"""
        if not self.config.gear_light:
            return
        if self._uploading:
            return
        try:
            self.device.set_rgb_color(*self.GEAR_RGB[gear % len(self.GEAR_RGB)])
        except Exception as e:
            from .logbuf import LOGBUF
            LOGBUF.write(f'[挡位灯] 写入失败: {e}')

    # ============ 调试面板 ============
    def debug_send(self, hex_str: str) -> str:
        if getattr(self.device, 'model_id', '') == 'BRB03':
            return 'BRB03 请使用设备设置中的机型查询；未验证写入保持关闭'
        """发送原始 hex 命令并返回应答文本 (调试面板用, 慎重!)"""
        if self._uploading:
            return '上传进行中, 调试发送已暂停'
        clean = hex_str.replace(' ', '').replace(',', '').replace('0x', '').replace('0X', '')
        try:
            data = bytes.fromhex(clean)
        except ValueError:
            return 'hex 格式错误'
        if not data:
            return '空命令'
        try:
            with self.device._lock:
                self.device._t.write(data)
                time.sleep(0.4)
                rxs = self.device._t.read_all(350, 8)
            return '\n'.join(rx.rstrip(b'\x00').hex(' ') for rx in rxs) or '(无应答)'
        except Exception as e:
            return f'发送失败: {e}'
