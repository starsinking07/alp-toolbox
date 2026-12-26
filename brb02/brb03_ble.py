"""Experimental BRB03 BLE, isolated from the verified BRB02 transport.

The caller controls discovery and pairing; automatic reconnect does not pair.
Supplied 2026-11-08
captures establish AE30/AE10/AE04 roles; this adapter has no local hardware test.
"""
import asyncio
import concurrent.futures
import queue
import threading
import time
from . import brb03_protocol as wire
from .device_models import ble_direct_target


class Brb03RxPending(ValueError):
    """A BLE notification won the race with a write that never started."""
    brb03_write_sent = False


class Brb03BLE:
    def __init__(self, cancel=None):
        self.cancel = cancel if cancel is not None else threading.Event()
        self._rx = queue.Queue(maxsize=128)
        self._decoder = wire.ReceiveBuffer()
        self._rx_lock = threading.Lock()
        self.last_heartbeat = None
        self.last_heartbeat_at = None
        self._overflow = threading.Event()
        self.trace = None
        self.phase = "idle"
        self.info = {}
        self.traces_notifications = False
        self._closed = False
        self._disconnected = threading.Event()
        self._disconnect_requested = False
        self._client = None
        self._write_char = None
        self._notify_char = None
        self._loop = asyncio.new_event_loop()
        self._write_lock = asyncio.Lock()
        self._thread = threading.Thread(target=self._loop_main, name='BRB03-BLE', daemon=True)
        self._thread.start()

    def _loop_main(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()

    def _run(self, operation, timeout, check_cancel=True):
        if self._loop.is_closed() or not self._thread.is_alive():
            operation.close()
            raise ConnectionError('BRB03 蓝牙会话已关闭')
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        deadline = time.monotonic() + timeout
        while True:
            if check_cancel and self.cancel.is_set():
                future.cancel()
                raise InterruptedError('BRB03 蓝牙操作已取消')
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                future.cancel()
                raise TimeoutError('BRB03 蓝牙操作超时')
            try:
                return future.result(timeout=min(remaining, 0.05))
            except concurrent.futures.TimeoutError:
                if future.done():
                    return future.result()

    @classmethod
    def open(cls, cancel=None, *, scanner=None, client_factory=None, device=None, timeout=45, pair=False, address=None, trace=None):
        # Imports do not scan. Injection is exclusively for offline verification.
        from bleak import BleakClient, BleakScanner
        transport = cls(cancel)
        transport.trace = trace
        transport.traces_notifications = trace is not None
        try:
            transport._run(transport._connect(scanner or BleakScanner,
                                              client_factory or BleakClient, device, timeout, pair, address), timeout+5)
            return transport
        except BaseException:
            transport.close()
            raise

    async def _connect(self, scanner, client_factory, device=None, timeout=45, pair=False, address=None):
        self.phase = 'discovery'
        if self.trace is not None: self.trace.event('ble_discovery_started', cached_address=address is not None)
        verify_gap = address is not None
        if device is not None:
            # Windows may expose the correct advertisement local_name while the
            # BLEDevice.name is empty/stale. Keep the fresh device/details and
            # verify GAP before notifications; do not replace it with an address.
            selected = device
            verify_gap = (getattr(device, 'name', None) != wire.DEVICE_NAME or
                          isinstance(getattr(device,'details',None),dict) and device.details.get('alp_source')=='windows_paired')
        elif address is not None:
            selected = ble_direct_target(address)
        else:
            devices = await scanner.discover(timeout=min(6.0, timeout), return_adv=True)
            matches = [dev for dev, advert in devices.values()
                       if (advert.local_name or dev.name or '') == wire.DEVICE_NAME]
            if len(matches) != 1:
                raise ConnectionError('未找到风神 BRB03 蓝牙，请打开设备蓝牙并进入配对状态'
                                      if not matches else '发现多台风神 BRB03，请只保留一台后再连接')
            selected = matches[0]
        if self.cancel.is_set():
            raise InterruptedError('BRB03 蓝牙连接已取消')
        # Pair before service discovery/notify; this may show the Windows pairing UI.
        # No fallback to another model, service, write characteristic or write mode.
        self._client = client_factory(selected, timeout=min(30.0, timeout), pair=pair,
                                      disconnected_callback=self._on_disconnect, winrt={'use_cached_services':False})
        try:
            self.phase = 'connect_and_pair' if pair else 'connect'
            if self.trace is not None: self.trace.event('ble_connect_started', pairing_requested=pair)
            await self._client.connect()
            if not self._client.is_connected:
                raise ConnectionError('BRB03 蓝牙连接失败')
            if verify_gap:
                self.phase = 'gap_name'
                name = await self._client.read_gatt_char('00002a00-0000-1000-8000-00805f9b34fb')
                if bytes(name).decode('utf-8').rstrip('\0') != wire.DEVICE_NAME:
                    raise ConnectionError('蓝牙设备 GAP 名称不是黑鲨风神 BRB03，请重新扫描')
            self.phase = 'service_validation'
            inventory = []
            try:
                for svc in self._client.services:
                    inventory.append({'uuid':str(svc.uuid), 'characteristics':
                        [{'uuid':str(ch.uuid),'properties':list(ch.properties)}
                         for ch in svc.characteristics[:32]]})
            except TypeError:
                pass  # Legacy injected clients expose get_service only.
            if self.trace is not None:
                self.trace.event('ble_services_discovered', services=inventory[:64],
                    discarded_services=max(0,len(inventory)-64), cache_mode='uncached', pairing_requested=pair)
            service = self._client.services.get_service(wire.BLE_SERVICE_UUID)
            if service is None:
                raise ConnectionError('BRB03 未发现 AE30 控制服务；Windows 已连接可能仅为 HID，请确认配对后重试（服务清单已记入诊断）')
            writes = [ch for ch in service.characteristics if ch.uuid.lower() == wire.BLE_WRITE_UUID
                      and 'write' in ch.properties]
            notifies = [ch for ch in service.characteristics if ch.uuid.lower() == wire.BLE_NOTIFY_UUID
                        and 'notify' in ch.properties]
            if len(writes) != 1 or len(notifies) != 1:
                raise ConnectionError('BRB03 AE10/AE04 特征属性不匹配，未发送命令')
            self._write_char = writes[0]
            self._notify_char = notifies[0]
            self.info = {'mtu': getattr(self._client, 'mtu_size', None),
                         'write_properties': list(writes[0].properties),
                         'notify_properties': list(notifies[0].properties), 'pairing_requested': pair}
            self.phase = 'subscribe_notify'
            await self._client.start_notify(notifies[0], self._on_rx)
            self.phase = 'ready'
            if self.trace is not None: self.trace.event('ble_ready', **self.info)
        except BaseException as error:
            if self.trace is not None: self.trace.error('ble_setup', error, phase=self.phase)
            await self._disconnect()
            raise

    def has_pending_rx(self) -> bool:
        with self._rx_lock:
            return bool(self._decoder.pending)

    def take_pending_rx(self) -> bytes:
        return self._take_pending_rx_for(None)

    def _take_pending_rx_for(self, command: int | None) -> bytes:
        with self._rx_lock:
            pending = self._decoder.pending
            if command is not None and (len(pending) < 3 or pending[2] != command):
                return b''
            tail = bytes(pending)
            pending.clear()
            return tail

    def _on_rx(self, _characteristic, data):
        if self._closed:
            return
        if self.trace is not None: self.trace.frame('rx', data, layer='ble_notification')
        # Publish completed frames before the worker can observe an empty tail.
        with self._rx_lock:
            self._queue_notification(data)

    def _queue_notification(self, data):
        try:
            for frame in self._decoder.feed(data):
                if frame.command == 0x06:
                    if frame.checksum_kind == 'invalid' or wire.parse_heartbeat(frame.payload) is None:
                        continue
                    # The device reports every second even while the UI is idle.
                    # Preserve only its latest report; never fill the reply queue.
                    self.last_heartbeat = frame
                    self.last_heartbeat_at = time.monotonic()
                    continue
                if frame.command in (0x15, 0x16):
                    # High-frequency stream ACKs are ignored so _rx never overflows.
                    continue
                self._rx.put_nowait(frame.raw)
        except (queue.Full, ValueError):
            # Dropping a reply silently could corrupt request correlation.
            self._overflow.set()

    @property
    def is_connected(self):
        # Shared transport contract used by UnifiedDevice/worker. This reads
        # Bleak's session state only; it sends no GATT query or heartbeat.
        return (not self._closed and not self._disconnected.is_set()
                and self._thread.is_alive() and not self._loop.is_closed()
                and self._client is not None and bool(self._client.is_connected))

    def _on_disconnect(self, _client):
        self._disconnected.set()
        requested = self._disconnect_requested or self._closed
        if self.trace is not None:
            self.trace.event('ble_disconnected', requested=requested, phase=self.phase)
        if not requested:
            self.phase = 'disconnected'

    def _check_connection(self):
        if not self.is_connected:
            raise ConnectionError('BRB03 蓝牙已断开，请重新连接')
        if self._overflow.is_set():
            raise BufferError('BRB03 蓝牙接收缓冲已满，请重新连接')

    def write(self, data, *, require_idle_rx=False):
        self._check_connection()
        data = bytes(data)
        # Normal write frames are <= 20B (queries, fixed cooling, RGB/gear lights, 0x15/0x16 streams).
        if len(data) > 20:
            raise ValueError('BRB03 蓝牙实验入口不发送长帧')
        try:
            self._run(self._write(data, require_idle_rx), 5)
        except TimeoutError as error:
            # A disconnect callback or RX overflow can race the GATT deadline.
            self._check_connection()
            if self.trace is not None:
                self.trace.error('ble_write_timeout', error, command=f'0x{data[2]:02X}')
            raise
        return len(data)

    async def _write(self, data, require_idle_rx=False):
        # Serialized with callbacks on the BLE loop: stale partial notifications
        # cannot bridge the next command's send boundary.
        # A cancelled WinRT write can still be unwinding after _run times out.
        async with self._write_lock:
            self._check_connection()
            with self._rx_lock:
                if require_idle_rx:
                    # A notification raced the session's last drain. Leave it
                    # intact for the next drain and never send a stale decision.
                    if self._decoder.pending or not self._rx.empty():
                        raise Brb03RxPending('BRB03 发送前收到新数据，未发送，请重试')
                else:
                    self._decoder.pending.clear()
            await self._client.write_gatt_char(self._write_char, data, response=True)

    def read(self, timeout_ms):
        self._check_connection()
        try:
            data = self._rx.get(timeout=max(0, timeout_ms)/1000)
        except queue.Empty:
            self._check_connection()
            raise TimeoutError('BRB03 蓝牙读取超时') from None
        self._check_connection()
        return data

    async def _disconnect(self):
        self._disconnect_requested = True
        client, self._client = self._client, None
        notify_char, self._notify_char = self._notify_char, None
        self._write_char = None
        if client is not None and client.is_connected:
            if notify_char is not None:
                try:
                    await client.stop_notify(notify_char)
                except Exception as err:
                    if self.trace is not None:
                        self.trace.error('ble_stop_notify', err, phase=self.phase)
            try:
                await client.disconnect()
            except Exception as err:
                if self.trace is not None:
                    self.trace.error('ble_disconnect', err, phase=self.phase)

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.trace is not None: self.trace.event('ble_close_requested', phase=self.phase)
        try:
            self._run(self._disconnect(), 5, check_cancel=False)
        except Exception:
            pass
        finally:
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=2)
