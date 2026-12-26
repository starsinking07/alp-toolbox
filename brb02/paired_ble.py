"""Windows paired/connected cooler discovery without requiring advertisements.

Only OS identity/status is read. No pairing, unpairing, GATT read or write.
The resulting BLEDevice bypasses Bleak 3.0.2's address-only implicit scan.
"""
import asyncio
import sys
from bleak.backends.device import BLEDevice

from .device_models import MODELS


async def paired_ble_candidates(*, observations=None, cancel_event=None, timeout=4,
                                enumerator=None, resolver=None):
    details = observations if observations is not None else {}
    details.update(status='enumerating', source='windows_paired', devices=[])
    if enumerator is None:
        if sys.platform != 'win32':
            details['status'] = 'unavailable'
            return []
        from bleak.backends.winrt.util import assert_mta
        from winrt.windows.devices.enumeration import DeviceInformation
        from winrt.windows.devices.bluetooth import BluetoothLEDevice
        async def enumerator():
            await assert_mta()
            return await DeviceInformation.find_all_async_aqs_filter(
                BluetoothLEDevice.get_device_selector_from_pairing_state(True))
        resolver = BluetoothLEDevice.from_id_async

    async def collect():
        name_to_model = {m.ble_name: m.id for m in MODELS.values()}
        infos = await enumerator()
        found, records = [], []
        for info in infos:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError('已配对设备查询已取消')
            expected_model = name_to_model.get(info.name)
            # Never open unrelated peripherals or renamed entries.
            if expected_model is None or not info.pairing.is_paired:
                continue
            native = None
            try:
                native = await resolver(info.id)
                if native is None:
                    continue
                paired = bool(native.device_information.pairing.is_paired)
                connected = int(native.connection_status) == 1
                number = int(native.bluetooth_address)
                if native.name != info.name or not paired or not 0 < number < 2**48:
                    continue
                address = ':'.join(f'{number:012X}'[i:i+2] for i in range(0,12,2))
                records.append({'model':expected_model, 'name':native.name, 'address':address,
                                'paired':paired, 'connected':connected})
                # A stale, disconnected bond alone is not evidence of availability.
                if connected:
                    found.append((expected_model, BLEDevice(address,native.name,
                        {'alp_source':'windows_paired','paired':True,'connected':True})))
            finally:
                if native is not None:
                    native.close()
        details.update(status='complete', matched_devices=len(found),
                       devices=records[:32], discarded_records=max(0,len(records)-32))
        return found

    task = asyncio.create_task(collect())
    deadline = asyncio.get_running_loop().time()+timeout
    try:
        while not task.done():
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError('已配对设备查询已取消')
            remaining = deadline-asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError('Windows 已配对设备查询超时')
            await asyncio.wait({task},timeout=min(.05,remaining))
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError('已配对设备查询已取消')
        return await task
    except InterruptedError:
        details['status'] = 'cancelled'
        raise
    except Exception as error:
        details.update(status='failed',error_type=type(error).__name__,message=str(error))
        return []
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
