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
#    2026-12-01 升级为: 窗口瞬态峰值融合 + 自适应动态包络 (AGC) + 快攻快放平滑 + 降档迟滞死区,
#    避免正常音量听歌时锁死在 3 档, 并保证恒定音量稳定零抽搐。
TH_1, TH_2, TH_3 = 0.002, 0.012, 0.05
PUSH_HZ = 4.9
PUSH_INTERVAL_S = 1.0 / PUSH_HZ
ATTACK_ALPHA = 0.85
RELEASE_ALPHA = 0.72
HYSTERESIS_RATIO = 0.75
FIRMWARE_FADE_IN_S = 0.10     # 双机型 0x15 收到 0x01 后约 100ms 渐亮
FIRMWARE_FADE_OUT_S = 0.50    # 双机型 0x15 收到非 0x01 后约 500ms 衰减
WIRE_MIN_HOLD_S = 0.095       # 确保至少完成一次 100ms 渐亮周期，避免脉冲过短未亮先灭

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
    """将高频音频块聚合为严格限频、瞬态敏感且带自适应包络与迟滞的 0-3 电平输出。"""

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
        self._window_peak = 0.0
        self._smoothed_rms: float | None = None
        self._cur_level = -1
        self._last_push: float | None = None
        self._env_peak = 0.0
        self._env_floor = 0.0
        self._active_windows = 0
        self._silent_windows = 0
        self._cur_wire_level = 0
        self._wire_on_since: float | None = None

    def set_thresholds(self, th) -> None:
        with self._lock:
            self._th = tuple(float(v) for v in th)

    def reset(self) -> None:
        with self._lock:
            self._window_sum_sq = 0.0
            self._window_count = 0
            self._window_peak = 0.0
            self._smoothed_rms = None
            self._cur_level = -1
            self._last_push = None
            self._env_peak = 0.0
            self._env_floor = 0.0
            self._active_windows = 0
            self._silent_windows = 0
            self._cur_wire_level = 0
            self._wire_on_since = None

    def _effective_thresholds_locked(self) -> tuple[float, float, float]:
        t1, t2, t3 = self._th
        if self._active_windows < 3 or self._env_peak <= t1 * 2.5:
            return self._th
        if t3 <= 0.035:
            r2, r3 = 0.28, 0.62
        elif t3 >= 0.090:
            r2, r3 = 0.48, 0.84
        else:
            r2, r3 = 0.36, 0.72
        base = max(t1, min(self._env_floor, self._env_peak * 0.55))
        span = max(self._env_peak - base, self._env_peak * 0.25)
        if self._env_peak > t3:
            eff_t2 = max(t2, base + span * r2)
            eff_t3 = max(t3, base + span * r3)
        else:
            eff_t2 = max(t1 * 1.6, min(t2, base + span * r2))
            eff_t3 = max(eff_t2 * 1.4, min(t3, base + span * r3))
        eff_t2 = max(eff_t2, t1 * 1.05)
        eff_t3 = max(eff_t3, eff_t2 * 1.08)
        return (t1, eff_t2, eff_t3)

    def to_wire_level(self, level: int) -> int:
        """Map internal 0-3 tier to firmware-verified 0x15 binary trigger (0x01=lit, 0x00=decay)."""
        with self._lock:
            return self._to_wire_level_locked(level)

    def _to_wire_level_locked(self, level: int, now: float | None = None) -> int:
        if level <= 0:
            self._cur_wire_level = 0
            self._wire_on_since = None
            return 0
        # BRB02 3.0.3 / BRB03 1.1.2 renderers only treat 0x01 as lit; >=0x02 decays to dark!
        t1, _t2, t3 = self._th
        candidate = 1
        if (
            self._active_windows >= 3
            and self._env_peak > max(t1 * 2.5, self._env_floor * 1.45)
            and self._smoothed_rms is not None
        ):
            ratio = 0.35 if t3 <= 0.035 else (0.65 if t3 >= 0.090 else 0.50)
            beat_th = self._env_floor + (self._env_peak - self._env_floor) * ratio
            if self._cur_wire_level == 1:
                candidate = 1 if self._smoothed_rms >= beat_th * 0.88 else 0
            else:
                candidate = 1 if self._smoothed_rms >= beat_th else 0
        if candidate == 1:
            if self._cur_wire_level == 0 and now is not None:
                self._wire_on_since = now
            self._cur_wire_level = 1
            return 1
        if (
            now is not None
            and self._cur_wire_level == 1
            and self._wire_on_since is not None
            and (now - self._wire_on_since) < WIRE_MIN_HOLD_S
        ):
            return 1
        self._cur_wire_level = 0
        self._wire_on_since = None
        return 0

    def _feed_locked(self, rms: float, now: float) -> tuple[int, int] | None:
        clean_rms = float(rms) if math.isfinite(rms) and rms > 0.0 else 0.0
        self._window_sum_sq += clean_rms * clean_rms
        self._window_count += 1
        if clean_rms > self._window_peak:
            self._window_peak = clean_rms
        if self._last_push is not None and (now - self._last_push) < self.push_interval:
            return None
        win_rms = math.sqrt(self._window_sum_sq / self._window_count)
        win_energy = 0.65 * self._window_peak + 0.35 * win_rms
        self._window_sum_sq = 0.0
        self._window_count = 0
        self._window_peak = 0.0

        t1 = self._th[0]
        if win_energy < t1:
            self._silent_windows += 1
            if self._silent_windows >= 3:
                self._env_peak *= 0.80
                self._env_floor *= 0.80
            if self._silent_windows >= 8:
                self._env_peak = 0.0
                self._env_floor = 0.0
                self._active_windows = 0
        else:
            self._silent_windows = 0
            self._active_windows += 1
            if self._env_peak <= 0.0:
                self._env_peak = win_energy
            else:
                alpha_p = 0.35 if win_energy > self._env_peak else 0.06
                self._env_peak += alpha_p * (win_energy - self._env_peak)
            if self._env_floor <= 0.0:
                self._env_floor = win_energy
            else:
                alpha_f = 0.28 if win_energy < self._env_floor else 0.04
                self._env_floor += alpha_f * (win_energy - self._env_floor)

        eff_th = self._effective_thresholds_locked()
        if self._smoothed_rms is None:
            self._smoothed_rms = win_energy
        elif win_energy >= self._smoothed_rms:
            self._smoothed_rms += self.attack_alpha * (win_energy - self._smoothed_rms)
        else:
            self._smoothed_rms += self.release_alpha * (win_energy - self._smoothed_rms)
        if win_energy < t1 * 0.5 and self._silent_windows >= 2:
            self._smoothed_rms = min(self._smoothed_rms * 0.1, t1 * 0.5)

        level = _level_with_hysteresis(
            self._smoothed_rms,
            self._cur_level,
            eff_th,
            hysteresis_ratio=self.hysteresis_ratio,
        )
        self._cur_level = level
        self._last_push = now
        return level, self._to_wire_level_locked(level, now=now)

    def feed_rms(self, rms: float, now: float) -> int | None:
        """喂入单帧归一化 RMS, 未到发送节拍返回 None, 到点则返回平滑后的 0-3 档位。"""
        with self._lock:
            res = self._feed_locked(rms, now)
            return None if res is None else res[0]

    def feed_wire_level(self, rms: float, now: float) -> int | None:
        """喂入单帧归一化 RMS, 到点返回适配固件 0x15 渲染器的二态字节 (0 或 1)。"""
        with self._lock:
            res = self._feed_locked(rms, now)
            return None if res is None else res[1]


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

    @staticmethod
    def _close_stream(stream) -> None:
        if stream is None:
            return
        try:
            stream.stop_stream()
            stream.close()
        except Exception:
            pass

    @staticmethod
    def _open_loopback(pyaudio_mod, p, frames: int):
        dev = p.get_default_wasapi_loopback()
        rate = int(dev['defaultSampleRate'])
        ch = min(2, int(dev['maxInputChannels']))
        stream = p.open(format=pyaudio_mod.paInt16, channels=ch, rate=rate,
                        input=True, input_device_index=dev['index'],
                        frames_per_buffer=frames)
        return stream, dev.get('index'), str(dev.get('name', '')), rate

    def _run(self):
        try:
            import pyaudiowpatch as pyaudio
        except Exception as e:
            self.available = False
            self.log(f'[音频] pyaudiowpatch 不可用: {e}')
            return
        p = None
        stream = None
        frames = 1024
        try:
            p = pyaudio.PyAudio()
            try:
                stream, cur_index, cur_name, rate = self._open_loopback(pyaudio, p, frames)
            except Exception:
                self.log('[音频] 未找到 WASAPI loopback 设备')
                return
            self.log(f'[音频] loopback 采集: {cur_name} @{rate}Hz')

            last_dev_check = time.monotonic()
            stats_counts = [0, 0]
            stats_min = 1.0
            stats_max = 0.0
            stats_total = 0

            while not self._stop.is_set():
                now = time.monotonic()
                if now - last_dev_check >= 2.5:
                    last_dev_check = now
                    try:
                        new_dev = p.get_default_wasapi_loopback()
                        new_idx = new_dev.get('index')
                        new_name = str(new_dev.get('name', ''))
                        if (new_idx, new_name) != (cur_index, cur_name):
                            self._close_stream(stream)
                            stream, cur_index, cur_name, rate = self._open_loopback(pyaudio, p, frames)
                            self._tracker.reset()
                            self.log(f'[音频] loopback 切换设备: {cur_name} @{rate}Hz')
                            continue
                    except Exception:
                        pass

                try:
                    data = stream.read(frames, exception_on_overflow=False)
                except Exception as read_err:
                    self._close_stream(stream)
                    stream = None
                    if self._stop.wait(0.5):
                        break
                    try:
                        stream, cur_index, cur_name, rate = self._open_loopback(pyaudio, p, frames)
                        self._tracker.reset()
                        self.log(f'[音频] loopback 重连设备: {cur_name} @{rate}Hz')
                        continue
                    except Exception:
                        raise read_err

                n = len(data) // 2
                if n == 0:
                    continue
                samples = struct.unpack(f'<{n}h', data[:n * 2])
                rms = math.sqrt(sum(s * s for s in samples) / n) / 32768.0
                if rms < stats_min:
                    stats_min = rms
                if rms > stats_max:
                    stats_max = rms
                level = self._tracker.feed_wire_level(rms, time.monotonic())
                if level is None:
                    continue
                stats_counts[1 if level > 0 else 0] += 1
                stats_total += 1
                if stats_total >= 50:
                    if stats_max >= self._th[0]:
                        self.log(
                            f'[音频] 0x15 统计(50帧): 0={stats_counts[0]} 1={stats_counts[1]} '
                            f'rms={stats_min:.4f}..{stats_max:.4f}'
                        )
                    stats_counts = [0, 0]
                    stats_min = 1.0
                    stats_max = 0.0
                    stats_total = 0
                try:
                    self.level_cb(level)
                except Exception as e:
                    self.log(f'[音频] 回调异常: {e}')
        except Exception as e:
            self.available = False
            self.log(f'[音频] 采集异常: {e}')
        finally:
            self._close_stream(stream)
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass
