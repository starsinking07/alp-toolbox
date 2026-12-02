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


class Brb03LightStreamController:
    """Manage BRB03 0x15 audio and 0x16 keypress streams without impacting device IO."""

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
        self._capturing = False
        self._paused = False
        self._active_mode: str | None = None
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
            pusher = self._pusher if self._active_mode == 'audio' else None
        if pusher is not None and hasattr(pusher, 'set_sensitivity'):
            pusher.set_sensitivity(name)

    def stop(self) -> None:
        with self._lock:
            self._connected = False
            thread_to_join = self._sync_locked()
        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.5)

    def _desired_mode_locked(self) -> str | None:
        if (
            self._simulated
            or self._collecting
            or not self._connected
            or self._model_id != 'BRB03'
            or self._capturing
            or self._paused
            or self._rgb_on is not True
        ):
            return None
        if self._effect == BRB03_EFFECT_AUDIO:
            return 'audio'
        if self._effect == BRB03_EFFECT_REACTIVE:
            return 'keypress'
        return None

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

    def _sync_locked(self) -> threading.Thread | None:
        desired = self._desired_mode_locked()
        if desired == self._active_mode:
            return None
        old = self._pusher
        self._pusher = None
        self._active_mode = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
        self._pending_keypress = None
        self._pending_audio = None
        if desired is None:
            return self._stop_dispatcher_locked()
        self._ensure_dispatcher_locked()
        if desired == 'audio':
            pusher = self._audio_factory(self._push_audio_level, log=self._log, sensitivity=self._sensitivity)
            pusher.start()
            self._pusher = pusher
            self._active_mode = 'audio'
            self._log('[BRB03 灯效] 已启动音频律动电平推送 (0x15)')
        elif desired == 'keypress':
            pusher = self._keypress_factory(self._push_keypress, log=self._log)
            pusher.start()
            self._pusher = pusher
            self._active_mode = 'keypress'
            self._log('[BRB03 灯效] 已启动按键响应事件推送 (0x16)')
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
            packet = wire.audio_level(level)
        except ValueError:
            return
        if not self._async_send:
            self._invoke_send(packet, 0.0)
            return
        with self._lock:
            if self._active_mode != 'audio':
                return
            self._pending_audio = packet
            self._dispatch_event.set()

    def _push_keypress(self) -> None:
        packet = wire.keypress(0)
        if not self._async_send:
            self._invoke_send(packet, 0.0)
            return
        with self._lock:
            if self._active_mode != 'keypress':
                return
            self._pending_keypress = packet
            self._dispatch_event.set()
