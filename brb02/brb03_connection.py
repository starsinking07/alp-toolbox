"""BRB03-only transport session with stricter command matching than the official event wait.

The official application wakes on any non-heartbeat event, without a general
return code. We deliberately require a matching command for supported queries;
a matched raw reply is not confirmation that a setting took effect.
"""
from collections import deque
import threading
import time
from . import brb03_protocol as wire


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
        if self.device.write(self.ep_out, packet, 400) != len(packet):
            raise IOError('Short BRB03 USB write')

    def read(self, timeout_ms):
        if self._closed:
            raise ConnectionError('BRB03 USB closed')
        return bytes(self.device.read(self.ep_in, 65, timeout_ms))

    def close(self):
        if not self._closed:
            self._closed = True
            import usb.util
            usb.util.dispose_resources(self.device)


class Brb03Session:
    def __init__(self, transport, cancel=None, clock=time.monotonic):
        self.transport = transport
        self.cancel = cancel if cancel is not None else threading.Event()
        self.clock = clock
        self._lock = threading.Lock()
        self.unsolicited = deque(maxlen=32)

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
            valid=p[0]>0 and group<3 and slot<wire.DECORATIVE_GROUP_SIZES[group] and p[1]&0xe0 in (0,0x40) and p[2]<=4 and p[5]<=100
        elif c==0x19 and len(p)==8:valid=p[0]>0 and p[1]<=3 and p[2]<=100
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
            if self.cancel.is_set():
                return False
            self.transport.write(packet)
            return True
        finally:
            self._lock.release()

    def request(self, packet, allow_fixed=False, *, allow_control=False):
        wanted = self.validate_control(packet) if allow_control is True else self.validate(packet, allow_fixed)
        with self._lock:
            if self.cancel.is_set():
                raise InterruptedError('BRB03 operation cancelled')
            # Drain already queued replies before sending. An old ACK must not
            # count as acknowledgement of a new command with the same CMD.
            for _ in range(256):
                try:
                    old = self.transport.read(1)
                except Exception as exc:
                    if self._timeout(exc):
                        break
                    raise
                self.unsolicited.append(bytes(old))
            else:
                raise RuntimeError('BRB03 receive queue did not become idle')
            # Stale partial frames must never bridge the send boundary.
            decoder = wire.ReceiveBuffer()
            self.transport.write(packet)
            deadline = self.clock()+wire.ACK_TIMEOUT_S
            while self.clock() < deadline:
                if self.cancel.is_set():
                    raise InterruptedError('BRB03 operation cancelled')
                remaining = max(1, min(100, int((deadline-self.clock())*1000)))
                try:
                    raw = self.transport.read(remaining)
                except Exception as exc:
                    if self._timeout(exc):
                        continue
                    raise
                frames = decoder.feed(raw)
                matched = None
                for frame in frames:
                    if matched is None and wire.reply_matches(wanted, frame):
                        matched = frame
                    else:
                        self.unsolicited.append(frame.raw)
                if matched is not None:
                    return matched
            if decoder.pending:
                self.unsolicited.append(bytes(decoder.pending))
            raise TimeoutError(f'BRB03 0x{wanted.command:02X} 应答超时（1 秒）')

    @staticmethod
    def _timeout(exc):
        return (isinstance(exc, TimeoutError) or 'timeout' in type(exc).__name__.lower()
                or 'timed out' in str(exc).lower())

    def close(self):
        self.transport.close()
