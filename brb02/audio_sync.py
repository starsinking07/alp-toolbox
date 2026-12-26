# -*- coding: utf-8 -*-
"""音频同步电平源：WASAPI loopback 采集系统声音并提取鼓点与瞬态。

双机型 0x15 使用 0/1 控制灯带衰减和渐亮，独立保留 RMS 0–3 档接口。
依赖 pyaudiowpatch (WASAPI loopback); 不可用时 available=False。
"""
import math
import queue
import struct
import threading
import time
from collections import deque

# RMS → 档位阈值 (16bit 归一化到 0..1)
# ⚠️ 2026-10-21 主程序逆向: 官方的分档函数 (0x565F70) 用三个硬阈值 20 / 250 / 4000 切 4 档。
#    旧版直接按每块 1024 帧 (~21ms) 检查 `level != cur_level`, 会导致边界处高频闪烁 (最高 ~47Hz 抽搐);
#    2026-12-01 升级为: 窗口瞬态峰值融合 + 自适应动态包络 (AGC) + 快攻快放平滑 + 降档迟滞死区,
#    避免正常音量听歌时锁死在 3 档, 并保证恒定音量稳定零抽搐。
TH_1, TH_2, TH_3 = 0.002, 0.012, 0.05
PUSH_HZ = 4.9
PUSH_INTERVAL_S = 1.0 / PUSH_HZ
WIRE_PUSH_INTERVAL_S = 0.10   # 10Hz 推流节拍，匹配固件 ~100ms 渐亮与快节拍鼓点
ATTACK_ALPHA = 0.85
RELEASE_ALPHA = 0.72
HYSTERESIS_RATIO = 0.75
FIRMWARE_FADE_IN_S = 0.10     # 双机型 0x15 收到 0x01 后约 100ms 渐亮
FIRMWARE_FADE_OUT_S = 0.50    # 双机型 0x15 收到非 0x01 后约 500ms 衰减
WIRE_MIN_HOLD_S = 0.095       # 确保至少完成一次 100ms 渐亮周期，避免脉冲过短未亮先灭
WIRE_MAX_ON_S = 0.16          # 动态音乐到下一个或第二个发送节拍时收口
WIRE_MIN_OFF_S = 0.18         # 让 500ms 衰减过程在下次鼓点前显著降低亮度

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
        self._quiet_plateau_windows = 0
        self._prev_win_energy = 0.0
        self._cur_wire_level = 0
        self._wire_on_since: float | None = None
        self._wire_off_since: float | None = None
        self._wire_dynamic_since: float | None = None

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
            self._quiet_plateau_windows = 0
            self._prev_win_energy = 0.0
            self._cur_wire_level = 0
            self._wire_on_since = None
            self._wire_off_since = None
            self._wire_dynamic_since = None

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

    def _to_wire_level_locked(
        self,
        level: int,
        now: float | None = None,
        win_energy: float | None = None,
    ) -> int:
        # BRB02 3.0.3 / BRB03 1.1.2 renderers only treat 0x01 as lit; >=0x02 decays to dark!
        t1, _t2, t3 = self._th
        candidate = level > 0
        dynamic = (
            candidate
            and self._smoothed_rms is not None
            and self._env_peak > max(t1 * 2.5, self._env_floor * 1.06)
            and self._active_windows >= 3
        )
        if dynamic:
            ratio = 0.50 if t3 <= 0.035 else (0.82 if t3 >= 0.090 else 0.66)
            span = self._env_peak - self._env_floor
            beat_th = self._env_floor + span * ratio
            drop_th = self._env_floor + span * (ratio - 0.08)
            previous = self._prev_win_energy
            # A large local rise can still mark a beat while the envelope falls from a loud hit.
            onset_th = max(previous * 1.30, previous + t1,
                           min(beat_th, previous * (1.25 + 0.40 * ratio)))
            onset = (
                win_energy is not None
                and previous > 0.0
                and win_energy >= onset_th
            )
            if self._cur_wire_level == 1:
                candidate = self._smoothed_rms >= drop_th
            else:
                candidate = onset or self._smoothed_rms >= beat_th

        if now is not None:
            # A steady tone may already be lit when the first beat arrives.
            if dynamic and (candidate or self._cur_wire_level == 1):
                if self._wire_dynamic_since is None:
                    self._wire_dynamic_since = now
            else:
                self._wire_dynamic_since = None
            if self._cur_wire_level == 1 and self._wire_on_since is not None and level > 0:
                held = now - self._wire_on_since
                if held < WIRE_MIN_HOLD_S:
                    return 1
                if self._wire_dynamic_since is not None and now - self._wire_dynamic_since >= WIRE_MAX_ON_S:
                    candidate = False
            elif self._wire_off_since is not None and now - self._wire_off_since < WIRE_MIN_OFF_S:
                self._wire_dynamic_since = None
                return 0

        if candidate:
            if self._cur_wire_level == 0:
                self._wire_on_since = now
            self._cur_wire_level = 1
        else:
            if self._cur_wire_level == 1:
                self._wire_off_since = now
            self._cur_wire_level = 0
            self._wire_on_since = None
            self._wire_dynamic_since = None
        return self._cur_wire_level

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
            self._quiet_plateau_windows = 0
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
            if (
                self._env_peak > max(t1 * 1.06, win_energy * 1.08)
                and self._prev_win_energy > 0.0
                and abs(win_energy - self._prev_win_energy) <= max(t1, self._prev_win_energy * 0.15)
            ):
                self._quiet_plateau_windows += 1
            else:
                self._quiet_plateau_windows = 0
            if self._env_peak <= 0.0:
                self._env_peak = win_energy
            else:
                if win_energy > self._env_peak:
                    alpha_p = 0.40
                elif self._quiet_plateau_windows >= 5:
                    alpha_p = 0.65
                else:
                    alpha_p = 0.12
                self._env_peak += alpha_p * (win_energy - self._env_peak)
            if self._env_floor <= 0.0:
                self._env_floor = win_energy
            else:
                alpha_f = 0.30 if win_energy < self._env_floor else 0.04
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
        wire_lvl = self._to_wire_level_locked(level, now=now, win_energy=win_energy)
        self._prev_win_energy = win_energy
        return level, wire_lvl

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


_FFT_SIZE = 512
_FFT_ORDER = tuple(int(f'{i:09b}'[::-1], 2) for i in range(_FFT_SIZE))
_HANN = tuple(0.5 - 0.5 * math.cos(math.tau * i / (_FFT_SIZE - 1)) for i in range(_FFT_SIZE))
_HANN_SUM = sum(_HANN)
_FFT_TWIDDLES = tuple(
    tuple(complex(math.cos(math.pi * i / half), -math.sin(math.pi * i / half)) for i in range(half))
    for half in (1, 2, 4, 8, 16, 32, 64, 128, 256)
)
_FFT_BUTTERFLIES = tuple(
    (i, i + len(twiddles), twiddle)
    for twiddles in _FFT_TWIDDLES
    for start in range(0, _FFT_SIZE, 2 * len(twiddles))
    for i, twiddle in enumerate(twiddles, start)
)
_LOOPBACK_CHECK_S = 1.5
_PACKET_SILENCE_S = 0.14


class _PcmBeatEnergy:
    """Select a short PCM frame per push interval, then analyze its spectrum."""

    def __init__(self, rate: int, channels: int):
        self._channels = channels
        self._decimation = max(1, round(rate / 24000))
        self.frames = _FFT_SIZE * self._decimation
        self._sample_count = self.frames * channels
        self._pcm = struct.Struct(f'<{self._sample_count}h')
        stride = self._decimation * channels
        self._window = tuple((i * stride, (i + 1) * stride, _HANN[i]) for i in _FFT_ORDER)
        # A 3.5 ms box attenuates voice before choosing the strongest kick candidate.
        self._probe_size = round(rate * 0.0035)
        hz_per_bin = rate / self.frames
        self._bass_bins = slice(max(0, math.ceil(40 / hz_per_bin) - 1), math.floor(160 / hz_per_bin))
        self._buffer = bytearray()
        self.reset()

    def reset(self) -> None:
        self._buffer.clear()
        self._previous = ()
        self._candidate = None
        self._peak_bass_probe = -1.0
        self._peak_rms = 0.0

    def add(self, data: bytes) -> None:
        self._buffer.extend(data)
        for offset in range(0, len(self._buffer) - self._pcm.size + 1, self._pcm.size):
            samples = self._pcm.unpack_from(self._buffer, offset)
            rms = math.sqrt(math.sumprod(samples, samples) / self._sample_count) / 32768
            self._peak_rms = max(self._peak_rms, rms)
            width = self._probe_size * self._channels
            bass_probe = sum(
                (sum(samples[start + channel:start + width:self._channels])) ** 2
                for start in range(0, self._sample_count - width + 1, width)
                for channel in range(self._channels)
            )
            if bass_probe > self._peak_bass_probe:
                self._peak_bass_probe, self._candidate = bass_probe, samples
        consumed = len(self._buffer) // self._pcm.size * self._pcm.size
        del self._buffer[:consumed]

    def _spectrum(self, samples: tuple[int, ...]) -> list[float]:
        channels = self._channels
        if channels == 1:
            bins = [sum(samples[start:end]) * weight for start, end, weight in self._window]
        else:
            # One complex FFT carries two real channels with no cancellation in anti-phase stereo.
            bins = [
                complex(sum(samples[start:end:2]), sum(samples[start + 1:end:2])) * weight
                for start, end, weight in self._window
            ]
        for i, j, twiddle in _FFT_BUTTERFLIES:
            top = bins[i]
            bottom = bins[j] * twiddle
            bins[i], bins[j] = top + bottom, top - bottom
        scale = 2 / (_HANN_SUM * self._decimation * 32768)
        if channels == 1:
            return [abs(value) * scale for value in bins[1:_FFT_SIZE // 2]]
        return [
            math.hypot(abs(bins[i]), abs(bins[-i])) * (scale * 0.5)
            for i in range(1, _FFT_SIZE // 2)
        ]

    def take(self) -> tuple[float, float, float, float, float] | None:
        if self._candidate is None:
            return None
        samples, self._candidate = self._candidate, None
        rms, self._peak_rms = self._peak_rms, 0.0
        self._peak_bass_probe = -1.0
        if rms == 0.0:
            self._previous = ()
            return 0.0, 0.0, 0.0, 0.0, 0.0
        spectrum = self._spectrum(samples)
        band = self._bass_bins
        power = [value * value for value in spectrum]
        bass = math.sqrt(sum(power[band]))
        flux = [max(0.0, value - old) for value, old in zip(spectrum, self._previous)]
        self._previous = spectrum
        bass_flux = math.sqrt(sum(value * value for value in flux[band]))
        full_flux = math.sqrt(sum(value * value for value in flux))
        dominant = power.index(max(power))
        concentration = sum(power[max(0, dominant - 1):dominant + 2]) / max(sum(power), 1e-12)
        return rms, bass, bass_flux, full_flux, concentration


class _SpectralBeatGate:
    """Keep a steady signal lit and time-limit flashes from a recurrent beat."""

    def __init__(self):
        self._bass_history = deque(maxlen=14)
        self.reset()

    def reset(self):
        self._bass_history.clear()
        self._previous_rms = 0.0
        self._last_beat = -math.inf
        self._on_until = -math.inf

    def level(self, rms, bass, bass_flux, flux, concentration, now, thresholds):
        t1, _, t3 = thresholds
        bass_history = self._bass_history
        floor = sorted(bass_history)[len(bass_history) // 4] if bass_history else bass
        bass_history.append(bass)
        previous_rms, self._previous_rms = self._previous_rms, rms
        high = t3 <= 0.035
        low = t3 >= 0.090
        rise = max(t1 * (9.9 if low else 0.75), floor * (0.42 if low else 0.12))
        kick = bass > floor + rise and bass_flux > rise * 0.5
        broadband = previous_rms > 0 and rms > previous_rms * (1.50 if low else 1.35) and flux > rms * 0.23
        if concentration >= 0.84 and not kick:
            return 1
        if (kick or broadband) and now - self._last_beat >= 0.25:
            self._last_beat = now
            accented = high and bass - floor > max(t1 * 18, rms * 0.9)
            self._on_until = now + (0.155 if accented else WIRE_MIN_HOLD_S)
        if now - self._last_beat < 1.0:
            return int(now < self._on_until)
        # Broadband signals without recurring onsets still follow audible RMS.
        return 1


def _windows_render_endpoint() -> str | None:
    """Read the live WASAPI default ID even when PortAudio still has its old device list."""
    import ctypes
    from uuid import UUID

    ptr = ctypes.c_void_p
    call = ctypes.WINFUNCTYPE
    ole = ctypes.windll.ole32
    initialized = ole.CoInitializeEx(None, 0)
    # PortAudio may already have initialized this thread in a different COM apartment.
    if initialized < 0 and initialized != ctypes.c_long(0x80010106).value:  # RPC_E_CHANGED_MODE
        return None
    enumerator, endpoint, device_id = ptr(), ptr(), ptr()

    def method(obj, index, *args):
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ptr))).contents
        return call(ctypes.c_long, ptr, *args)(vtable[index])

    try:
        clsid = UUID('bcde0395-e52f-467c-8e3d-c4579291692e').bytes_le
        iid = UUID('a95664d2-9614-4f35-a746-de8db63617e6').bytes_le
        if ole.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(enumerator)) < 0:
            return None
        # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eMultimedia).
        if method(enumerator, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ptr))(
            enumerator, 0, 1, ctypes.byref(endpoint)
        ) < 0:
            return None
        if method(endpoint, 5, ctypes.POINTER(ptr))(endpoint, ctypes.byref(device_id)) < 0:
            return None
        return ctypes.wstring_at(device_id)
    finally:
        if device_id:
            ole.CoTaskMemFree(device_id)
        if endpoint:
            method(endpoint, 2)(endpoint)
        if enumerator:
            method(enumerator, 2)(enumerator)
        if initialized >= 0:
            ole.CoUninitialize()


class AudioLevelPusher:
    """采集并定时回调 0x15 二态电平。回调在独立线程执行，须线程安全。"""

    def __init__(self, level_cb, log=None, sensitivity: str = 'medium'):
        self.level_cb = level_cb
        self.log = log or (lambda s: None)
        self.sensitivity = str(sensitivity or 'medium').lower()
        self._th = thresholds_for(self.sensitivity)
        self._tracker = AudioLevelTracker(self._th, push_interval=WIRE_PUSH_INTERVAL_S)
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
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    @staticmethod
    def _open_loopback(pyaudio_mod, p, dev):
        rate = int(dev['defaultSampleRate'])
        ch = min(2, int(dev['maxInputChannels']))
        analyzer = _PcmBeatEnergy(rate, ch)
        packets = queue.Queue(maxsize=8)

        def callback(data, _frames, _time_info, _status):
            if data:
                packet = (time.monotonic(), data)
                try:
                    packets.put_nowait(packet)
                except queue.Full:
                    # Keep the newest audio when the consumer falls behind.
                    try:
                        packets.get_nowait()
                    except queue.Empty:
                        pass
                    packets.put_nowait(packet)
            return None, pyaudio_mod.paContinue

        options = dict(format=pyaudio_mod.paInt16, channels=ch, rate=rate, input=True,
                       input_device_index=dev['index'], frames_per_buffer=analyzer.frames)
        try:
            stream = p.open(**options, stream_callback=callback)
        except TypeError:
            stream = p.open(**options)
            packets = None
        return stream, packets, analyzer

    def _emit(self, level):
        try:
            self.level_cb(level)
        except Exception as error:
            self.log(f'[音频] 回调异常: {error}')

    def _run(self):
        try:
            import pyaudiowpatch as pyaudio
        except Exception as e:
            self.available = False
            self.log(f'[音频] pyaudiowpatch 不可用: {e}')
            self._emit(0)
            return
        p = None
        stream = None
        packets = None
        identity = None
        endpoint = None
        next_device_check = -math.inf
        last_packet = time.monotonic()
        last_push = None
        analyzer = None
        gate = _SpectralBeatGate()
        stats_counts = [0, 0]
        stats_min = 1.0
        stats_max = 0.0
        try:
            while not self._stop.is_set():
                now = time.monotonic()
                if now >= next_device_check:
                    next_device_check = now + _LOOPBACK_CHECK_S
                    try:
                        live_endpoint = (
                            _windows_render_endpoint() if getattr(pyaudio, 'pa', None) is not None else None
                        )
                        stream_inactive = False
                        if stream is not None:
                            is_active = getattr(stream, 'is_active', None)
                            if callable(is_active):
                                try:
                                    stream_inactive = not bool(is_active())
                                except Exception:
                                    stream_inactive = True
                        endpoint_lost = (
                            getattr(pyaudio, 'pa', None) is not None
                            and live_endpoint is None
                            and endpoint is not None
                        )
                        endpoint_changed = (
                            live_endpoint is not None
                            and live_endpoint != endpoint
                            and (endpoint is not None or p is not None)
                        )
                        if endpoint_lost or stream_inactive:
                            self._close_stream(stream)
                            stream = None
                            if endpoint_lost:
                                endpoint = None
                        if live_endpoint is not None:
                            endpoint = live_endpoint
                        if endpoint_changed or (stream is None and p is not None):
                            # Reinitialize PortAudio so its list follows Windows' endpoint change or hotplug.
                            self._close_stream(stream)
                            stream = None
                            old_backend, p = p, None
                            if old_backend is not None:
                                old_backend.terminate()
                        if p is None:
                            p = pyaudio.PyAudio()
                        dev = p.get_default_wasapi_loopback()
                        new_identity = (dev.get('index'), str(dev.get('name', '')))
                        if stream is None or new_identity != identity:
                            self._close_stream(stream)
                            stream = None
                            stream, packets, analyzer = self._open_loopback(pyaudio, p, dev)
                            action = '采集' if identity is None else (
                                '切换设备' if endpoint_changed or new_identity != identity else '重连设备'
                            )
                            identity = new_identity
                            self._tracker.reset()
                            gate = _SpectralBeatGate()
                            last_push = None
                            self.log(f'[音频] loopback {action}: {identity[1]} @{int(dev["defaultSampleRate"])}Hz')
                    except (OSError, LookupError, RuntimeError, ValueError) as error:
                        self.log(f'[音频] WASAPI loopback 暂不可用: {error}')

                data = b''
                try:
                    if stream is None:
                        self._stop.wait(0.05)
                    elif packets is not None:
                        try:
                            timestamp, data = packets.get(timeout=0.05)
                            last_packet = max(last_packet, timestamp)
                            if time.monotonic() - timestamp >= _PACKET_SILENCE_S:
                                data = b''
                        except queue.Empty:
                            pass
                    else:
                        available = getattr(stream, 'get_read_available', None)
                        if available is not None and available() < analyzer.frames:
                            self._stop.wait(0.05)
                        else:
                            data = stream.read(analyzer.frames, exception_on_overflow=False)
                            if data:
                                last_packet = time.monotonic()
                            else:
                                self._stop.wait(0.05)
                except Exception as error:
                    self.log(f'[音频] loopback 读取异常: {error}')
                    self._close_stream(stream)
                    stream = None
                if self._stop.is_set():
                    break
                now = time.monotonic()
                if data:
                    analyzer.add(data)
                if last_push is not None and now - last_push < WIRE_PUSH_INTERVAL_S:
                    continue
                if now - last_packet >= _PACKET_SILENCE_S:
                    if analyzer is not None:
                        analyzer.reset()
                    features = (0.0, 0.0, 0.0, 0.0, 0.0)
                else:
                    features = analyzer.take() if analyzer is not None else None
                    if features is None:
                        continue
                rms = features[0]
                rms_level = self._tracker.feed_rms(rms, now)
                if rms_level is None:
                    continue
                last_push = now
                if rms > 0.0 and rms_level > 0:
                    level = gate.level(*features, now, self._th)
                else:
                    gate.reset()
                    level = 0
                stats_min = min(rms, stats_min)
                if rms > stats_max:
                    stats_max = rms
                stats_counts[level] += 1
                if sum(stats_counts) >= 50:
                    if stats_max >= self._th[0]:
                        self.log(
                            f'[音频] 0x15 统计(50帧): 0={stats_counts[0]} 1={stats_counts[1]} '
                            f'rms={stats_min:.4f}..{stats_max:.4f}'
                        )
                    stats_counts = [0, 0]
                    stats_min = 1.0
                    stats_max = 0.0
                self._emit(level)
        except Exception as e:
            self.available = False
            self.log(f'[音频] 采集异常: {e}')
            self._emit(0)
        finally:
            self._close_stream(stream)
            try:
                if p is not None:
                    p.terminate()
            except Exception:
                pass
