"""One active cooler session; BRB02 commands remain in its proven implementation."""
import asyncio
from collections import deque
import threading
import time
from .device import Brb02Device
from .device_models import MODELS, ble_candidates, model_for_ble_name, model_info, usb_candidates
from .device_trace import DeviceTrace, TracedTransport
from . import brb03_protocol as wire
from .brb03_connection import Brb03USB, Brb03Session
from .brb03_ble import Brb03BLE
from .paired_ble import paired_ble_candidates


class CombinedCancel:
    def __init__(self, *events): self.events = [e for e in events if e is not None]
    def is_set(self): return any(e.is_set() for e in self.events)
    def wait(self, timeout=None):
        deadline = time.monotonic()+timeout if timeout is not None else None
        while not self.is_set():
            if deadline is not None and time.monotonic() >= deadline: return False
            time.sleep(.02)
        return True


class UnifiedDevice(Brb02Device):
    unified = True

    def __init__(self, conn_type='usb', config=None):
        super().__init__(conn_type)
        self.config = config
        self.model_id = ''
        self.preferred_model = getattr(config, 'device_model', 'auto')
        self.last_model = getattr(config, 'last_device_model', '')
        self.trace = DeviceTrace()
        self._session = None
        self._connecting = False
        self._connection_live = False
        self._connection_metadata = {}
        self._session_cancel = threading.Event()
        self._passive_decoder = wire.ReceiveBuffer()
        self._last_heartbeat = None
        self._last_heartbeat_ts = 0.0
        self.allow_fixed_experiment = False
        self.allow_controls = False
        self.brb03_temperature_sync = False
        self.last_cooling = None
        self.last_switches = None
        self.last_power_good = None
        self.last_rgb_effect = None
        self.last_decorative = None
        self._pushed_events = deque(maxlen=16)
        self._candidate_ble = None
        self._cached_address_backoff = {}
        self._rejected_pro_addresses = set()
        self.last_ble_scan = {}
        self.last_connection_hint = ''

    @property
    def MAX_RPM(self):
        return MODELS[self.model_id].max_rpm if self.model_id in MODELS else 4800

    @property
    def connected(self):
        if self.model_id == 'BRB03':
            try: live = self._t is not None and self._t.is_connected
            except Exception: live = False
        else:
            live = super().connected
        self._connection_live = bool(live)
        return self._connection_live

    def _choose(self, candidates, preferred=None):
        wanted = preferred or self.preferred_model
        if wanted in MODELS:
            candidates = [pair for pair in candidates if pair[0] == wanted]
        elif self.last_model in MODELS:
            matching = [pair for pair in candidates if pair[0] == self.last_model]
            if matching: candidates = matching
        if len(candidates) > 1:
            raise ConnectionError('发现多台散热器，请在系统设置的设备型号中选择，或只保留一台连接')
        return candidates[0] if candidates else None

    def probe_usb(self, same_model=False):
        return self._choose(usb_candidates(), self.model_id if same_model else None)

    def probe_ble(self, timeout=4, same_model=False, cancel_event=None):
        from copy import deepcopy
        observations = {}
        remembered = getattr(self.config, 'brb03_ble_address', '')
        async def discover():
            paired_observations = {}
            air, paired = await asyncio.gather(
                ble_candidates(timeout, observations=observations,
                    known_addresses={remembered: 'BRB03'} if remembered else {}, cancel_event=cancel_event),
                paired_ble_candidates(observations=paired_observations, cancel_event=cancel_event))
            observations['windows_paired'] = paired_observations
            # Prefer fresh advertisements when both sources describe the same MAC.
            merged = {}
            for model, dev in paired+air:
                merged[(model,str(getattr(dev,'address',id(dev))).upper())] = (model,dev)
            observations['combined_candidates'] = len(merged)
            return list(merged.values())
        try:
            candidates = asyncio.run(discover())
            candidate = self._choose(candidates, self.model_id if same_model else None)
        finally:
            self.last_ble_scan = deepcopy(observations)
            self.trace.event('ble_scan_result', **deepcopy(observations))
        self._candidate_ble = candidate
        target_model = ((self.model_id if same_model else None)
                        or (self.preferred_model if self.preferred_model in MODELS else self.last_model))
        if candidate:
            self.last_connection_hint = ''
        elif target_model == 'BRB03':
            self.last_connection_hint = (
                '未发现广播中或 Windows 已连接的散热器；BRB03 可能已过 60 秒广播窗口或不在可发现状态，'
                '请按机身键/重新通电（或长按 7 秒重进配对）后再扫描'
            )
        else:
            self.last_connection_hint = '未发现广播中或 Windows 已连接的散热器，请确认设备蓝牙状态后重试'
        self.trace.event('ble_discovery', found_model=candidate[0] if candidate else None)
        return candidate

    def connect(self, timeout=None, cancel_event=None, allow_pairing=False):
        if cancel_event is not None and cancel_event.is_set(): return False
        if self._t is not None and self.connected: return True
        self.disconnect()
        self._session_cancel = threading.Event()
        cancellation = CombinedCancel(cancel_event, self._session_cancel)
        self.last_connection_hint = ''
        self._connection_metadata = {'attempted_channel': self.conn_type, 'preferred_model': self.preferred_model}
        self._connecting = True
        started = time.monotonic()
        self.trace.set_context(model='', channel=self.conn_type, session_id=f'{time.monotonic_ns():x}')
        self.trace.event('connect_attempt', channel=self.conn_type, preferred_model=self.preferred_model)
        try:
            if self.conn_type == 'usb':
                candidate = self.probe_usb()
            else:
                candidate, self._candidate_ble = self._candidate_ble, None
                if candidate is not None: candidate = self._choose([candidate])
                remembered = getattr(self.config, 'last_device_model', '')
                address = (getattr(self.config, 'brb03_ble_address', '') if remembered == 'BRB03'
                           else self.ble_address if remembered in ('', 'BRB02') else '')
                cached_model = 'BRB03' if remembered == 'BRB03' else 'BRB02'
                compatible = self.preferred_model not in MODELS or self.preferred_model == cached_model
                scanned = False
                # A user-requested scan must be able to discover a different model
                # even when the previous Pro address is still saved.
                if candidate is None and (allow_pairing or cached_model == 'BRB03'):
                    candidate = self.probe_ble(min(timeout or 6, 12 if allow_pairing else 6),
                                               cancel_event=cancellation)
                    self._candidate_ble = None
                    scanned = True
                if (candidate is None and address and compatible and cached_model != 'BRB03' and
                        address.upper() not in self._rejected_pro_addresses and
                        time.monotonic() >= self._cached_address_backoff.get(address, 0)):
                    candidate = (cached_model, None)
                if candidate is None and not scanned:
                    candidate = self.probe_ble(min(timeout or 6, 6), cancel_event=cancellation)
                    self._candidate_ble = None
            if candidate is None:
                self.trace.event('not_found', channel=self.conn_type)
                return False
            model, discovered = candidate
            self.trace.event('identified', model=model, channel=self.conn_type,
                             source='usb_vid_pid' if self.conn_type=='usb' else 'windows_paired_pending_gap'
                             if isinstance(getattr(discovered,'details',None),dict) and discovered.details.get('alp_source')=='windows_paired'
                             else 'ble_name' if discovered is not None else 'gap_name_verification_required')
            self._connection_metadata.update(model=model, pid=f'0x{MODELS[model].pid:04X}')
            self.model_id = model
            self.trace.set_context(model=model, channel=self.conn_type, session_id=self.trace.context['session_id'])
            self.firmware = ''
            self.last_cooling = self.last_switches = None
            self._rgb_cfg_head = None
            self._rgb_cfg_ts = 0.0
            self._last_heartbeat = None
            self._last_heartbeat_ts = 0.0
            if model == 'BRB02':
                if self.conn_type == 'ble' and discovered is not None:
                    self.ble_address = discovered.address
                ok = super().connect(timeout=timeout, cancel_event=cancellation)
                if not ok:
                    if self.conn_type == 'ble' and discovered is None and address:
                        self._cached_address_backoff[address] = time.monotonic()+15
                        self.trace.event('cached_address_backoff', seconds=15)
                    return False
                if self.conn_type == 'ble' and discovered is None:
                    # A remembered address is not identity proof. Verify GAP name
                    # before publishing a model or sending any application command.
                    raw_name = self._t._sched(self._t._client.read_gatt_char(
                        '00002a00-0000-1000-8000-00805f9b34fb'), timeout=4, cancel_event=cancellation)
                    gap_name = bytes(raw_name).decode('utf-8', errors='replace')
                    gap_model = model_for_ble_name(gap_name)
                    if gap_model != model:
                        self._rejected_pro_addresses.add(address.upper())
                        self.trace.event('cached_pro_identity_rejected', reported_model=gap_model,
                                         name_present=bool(gap_name.strip(' \t\r\n\0')))
                        self.disconnect()
                        self.model_id = ''
                        self.last_connection_hint = '记忆蓝牙地址未能确认是风神 Pro，已跳过旧地址，正在等待重新扫描'
                        return False
                elif self.conn_type == 'ble':
                    # Fresh identification may establish that a previously rejected address is valid again.
                    self._rejected_pro_addresses.discard(discovered.address.upper())
                self._t = TracedTransport(self._t, self.trace)
            else:
                if self.conn_type == 'usb':
                    transport = Brb03USB(discovered)
                else:
                    remembered_address = getattr(self.config, 'brb03_ble_address', '') if discovered is None else None
                    # The tester can subscribe/query without creating a Windows
                    # bond. Pair only for a concrete ATT authentication/encryption
                    # error and explicit user permission; never for missing AE30.
                    from bleak.exc import BleakGATTProtocolError
                    try:
                        transport = Brb03BLE.open(cancel=cancellation, device=discovered,
                            timeout=timeout or 6, pair=False, address=remembered_address, trace=self.trace)
                    except BleakGATTProtocolError as error:
                        if not allow_pairing or int(error.code) not in (0x05,0x0F) or cancellation.is_set():
                            raise
                        self.trace.event('ble_auth_pair_retry', att_code=f'0x{int(error.code):02X}')
                        transport = Brb03BLE.open(cancel=cancellation, device=discovered,
                            timeout=timeout or 6, pair=True, address=remembered_address, trace=self.trace)
                    self.ble_address = discovered.address if discovered is not None else remembered_address
                self._t = TracedTransport(transport, self.trace)
                self._session = Brb03Session(self._t, cancellation)
                self.firmware = wire.firmware_version(self._session.request(wire.query(1)))
            if cancellation.is_set():
                self.disconnect(); return False
            self._connection_live = True
            self.last_model = model
            self._connection_metadata = {'channel': self.conn_type, 'model': model,
                'vid': '0xE2B7', 'pid': f'0x{MODELS[model].pid:04X}',
                'ble_address': self.ble_address if self.conn_type == 'ble' else None,
                'identity_source': 'usb_vid_pid' if self.conn_type=='usb' else 'ble_gap_name'
                    if discovered is None or (model == 'BRB03' and
                        (getattr(discovered, 'name', None) != wire.DEVICE_NAME or
                         isinstance(getattr(discovered,'details',None),dict) and discovered.details.get('alp_source')=='windows_paired'))
                    else 'ble_advertisement'}
            if model == 'BRB03':
                if self.conn_type == 'usb':
                    self._connection_metadata.update(interface=self._t.interface,
                        ep_in=f'0x{self._t.ep_in:02X}', ep_out=f'0x{self._t.ep_out:02X}')
                else:
                    self._connection_metadata.update(service=wire.BLE_SERVICE_UUID,
                        write=wire.BLE_WRITE_UUID, notify=wire.BLE_NOTIFY_UUID,
                        pairing_requested=bool((getattr(self._t, 'info', {}) or {}).get('pairing_requested', False)), ble_details=dict(getattr(self._t, 'info', {}) or {}))
            self.trace.event('connected', model=model, channel=self.conn_type,
                             elapsed_ms=round((time.monotonic()-started)*1000))
            return True
        except InterruptedError as error:
            self.trace.event('connect_cancelled', message=str(error))
            self.disconnect()
            raise
        except Exception as error:
            if self.conn_type == 'ble' and locals().get('discovered', True) is None:
                failed_address = locals().get('address')
                if failed_address:
                    self._cached_address_backoff[failed_address] = time.monotonic()+15
                    self.trace.event('cached_address_backoff', seconds=15)
            self.trace.error('connect', error, model=self.trace.context.get('model', ''), channel=self.conn_type,
                             elapsed_ms=round((time.monotonic()-started)*1000))
            self.disconnect()
            raise
        finally:
            self._connecting = False

    def cancel_pending(self, reason='requested'):
        self.trace.event('cancel_requested', reason=reason)
        self._session_cancel.set()

    def disconnect(self):
        if self._t is not None:
            self.trace.event('disconnect', model=self.model_id, channel=self.conn_type)
        if not self._connecting: self._session_cancel.set()
        self._session = None
        super().disconnect()
        self._connection_live = False
        self.allow_fixed_experiment = False
        self.allow_controls = False
        self.brb03_temperature_sync = False
        self.last_power_good = None
        self.last_rgb_effect = None
        self.last_decorative = None
        self._pushed_events.clear()
        self._passive_decoder = wire.ReceiveBuffer()

    def diagnostic_snapshot(self):
        # Cached fields only. In particular, no firmware query, USB enumeration or GATT read.
        from copy import deepcopy
        return {**model_info(self), 'connected_cached': self._connection_live,
                'ble_scan': deepcopy(self.last_ble_scan), 'connection_hint': self.last_connection_hint,
                'identity_state': 'connected' if self._connection_live else 'last_seen' if self.model_id else 'unknown',
                'last_model': self.last_model, 'firmware': self.firmware or None,
                'transport': dict(self._connection_metadata), 'cooling': self.last_cooling,
                'switches': self.last_switches, 'power_good': self.last_power_good,
                'fixed_experiment_enabled': self.allow_fixed_experiment,
                'controls_enabled':self.allow_controls,'logo_temperature_sync':self.brb03_temperature_sync,
                'last_heartbeat_at': self._last_heartbeat_ts or None,
                'last_heartbeat_hex': self._last_heartbeat.raw.hex(' ') if self._last_heartbeat else None,
                'trace': self.trace.snapshot()}

    def brb03_request(self, packet, allow_fixed=False, *, allow_control=False):
        if self.model_id != 'BRB03' or self._session is None:
            raise ConnectionError('当前未连接黑鲨风神 BRB03')
        if allow_fixed and not self.allow_fixed_experiment:
            raise ValueError('请先手动允许本次连接的 BRB03 固定转速实验')
        if allow_control:
            if not self.allow_controls:raise ValueError('请先启用本次连接的 BRB03 测试控制')
            Brb03Session.validate_control(packet)
        else:Brb03Session.validate(packet, allow_fixed)
        self._passive_decoder.pending.clear()
        try:
            reply = self._session.request(packet, allow_fixed=allow_fixed, allow_control=allow_control)
            self.trace.event('matched_reply', command=f'0x{reply.command:02X}', payload=reply.payload.hex(' '),
                             tail=reply.tail, integrity=reply.checksum_kind)
            return reply
        except Exception as error:
            self.trace.error('request', error, command=f'0x{packet[2]:02X}')
            # A timed-out reply has no sequence id; do not reuse this session.
            self.disconnect()
            raise

    def send_brb03_stream(self, packet, *, lock_timeout: float = 0.0) -> bool:
        """Send 0x15/0x16 stream packet non-blockingly without breaking the active session."""
        session = self._session
        if (self.model_id != 'BRB03' or not self._connection_live
                or session is None or not self.allow_controls):
            return False
        try:
            return bool(session.try_send_stream(packet, lock_timeout=lock_timeout))
        except Exception:
            return False

    def _send(self, frame, wait_s=0.45, max_rx=6):
        if self.model_id != 'BRB03': return super()._send(frame, wait_s, max_rx)
        # Inherited Pro helpers can never bypass BRB03's query/write boundary.
        reply = self.brb03_request(frame, allow_fixed=False)
        return [(reply.command, reply.payload)]

    def get_firmware_version(self):
        if self.model_id == 'BRB03': return self.firmware or '?'
        value = super().get_firmware_version()
        if value and value != '?': self.firmware = value
        return value

    def get_cur_cooling(self):
        if self.model_id != 'BRB03':
            value = super().get_cur_cooling()
        else:
            payload = self.brb03_request(wire.query(0x25)).payload
            from .brb03_cooling import decode
            value = decode(payload)
        self.last_cooling = value
        return value

    def get_curve(self, *args, **kwargs):
        return None if self.model_id == 'BRB03' else super().get_curve(*args, **kwargs)

    def get_on_off_vector(self):
        if self.model_id == 'BRB03':
            data = self.brb03_request(wire.query(3)).payload
            value = {'smart_startstop': bool(data[0]), 'power_on': bool(data[1])}
        else: value = super().get_on_off_vector()
        self.last_switches = value
        return value

    def get_rgb_switch(self):
        if self.model_id == 'BRB03':
            return bool(self.brb03_request(wire.query(0x11, 0)).payload[0])
        return super().get_rgb_switch()

    def get_rgb_effect(self):
        return None if self.model_id == 'BRB03' else super().get_rgb_effect()

    def set_fixed_rpm(self, rpm, level=None, src=None, **kwargs):
        if self.model_id != 'BRB03': return super().set_fixed_rpm(rpm, level=level, src=src, **kwargs)
        packet = wire.cooling_fixed(1, int(rpm), gear=1 if level is None else level)
        return self.brb03_request(packet, allow_fixed=True)

    def mark_host_control(self):
        if self.model_id != 'BRB03': return super().mark_host_control()

    def push_host_info(self, entries):
        if self.model_id != 'BRB03': return super().push_host_info(entries)

    def _ingest_brb03_unsolicited_frame(self, frame):
        if frame.checksum_kind == 'invalid':
            if self._session is not None:
                self._session.unsolicited.append(frame.raw)
            return
        cmd = frame.command
        payload = frame.payload
        if cmd == 0x25 and len(payload) in (5, 15):
            from .brb03_cooling import decode
            decoded = decode(payload)
            if decoded.get('mode') in ('fixed', 'curve'):
                self.last_cooling = decoded
                self._pushed_events.append(('cooling', decoded))
                self.trace.event('device_push_sync', command='0x25',
                                 level=decoded.get('level'), mode=decoded.get('mode'))
                return
        elif cmd == 0x13 and len(payload) == 8:
            from . import brb03_actions
            parsed = {'effect': payload[0], **brb03_actions._light(payload)}
            self.last_rgb_effect = parsed
            self._pushed_events.append(('rgb_effect', parsed))
            self.trace.event('device_push_sync', command='0x13', effect=parsed['effect'])
            return
        elif cmd == 0x29 and len(payload) == 9:
            from . import brb03_actions
            parsed = brb03_actions._light(payload, True)
            self.last_decorative = parsed
            self.brb03_temperature_sync = (parsed.get('group') == 0)
            self._pushed_events.append(('decorative', parsed))
            self.trace.event('device_push_sync', command='0x29',
                             group=parsed.get('group'), slot=parsed.get('slot'))
            return
        if self._session is not None:
            self._session.unsolicited.append(frame.raw)

    def pop_brb03_pushed_snapshot(self) -> dict:
        snapshot = {}
        while self._pushed_events:
            key, val = self._pushed_events.popleft()
            snapshot[key] = val
        return snapshot

    def poll_report(self, seconds=1.1):
        if self.model_id != 'BRB03':
            res = super().poll_report(seconds)
            if isinstance(res, dict):
                flag = res.get('flag')
                pg = (flag == 1) if flag in (0, 1) else None
                self.last_power_good = pg
                res = {**res, 'power_good': pg}
            return res
        if not self._connection_live or self._t is None or self._session is None:return None
        if self.conn_type == 'ble':
            transport = self._t.transport
            frame = transport.last_heartbeat
            received = transport.last_heartbeat_at
            if frame and received != getattr(self, '_ble_heartbeat_seen', None):
                self._ble_heartbeat_seen = received
                if not getattr(transport, 'traces_notifications', False):
                    self.trace.frame('rx', frame.raw, layer='heartbeat')
                self._last_heartbeat, self._last_heartbeat_ts = frame, time.time()
            if self._session._lock.acquire(blocking=False):
                try:
                    for _ in range(16):
                        try:
                            raw = self._t.read(0)
                        except Exception as error:
                            if Brb03Session._timeout(error):
                                break
                            raise
                        try:
                            parsed_frame = wire.parse_received(raw)
                        except ValueError:
                            self._session.unsolicited.append(bytes(raw))
                        else:
                            self._ingest_brb03_unsolicited_frame(parsed_frame)
                finally:
                    self._session._lock.release()
        else:
            deadline = time.monotonic()+min(seconds, .3)
            with self._session._lock:
                while time.monotonic() < deadline:
                    try: chunk = self._t.read(50)
                    except Exception as error:
                        if Brb03Session._timeout(error): continue
                        raise
                    for frame in self._passive_decoder.feed(chunk):
                        if frame.command == 6 and len(frame.payload) == 4:
                            self._last_heartbeat, self._last_heartbeat_ts = frame, time.time()
                        else: self._ingest_brb03_unsolicited_frame(frame)
        if self._last_heartbeat and time.time()-self._last_heartbeat_ts < 3.5:
            parsed_hb = wire.parse_heartbeat(self._last_heartbeat.payload)
            if parsed_hb is not None:
                self.last_power_good = parsed_hb['power_good']
                return {**parsed_hb, 'model': 'BRB03', 'status_source': 'heartbeat'}
        return None
