# -*- coding: utf-8 -*-
"""音频同步电平源 (0.1.8): WASAPI loopback 采集系统声音 → RMS 分档 (0-3) → 回调。

协议: 0x15 = `A5 05 15 [档位]` @约 4.9Hz, 档位 0=静音 1/2/3=渐强 (cap3 实测 0-3)。
依赖 pyaudiowpatch (WASAPI loopback); 不可用时 available=False。
"""
import math
import struct
import threading
import time

# RMS → 档位阈值 (16bit 归一化到 0..1)
# ⚠️ 2026-10-21 主程序逆向: 官方的分档函数 (0x565F70) 用三个硬阈值 20 / 250 / 4000 切 4 档。
#    旧版直接按每块 1024 帧 (~21ms) 检查 `level != cur_level`, 会导致边界处高频闪烁 (最高 ~47Hz 抽搐);
#    现改为严格按 PUSH_INTERVAL_S 聚合窗口能量 + 快攻慢放平滑 + 降档迟滞死区后再分档发送。
TH_1, TH_2, TH_3 = 0.002, 0.012, 0.05
PUSH_HZ = 4.9
PUSH_INTERVAL_S = 1.0 / PUSH_HZ
ATTACK_ALPHA = 0.65
RELEASE_ALPHA = 0.30
HYSTERESIS_RATIO = 0.75

# 灵敏度预设 (2026-10-21): 给用户一个旋钮, 免得只能改代码。
#   high   = 小声也亮 (阈值最低)
#   medium = 现行默认 (与 0.1.8~0.1.14 行为一致)
#   low    = 接近官方的陡峭度 (第 3 档要更响才触发)
SENSITIVITY = {
    'high':   (0.0015, 0.008, 0.030),
    'medium': (TH_1, TH_2, TH_3),
    'low':    (0.0040, 0.030, 0.120),
}


def thresholds_for(name: str):
    return SENSITIVITY.get(str(name or 'medium').lower(), SENSITIVITY['medium'])


def _level_from_rms(rms: float, th=(TH_1, TH_2, TH_3)) -> int:
    t1, t2, t3 = th
    if rms < t1:
        return 0
    if rms < t2:
        return 1
    if rms < t3:
        return 2
    return 3


def _level_with_hysteresis(
    rms: float,
    cur_level: int,
    th=(TH_1, TH_2, TH_3),
    hysteresis_ratio: float = HYSTERESIS_RATIO,
) -> int:
    """带降档迟滞的分档计算: 升档按原阈值即时响应, 降档需跌破 0.75× 阈值以抑制边界抖动。"""
    raw = _level_from_rms(rms, th)
    if cur_level < 0 or raw >= cur_level:
        return raw
    level = cur_level
    while level > raw:
        threshold = th[level - 1]
        if rms < threshold * hysteresis_ratio:
            level -= 1
        else:
            break
    return level


class AudioLevelTracker:
    """将高频音频块聚合为严格限频、平滑且带迟滞的 0-3 电平输出。"""

    def __init__(
        self,
        th=(TH_1, TH_2, TH_3),
        *,
        push_interval: float = PUSH_INTERVAL_S,
        attack_alpha: float = ATTACK_ALPHA,
        release_alpha: float = RELEASE_ALPHA,
        hysteresis_ratio: float = HYSTERESIS_RATIO,
    ):
        self._lock = threading.Lock()
        self._th = tuple(float(v) for v in th)
        self.push_interval = max(0.05, float(push_interval))
        self.attack_alpha = max(0.05, min(1.0, float(attack_alpha)))
        self.release_alpha = max(0.05, min(1.0, float(release_alpha)))
        self.hysteresis_ratio = max(0.1, min(1.0, float(hysteresis_ratio)))
        self._window_sum_sq = 0.0
        self._window_count = 0
        self._smoothed_rms: float | None = None
        self._cur_level = -1
        self._last_push: float | None = None

    def set_thresholds(self, th) -> None:
        with self._lock:
            self._th = tuple(float(v) for v in th)

    def reset(self) -> None:
        with self._lock:
            self._window_sum_sq = 0.0
            self._window_count = 0
            self._smoothed_rms = None
            self._cur_level = -1
            self._last_push = None

    def feed_rms(self, rms: float, now: float) -> int | None:
        """喂入单帧归一化 RMS, 未到发送节拍返回 None, 到点则返回平滑后的 0-3 档位。"""
        clean_rms = float(rms) if math.isfinite(rms) and rms > 0.0 else 0.0
        with self._lock:
            self._window_sum_sq += clean_rms * clean_rms
            self._window_count += 1
            if self._last_push is not None and (now - self._last_push) < self.push_interval:
                return None
            win_rms = math.sqrt(self._window_sum_sq / self._window_count)
            self._window_sum_sq = 0.0
            self._window_count = 0
            if self._smoothed_rms is None:
                self._smoothed_rms = win_rms
            elif win_rms >= self._smoothed_rms:
                self._smoothed_rms += self.attack_alpha * (win_rms - self._smoothed_rms)
            else:
                self._smoothed_rms += self.release_alpha * (win_rms - self._smoothed_rms)
            level = _level_with_hysteresis(
                self._smoothed_rms,
                self._cur_level,
                self._th,
                hysteresis_ratio=self.hysteresis_ratio,
            )
            self._cur_level = level
            self._last_push = now
            return level


class AudioLevelPusher:
    """采集 + 分档 + 定时回调 (level 0-3)。回调在独立线程执行, 须线程安全。"""

    def __init__(self, level_cb, log=None, sensitivity: str = 'medium'):
        self.level_cb = level_cb
        self.log = log or (lambda s: None)
        self.sensitivity = str(sensitivity or 'medium').lower()
        self._th = thresholds_for(self.sensitivity)
        self._tracker = AudioLevelTracker(self._th)
        self.available = True
        self._stop = threading.Event()
        self._t: threading.Thread | None = None

    def start(self):
        if self._t is not None:
            return
        self._stop.clear()
        self._tracker.reset()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def set_sensitivity(self, name: str):
        """运行中切换灵敏度 (参数页改动立即生效, 不必重连/重启灯效)。"""
        self.sensitivity = str(name or 'medium').lower()
        self._th = thresholds_for(self.sensitivity)
        self._tracker.set_thresholds(self._th)
        self.log(f'[音频] 灵敏度 → {self.sensitivity} (阈值 {self._th[0]:.4f}/'
                 f'{self._th[1]:.3f}/{self._th[2]:.3f})')

    def stop(self):
        self._stop.set()
        if self._t is not None:
            self._t.join(timeout=3)
            self._t = None

    def _run(self):
        try:
            import pyaudiowpatch as pyaudio
        except Exception as e:
            self.available = False
            self.log(f'[音频] pyaudiowpatch 不可用: {e}')
            return
        p = None
        stream = None
        try:
            p = pyaudio.PyAudio()
            try:
                dev = p.get_default_wasapi_loopback()
            except Exception:
                self.log('[音频] 未找到 WASAPI loopback 设备')
                return
            rate = int(dev['defaultSampleRate'])
            ch = min(2, int(dev['maxInputChannels']))
            frames = 1024
            stream = p.open(format=pyaudio.paInt16, channels=ch, rate=rate,
                            input=True, input_device_index=dev['index'],
                            frames_per_buffer=frames)
            self.log(f'[音频] loopback 采集: {dev["name"]} @{rate}Hz')
            while not self._stop.is_set():
                data = stream.read(frames, exception_on_overflow=False)
                n = len(data) // 2
                if n == 0:
                    continue
                samples = struct.unpack(f'<{n}h', data[:n * 2])
                rms = math.sqrt(sum(s * s for s in samples) / n) / 32768.0
                level = self._tracker.feed_rms(rms, time.monotonic())
                if level is None:
                    continue
                try:
                    self.level_cb(level)
                except Exception as e:
                    self.log(f'[音频] 回调异常: {e}')
        except Exception as e:
            self.available = False
            self.log(f'[音频] 采集异常: {e}')
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass
