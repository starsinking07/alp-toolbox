"""BRB03 static-evidence codecs, isolated from the hardware-verified BRB02 codec.

Source: BlackSharkEquipmentBox 1.0.9.9 / BRB_PROTOCOL_v2.md, supplemented
2026-11-08 with supplied BRB03 BLE capture logs. Unknown fields keep neutral
names; building a frame does not authorize sending it. Runtime policy lives
in brb03_connection.
"""
import binascii
from dataclasses import dataclass
import math
import struct

VID, PID = 0xE2B7, 0x7002
DEVICE_NAME = 'BS BRB03 Cooler'
DISPLAY_NAME = '黑鲨风神'
# Hardware identity confirmed by the user on 2026-11-07. Shared commands in
# the official application's mission table do not establish model features.
HAS_SCREEN = False
HAS_DOCK = False
HARDWARE_TRANSPORTS = ('usb', 'ble')
IMPLEMENTED_TRANSPORTS = ('usb', 'ble')
# Supplied 2026-11-08 BRB03 service discovery + successful BLE query captures.
# These roles are BRB03-only; BRB02 retains its hardware-verified AE41/AE04.
BLE_UUID_CANDIDATES = tuple(f'0000{short}-0000-1000-8000-00805f9b34fb'
                            for short in ('ae10', 'ae04', 'ae30'))
BLE_WRITE_UUID, BLE_NOTIFY_UUID, BLE_SERVICE_UUID = BLE_UUID_CANDIDATES
BLE_ROLES_VERIFIED = True
ACK_TIMEOUT_S = 1.0
MIN_RPM, MAX_RPM = 1200, 4000
# 0x23 replies with a one-byte source value in both supplied capture runs.
READ_COMMANDS = frozenset((0x01, 0x03, 0x13, 0x23, 0x25, 0x29))
READ_ARITY = {**dict.fromkeys(READ_COMMANDS, 0),
              0x11: 1, 0x14: 1, 0x18: 2, 0x26: 2, 0x28: 2}
EXTENDED_READ_COMMANDS = frozenset((0x09, 0x0A, 0x21))
EXTENDED_READ_ARITY = dict.fromkeys(EXTENDED_READ_COMMANDS, 0)
ALL_READ_ARITY = {**READ_ARITY, **EXTENDED_READ_ARITY}
DECORATIVE_GROUP_SIZES = (3, 2, 4)
DECORATIVE_MODES = ('常亮', '呼吸', '闪烁', '响应', '彩色循环')
SYSTEM_TAGS = {0: 'CPU 温度', 1: 'GPU 温度', 2: 'CPU 占用率',
               3: 'GPU 占用率', 5: '存储占用率', 6: '内存占用率', 7: '当日分钟数'}


def integer(value, low, high, name):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{name} must be an integer in {low}..{high}')
    return value


def byte(value, name='field'):
    return integer(value, 0, 255, name)


@dataclass(frozen=True)
class Frame:
    command: int
    payload: bytes
    tail: int | None = None
    raw: bytes = b''
    checksum_kind: str = ''


def rx_crc(body: bytes) -> int:
    """CRC-16/XMODEM low byte used on all BRB02/BRB03 RX command replies except 0x06."""
    return binascii.crc_hqx(bytes(body), 0) & 0xFF


def rx_checksum_kind(packet: bytes) -> str:
    """Classify RX frame tail per 2026-12-02 firmware disassembly (0x06=SUM, others=CRC)."""
    data = bytes(packet)
    if len(data) < 4 or data[0] != 0xA5 or data[1] != len(data):
        return 'invalid'
    tail = data[-1]
    body = data[:-1]
    cmd = data[2]
    if cmd == 0x06:
        return 'sum' if (sum(body) & 0xFF) == tail else 'invalid'
    if rx_crc(body) == tail:
        return 'rx_crc'
    if (sum(body) & 0xFF) == tail:
        return 'tx_sum_legacy'
    return 'invalid'


def rx_checksum_ok(packet: bytes) -> bool:
    return rx_checksum_kind(packet) != 'invalid'


def build(command, payload=b''):
    byte(command, 'command')
    payload = bytes(payload)
    if len(payload) > 251:
        raise ValueError('A5 payload exceeds 251 bytes')
    body = bytes((0xA5, len(payload)+4, command))+payload
    return body+bytes((sum(body) & 255,))


def build_reply(command, payload=b''):
    """Build a firmware-accurate RX reply (0x06=SUM, all other replies=CRC-16/XMODEM low byte)."""
    byte(command, 'command')
    payload = bytes(payload)
    if len(payload) > 251:
        raise ValueError('A5 payload exceeds 251 bytes')
    body = bytes((0xA5, len(payload) + 4, command)) + payload
    tail = (sum(body) & 0xFF) if command == 0x06 else rx_crc(body)
    return body + bytes((tail,))


def parse(packet):
    packet = bytes(packet)
    # Only an explicit zero report ID is accepted; do not scan arbitrary bytes.
    if packet[:2] == b'\x00\xa5':
        packet = packet[1:]
    if len(packet) < 4 or packet[0] != 0xA5 or not 4 <= packet[1] <= len(packet):
        raise ValueError('Invalid/truncated BRB03 A5 frame')
    data = packet[:packet[1]]
    if sum(data[:-1]) & 255 != data[-1]:
        raise ValueError('BRB03 checksum mismatch; response retained as unknown')
    return Frame(data[2], data[3:-1])


def parse_received(packet, *, strict_checksum: bool = False):
    """Decode RX frame using LEN and classify tail via firmware CRC-16/XMODEM vs 0x06 SUM."""
    packet = bytes(packet)
    if len(packet) < 4 or packet[0] != 0xA5 or packet[1] != len(packet):
        raise ValueError('Invalid/truncated BRB03 RX frame')
    kind = rx_checksum_kind(packet)
    if strict_checksum and kind not in ('rx_crc', 'sum'):
        raise ValueError('BRB03 RX checksum mismatch')
    return Frame(packet[2], packet[3:-1], packet[-1], packet, kind)


class ReceiveBuffer:
    """Incremental A5/LEN framing, including padded reports and BLE fragments.

    Discard framing noise, never scan for a new header inside a complete frame.
    Incomplete frames remain buffered across notifications and read timeouts.
    A new transaction must create a new buffer after draining stale packets.
    """
    def __init__(self):
        self.pending = bytearray()

    def feed(self, chunk):
        if len(chunk) > 65536:
            self.pending.clear()
            raise ValueError('BRB03 RX chunk exceeds bounded input size')
        self.pending.extend(chunk)
        frames = []
        while self.pending:
            start = self.pending.find(b'\xa5')
            if start < 0:
                self.pending.clear()
                break
            if start:
                del self.pending[:start]
            if len(self.pending) < 2:
                break
            length = self.pending[1]
            if length < 4:
                del self.pending[0]
                continue
            if len(self.pending) < length:
                break
            raw = bytes(self.pending[:length])
            del self.pending[:length]
            frames.append(parse_received(raw))
        return frames


def reply_matches(wanted, received):
    """Generic one-byte ACKs and corrupted RX checksums must not satisfy queries."""
    if wanted.command != received.command or received.checksum_kind == 'invalid':
        return False
    if wanted.command == 0x01:
        try:
            firmware_version(received)
            return True
        except ValueError:
            return False
    sizes = {0x03: (2,), 0x08: (1,), 0x09: (1,), 0x0A: (1,),
             0x11: (1,), 0x13: (8,), 0x14: (8,),
             0x18: (9,), 0x20: (1,), 0x21: (1,), 0x22: (1,), 0x23: (1,),
             0x25: (5, 15), 0x26: (5, 15),
             0x28: (8,), 0x29: (9,), 0x24: (1,),
             0x02: (1,), 0x07: (1,), 0x10: (1,), 0x12: (1,), 0x17: (1,), 0x19: (1,)}
    return len(received.payload) in sizes.get(wanted.command, ())


def query(command, *parameters):
    byte(command, 'command')
    if command not in ALL_READ_ARITY or len(parameters) != ALL_READ_ARITY[command]:
        raise ValueError('Query requires the documented number of BRB03 parameters')
    values = bytes(byte(value, 'query parameter') for value in parameters)
    if command == 0x14 and values[0] == 0:
        raise ValueError('RGB configuration index starts at 1; index 0 has no data reply')
    return build(command, values)


def firmware_version(frame):
    """Decode only the documented ASCII version, never a general status code."""
    if frame.command != 0x01:
        raise ValueError('Not a firmware-version reply')
    value = frame.payload.rstrip(b'\0')
    if not value or any(c < 32 or c > 126 for c in value):
        raise ValueError('Firmware version is empty or not printable ASCII')
    return value.decode('ascii')


def pct_to_rpm(percent):
    value = float(percent)
    if not math.isfinite(value):
        raise ValueError('Non-finite percentage')
    return math.ceil((min(100, max(10, value))-10)/90*2800+1200)


def cooling_fixed(index, rpm, gear=1):
    return build(0x24, bytes((byte(index, 'index'), 0, integer(gear, 1, 3, 'gear')))+
                 struct.pack('<H', integer(rpm, MIN_RPM, MAX_RPM, 'rpm')))


def cooling_curve(index, points, gear=0):
    """Four anchors; live policy permits only captured gear 4. Gear 0 is legacy offline."""
    points = list(points)
    if len(points) != 4:
        raise ValueError('Exactly four curve anchors required')
    payload = bytes((byte(index, 'index'), 1, integer(gear, 0, 4, 'gear')))
    previous_t, previous_r = -1, -1
    for temperature, rpm in points:
        integer(temperature, 0, 110, 'temperature')
        integer(rpm, MIN_RPM, MAX_RPM, 'rpm')
        if temperature <= previous_t or rpm < previous_r:
            raise ValueError('Curve temperatures must increase and RPM must not decrease')
        payload += struct.pack('<BH', temperature, rpm)
        previous_t, previous_r = temperature, rpm
    return build(0x24, payload)


def rgb_switch(zone, enabled):
    if not isinstance(enabled, bool):
        raise ValueError('enabled must be bool')
    return build(0x10, bytes((byte(zone, 'zone'), int(enabled))))


def rgb_switch_get(zone):
    return build(0x11, bytes((byte(zone, 'zone'),)))


def audio_level(level):
    """Build 0x15 audio reactive tier frame (0..3)."""
    return build(0x15, bytes((integer(level, 0, 3, 'level'),)))


def keypress(zone=0):
    return build(0x16, bytes((byte(zone, 'zone'),)))


def _rgb(channels):
    if len(channels) != 3:
        raise ValueError('Exactly three RGB channels required')
    return bytes(byte(value, 'RGB channel') for value in channels)


def decorative_light(item_index, group, slot, mode, speed, brightness, rgb, *, reserved=0):
    """Offline 0x17: one-based configuration page, grouped slot, mode/speed/brightness/RGB.

    ``item_index`` identifies a stackedWidgetConfig page, not a device or
    scene. Its relation to dynamically created subpages remains unresolved;
    two static pages do not establish the device's maximum index.
    Speed range/sign and packed bit5..7 remain unresolved.
    ``speed`` is a raw u16, not a UI slider value.
    ``reserved`` preserves evidence bytes; no live writes are authorized.
    """
    integer(item_index, 1, 255, 'item_index')
    integer(group, 0, 2, 'group')
    integer(slot, 0, DECORATIVE_GROUP_SIZES[group]-1, 'slot')
    packed = group | slot << 2 | integer(reserved, 0, 7, 'reserved') << 5
    payload = bytes((item_index, packed, integer(mode, 0, 4, 'mode')))
    payload += struct.pack('<H', integer(speed, 0, 65535, 'raw speed'))
    payload += bytes((integer(brightness, 0, 100, 'brightness'),)) + _rgb(rgb)
    return build(0x17, payload)


def gear_light(page, slot, brightness, speed_value, rgb):
    """Offline 0x19: zero-based page, slot, brightness, raw speed field and RGB.

    Its 5000..15000 UI-derived field is NOT the 1200..4000 fan RPM command.
    Supplied readback confirms page 0 / slot 0. Other defaults remain unknown.
    """
    payload = bytes((integer(page, 0, 255, 'page'), byte(slot, 'slot'),
                     integer(brightness, 0, 100, 'brightness')))
    payload += struct.pack('<H', integer(speed_value, 0, 65535, 'raw speed value'))
    return build(0x19, payload + _rgb(rgb))


def on_off_settings(smart_start_stop, power_on_self_start):
    """Offline 0x02 has two independent bools; it is not a single power toggle."""
    if not all(isinstance(v, bool) for v in (smart_start_stop, power_on_self_start)):
        raise ValueError('Both settings must be bool')
    return build(0x02, bytes((smart_start_stop, power_on_self_start)))


def parse_heartbeat(payload: bytes) -> dict | None:
    """Decode 0x06 RPM. Firmware 1.0.9's single trailing flag is opaque."""
    data = bytes(payload)
    if len(data) not in (3, 4):
        return None
    pg = (data[2] == 1) if len(data) == 4 and data[2] in (0, 1) else None
    return {
        'rpm': int.from_bytes(data[:2], 'little'),
        'power_good': pg,
        'status_byte': data[3] if len(data) == 4 else None,
        'raw_flags': data[2:].hex(' '),
    }


def scene_lock(enabled: bool) -> bytes:
    """Build 0x08 scene state / button-gating write frame ([0/1])."""
    if not isinstance(enabled, bool):
        raise ValueError('scene_lock enabled must be bool')
    return build(0x08, bytes((int(enabled),)))


def fan_switch(enabled: bool) -> bytes:
    """Build 0x20 independent fan switch write frame ([0/1])."""
    if not isinstance(enabled, bool):
        raise ValueError('fan_switch enabled must be bool')
    return build(0x20, bytes((int(enabled),)))


def temperature_source(source: int) -> bytes:
    """Build 0x22 curve temperature source write frame (0=CPU, 1=GPU)."""
    return build(0x22, bytes((integer(source, 0, 1, 'temperature_source'),)))


def system_info(entries):
    """Offline 0x07 TLV: known tags, u16 LE, then checksum (no extra terminator).

    At 0x59a740 FF is appended as a checksum placeholder and overwritten at
    0x54f896/0x54f8ab. Seven entries therefore total 26 bytes, not 27.
    Zero is real data; unknown readings must be omitted by the caller.
    Live temperature delivery is gated by the selected BRB03 LOGO profile; persisted curve writes remain disabled.
    """
    values = {}
    for tag, value in entries:
        byte(tag, 'tag')
        if tag not in SYSTEM_TAGS or tag in values:
            raise ValueError('Unknown or duplicate system-info tag')
        values[tag] = integer(value, 0, 1439 if tag == 7 else 100, 'system-info value')
    payload = bytes((len(values),))
    for tag, value in sorted(values.items()):
        payload += struct.pack('<BH', tag, value)
    return build(0x07, payload)


def light_query(command, mode, sub):
    if command not in (0x18, 0x28):
        raise ValueError('Not a BRB03 light query')
    return query(command, mode, sub)


def long_packets(command, payload):
    """Offline A4 codec from shared tooling; runtime long transfers are disabled.

    This generic frame format does not imply BRB03 has a screen or a dock.
    """
    byte(command, 'command')
    payload = bytes(payload)
    count = (len(payload)+57)//58
    if count > 0x7FFF:
        raise ValueError('Too many A4 blocks')
    frames = []
    for index in range(count):
        part = payload[index*58:(index+1)*58]
        sequence = count-index | (0x8000 if index == 0 else 0)
        body = struct.pack('<BBHB', 0xA4, len(part)+6, sequence, command)+part
        frames.append(body+bytes((sum(body) & 255,)))
    return frames
