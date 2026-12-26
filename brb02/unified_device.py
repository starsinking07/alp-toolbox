"""One active cooler session; BRB02 commands remain in its proven implementation."""
import asyncio
from concurrent.futures import Future, wait
import threading
import time
from .device import Brb02Device
from .device_models import (
    MODELS,
    ble_candidates,
    ble_direct_target,
    model_for_ble_name,
    model_info,
    usb_candidates,
)
from .device_trace import DeviceTrace, TracedTransport
from . import brb03_protocol as wire
from .brb03_connection import Brb03USB, Brb03Session
from .brb03_ble import Brb03BLE, Brb03RxPending
from .paired_ble import paired_ble_candidates


_PUSH_COMMANDS = (0x25, 0x13, 0x29, 0x28, 0x11)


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
    _PROBE_DISCONNECT_TIMEOUT = 1.0

    def __init__(self, conn_type='usb', config=None):
        super().__init__(conn_type)
        self.config = config
        self.model_id = ''
        self.preferred_model = getattr(config, 'device_model', 'auto')
        self.last_model = getattr(config, 'last_device_model', '')
        self.trace = DeviceTrace()
        self._session = None
        self._brb03_request_lock = threading.Lock()
        self._brb03_timeout_streak = 0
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
        self._push_revisions = {}
        self.last_rgb_on = self.last_gear_light = None
        self._push_lock = threading.Lock()
        self._pushed_events = {}
        self._candidate_ble = None
        self._pro_ble_address: str | None = None
        self._cached_address_backoff = {}
        self._rejected_pro_addresses = set()
        self._pro_direct_probe_next_ts = 0.0
        self._pro_probe: tuple[str, Future] | None = None
        self.last_ble_scan = {}
        self.last_connection_hint = ''

    @property
    def MAX_RPM(self):
        return MODELS[self.model_id].max_rpm if self.model_id in MODELS else 4800

    @property
    def connected(self):
        if self._connecting:
            return False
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

    def _remembered_pro_address(self) -> str:
        # Once BRB03 takes over the shared transport address, use the saved Pro address.
        address = self.ble_address if self._pro_ble_address is None else self._pro_ble_address
        return str(address or getattr(self.config, 'ble_address', '') or '').strip()

    def _pro_probe_pending(self, address: str | None = None) -> bool:
        probe = self._pro_probe
        return (probe is not None and not probe[1].done()
                and (address is None or probe[0] == address.upper()))

    def _probe_remembered_pro_ble(
        self,
        address: str,
        timeout: float = 4.0,
        *,
        cancel_event=None,
        observations: dict | None = None,
    ):
        from bleak import BleakClient
        from bleak.backends.device import BLEDevice
        from bleak.exc import BleakDeviceNotFoundError
        details = observations if observations is not None else {}

        def report(status, **info):
            details['remembered_pro_probe'] = {'address': address, 'status': status, **info}

        if cancel_event is not None and cancel_event.is_set():
            report('cancelled')
            raise InterruptedError('蓝牙探测已取消')
        if self._pro_probe_pending():
            report('cleanup_pending')
            return None

        abandoned = threading.Event()
        completed = Future()
        probe_timeout = max(float(timeout or 4.0) + 2.0, 2.0)
        target = ble_direct_target(address)

        async def identify(client):
            await client.connect()
            if not client.is_connected:
                return {'status': 'unreachable'}
            raw_name = await client.read_gatt_char('00002a00-0000-1000-8000-00805f9b34fb')
            gap_name = bytes(raw_name).decode('utf-8', errors='replace')
            gap_model = model_for_ble_name(gap_name)
            if gap_model == 'BRB02':
                return {'status': 'matched', 'model': 'BRB02'}
            return {'status': 'identity_rejected', 'reported_model': gap_model,
                    'name_present': bool(gap_name.strip(' \t\r\n\0'))}

        async def _disconnect_client(client_obj):
            if client_obj is None:
                return None
            try:
                await asyncio.wait_for(client_obj.disconnect(), self._PROBE_DISCONNECT_TIMEOUT)
                if client_obj.is_connected:
                    raise ConnectionError('临时蓝牙会话仍在线')
                return None
            except Exception as error:
                return {'status': 'disconnect_failed', 'error_type': type(error).__name__}

        async def run_probe():
            if abandoned.is_set():
                return {'status': 'cancelled'}
            attempts = ({'use_cached_services': False},)
            if isinstance(target, BLEDevice):
                attempts = (
                    {'use_cached_services': False},
                    {'use_cached_services': False, 'address_type': 'public'},
                )
            deadline_at = asyncio.get_running_loop().time() + probe_timeout
            result = {'status': 'unreachable'}
            for idx, winrt_opts in enumerate(attempts):
                if abandoned.is_set():
                    return {'status': 'cancelled'}
                remaining_probe = deadline_at - asyncio.get_running_loop().time()
                if remaining_probe <= 0:
                    return {'status': 'unreachable', 'error_type': 'TimeoutError'}
                client = BleakClient(target, timeout=timeout, winrt=dict(winrt_opts))
                task = asyncio.create_task(identify(client))
                retry_public = False
                try:
                    async with asyncio.timeout(remaining_probe):
                        while not task.done() and not abandoned.is_set():
                            await asyncio.wait({task}, timeout=0.05)
                        if task.done():
                            result = await task
                            if idx > 0 and isinstance(result, dict):
                                result['address_type_fallback'] = 'public'
                        else:
                            result = {'status': 'cancelled'}
                except BleakDeviceNotFoundError as error:
                    result = {'status': 'unreachable', 'error_type': type(error).__name__}
                    retry_public = (idx + 1 < len(attempts)) and not abandoned.is_set()
                except Exception as error:
                    result = {'status': 'unreachable', 'error_type': type(error).__name__}
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    disconnect_err = await _disconnect_client(client)
                    if disconnect_err is not None:
                        result = disconnect_err
                        retry_public = False
                if not retry_public:
                    break
            return result

        def probe_in_thread():
            try:
                result = asyncio.run(run_probe())
            except (Exception, asyncio.CancelledError) as error:
                result = {'status': 'unreachable', 'error_type': type(error).__name__}
            completed.set_result(result)

        # WinRT can block inside native Close(). Keep that wait off the device
        # worker and allow only one temporary probe while its cleanup is pending.
        thread = threading.Thread(target=probe_in_thread, name='BRB02-BLE-probe', daemon=True)
        deadline = time.monotonic() + probe_timeout + self._PROBE_DISCONNECT_TIMEOUT
        thread.start()
        self._pro_probe = (address.upper(), completed)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    report('cancelled')
                    raise InterruptedError('蓝牙探测已取消')
                if completed.done():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    report('unreachable', error_type='TimeoutError')
                    return None
                wait((completed,), timeout=min(0.05, remaining))
        finally:
            abandoned.set()

        result = completed.result()
        report(**result)
        if result['status'] == 'matched':
            return ('BRB02', None)
        if result['status'] == 'identity_rejected':
            self._rejected_pro_addresses.add(address.upper())
            self.last_connection_hint = '记忆蓝牙地址未能确认是风神 Pro，已跳过旧地址，正在等待重新扫描'
        return None

    def probe_ble(self, timeout=4, same_model=False, cancel_event=None):
        from copy import deepcopy
        self._candidate_ble = None
        observations = {}
        remembered = str(getattr(self.config, 'brb03_ble_address', '') or '').strip()
        known_addresses = {remembered: 'BRB03'} if remembered else {}
        pro_addr = self._remembered_pro_address()
        allow_pro_remembered = (
            self.preferred_model in ('', 'auto', 'BRB02')
            and not (same_model and self.model_id == 'BRB03')
        )
        if (
            pro_addr
            and allow_pro_remembered
            and pro_addr.upper() not in self._rejected_pro_addresses
            and pro_addr.upper() not in {k.upper() for k in known_addresses}
        ):
            known_addresses[pro_addr] = 'BRB02'
        async def discover():
            paired_observations = {}
            air, paired = await asyncio.gather(
                ble_candidates(timeout, observations=observations,
                    known_addresses=known_addresses, cancel_event=cancel_event),
                paired_ble_candidates(observations=paired_observations, cancel_event=cancel_event))
            observations['windows_paired'] = paired_observations
            # Prefer fresh advertisements when both sources describe the same MAC.
            merged = {}
            for model, dev in paired+air:
                merged[(model,str(getattr(dev,'address',id(dev))).upper())] = (model,dev)
            observations['combined_candidates'] = len(merged)
            return list(merged.values())
        candidate = None
        target_model = ((self.model_id if same_model else None)
                        or (self.preferred_model if self.preferred_model in MODELS else self.last_model))
        try:
            candidates = asyncio.run(discover())
            candidates = [pair for pair in candidates
                          if not self._pro_probe_pending(str(getattr(pair[1], 'address', '') or ''))]
            candidate = self._choose(candidates, self.model_id if same_model else None)
            if (
                candidate is None
                and self.conn_type == 'usb'
                and target_model in ('', 'auto', 'BRB02')
                and pro_addr
                and pro_addr.upper() not in self._rejected_pro_addresses
                and time.monotonic() >= self._cached_address_backoff.get(pro_addr, 0)
                and time.monotonic() >= self._pro_direct_probe_next_ts
            ):
                self._pro_direct_probe_next_ts = time.monotonic() + 15.0
                direct = self._probe_remembered_pro_ble(
                    pro_addr,
                    timeout=min(timeout or 4, 4),
                    cancel_event=cancel_event,
                    observations=observations,
                )
                if direct is not None:
                    self._pro_ble_address = pro_addr
                    candidate = direct
                    observations['combined_candidates'] = 1
        finally:
            self.last_ble_scan = deepcopy(observations)
            self.trace.event('ble_scan_result', **deepcopy(observations))
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('蓝牙探测已取消')
        self._candidate_ble = candidate
        if candidate:
            self.last_connection_hint = ''
        elif (observations.get('remembered_pro_probe') or {}).get('status') == 'identity_rejected':
            pass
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
                address = self._remembered_pro_address()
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
            needs_gap_verify = self.conn_type == 'ble' and (
                discovered is None
                or model_for_ble_name(getattr(discovered, 'name', None) or '') != model
                or (
                    isinstance(getattr(discovered, 'details', None), dict)
                    and discovered.details.get('alp_source') == 'windows_paired'
                )
            )
            self.trace.event('identified', model=model, channel=self.conn_type,
                             source='usb_vid_pid' if self.conn_type=='usb' else 'windows_paired_pending_gap'
                             if isinstance(getattr(discovered,'details',None),dict) and discovered.details.get('alp_source')=='windows_paired'
                             else 'gap_name_verification_required' if needs_gap_verify else 'ble_name')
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
                if self.conn_type == 'ble':
                    address = discovered.address if discovered is not None else self._remembered_pro_address()
                    if not address or self._pro_probe_pending(address):
                        return False
                    self.ble_address = address
                ok = super().connect(timeout=timeout, cancel_event=cancellation)
                if not ok:
                    if self.conn_type == 'ble' and discovered is None and address:
                        self._cached_address_backoff[address] = time.monotonic()+15
                        self.trace.event('cached_address_backoff', seconds=15)
                    return False
                if needs_gap_verify:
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
                if self.conn_type == 'ble':
                    # Fresh identification may establish that a previously rejected address is valid again.
                    self._pro_ble_address = self.ble_address
                    self._rejected_pro_addresses.discard(address.upper())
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
                    if self._pro_ble_address is None:
                        self._pro_ble_address = self._remembered_pro_address()
                    self.ble_address = discovered.address if discovered is not None else remembered_address
                self._t = TracedTransport(transport, self.trace)
                self._session = Brb03Session(
                    self._t, cancellation, harvest_pushes=self._harvest_brb03_unsolicited_pushes,
                    on_temperature_state=self._observe_temperature_state)
                self._passive_decoder = self._session.rx_decoder
                self._brb03_timeout_streak = 0
                self.firmware = wire.firmware_version(self._session.request(wire.query(1)))
            if cancellation.is_set():
                self.disconnect(); return False
            self._connection_live = True
            self.last_model = model
            self._connection_metadata = {'channel': self.conn_type, 'model': model,
                'vid': '0xE2B7', 'pid': f'0x{MODELS[model].pid:04X}',
                'ble_address': self.ble_address if self.conn_type == 'ble' else None,
                'identity_source': 'usb_vid_pid' if self.conn_type=='usb' else 'ble_gap_name'
                    if needs_gap_verify or (model == 'BRB03' and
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
        with self._push_lock:
            if self.model_id == 'BRB03':
                self.last_cooling = None
            self.last_rgb_effect = self.last_decorative = None
            self.last_rgb_on = self.last_gear_light = None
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
                'brb03_timeout_streak': self._brb03_timeout_streak,
                'last_heartbeat_at': self._last_heartbeat_ts or None,
                'last_heartbeat_hex': self._last_heartbeat.raw.hex(' ') if self._last_heartbeat else None,
                'trace': self.trace.snapshot()}

    def is_brb03_request_in_flight(self) -> bool:
        return self._brb03_request_lock.locked()

    def brb03_request(self, packet, allow_fixed=False, *, allow_control=False,
                      disconnect_on_timeout=False, before_send=None):
        # Include final push harvesting in the in-flight interval.
        with self._brb03_request_lock:
            return self._brb03_request(packet, allow_fixed, allow_control=allow_control,
                                       disconnect_on_timeout=disconnect_on_timeout, before_send=before_send)

    def _brb03_request(self, packet, allow_fixed=False, *, allow_control=False,
                       disconnect_on_timeout=False, before_send=None):
        if self.model_id != 'BRB03' or self._session is None:
            raise ConnectionError('当前未连接黑鲨风神 BRB03')
        if allow_fixed and not self.allow_fixed_experiment:
            raise ValueError('请先手动允许本次连接的 BRB03 固定转速实验')
        if allow_control:
            if not self.allow_controls:raise ValueError('请先启用本次连接的 BRB03 测试控制')
            Brb03Session.validate_control(packet)
        else:Brb03Session.validate(packet, allow_fixed)
        try:
            reply = self._session.request(packet, allow_fixed=allow_fixed, allow_control=allow_control,
                                          before_send=before_send)
            if reply is None:
                return None
            self._brb03_timeout_streak = 0
            self.trace.event('matched_reply', command=f'0x{reply.command:02X}', payload=reply.payload.hex(' '),
                             tail=reply.tail, integrity=reply.checksum_kind)
            return reply
        except Brb03RxPending as error:
            # Background temperature writes can be skipped. The poller already
            # handles a missed sample without releasing a healthy connection.
            if packet[2] == 0x07 and before_send is not None:
                return None
            if packet[2] == 0x25:
                raise Brb03Session._tag_write_sent(TimeoutError(str(error)), False) from error
            raise
        except (ValueError, InterruptedError):
            raise
        except Exception as error:
            fatal = isinstance(error, (ConnectionError, BufferError)) or not self.connected
            details = {}
            if isinstance(error, TimeoutError):
                fatal = fatal or disconnect_on_timeout
                if not fatal:
                    self._brb03_timeout_streak += 1
                details.update(timeout_kept_alive=not fatal, timeout_streak=self._brb03_timeout_streak,
                               write=bool(allow_fixed or allow_control))
            self.trace.error('request', error, command=f'0x{packet[2]:02X}', **details)
            if fatal:
                self.disconnect()
            raise
        finally:
            if self._session is not None:
                if self.conn_type == 'usb':
                    self._harvest_brb03_heartbeats()
                self._harvest_brb03_unsolicited_pushes()

    def _observe_temperature_state(self, command, payload):
        """Apply current-state replies even if their caller later fails to finish."""
        from .brb03_actions import _decode_snapshot
        name = 'cooling' if command == 0x25 else 'decorative'
        if payload is None:
            if name == 'decorative':
                self._commit_brb03_state(name, None, pushed=True)
            elif (self.last_cooling or {}).get('mode') == 'curve':
                # Wait for the next clean poll. Never publish the late response
                # as a gear change or interfere with independent logo demand.
                self._commit_brb03_state(name, None, invalidated=True)
            return
        try:
            value = _decode_snapshot(name, payload)
        except ValueError as error:
            self._commit_brb03_state(name, None, invalidated=True)
            self.trace.error('invalid_state_reply', error, command=f'0x{command:02X}')
            return
        self._commit_brb03_state(name, value)

    def _harvest_brb03_unsolicited_pushes(self):
        for frame in self._session.take_clean_pushes():
            if frame.command in _PUSH_COMMANDS:
                self._ingest_brb03_unsolicited_frame(frame, ignore_dirty=True)

    def _harvest_brb03_heartbeats(self):
        # Drained USB reports can be padded or contain several complete frames.
        # Consume each heartbeat once so stale traffic cannot extend liveness.
        pending = self._session.unsolicited
        latest = None
        for _ in range(len(pending)):
            raw = pending.popleft()
            if b'\x06' not in raw:
                pending.append(raw)
                continue
            frames = wire.ReceiveBuffer().feed(raw)
            retained = []
            for frame in frames:
                parsed = (wire.parse_heartbeat(frame.payload)
                          if frame.command == 6 and frame.checksum_kind != 'invalid' else None)
                if parsed is None:
                    retained.append(frame.raw)
                else:
                    self._last_heartbeat, self._last_heartbeat_ts = frame, time.time()
                    latest = parsed
            if len(retained) == len(frames):
                pending.append(raw)
            else:
                pending.extend(retained)
        return latest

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

    def _read_brb03_current(self, name, packet, decode):
        revision = None

        def remember_revision():
            nonlocal revision
            revision = self.brb03_push_revision(name)

        reply = self.brb03_request(packet, before_send=remember_revision)
        if revision is not None and revision != self.brb03_push_revision(name):
            return getattr(self, 'last_' + name)
        value = decode(reply.payload)
        self._commit_brb03_state(name, value)
        return value

    def get_cur_cooling(self):
        if self.model_id != 'BRB03':
            value = super().get_cur_cooling()
        else:
            from .brb03_cooling import decode
            return self._read_brb03_current('cooling', wire.query(0x25), decode)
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
            def decode_switch(payload):
                if payload not in (bytes([0]), bytes([1])):
                    raise ValueError('RGB 开关状态未确认')
                return bool(payload[0])
            return self._read_brb03_current('rgb_on', wire.query(0x11, 0), decode_switch)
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

    @property
    def logo_push_revision(self) -> int:
        return self.brb03_push_revision('decorative')

    def brb03_push_revision(self, name: str) -> int:
        with self._push_lock:
            return self._push_revisions.get(name, 0)

    def commit_brb03_readback(self, name, value):
        self._commit_brb03_state(name, value)

    def _commit_brb03_state(self, name, value, *, pushed=False, invalidated=False):
        # Single worker receives in wire order. Publish runs on the engine
        # thread, so replace the cache and pending value together.
        with self._push_lock:
            setattr(self, 'last_' + name, value)
            if name == 'decorative':
                self.brb03_temperature_sync = bool(value and value['group'] == 0)
            if pushed or invalidated:
                self._push_revisions[name] = self._push_revisions.get(name, 0) + 1
            if pushed:
                self._pushed_events[name] = value
            else:
                self._pushed_events.pop(name, None)

    def _ingest_brb03_unsolicited_frame(self, frame, *, ignore_dirty: bool = False):
        # A timed-out query can arrive while the worker polls for heartbeats.
        # Never publish it as a fresh physical-button event.
        if not ignore_dirty and self._session is not None and self._session.quarantine_push(frame):
            self._session.unsolicited.append(frame.raw)
            return
        if frame.checksum_kind == 'invalid':
            if self._session is not None:
                self._session.unsolicited.append(frame.raw)
            return
        cmd = frame.command
        payload = frame.payload
        if cmd == 0x25:
            from .brb03_cooling import decode
            decoded = decode(payload)
            if decoded.get('mode') in ('fixed', 'curve'):
                self._commit_brb03_state('cooling', decoded, pushed=True)
                self.trace.event('device_push_sync', command='0x25',
                                 level=decoded.get('level'), mode=decoded.get('mode'))
                return
            self._observe_temperature_state(cmd, None)
        elif cmd == 0x13 and len(payload) == 8:
            from .brb03_actions import _rgb_effect
            try:
                parsed = _rgb_effect(payload)
            except ValueError as error:
                self.trace.error('device_push_sync', error, command='0x13')
                return
            self._commit_brb03_state('rgb_effect', parsed, pushed=True)
            self.trace.event('device_push_sync', command='0x13', effect=parsed['effect'])
            return
        elif cmd == 0x29:
            from . import brb03_actions
            try:
                brb03_actions._check_logo_page(payload)
            except ValueError as error:
                self._commit_brb03_state('decorative', None, invalidated=True)
                self.trace.error('device_push_sync', error, command='0x29')
                return
            parsed = brb03_actions._light(payload, True)
            self._commit_brb03_state('decorative', parsed, pushed=True)
            self.trace.event('device_push_sync', command='0x29',
                             group=parsed.get('group'), slot=parsed.get('slot'))
            return
        elif cmd == 0x11 and len(payload) == 1 and payload[0] in (0, 1):
            self._commit_brb03_state('rgb_on', bool(payload[0]), pushed=True)
            return
        elif cmd == 0x28:
            from .brb03_actions import _gear_light
            try:
                parsed = _gear_light(payload)
            except ValueError as error:
                self.trace.error('device_push_sync', error, command='0x28')
                return
            self._commit_brb03_state('gear_light', parsed, pushed=True)
            return
        if self._session is not None:
            self._session.unsolicited.append(frame.raw)

    def pop_brb03_pushed_snapshot(self) -> dict:
        with self._push_lock:
            snapshot, self._pushed_events = self._pushed_events, {}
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
            if (frame and received != getattr(self, '_ble_heartbeat_seen', None)
                    and frame.command == 6 and frame.checksum_kind != 'invalid'
                    and wire.parse_heartbeat(frame.payload) is not None):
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
            nonblocking = seconds <= 0
            deadline = time.monotonic() + min(seconds, .3)
            with self._session._lock:
                self._harvest_brb03_heartbeats()
                # A zero USB timeout means wait forever. Bound an immediate poll
                # by both a 1 ms read and the number of already queued reports.
                immediate_reads = 16 if nonblocking else 0
                while immediate_reads > 0 or time.monotonic() < deadline:
                    if nonblocking:
                        immediate_reads -= 1
                    try:
                        chunk = self._t.read(1 if nonblocking else 50)
                    except Exception as error:
                        if not Brb03Session._timeout(error):
                            raise
                        if nonblocking:
                            break
                        continue
                    for frame in self._passive_decoder.feed(chunk):
                        if (frame.command == 6 and frame.checksum_kind != 'invalid'
                                and wire.parse_heartbeat(frame.payload) is not None):
                            self._last_heartbeat, self._last_heartbeat_ts = frame, time.time()
                        else: self._ingest_brb03_unsolicited_frame(frame)
        if self._last_heartbeat and time.time()-self._last_heartbeat_ts < 3.5:
            parsed_hb = wire.parse_heartbeat(self._last_heartbeat.payload)
            if parsed_hb is not None:
                self.last_power_good = parsed_hb['power_good']
                return {**parsed_hb, 'model': 'BRB03', 'status_source': 'heartbeat'}
        return None
