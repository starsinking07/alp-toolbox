"""Identity and capabilities shared by connection, UI and diagnostics."""
from dataclasses import dataclass, asdict
import re


@dataclass(frozen=True)
class DeviceModel:
    id: str
    name: str
    ble_name: str
    pid: int
    max_rpm: int
    screen: bool
    control: str

    def snapshot(self):
        return asdict(self)


MODELS = {
    'BRB02': DeviceModel('BRB02', '黑鲨风神Pro', 'BS BRB02 Cooler Pro', 0x7001, 4800, True, 'full'),
    'BRB03': DeviceModel('BRB03', '黑鲨风神', 'BS BRB03 Cooler', 0x7002, 4000, False, 'manual'),
}


GEAR_NAMES=('低噪','平衡','强效','智享')

_MANUAL_DISCONNECT_CANCEL_TOKENS = (
    'BRB03 蓝牙操作已取消',
    'BRB03 operation cancelled',
)


def is_manual_disconnect_cancel_error(text: str) -> bool:
    """Return True for expected cancellation noise raised when closing a live BRB03 session."""
    msg = str(text or '')
    return '连接异常' in msg and any(token in msg for token in _MANUAL_DISCONNECT_CANCEL_TOKENS)

def capabilities(model):
    return {'screen':model=='BRB02','fan_curve':model in MODELS,'pro_button_profiles':model=='BRB02',
            'manual_fan':model in MODELS,'rgb':model in MODELS,'logo':model=='BRB03','gear_leds':model=='BRB03'}

def gear_state(level):
    valid=isinstance(level,int) and not isinstance(level,bool) and 1<=level<=4
    return {'level':level if valid else None,'name':GEAR_NAMES[level-1] if valid else '待读取',
            'led_count':min(level,3) if valid else 0,'rainbow':level==4 if valid else False}


def model_info(device):
    # Do not infer a model from firmware, a remembered address or a generic name.
    identifier = getattr(device, 'model_id', '')
    model = MODELS.get(identifier) if isinstance(identifier, str) else None
    return {'model': model.id if model else '', 'device_name': model.name if model else '未识别散热器',
            'has_screen': model.screen if model else False,
            'max_rpm': model.max_rpm if model else 4800,
            'control': model.control if model else 'unknown',
            'capabilities':capabilities(model.id if model else '')}


def usb_candidates():
    import usb.core
    from .transport_usb import _backend
    backend = _backend()
    devices = list(usb.core.find(idVendor=0xE2B7, backend=backend, find_all=True) or [])
    return [(model.id, dev) for dev in devices for model in MODELS.values()
            if dev.idProduct == model.pid]


def model_for_ble_name(name):
    """Match a full advertised/GAP label, allowing case and edge padding."""
    normalized = name.strip(' \t\r\n\0').casefold()
    return next((m.id for m in MODELS.values() if normalized == m.ble_name.casefold()), None)


_MAC_RE = re.compile(r'^([0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}$')


def ble_direct_target(target):
    """Wrap a 6-byte MAC string in BLEDevice so bleak 3.0.2 connects directly without rescanning."""
    if not isinstance(target, str):
        return target
    text = target.strip()
    if not _MAC_RE.match(text):
        return target
    from bleak.backends.device import BLEDevice
    mac = text.replace('-', ':').upper()
    return BLEDevice(mac, None, {'alp_source': 'remembered_address'})


async def ble_candidates(timeout=4, *, observations=None, known_addresses=None, cancel_event=None):
    import asyncio
    from datetime import datetime
    from bleak import BleakScanner
    # Record only counts for unrelated devices. Names/addresses are retained only
    # for cooler candidates or the explicitly remembered BRB03 address.
    details = observations if observations is not None else {}
    details.update(at=datetime.now().astimezone().isoformat(timespec='seconds'),
                   timeout_s=timeout, status='scanning')
    task = asyncio.create_task(BleakScanner.discover(timeout=timeout, return_adv=True))
    try:
        while not task.done():
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError('蓝牙扫描已取消')
            await asyncio.wait({task}, timeout=.05)
        discovered = await task
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('蓝牙扫描已取消')
    except BaseException as error:
        details.update(status='cancelled' if isinstance(error, InterruptedError) else 'failed',
                       error_type=type(error).__name__, message=str(error))
        raise
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    known = {str(address).upper(): model for address, model in (known_addresses or {}).items()
             if address and model in MODELS}
    found, records = [], []
    named = 0
    remembered_seen = False
    for key, (device, advert) in discovered.items():
        local_name = getattr(advert, 'local_name', None) or ''
        device_name = getattr(device, 'name', None) or ''
        name = local_name or device_name
        address = str(getattr(device, 'address', key))
        remembered = known.get(address.upper())
        remembered_seen = remembered_seen or bool(remembered)
        named += bool(name)
        model = model_for_ble_name(name)
        # An unnamed advertisement at the remembered address is only a candidate.
        # The transport must verify GAP identity before subscribing or writing.
        if model is None and not name and remembered:
            model = remembered
        if model:
            found.append((model, device))
        if model or remembered or name.startswith('BS BRB'):
            records.append({'model': model, 'address': address, 'local_name': local_name[:80],
                            'device_name': device_name[:80], 'rssi': getattr(advert, 'rssi', None),
                            'service_uuids': list(getattr(advert, 'service_uuids', []) or [])[:8],
                            'requires_gap_verification': bool(model and device_name != MODELS[model].ble_name)})
    details.update(status='complete', total_devices=len(discovered), named_devices=named,
                   matched_devices=len(found), remembered_address_seen=remembered_seen,
                   devices=records[:32], discarded_records=max(0, len(records)-32))
    return found
