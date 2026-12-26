"""Safe host-driven RGB stream controller for BRB03 (audio 0x15 & reactive 0x16)."""
from __future__ import annotations

import inspect
import threading
import time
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
        self._inflight_cond = threading.Condition(self._lock)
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
        self._keypress_stream = None
        self._pusher = None

        self._pending_keypress: int | None = None
        self._keypress_generation = 0
        self._inflight_keypress_gen: int | None = None
        self._strip_cooldown_until = 0.0
        self._strip_retry_until = 0.0
        self._pending_audio: tuple[int, bytes] | None = None
        self._audio_stream: object | None = None
        self._inflight_audio_wire: int | None = None
        self._last_sent_audio_wire: int | None = None
        self._dispatch_event: threading.Event | None = None
        self._dispatch_stop: threading.Event | None = None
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
                self._last_sent_audio_wire = None
            retired_audio, dispatcher, wait_kp_gen = self._sync_locked()
        self._finish_sync(retired_audio, dispatcher, wait_kp_gen)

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
            retired_audio, dispatcher, wait_kp_gen = self._sync_locked()
        self._finish_sync(retired_audio, dispatcher, wait_kp_gen)

    def set_capturing(self, capturing: bool) -> None:
        with self._lock:
            self._capturing = bool(capturing)
            retired_audio, dispatcher, wait_kp_gen = self._sync_locked()
        self._finish_sync(retired_audio, dispatcher, wait_kp_gen)

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            retired_audio, dispatcher, wait_kp_gen = self._sync_locked()
        self._finish_sync(retired_audio, dispatcher, wait_kp_gen)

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
            retired_audio, dispatcher, wait_kp_gen = self._sync_locked()
        self._finish_sync(retired_audio, dispatcher, wait_kp_gen)

    def _desired_keypress_throttle_locked(self, kp_zone: int | None) -> float:
        if kp_zone == 1:
            return 0.04
        if kp_zone == 2:
            return 0.06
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
        # The old dispatcher owns the sender until its in-flight write exits.
        if self._dispatch_thread is not None:
            return
        stop_event = threading.Event()
        dispatch_event = threading.Event()
        self._dispatch_stop = stop_event
        self._dispatch_event = dispatch_event
        t = threading.Thread(
            target=self._dispatch_loop,
            args=(stop_event, dispatch_event),
            daemon=True,
            name='Brb03LightStreamSend',
        )
        self._dispatch_thread = t
        if self._pending_keypress is not None or self._pending_audio is not None:
            dispatch_event.set()
        t.start()

    def _stop_dispatcher_locked(self) -> threading.Thread | None:
        self._pending_keypress = None
        self._pending_audio = None
        thread = self._dispatch_thread
        if self._dispatch_stop is not None:
            self._dispatch_stop.set()
        if self._dispatch_event is not None:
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

    def _finish_sync(self, retired_audio, dispatcher, wait_kp_gen: int | None = None) -> None:
        # A capture callback can be waiting for the controller lock as it stops.
        self._stop_pusher_quiet(retired_audio)
        if wait_kp_gen is not None:
            with self._lock:
                if self._dispatch_thread is not threading.current_thread():
                    self._inflight_cond.wait_for(
                        lambda: self._inflight_keypress_gen != wait_kp_gen,
                        timeout=0.35,
                    )
        if dispatcher is not None and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=1.0)

    def _sync_locked(self):
        need_audio, kp_zone = self._desired_targets_locked()
        need_kp = (kp_zone is not None)
        had_audio = (self._audio_pusher is not None)
        had_kp = (self._keypress_pusher is not None)
        old_zone = self._active_keypress_zone
        wait_kp_gen: int | None = None
        if old_zone != kp_zone:
            self._active_keypress_zone = kp_zone
            self._keypress_generation += 1
            self._pending_keypress = None
            self._strip_cooldown_until = 0.0
            self._strip_retry_until = 0.0
            if self._inflight_keypress_gen is not None:
                wait_kp_gen = self._inflight_keypress_gen
            if self._dispatch_event is not None:
                self._dispatch_event.set()

        if need_audio == had_audio and need_kp == had_kp:
            if need_kp and old_zone != kp_zone:
                self._log(f'[BRB03 灯效] 响应目标切换为 0x16 [{kp_zone:02d}]')
            if need_kp and self._keypress_pusher is not None and hasattr(self._keypress_pusher, 'set_throttle'):
                self._keypress_pusher.set_throttle(self._desired_keypress_throttle_locked(kp_zone))
            return None, None, wait_kp_gen

        retired_audio = None
        if had_audio and not need_audio:
            retired_audio, self._audio_pusher = self._audio_pusher, None
            self._audio_stream = None
            self._pending_audio = None
            self._inflight_audio_wire = None
            self._last_sent_audio_wire = None
        if had_kp and not need_kp:
            self._keypress_stream = None
            self._stop_pusher_quiet(self._keypress_pusher)
            self._keypress_pusher = None

        if not need_audio and not need_kp:
            self._pusher = None
            self._active_mode = None
            return retired_audio, self._stop_dispatcher_locked(), wait_kp_gen

        self._ensure_dispatcher_locked()
        if need_audio and self._audio_pusher is None:
            self._last_sent_audio_wire = None
            audio_stream = object()
            ap = self._audio_factory(lambda level: self._push_audio_level(level, audio_stream),
                                     log=self._log, sensitivity=self._sensitivity)
            self._audio_stream = audio_stream
            self._audio_pusher = ap
            ap.start()
            self._log('[BRB03 灯效] 已启动音频律动电平推送 (0x15)')
        if need_kp and self._keypress_pusher is None:
            stream = self._keypress_stream = object()
            kp = self._keypress_factory(lambda: self._push_keypress(stream), log=self._log)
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
        return retired_audio, None, wait_kp_gen

    def _invoke_send(self, packet: bytes, lock_timeout: float) -> bool:
        if self._send_accepts_timeout:
            return bool(self._send_fn(packet, lock_timeout=lock_timeout))
        return bool(self._send_fn(packet))

    def _dispatch_loop(self, stop_event: threading.Event, dispatch_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                packet = None
                audio_stream = None
                keypress_generation = None
                wait = None
                with self._lock:
                    if stop_event.is_set():
                        break
                    dispatch_event.clear()
                    zone = self._pending_keypress
                    if zone == 0:
                        wait = max(0.0, self._strip_cooldown_until - time.monotonic())
                    if zone is not None and not wait:
                        if zone == 0 and self._strip_retry_until > 0.0:
                            remaining_retry = self._strip_retry_until - time.monotonic()
                            if remaining_retry <= 0.0:
                                self._pending_keypress = None
                                self._strip_retry_until = 0.0
                                continue
                            lock_timeout = min(0.12, max(0.005, remaining_retry))
                        else:
                            lock_timeout = 0.12
                        packet = wire.keypress(zone)
                        keypress_generation = self._keypress_generation
                        self._inflight_keypress_gen = keypress_generation
                        self._pending_keypress = None
                    elif self._pending_audio is not None:
                        audio_wire, packet = self._pending_audio
                        self._pending_audio = None
                        if audio_wire == self._last_sent_audio_wire:
                            continue
                        audio_stream = self._audio_stream
                        self._inflight_audio_wire = audio_wire
                        lock_timeout = 0.05
                if packet is None:
                    dispatch_event.wait(wait)
                    continue
                if stop_event.is_set():
                    if keypress_generation is not None:
                        with self._lock:
                            self._inflight_keypress_gen = None
                            self._inflight_cond.notify_all()
                    break
                try:
                    sent_ok = self._invoke_send(packet, lock_timeout)
                except Exception:
                    sent_ok = False
                with self._lock:
                    if keypress_generation is not None:
                        self._inflight_keypress_gen = None
                        self._inflight_cond.notify_all()
                    if audio_stream is not None and audio_stream is self._audio_stream:
                        self._inflight_audio_wire = None
                        if sent_ok:
                            self._last_sent_audio_wire = audio_wire
                    elif zone == 0 and keypress_generation == self._keypress_generation:
                        now = time.monotonic()
                        if sent_ok:
                            # Firmware only accepts another strip wave after the current one ends.
                            self._strip_cooldown_until = now + self._strip_period_ms / 1000 + 0.03
                            self._strip_retry_until = 0.0
                        elif not stop_event.is_set() and self._active_keypress_zone == 0:
                            if self._strip_retry_until <= 0.0:
                                self._strip_retry_until = now + 0.60
                            if now < self._strip_retry_until:
                                if self._pending_keypress is None:
                                    self._pending_keypress = 0
                                self._strip_cooldown_until = now + 0.02
                            else:
                                self._strip_retry_until = 0.0
        finally:
            with self._lock:
                self._dispatch_thread = None
                self._dispatch_stop = None
                self._dispatch_event = None
                if self._active_mode is not None:
                    self._ensure_dispatcher_locked()

    def _push_audio_level(self, level: int, audio_stream: object) -> None:
        try:
            wire_lvl = 1 if int(level) > 0 else 0
            packet = wire.audio_level(wire_lvl)
        except (TypeError, ValueError):
            return
        with self._lock:
            if audio_stream is not self._audio_stream:
                return
            if self._async_send:
                if self._pending_audio is not None:
                    if self._pending_audio[0] == wire_lvl:
                        return
                elif wire_lvl == (
                    self._inflight_audio_wire
                    if self._inflight_audio_wire is not None else self._last_sent_audio_wire
                ):
                    return
                self._pending_audio = (wire_lvl, packet)
                if self._dispatch_event is not None:
                    self._dispatch_event.set()
                return
            if wire_lvl == self._last_sent_audio_wire:
                return
        if self._invoke_send(packet, 0.0):
            with self._lock:
                if audio_stream is self._audio_stream:
                    self._last_sent_audio_wire = wire_lvl

    def _push_keypress(self, stream: object) -> None:
        with self._lock:
            zone = self._active_keypress_zone
            async_send = self._async_send
            if zone is None or stream is not self._keypress_stream:
                return
            if async_send:
                self._pending_keypress = zone
                if self._dispatch_event is not None:
                    self._dispatch_event.set()
                return
        self._invoke_send(wire.keypress(zone), 0.0)
