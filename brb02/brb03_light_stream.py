"""Safe host-driven RGB stream controller for BRB03 (audio 0x15 & reactive 0x16)."""
from __future__ import annotations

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
        send_fn: Callable[[bytes], bool],
        *,
        sensitivity: str = 'medium',
        simulated: bool = False,
        collecting: bool = False,
        log: Callable[[str], None] | None = None,
        audio_factory=AudioLevelPusher,
        keypress_factory=KeyPressPusher,
    ):
        self._send_fn = send_fn
        self._sensitivity = str(sensitivity or 'medium').lower()
        self._simulated = bool(simulated)
        self._collecting = bool(collecting)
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
            self._sync_locked()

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
            self._sync_locked()

    def set_capturing(self, capturing: bool) -> None:
        with self._lock:
            self._capturing = bool(capturing)
            self._sync_locked()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            self._sync_locked()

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
            self._sync_locked()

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

    def _sync_locked(self) -> None:
        desired = self._desired_mode_locked()
        if desired == self._active_mode:
            return
        old = self._pusher
        self._pusher = None
        self._active_mode = None
        if old is not None:
            try:
                old.stop()
            except Exception:
                pass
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

    def _push_audio_level(self, level: int) -> None:
        try:
            packet = wire.audio_level(level)
        except ValueError:
            return
        self._send_fn(packet)

    def _push_keypress(self) -> None:
        self._send_fn(wire.keypress(0))
