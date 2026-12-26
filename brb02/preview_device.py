"""In-memory cooler and telemetry for the developer window."""
from collections import deque
from dataclasses import dataclass
from types import SimpleNamespace
import math
import time

from PySide6.QtCore import QObject, QTimer, Signal

from . import brb03_actions, brb03_protocol as wire, protocol
from .brb03_cooling import decode, estimate_rpm
from .config import Config
from .logbuf import LOGBUF


FIXED_RPM = (1350, 2200, 3300)
SMART_CURVE = ((25, 1300), (45, 1700), (65, 2600), (85, 3700))
FIRMWARE = {'BRB02': '3.0.3', 'BRB03': '1.1.1'}


class PreviewConfig(Config):
    def save(self):
        """Edits are kept in this window's configuration until it closes."""


@dataclass
class PreviewTemperatures:
    cpu: float = 64.0
    gpu: float = 49.0
    cpu_power: float = 39.0
    gpu_power: float = 22.0
    cpu_ok: bool = True
    cpu_name: str = '模拟 CPU'
    gpu_name: str = '模拟 GPU'

    def snapshot(self):
        return self.cpu, self.gpu


class PreviewCooler:
    """Simulate the replies consumed by the existing BRB03 action handler."""

    def __init__(self, model, channel, pro_rpm):
        self.model_id = model
        self.conn_type = channel
        self.connected = True
        self.allow_controls = False
        self.allow_fixed_experiment = False
        self.trace = SimpleNamespace(event=lambda *args, **kwargs: None)
        self.firmware = FIRMWARE[model]
        self.power_good = True
        self._scene_lock = False
        self._fan_on = True
        self._temp_source = 0
        self.last_switches = {'smart_startstop': True, 'power_on': True}
        self.rgb_on = True
        self.screen_on = True
        self.lighting = dict(mode=protocol.RGB_MODE_STEADY, speed=3000,
                             brightness=80, color_mode=protocol.RGB_COLOR_SINGLE, rgb=(0, 128, 255))
        self._switches = bytes((1, 1))
        self._rgb = bytes((4, 0xb8, 0x0b, 80, 1, 0, 128, 255))
        self._logo = bytes((1, 2, 0, 0xb8, 0x0b, 75, 0, 255, 160))
        self._logos = {}
        self._gear_lights = {}
        self._cooling_presets = {
            gear: wire.parse(wire.cooling_fixed(1, rpm, gear=gear)).payload
            for gear, rpm in enumerate(FIXED_RPM, 1)
        }
        self._cooling_presets[4] = wire.parse(wire.cooling_curve(1, SMART_CURVE, gear=4)).payload
        self._cooling = self._cooling_presets[4]
        self.last_cooling = decode(self._cooling) if model == 'BRB03' else {'level': 1, 'rpm': pro_rpm}

    def get_firmware_version(self):
        return self.firmware if self.connected else ''

    def brb03_request(self, packet, allow_control=False):
        if not self.connected or self.model_id != 'BRB03':
            raise ConnectionError('模拟设备未连接')
        frame = wire.parse(packet)
        command, payload = frame.command, frame.payload
        if command in wire.ALL_READ_ARITY:
            if len(payload) != wire.ALL_READ_ARITY[command]:
                raise ValueError('查询参数数量不正确')
            reply = self._read_brb03(command, payload)
        elif allow_control and self.allow_controls:
            self._write_brb03(command, payload)
            reply = b'\x00'
        else:
            raise ValueError('此模拟操作未开放')
        return wire.parse_received(wire.build_reply(command, reply))

    def _read_brb03(self, command, payload):
        replies = {0x01: self.firmware.encode('ascii'), 0x03: self._switches,
                   0x09: bytes((int(self._scene_lock),)), 0x0A: bytes((int(self.power_good),)),
                   0x11: bytes((self.rgb_on,)), 0x13: self._rgb,
                   0x21: bytes((int(self._fan_on),)), 0x23: bytes((self._temp_source,)),
                   0x25: self._cooling, 0x29: self._logo}
        if command in replies:
            return replies[command]
        if command == 0x14:
            return bytes((wire.integer(payload[0], 1, 8, 'preset'),)) + self._rgb[1:]
        if command == 0x18:
            key = payload[1]
            return self._logos.get(key, bytes((1, key)) + self._logo[2:])
        if command == 0x26:
            gear = wire.integer(payload[1], 1, 4, 'gear')
            return self._cooling_presets[gear]
        if command == 0x28:
            gear = wire.integer(payload[1], 0, 3, 'slot')
            if gear == 3:
                return self._gear_lights.get(gear, bytes((1, 3, 70, 0x88, 0x13, 63, 255, 208)))
            return self._gear_lights.get(gear, bytes((1, gear, 70, 0, 0, 63, 255, 208)))
        raise ValueError('此查询暂无模拟数据')

    def _write_brb03(self, command, payload):
        if command == 0x02 and len(payload) == 2:
            self._switches = payload
        elif command == 0x08 and len(payload) == 1:
            self._scene_lock = bool(payload[0])
        elif command == 0x10 and len(payload) == 2:
            self.rgb_on = bool(payload[1])
        elif command == 0x12 and len(payload) == 8:
            self._rgb = payload
        elif command == 0x17 and len(payload) == 9:
            self._logo = self._logos[payload[1] & 0x1f] = payload
        elif command == 0x19 and len(payload) == 8:
            self._gear_lights[payload[1]] = payload
        elif command == 0x20 and len(payload) == 1:
            self._fan_on = bool(payload[0])
        elif command == 0x22 and len(payload) == 1:
            self._temp_source = int(payload[0])
        elif command == 0x24 and (cooling := decode(payload))['mode'] != 'unknown':
            self._cooling_presets[cooling['level']] = self._cooling = payload
            self.last_cooling = cooling
        else:
            raise ValueError('此写入暂无模拟数据')

    def select_gear(self, gear):
        self._cooling = self._cooling_presets[gear]
        self.last_cooling = decode(self._cooling)


class PreviewWorker(QObject):
    statusChanged = Signal(dict)
    tempsChanged = Signal(float, float)
    connectionChanged = Signal(bool, str)
    infoChanged = Signal(dict)
    deviceGearChanged = Signal(int, int)
    deviceSwitchesChanged = Signal(dict)
    uploadCountChanged = Signal(int)
    uploadProgress = Signal(int, int)
    uploadFinished = Signal(dict)
    screenReadFinished = Signal(dict)
    brb03ControlFinished = Signal(dict)
    brb03QueryFinished = Signal(dict)

    screen_active = False
    uploading = False

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.device = PreviewCooler('BRB03', 'usb', config.fixed_rpm)
        self.temps = PreviewTemperatures()
        self.history = deque(maxlen=180)
        self.firmware_version = ''
        self._last_status = {}
        self._last_sent_rpm = None
        self._last_dev_level = None
        self._last_tec_sent = None
        self._last_send_ts = 0.0
        self._tick_number = 0
        self._vary = True
        self._pending = None
        self._connection_epoch = 0
        self._stopped = False
        self.fail_next = False
        self._timer = QTimer(self, interval=850)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

    def configure(self, model, channel, online):
        previous = self.device
        if model != previous.model_id:
            if previous.connected:
                self.pause_connection()
            self.device = PreviewCooler(model, channel, self.config.fixed_rpm)
            self._last_dev_level = self._last_tec_sent = None
            self._last_sent_rpm = None
            self._last_send_ts = 0.0
            self.history.clear()
        self.device.conn_type = channel
        self._connection_epoch += 1
        self.config.conn_type = channel
        self.device.connected = bool(online)
        if self._pending is not None:
            self._pending = None
            self.brb03ControlFinished.emit({'ok': False, 'message': '模拟连接已切换'})
        if not online:
            self._last_status = {}
        self.connectionChanged.emit(bool(online), f'模拟 {model} · {channel.upper()} · '
                                    + ('已连接' if online else '离线'))
        self.publish_info()
        if online and model == 'BRB03':
            self.request_brb03_control('refresh', {})
        self.tick()

    def publish_info(self):
        dev = self.device
        self.infoChanged.emit({'firmware': dev.get_firmware_version(), 'rgb_on': dev.rgb_on,
                               'cooling': dev.last_cooling if dev.connected else None})

    def tick(self):
        self._tick_number += 1
        phase = math.sin(self._tick_number / 5) if self._vary else 0
        temps = self.temps
        temps.cpu, temps.gpu = round(64 + 9 * phase, 1), round(49 + 5 * phase, 1)
        temps.cpu_power, temps.gpu_power = 39 + 10 * phase, 22 + 8 * phase
        dev = self.device
        rpm = 0
        if dev.connected:
            if dev.model_id == 'BRB03' and not getattr(dev, '_fan_on', True):
                rpm = 0
            else:
                cooling = dev.last_cooling
                rpm = cooling.get('rpm')
                if rpm is None:
                    temperature = temps.cpu if cooling['temperature_source'] == 'CPU' else temps.gpu
                    rpm = estimate_rpm(cooling['curve'], temperature)
                rpm = max(0, round((rpm or 0) + 55 * phase))
        self._last_status = {'rpm': rpm, 'power_good': getattr(dev, 'power_good', True)}
        self.history.append((time.time(), temps.cpu, temps.gpu, rpm, temps.cpu_power, temps.gpu_power))
        self.tempsChanged.emit(*temps.snapshot())
        self.statusChanged.emit(self._last_status.copy())

    def set_varying(self, enabled):
        self._vary = enabled
        self.tick()

    def pause_connection(self):
        self.configure(self.device.model_id, self.device.conn_type, False)
        return True

    def resume_connection(self):
        self.request_reconnect(self.config.conn_type)

    def request_reconnect(self, channel):
        model = self.config.device_model
        if model not in FIRMWARE:
            model = self.device.model_id
        self.configure(model, channel, True)

    def simulate_gear(self, gear):
        if not self.device.connected:
            return
        if self.device.model_id == 'BRB03':
            self.device.select_gear(gear)
            self.publish_info()
        else:
            rpm = (1100, 1600, 2100, 3500)[gear - 1]
            self._last_dev_level = self._last_tec_sent = gear
            self.apply_fixed_rpm(rpm)
            self.deviceGearChanged.emit(gear, rpm)

    def request_brb03_control(self, action, values=None):
        dev = self.device
        if self._stopped or self._pending or not dev.connected or dev.model_id != 'BRB03':
            return False
        request = self._pending = object()

        def complete():
            if self._stopped or self._pending is not request or dev is not self.device or not dev.connected:
                return
            self._pending = None
            try:
                if self.fail_next and action not in brb03_actions.READ_ACTIONS:
                    self.fail_next = False
                    raise TimeoutError('模拟写入超时')
                result = brb03_actions.execute(dev, action, values or {})
            except (ValueError, ConnectionError, TimeoutError) as exc:
                result = {'ok': False, 'message': str(exc)}
            result['message'] = '模拟 · ' + result['message']
            self.brb03ControlFinished.emit({'action': action, **result})
            if action in ('fixed', 'curve', 'switches', 'rgb_switch') and result['ok']:
                self.publish_info()
                self.tick()
            LOGBUF.write(f'[模拟设备] {action} · {result["message"]}')

        QTimer.singleShot(120, self, complete)
        return True

    def request_brb03(self, packet, allow_fixed=False):
        dev = self.device
        epoch = self._connection_epoch
        if self._stopped or not dev.connected:
            return False

        def complete():
            if self._stopped:
                return
            try:
                if epoch != self._connection_epoch:
                    raise ConnectionError('模拟连接已切换')
                frame = wire.parse(packet)
                if frame.command != 0x24 and frame.command not in wire.ALL_READ_ARITY:
                    raise ValueError('此命令暂无模拟数据')
                reply = dev.brb03_request(packet, allow_control=allow_fixed and dev.allow_fixed_experiment)
                message = f'模拟 0x{frame.command:02X} 回包 · {reply.raw.hex(" ").upper()}'
                if frame.command == 0x24:
                    self._last_sent_rpm = dev.last_cooling['rpm']
                    self.publish_info()
                    self.tick()
            except (ConnectionError, ValueError) as exc:
                message = f'模拟 · {exc}'
            self.brb03QueryFinished.emit({'connected': self.device.connected, 'message': message})

        QTimer.singleShot(120, self, complete)
        return True

    def set_brb03_controls(self, enabled):
        self.device.allow_controls = bool(enabled)

    def set_brb03_fixed_experiment(self, enabled):
        self.device.allow_fixed_experiment = bool(enabled)

    def apply_fixed_rpm(self, rpm, **_kwargs):
        if self.device.connected and self.device.model_id == 'BRB02':
            self._last_sent_rpm = int(rpm)
            self._last_send_ts = time.time()
            self.device.last_cooling = {'level': self._last_dev_level or 1, 'rpm': int(rpm)}
            self.publish_info()
            self.tick()

    def set_device_switches(self, smart_startstop, power_on):
        switches = {'smart_startstop': bool(smart_startstop), 'power_on': bool(power_on)}
        self.device.last_switches = switches
        self.deviceSwitchesChanged.emit(switches)

    def set_rgb(self, enabled):
        if not self.device.connected:
            return False
        self.device.rgb_on = bool(enabled)
        return True

    def get_rgb_switch(self):
        return self.device.rgb_on if self.device.connected else None

    def set_lighting(self, mode, speed, brightness, color_mode, rgb, color_option=None):
        if not self.device.connected:
            return False
        mode = mode if color_option is None else (mode & 0xf) | (color_option << 4)
        self.device.lighting = dict(mode=mode, speed=speed, brightness=brightness, color_mode=color_mode, rgb=rgb)
        return True

    def get_lighting(self):
        return self.device.lighting.copy() if self.device.connected else None

    def get_lcd_switch_status(self):
        if self.device.connected and self.device.model_id == 'BRB02':
            return self.device.screen_on
        return None

    def set_lcd_switch(self, enabled):
        if self.get_lcd_switch_status() is None:
            return None
        self.device.screen_on = bool(enabled)
        return self.device.screen_on

    def debug_send(self, _command):
        return '开发者模式 · 原始命令未发送'

    def start_image_upload(self, *_args, **_kwargs):
        raise RuntimeError('开发者模式只预览屏幕图片')

    def start_screen_read(self):
        QTimer.singleShot(0, self, lambda: self.screenReadFinished.emit(
            {'ok': False, 'reason': '开发者模式没有实际屏图'}))
        return True

    def cancel_image_upload(self):
        return None

    def restore_info_card(self):
        if self.device.connected:
            QTimer.singleShot(0, self, lambda: self.uploadFinished.emit(
                {'ok': True, 'reason': '模拟恢复信息卡'}))

    def request_button_push(self, _level):
        LOGBUF.write('[模拟设备] 已应用按键档位配置')

    def read_device_button_profiles(self):
        return 4 if self.device.connected else 0

    def read_param_page_layout(self):
        return None

    def send_param_page_config(self):
        return None

    def reset_learning(self):
        return None

    def gear_light_hook(self, _gear):
        return None

    def apply_light_mode_effects(self, _mode):
        return None

    def set_audio_sensitivity(self, _name):
        return None

    def isRunning(self):
        return False

    def stop(self):
        self._stopped = True
        self._timer.stop()
