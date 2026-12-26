"""BRB03-only transport session with stricter command matching than the official event wait.

The official application wakes on any non-heartbeat event, without a general
return code. We deliberately require a matching command for supported queries;
a matched raw reply is not confirmation that a setting took effect.
"""
from collections import deque
import errno
import threading
import time
from . import brb03_protocol as wire
from .lighting_specs import logo_spec

# Only verified read-only commands that the device never sends as unsolicited pushes
# (0x06/0x13/0x25/0x29 can be pushed on heartbeats or physical button presses).
_BARRIER_COMMANDS = (0x01, 0x03, 0x23)


class Brb03USB:
    """Endpoints come from a single interrupt interface, never BRB02 constants."""
    def __init__(self, device):
        self.device = device
        self._closed = False
        if (device.idVendor, device.idProduct) != (wire.VID, wire.PID):
            raise ValueError('BRB03 adapter only accepts E2B7:7002')
        configuration = device.get_active_configuration()
        pairs = []
        for interface in configuration:
            endpoints = [e for e in interface if e.bmAttributes & 3 == 3]
            inputs = [e.bEndpointAddress for e in endpoints if e.bEndpointAddress & 0x80]
            outputs = [e.bEndpointAddress for e in endpoints if not e.bEndpointAddress & 0x80]
            if len(inputs) == len(outputs) == 1 and interface.bAlternateSetting == 0:
                pairs.append((interface.bInterfaceNumber, inputs[0], outputs[0]))
        if len(pairs) != 1:
            raise ValueError('BRB03 interrupt interface is missing or ambiguous; no IO performed')
        self.interface, self.ep_in, self.ep_out = pairs[0]

    @property
    def is_connected(self):
        if self._closed: return False
        try:
            # Only cached descriptor access; actual unplug errors surface on IO.
            self.device.get_active_configuration()
            return True
        except Exception:
            return False

    @classmethod
    def open(cls):
        import usb.core
        from .transport_usb import _backend
        devices = list(usb.core.find(idVendor=wire.VID, idProduct=wire.PID,
                                    backend=_backend(), find_all=True) or [])
        if len(devices) != 1:
            raise ConnectionError('未找到 BRB03 USB 设备' if not devices else '发现多台 BRB03，请只连接一台后再试')
        return cls(devices[0])

    def write(self, data):
        if self._closed or len(data) > 65:
            raise ValueError('USB closed or frame too large')
        packet = bytes(data).ljust(65, b'\0')
        try:
            written = self.device.write(self.ep_out, packet, 400)
        except Exception as exc:
            if not isinstance(exc, TimeoutError) and Brb03Session._timeout(exc):
                raise TimeoutError(f'BRB03 USB 传输超时: {exc}') from exc
            raise
        if written != len(packet):
            raise IOError('Short BRB03 USB write')

    def read(self, timeout_ms):
        if self._closed:
            raise ConnectionError('BRB03 USB closed')
        try:
            return bytes(self.device.read(self.ep_in, 65, timeout_ms))
        except Exception as exc:
            if not isinstance(exc, TimeoutError) and Brb03Session._timeout(exc):
                raise TimeoutError(f'BRB03 USB 传输超时: {exc}') from exc
            raise

    def close(self):
        if not self._closed:
            self._closed = True
            import usb.util
            usb.util.dispose_resources(self.device)


class USBReportBuffer(wire.ReceiveBuffer):
    """Recognize an independent USB report at a read boundary after truncation."""

    def __init__(self, on_lost_fragment):
        super().__init__()
        self._on_lost_fragment = on_lost_fragment

    def feed(self, chunk):
        if (self.pending and 4 <= len(chunk) <= 65 and chunk[0] == 0xA5
                and wire.rx_checksum_ok(chunk[:chunk[1]])):
            # Prefer a valid continuation, even if the payload contains A5.
            joined = self.pending + chunk
            if not wire.rx_checksum_ok(joined[:joined[1]]):
                # Never consume a fresh report as the missing tail. A heartbeat
                # can restart framing but cannot confirm the current logo page.
                self._on_lost_fragment(self.pending)
                self.pending.clear()
        return super().feed(chunk)


class Brb03Session:
    def __init__(self, transport, cancel=None, clock=time.monotonic, *, harvest_pushes=None,
                 on_lost_logo=None, on_temperature_state=None):
        self.transport = transport
        self._has_pending_rx = getattr(transport, 'has_pending_rx', None)
        self._take_pending_rx = getattr(transport, 'take_pending_rx', None)
        self.cancel = cancel if cancel is not None else threading.Event()
        self.clock = clock
        self._lock = threading.Lock()
        # USB polling, pre-send draining and reply waits consume one byte stream
        # under _lock. A timeout ends the wait, not the unfinished frame.
        self._on_lost_logo = on_lost_logo
        self._on_temperature_state = on_temperature_state
        self.rx_decoder = (USBReportBuffer(self._lost_fragment)
                           if self._has_pending_rx is None and (on_temperature_state or on_lost_logo)
                           else wire.ReceiveBuffer())
        self.unsolicited = deque(maxlen=32)
        self._recent_unsolicited = deque(maxlen=512)
        self._harvest_pushes = harvest_pushes
        self._stale_rx_dirty = False
        self._dirty_cmd = None
        self._dirty_cmds = set()

    def _temperature_state(self, command, payload=None):
        """Deliver a matched state or revoke its authority in receive order."""
        if command not in (0x25, 0x29):
            return
        if self._on_temperature_state:
            if self._harvest_pushes:
                self._harvest_pushes()
            self._on_temperature_state(command, payload)
        elif command == 0x29 and payload is None and self._on_lost_logo:
            self._on_lost_logo()

    def _lost_fragment(self, tail):
        if len(tail) < 3:
            self._temperature_state(0x25)
            self._temperature_state(0x29)
        else:
            self._temperature_state(tail[2])

    def _record_unsolicited(self, frame, *, extra_blocked=None):
        # Decide at arrival, before a later FIFO barrier in the same read can
        # clear the quarantine. Only confirmed pushes enter the harvest queue.
        if (self.quarantine_push(frame) or frame.command == extra_blocked
                or frame.checksum_kind == 'invalid'):
            return
        # A single read may contain many frames. Flush a full batch before
        # deque eviction even if the 256-read drain window is not over yet.
        if len(self._recent_unsolicited) == self._recent_unsolicited.maxlen and self._harvest_pushes:
            self._harvest_pushes()
        self._recent_unsolicited.append(frame)

    @property
    def quarantine_all_pushes(self):
        # A retained USB prefix alone does not imply an outstanding command.
        # BLE can discard a partial notification, so keep its conservative fence.
        return self._stale_rx_dirty and not self._dirty_cmds and self._has_pending_rx is not None

    def quarantine_push(self, frame) -> bool:
        """A quarantined reply can revoke a send reason but never authorize one."""
        if not self.quarantine_all_pushes and frame.command not in self._dirty_cmds:
            return False
        if frame.checksum_kind != 'invalid':
            self._temperature_state(frame.command)
        return True

    @staticmethod
    def validate(packet, allow_fixed=False):
        frame = wire.parse(packet)
        if len(packet) != packet[1]:
            raise ValueError('Outgoing BRB03 frame must have exact length')
        valid_read = (frame.command in wire.ALL_READ_ARITY and
                      len(frame.payload) == wire.ALL_READ_ARITY[frame.command])
        if valid_read:
            # Reuse semantic query validation as well as its byte arity.
            wire.query(frame.command, *frame.payload)
            if frame.command == 0x18:
                page, packed = frame.payload
                group, slot = packed & 3, (packed >> 2) & 7
                if not 1 <= page <= 8:
                    raise ValueError(f'标志灯配置页号 {page} 越界（应为 1–8）')
                if packed & 0xe0 not in (0, 0x40) or group >= 3 or slot >= wire.DECORATIVE_GROUP_SIZES[group]:
                    raise ValueError(f'标志灯查询参数 0x{packed:02X} 越界')
            elif frame.command == 0x28:
                page, slot = frame.payload
                if not 1 <= page <= 8:
                    raise ValueError(f'标志灯配置页号 {page} 越界（应为 1–8）')
                if slot > 3:
                    raise ValueError(f'档位灯查询槽位 {slot} 越界（应为 0–3）')
            return frame
        if allow_fixed is True and frame.command == 0x24 and len(frame.payload) == 5:
            index, form, gear, low, high = frame.payload
            if form == 0 and 1 <= gear <= 3 and wire.MIN_RPM <= low+(high << 8) <= wire.MAX_RPM:
                return frame
        raise ValueError('此 BRB03 写入尚未验证；仅允许查询或显式启用的固定转速实验')

    @staticmethod
    def validate_control(packet):
        frame=wire.parse(packet)
        if len(packet)!=packet[1]:raise ValueError('Control frame must have exact length')
        p=frame.payload;c=frame.command
        valid=False
        if c==0x24 and len(p)==5:
            valid=p[0] in (0,1) and p[1]==0 and 1<=p[2]<=3 and wire.MIN_RPM<=int.from_bytes(p[3:5],'little')<=wire.MAX_RPM
        elif c==0x24 and len(p)==15:
            from .brb03_cooling import decode
            valid=p[2]==4 and decode(p).get('mode')=='curve'
        elif c==7 and p and 1<=p[0]<=7 and len(p)==1+3*p[0]:
            entries=[(p[i],int.from_bytes(p[i+1:i+3],'little')) for i in range(1,len(p),3)]
            valid=wire.system_info(entries)==packet
        elif c==2 and len(p)==2:valid=all(v in (0,1) for v in p)
        elif c in (0x08, 0x20, 0x22) and len(p)==1:valid=p[0] in (0,1)
        elif c==0x10 and len(p)==2:valid=p[0]==0 and p[1] in (0,1)
        elif c==0x12 and len(p)==8:valid=1<=p[0]<=15 and p[3]<=100 and p[4] in (1, 0x0A)
        elif c==0x17 and len(p)==9:
            group=p[1]&3;slot=(p[1]>>2)&7
            valid = (1 <= p[0] <= 8 and group < 3 and slot < wire.DECORATIVE_GROUP_SIZES[group]
                     and p[1] & 0xe0 in (0, 0x40) and p[2] <= 4 and p[5] <= 100)
            if valid and p[2]:
                lo, _, hi = logo_spec(p[2])['period_range']
                valid = lo <= int.from_bytes(p[3:5], 'little') <= hi
        elif c==0x19 and len(p)==8:valid=1<=p[0]<=8 and p[1]<=3 and p[2]<=100
        if not valid:raise ValueError('未实测或不完整的 BRB03 控制参数，未发送')
        return frame

    @staticmethod
    def validate_stream(packet):
        frame = wire.parse(packet)
        if len(packet) != packet[1]:
            raise ValueError('Stream frame must have exact length')
        p = frame.payload
        c = frame.command
        if c == 0x15 and len(p) == 1 and 0 <= p[0] <= 3:
            return frame
        if c == 0x16 and len(p) == 1 and 0 <= p[0] <= 2:
            return frame
        raise ValueError('仅允许 0x15 音频档位或 0x16 按键触发流')

    def try_send_stream(self, packet, *, lock_timeout: float = 0.0) -> bool:
        """Best-effort stream write; drops frame if session lock stays busy past lock_timeout."""
        self.validate_stream(packet)
        timeout = max(0.0, float(lock_timeout or 0.0))
        acquired = (
            self._lock.acquire(timeout=timeout)
            if timeout > 0.0
            else self._lock.acquire(blocking=False)
        )
        if not acquired:
            return False
        try:
            if self.cancel.is_set() or self._stale_rx_dirty:
                return False
            try:
                self._write_packet(packet)
            except ValueError as exc:
                if getattr(exc, 'brb03_write_sent', True) is False:
                    return False
                raise
            return True
        finally:
            self._lock.release()

    @staticmethod
    def _tag_write_sent(exc, sent: bool):
        try:
            setattr(exc, 'brb03_write_sent', sent)
        except Exception:
            pass
        return exc

    def take_clean_pushes(self):
        while self._recent_unsolicited:
            yield self._recent_unsolicited.popleft()

    def request(self, packet, allow_fixed=False, *, allow_control=False,
                before_send=None, initial_pending=b''):
        """Run before_send after harvesting pushes. Explicit False skips this send."""
        try:
            wanted = self.validate_control(packet) if allow_control is True else self.validate(packet, allow_fixed)
        except Exception as exc:
            self._tag_write_sent(exc, False)
            raise
        with self._lock:
            self._recent_unsolicited.clear()
            if self.cancel.is_set():
                raise self._tag_write_sent(InterruptedError('BRB03 operation cancelled'), False)
            try:
                # Reassemble passive USB fragments before applying per-command quarantine.
                self._drain_before_send(initial_pending=initial_pending)
            except Exception as exc:
                self._tag_write_sent(exc, False)
                raise
            need_barrier = self._stale_rx_dirty
            if need_barrier:
                # FIFO replies have no sequence IDs. Rotate across never-timed-out
                # read-only commands so an earlier timed-out barrier reply can never
                # satisfy a later barrier attempt.
                barrier_cmd = next((cmd for cmd in _BARRIER_COMMANDS if cmd not in self._dirty_cmds), None)
                if barrier_cmd is None:
                    raise self._tag_write_sent(
                        ConnectionError('BRB03 连续同步屏障超时，会话无法恢复，请重新连接'), False)
                barrier = wire.query(barrier_cmd)
                try:
                    self._exchange(barrier, wire.parse(barrier))
                except TimeoutError as exc:
                    self._dirty_cmds.add(barrier_cmd)
                    self._dirty_cmd = barrier_cmd
                    err = TimeoutError('BRB03 通道同步排空超时，未发送新请求')
                    raise self._tag_write_sent(err, False) from exc
                except Exception as exc:
                    if getattr(exc, 'brb03_write_sent', True) is not False:
                        self._dirty_cmds.add(barrier_cmd)
                        self._dirty_cmd = barrier_cmd
                    self._tag_write_sent(exc, False)
                    raise
            # A barrier with no partial frame can still have a queued next block.
            # Consume both under the session lock before deciding whether to send.
            try:
                if need_barrier:
                    self._drain_before_send()
                if self._harvest_pushes:
                    self._harvest_pushes()
                if before_send is not None and before_send() is False:
                    return None
            except Exception as exc:
                self._tag_write_sent(exc, False)
                raise
            try:
                reply = self._exchange(packet, wanted)
            except Exception as exc:
                if getattr(exc, 'brb03_write_sent', True) is not False:
                    self._stale_rx_dirty = True
                    self._dirty_cmd = wanted.command
                    self._dirty_cmds.add(wanted.command)
                    self._temperature_state(wanted.command)
                raise
            # A matched reply has crossed the FIFO boundary. A timeout in
            # the next push must not quarantine that already answered command.
            if self.rx_decoder.pending:
                self._drain_before_send(sent=True)
            return reply

    def _discard_ble_partial(self, tail):
        self.unsolicited.append(tail)
        self._lost_fragment(tail)

    def _write_packet(self, packet):
        if self._has_pending_rx is not None:
            self.transport.write(packet, require_idle_rx=True)
        else:
            self.transport.write(packet)

    def _exchange(self, packet, wanted):
        if self.cancel.is_set():
            raise self._tag_write_sent(InterruptedError('BRB03 operation cancelled'), False)
        # The pre-send drain must finish before this request can match a reply.
        decoder = self.rx_decoder
        try:
            self._write_packet(packet)
        except Exception as exc:
            if getattr(exc, 'brb03_write_sent', True) is False:
                raise
            if not isinstance(exc, TimeoutError) and self._timeout(exc):
                raise self._tag_write_sent(TimeoutError(str(exc)), True) from exc
            self._tag_write_sent(exc, True)
            raise
        deadline = self.clock() + wire.ACK_TIMEOUT_S
        while self.clock() < deadline:
            if self.cancel.is_set():
                raise self._tag_write_sent(InterruptedError('BRB03 operation cancelled'), True)
            remaining = max(1, min(100, int((deadline-self.clock())*1000)))
            try:
                raw = self.transport.read(remaining)
            except Exception as exc:
                if self._timeout(exc):
                    continue
                self._tag_write_sent(exc, True)
                raise
            matched, _ = self._receive_frames(decoder, raw, wanted)
            if matched is not None:
                return matched
        if decoder.pending:
            self.unsolicited.append(bytes(decoder.pending))
        # Quarantine only an identifiable reply already partial at timeout.
        # A different command or an incomplete header still needs a bounded drain.
        take_timed_out = getattr(self.transport, '_take_pending_rx_for', None)
        if take_timed_out is not None:
            tail = take_timed_out(wanted.command)
            if tail:
                # The failed request invalidates its own command in request().
                self.unsolicited.append(tail)
        raise self._tag_write_sent(TimeoutError(f'BRB03 0x{wanted.command:02X} 应答超时（1 秒）'), True)

    def _receive_frames(self, decoder, raw, wanted=None):
        """Apply FIFO quarantine in wire order, including the tail after a match."""
        matched = None
        frames = decoder.feed(raw)
        for frame in frames:
            if wanted is not None and matched is None and wire.reply_matches(wanted, frame):
                matched = frame
                # Commit before processing later pushes or draining their tails.
                # An unrelated tail timeout must not resurrect a stale target.
                self._temperature_state(frame.command, frame.payload)
                if self._stale_rx_dirty:
                    # Only a barrier can be sent on a dirty session. The FIFO
                    # boundary is the matched frame, not the end of its block.
                    self._stale_rx_dirty = False
                    self._dirty_cmd = None
                    self._dirty_cmds.clear()
            else:
                if wanted is not None:
                    self.unsolicited.append(frame.raw)
                blocked = wanted.command if wanted is not None and matched is None else None
                self._record_unsolicited(frame, extra_blocked=blocked)
        return matched, bool(frames)

    def _drain_before_send(self, *, initial_pending=b'', sent=False):
        decoder = self.rx_decoder
        decoder.pending.extend(initial_pending)

        def pending():
            return bool(decoder.pending) or (self._has_pending_rx is not None and self._has_pending_rx())

        deadline = None
        for _ in range(256):
            if self.cancel.is_set():
                raise InterruptedError('BRB03 operation cancelled')
            if pending():
                if deadline is None:
                    deadline = self.clock() + min(0.15, wire.ACK_TIMEOUT_S)
                elif self.clock() >= deadline:
                    break
            try:
                old = self.transport.read(1)
            except Exception as exc:
                if not self._timeout(exc):
                    raise
                if pending():
                    continue
                if deadline is not None:
                    # Completion can race an empty read, including a filtered ACK.
                    deadline = None
                    continue
                return
            self.unsolicited.append(bytes(old))
            _, completed = self._receive_frames(decoder, old)
            if completed:
                deadline = None
        tail = self._take_pending_rx() if self._take_pending_rx else b''
        if decoder.pending or tail:
            if decoder.pending:
                self.unsolicited.append(bytes(decoder.pending))
            if tail:
                self._discard_ble_partial(tail)
            self._stale_rx_dirty = True
            raise self._tag_write_sent(TimeoutError('BRB03 接收分片未收全，需重新同步'), sent)
        raise BufferError('BRB03 receive queue did not become idle')

    @staticmethod
    def _timeout(exc):
        if isinstance(exc, (ConnectionError, BufferError, InterruptedError)):
            return False
        if isinstance(exc, TimeoutError):
            return True
        if getattr(exc, 'winerror', None) in (121, 1460):
            return True
        if getattr(exc, 'errno', None) in (errno.ETIMEDOUT, 110, 10060):
            return True
        return ('timeout' in type(exc).__name__.lower()
                or 'timed out' in str(exc).lower())

    def close(self):
        self.transport.close()
