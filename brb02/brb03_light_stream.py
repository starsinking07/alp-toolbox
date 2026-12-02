"""Safe host-driven RGB stream controller for BRB03 (audio 0x15 & reactive 0x16)."""
from __future__ import annotations

import inspect
import threading
from typing import Callable

from . import brb03_protocol as wire
from .audio_sync import AudioLevelPusher
from .keypress_sync import KeyPressPusher

BRB03_EFFECT_REACTIVE = 6
BRB03_EFFECT_AUDIO = 7
BRB03_LOGO_MODE_REACTIVE = 3


class Brb03LightStreamController:
    """Manage BRB03 0x15 audio and 0x16 strip/logo keypress streams without impacting device IO."""

    def __init__(
        self,
        send_fn: Callable[..., bool],
        *,
        sensitivity: str = 'medium',
        simulated: bool = False,
        collecting: bool = False,
        async_send: bool = False,
        log: Callable[[str], None] | None = None,
        audio_factory=AudioLevelPusher,
        keypress_factory=KeyPressPusher,
    ):
        self._send_fn = send_fn
        self._send_accepts_timeout = self._detect_timeout_arg(send_fn)
        self._sensitivity = str(sensitivity or 'medium').lower()
        self._simulated = bool(simulated)
        self._collecting = bool(collecting)
        self._async_send = bool(async_send)
        self._log = log or (lambda _msg: None)
        self._audio_factory = audio_factory
        self._keypress_factory = keypress_factory

        self._lock = threading.Lock()
        self._connected = False
        self._model_id = ''
        self._rgb_on: bool | None = None
        self._effect: int | None = None
        self._logo_mode: int | None = None
        self._capturing = False
        self._paused = False
        self._active_mode: str | None = None
        self._active_keypress_zone: int | None = None
        self._strip_period_ms: int = 1000
        self._audio_pusher = None
        self._keypress_pusher = None
        self._pusher = None

        self._pending_keypress: bytes | None = None
        self._pending_audio: bytes | None = None
        self._dispatch_event = threading.Event()
        self._dispatch_stop = threading.Event()
        self._dispatch_thread: threading.Thread | None = None

    @staticmethod
    def _detect_timeout_arg(send_fn) -> bool:
        try:
            sig = inspect.signature(send_fn)
        except (TypeError, ValueError):
            return False
        for name, param in sig.parameters.items():
            if param.kind == inspect.Parameter.VAR_KEYWORD or name == 'lock_timeout':
                return True
        return False

    @property
    def active_mode(self) -> str | None:
        with self._lock:
            return self._active_mode

    def update_connection(self, connected: bool, model_id: str) -> None:
        with self._lock:
            self._connected = bool(connected)
            self._model_id = str(model_id or '')
            if not self._connected or self._model_id != 'BRB03':
                self._rgb_on = None
                self._effect = None
                self._logo_mode = None
            thread_to_join = self._sync_locked()
        if thread_to_join is not None:
            thread_to_join.join(timeout=1.0)

    def update_from_snapshot(self, snapshot: dict) -> None:
        if not isinstance(snapshot, dict):
            return
        with self._lock:
            if 'rgb_on' in snapshot:
                self._rgb_on = bool(snapshot['rgb_on'])
            rgb_effect = snapshot.get('rgb_effect')
            if isinstance(rgb_effect, dict) and 'effect' in rgb_effect:
                try:
                    self._effect = int(rgb_effect['effect'])
                except (TypeError, ValueError):
                    pass
            if isinstance(rgb_effect, dict) and 'speed' in rgb_effect:
                try:
                    self._strip_period_ms = max(300, min(1000, int(rgb_effect['speed'])))
                except (TypeError, ValueError):
                    pass
            decor = snapshot.get('decorative') or snapshot.get('logo_profile')
            if isinstance(decor, dict) and 'mode' in decor:
                try:
                    self._logo_mode = int(decor['mode'])
                except (TypeError, ValueError):
                    pass
            thread_to_join = self._sync_locked()
        if thread_to_join is not None:
            thread_to_join.join(timeout=1.0)

    def set_capturing(self, capturing: bool) -> None:
        with self._lock:
            self._capturing = bool(capturing)
            thread_to_join = self._sync_locked()
        if thread_to_join is not None:
            thread_to_join.join(timeout=1.0)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            thread_to_join = self._sync_locked()
        if thread_to_join is not None:
            thread_to_join.join(timeout=1.0)

    def set_sensitivity(self, sensitivity: str) -> None:
        name = str(sensitivity or 'medium').lower()
        with self._lock:
            self._sensitivity = name
            pusher = self._audio_pusher
        if pusher is not None and hasattr(pusher, 'set_sensitivity'):
            pusher.set_sensitivity(name)

    def stop(self) -> None:
        with self._lock:
            self._connected = False
            thread_to_join = self._sync_locked()
        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.5)

    def _desired_keypress_throttle_locked(self, kp_zone: int | None) -> float:
        if kp_zone == 1:
            return 0.04
        if kp_zone == 2:
            return 0.06
        if kp_zone == 0:
            return round(max(0.12, min(0.35, self._strip_period_ms * 0.0005)), 3)
        return 0.05

    def _desired_targets_locked(self) -> tuple[bool, int | None]:
        if (
            self._simulated
            or self._collecting
            or not self._connected
            or self._model_id != 'BRB03'
            or self._capturing
            or self._paused
        ):
            return False, None
        need_audio = (self._rgb_on is True and self._effect == BRB03_EFFECT_AUDIO)
        strip_reactive = (self._rgb_on is True and self._effect == BRB03_EFFECT_REACTIVE)
        logo_reactive = (self._logo_mode == BRB03_LOGO_MODE_REACTIVE)
        if strip_reactive and logo_reactive:
            kp_zone = 2
        elif strip_reactive:
            kp_zone = 0
        elif logo_reactive:
            kp_zone = 1
        else:
            kp_zone = None
        return need_audio, kp_zone

    def _ensure_dispatcher_locked(self) -> None:
        if not self._async_send:
            return
        if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
            return
        self._dispatch_stop.clear()
        self._dispatch_event.clear()
        t = threading.Thread(target=self._dispatch_loop, daemon=True, name='Brb03LightStreamSend')
        self._dispatch_thread = t
        t.start()

    def _stop_dispatcher_locked(self) -> threading.Thread | None:
        self._pending_keypress = None
        self._pending_audio = None
        thread = self._dispatch_thread
        if thread is None:
            return None
        self._dispatch_thread = None
        self._dispatch_stop.set()
        self._dispatch_event.set()
        return thread

    @staticmethod
    def _stop_pusher_quiet(pusher) -> None:
        if pusher is None:
            return
        try:
            pusher.stop()
        except Exception:
            pass

    def _sync_locked(self) -> threading.Thread | None:
        need_audio, kp_zone = self._desired_targets_locked()
        need_kp = (kp_zone is not None)
        had_audio = (self._audio_pusher is not None)
        had_kp = (self._keypress_pusher is not None)
        old_zone = self._active_keypress_zone

        if need_audio == had_audio and need_kp == had_kp:
            if need_kp and old_zone != kp_zone:
                self._active_keypress_zone = kp_zone
                self._log(f'[BRB03 灯效] 响应目标切换为 0x16 [{kp_zone:02d}]')
            if need_kp and self._keypress_pusher is not None and hasattr(self._keypress_pusher, 'set_throttle'):
                self._keypress_pusher.set_throttle(self._desired_keypress_throttle_locked(kp_zone))
            return None

        if had_audio and not need_audio:
            self._stop_pusher_quiet(self._audio_pusher)
            self._audio_pusher = None
            self._pending_audio = None
        if had_kp and not need_kp:
            self._stop_pusher_quiet(self._keypress_pusher)
            self._keypress_pusher = None
            self._pending_keypress = None
        self._active_keypress_zone = kp_zone

        if not need_audio and not need_kp:
            self._pusher = None
            self._active_mode = None
            return self._stop_dispatcher_locked()

        self._ensure_dispatcher_locked()
        if need_audio and self._audio_pusher is None:
            ap = self._audio_factory(self._push_audio_level, log=self._log, sensitivity=self._sensitivity)
            ap.start()
            self._audio_pusher = ap
            self._log('[BRB03 灯效] 已启动音频律动电平推送 (0x15)')
        if need_kp and self._keypress_pusher is None:
            kp = self._keypress_factory(self._push_keypress, log=self._log)
            if hasattr(kp, 'set_throttle'):
                kp.set_throttle(self._desired_keypress_throttle_locked(kp_zone))
            kp.start()
            self._keypress_pusher = kp
            self._log(f'[BRB03 灯效] 已启动按键响应事件推送 (0x16 [{kp_zone:02d}])')
        elif need_kp and self._keypress_pusher is not None and hasattr(self._keypress_pusher, 'set_throttle'):
            self._keypress_pusher.set_throttle(self._desired_keypress_throttle_locked(kp_zone))

        if self._audio_pusher is not None and self._keypress_pusher is not None:
            self._active_mode = 'audio+keypress'
            self._pusher = self._audio_pusher
        elif self._audio_pusher is not None:
            self._active_mode = 'audio'
            self._pusher = self._audio_pusher
        else:
            self._active_mode = 'keypress'
            self._pusher = self._keypress_pusher
        return None

    def _invoke_send(self, packet: bytes, lock_timeout: float) -> bool:
        if self._send_accepts_timeout:
            return bool(self._send_fn(packet, lock_timeout=lock_timeout))
        return bool(self._send_fn(packet))

    def _dispatch_loop(self) -> None:
        while not self._dispatch_stop.is_set():
            self._dispatch_event.wait(0.2)
            self._dispatch_event.clear()
            while not self._dispatch_stop.is_set():
                packet = None
                lock_timeout = 0.0
                with self._lock:
                    if self._pending_keypress is not None:
                        packet = self._pending_keypress
                        self._pending_keypress = None
                        lock_timeout = 0.12
                    elif self._pending_audio is not None:
                        packet = self._pending_audio
                        self._pending_audio = None
                        lock_timeout = 0.05
                if packet is None:
                    break
                try:
                    self._invoke_send(packet, lock_timeout)
                except Exception:
                    pass

    def _push_audio_level(self, level: int) -> None:
        try:
            wire_lvl = 1 if int(level) > 0 else 0
            packet = wire.audio_level(wire_lvl)
        except (TypeError, ValueError):
            return
        if not self._async_send:
            self._invoke_send(packet, 0.0)
            return
        with self._lock:
            if self._audio_pusher is None:
                return
            self._pending_audio = packet
            self._dispatch_event.set()

    def _push_keypress(self) -> None:
        with self._lock:
            zone = self._active_keypress_zone
            async_send = self._async_send
            if zone is None:
                return
            packet = wire.keypress(zone)
            if async_send:
                self._pending_keypress = packet
                self._dispatch_event.set()
                return
        self._invoke_send(packet, 0.0)
