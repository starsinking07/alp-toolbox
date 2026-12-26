# -*- coding: utf-8 -*-
"""BRB02 蓝牙 BLE 传输层 (同步接口包装 bleak 异步)。

通道 (实测):
  写: 特征 0000AE41 (0xAE40 服务, write-without-response)
  收: 特征 0000AE04 (0xAE30 服务, notify)
  帧格式与 USB 完全一致: [A5][LEN][CMD][params][CK], 发送不补零
  设备状态上报 (2Hz) 也从 BLE 推送

限制: 设备仅在配对模式广播 (长按物理按键 3-5 秒), 扫描到后可连接。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import CancelledError
import queue
import threading
import time
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDeviceNotFoundError

from .device_models import ble_direct_target

DEVICE_NAME = 'BS BRB02 Cooler Pro'
UUID_WRITE = '0000ae41-0000-1000-8000-00805f9b34fb'
UUID_NOTIFY = '0000ae04-0000-1000-8000-00805f9b34fb'
UUID_AE10 = '0000ae10-0000-1000-8000-00805f9b34fb'


class TransportBLE:
    """与 TransportUSB 同接口: write / read / read_all / close / serial"""

    _DISCONNECT_TIMEOUT = 2.0

    def __init__(self, address: Optional[str] = None, verbose: bool = False):
        if not isinstance(address, str) and hasattr(address, 'address'):
            self._ble_device = address
            self.address = address.address
        else:
            self._ble_device = None
            self.address = address
        self.verbose = verbose
        self._rx: queue.Queue = queue.Queue()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._client: Optional[BleakClient] = None
        self._connect_task: asyncio.Task | None = None
        self._ready = threading.Event()
        self._closed = False
        self._close_lock = threading.Lock()
        self._mtu_warned = False             # MTU 超限一次性告警 flag (审计 G21)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop_main, daemon=True)
        self._thread.start()

    # ---- asyncio 循环线程 ----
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

    def _sched(self, coro, timeout: float = 20.0, cancel_event=None):
        """在 loop 线程执行协程并同步等待结果"""
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        deadline = time.monotonic() + timeout
        while True:
            if cancel_event is not None and cancel_event.is_set():
                fut.cancel()
                raise CancelledError()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fut.cancel()
                raise TimeoutError('BLE operation timed out')
            try:
                return fut.result(timeout=min(remaining, 0.1))
            except TimeoutError:
                if fut.done():
                    return fut.result()  # Preserve an exception raised by the operation.

    # ---- 连接 ----
    def connect(self, timeout: float = 45.0, cancel_event=None) -> bool:
        t0 = time.time()
        if self._closed or (cancel_event is not None and cancel_event.is_set()):
            return False
        try:
            ok = self._sched(self._connect_in_loop(timeout),
                             timeout=timeout + self._DISCONNECT_TIMEOUT + 1.0,
                             cancel_event=cancel_event)
        except CancelledError:
            return False
        if ok:
            print(f'[ble] 已连接 {self.address}')
        else:
            print(f'[ble] 连接失败 ({time.time()-t0:.0f}s)')
        return ok

    async def _connect_in_loop(self, timeout: float) -> bool:
        if self._closed or self._connect_task is not None:
            return False
        if self._client is not None:
            return self.is_connected
        self._connect_task = asyncio.current_task()
        try:
            return await self._connect_coro(timeout)
        finally:
            self._connect_task = None

    async def _release_client(self) -> None:
        client = self._client
        if client is None:
            return

        async def disconnect():
            try:
                async with asyncio.timeout(self._DISCONNECT_TIMEOUT):
                    await client.disconnect()
                if client.is_connected:
                    raise ConnectionError('蓝牙会话仍在线')
            except Exception as error:
                # Keep ownership on failure so close() can retry and fallback cannot overlap.
                print(f'[ble] 蓝牙断连未确认: {error!r}')
                return
            self._client = None

        cleanup = asyncio.create_task(disconnect())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def _connect_coro(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        address = self.address
        target_dev = getattr(self, '_ble_device', None)
        from_scan = target_dev is not None
        # 未指定地址则扫描等待广播
        while address is None and not self._closed:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            try:
                async with asyncio.timeout(remaining):
                    devs = await BleakScanner.discover(timeout=min(2.0, remaining), return_adv=True)
            except TimeoutError:
                return False
            for addr, (d, adv) in devs.items():
                name = getattr(adv, 'local_name', None) or getattr(d, 'name', None) or ''
                if name == DEVICE_NAME:
                    address = getattr(d, 'address', None) or addr
                    self.address = address
                    target_dev = d
                    self._ble_device = d
                    from_scan = True
                    break
        if address is None:
            return False
        if target_dev is None:
            target_dev = ble_direct_target(address)

        attempts = [
            (target_dev, 10.0, {'use_cached_services': False}),
        ]
        if not from_scan and isinstance(target_dev, BLEDevice):
            attempts.append((
                target_dev,
                6.0,
                {'use_cached_services': False, 'address_type': 'public'},
            ))
            if isinstance(address, str):
                attempts.append((
                    address,
                    6.0,
                    {'use_cached_services': False},
                ))

        def on_rx(_characteristic, data: bytearray):
            if not self._closed:
                self._rx.put(bytes(data))
                if self.verbose:
                    print(f'[ble RX] {bytes(data).hex(" ")}')

        last_err = None
        ready = False
        for cand, max_step, winrt_opts in attempts:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0 or self._closed:
                break
            step_timeout = min(max_step, remaining)
            try:
                client = self._client = BleakClient(cand, timeout=step_timeout, winrt=winrt_opts)
                try:
                    async with asyncio.timeout(step_timeout):
                        await client.connect()
                except (BleakDeviceNotFoundError, TimeoutError) as error:
                    last_err = error
                else:
                    if client.is_connected:
                        remaining = deadline - time.monotonic()
                        if self._closed or remaining <= 0.0:
                            return False
                        async with asyncio.timeout(min(5.0, remaining)):
                            await client.start_notify(UUID_NOTIFY, on_rx)
                        if self._closed or time.monotonic() >= deadline or not client.is_connected:
                            return False
                        ready = True
                        break
            except Exception as error:
                print(f'[ble] 建链或订阅异常: {error!r}')
                return False
            finally:
                if not ready:
                    await self._release_client()
            if self._client is not None:
                return False
        if not ready:
            if last_err is not None:
                print(f'[ble] connect 异常: {last_err!r}')
            return False
        # 记录协商后的 MTU (2026-10-21): 官方 WinRT 栈不做显式 MTU 协商, 靠系统默认;
        # 若这里 <29 则 0x07(26B) 会发不出去, 诊断包里有这个值就能直接判。
        try:
            mtu = self._client.mtu_size
            from .logbuf import LOGBUF
            LOGBUF.write(f'[BLE] 已连接, 协商 MTU={mtu}')
            if mtu and mtu < 29:
                LOGBUF.write(f'[BLE] ⚠️ MTU {mtu} 偏小 (<29): 26B 的 0x07 参数推送将跳过, '
                             f'屏幕参数页不会刷新; 需要完整功能请用 USB')
        except Exception:
            pass
        self._ready.set()
        return True

    @property
    def is_connected(self) -> bool:
        try:
            return (not self._closed and self._ready.is_set()
                    and self._client is not None and self._client.is_connected)
        except Exception:
            return False

    # ---- 收发 (与 TransportUSB 同接口) ----
    def write(self, data: bytes) -> int:
        """发送协议帧 (不补零, 帧长即 LEN)"""
        if not self.is_connected:
            raise ConnectionError('BLE 未连接')
        try:
            mtu = self._client.mtu_size
        except Exception:
            mtu = None
        # ATT 写开销 3 字节: 帧长+3 超 MTU 时 GATT 必拒。
        # 2026-10-21: 以前只告警仍照发 —— 0x07 是 26B, 默认 MTU 23 时每秒都失败,
        # 异常一路上抛变成"内部错误"刷屏。现在直接跳过并只记一次日志 (屏幕参数页在
        # 小 MTU 的蓝牙下会保持空白, 但风扇控制不受影响, 属可接受降级)。
        if mtu is not None and len(data) + 3 > mtu:
            if not self._mtu_warned:
                self._mtu_warned = True
                try:
                    from .logbuf import LOGBUF
                    LOGBUF.write(f'[BLE] MTU={mtu} 放不下 {len(data)}B 帧 (需 ≥{len(data) + 3}), '
                                 f'已跳过此类帧; 屏幕参数页可能不刷新, 完整功能请用 USB')
                except Exception:
                    pass
            return 0
        self._sched(self._client.write_gatt_char(UUID_WRITE, data, response=False), timeout=5)
        if self.verbose:
            print(f'[ble TX] {data.hex(" ")}')
        return len(data)

    def read(self, timeout_ms: int = 300) -> bytes:
        """阻塞读取一个通知帧 (设备上报/命令应答)"""
        try:
            return self._rx.get(timeout=timeout_ms / 1000)
        except queue.Empty:
            raise TimeoutError(f'BLE read timeout ({timeout_ms}ms)')

    def read_all(self, timeout_ms: int = 100, max_pkts: int = 16) -> list:
        """非阻塞读空接收队列"""
        out = []
        for _ in range(max_pkts):
            try:
                out.append(self._rx.get(timeout=timeout_ms / 1000))
            except queue.Empty:
                break
        return out

    @property
    def serial(self) -> str:
        return self.address or ''

    # ---- 上传等时序敏感路径专用 (与 USB 传输层同接口) ----
    def write_exact(self, data: bytes) -> int:
        """BLE 帧本就不补零, 与 write 等价。"""
        return self.write(data)

    def read_exact(self, timeout_ms: int = 20, size: int = 64) -> bytes:
        return self.read(timeout_ms)

    # ---- 关闭 ----
    async def _close_in_loop(self):
        try:
            # Cancelling the connect waiter does not finish its coroutine. Let
            # its finally block close the attempt before stopping this loop.
            task = self._connect_task
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            await self._release_client()
        finally:
            self._loop.stop()

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._ready.clear()
            if self._loop.is_closed():
                return
            self._loop.call_soon_threadsafe(lambda: asyncio.create_task(self._close_in_loop()))
        # A native Windows close can block its loop. The loop still owns cleanup
        # after the caller's bounded wait expires.
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=2 * self._DISCONNECT_TIMEOUT + 0.5)


async def scan_for_cooler(timeout: float = 8.0) -> Optional[str]:
    """扫描广播中的散热器, 返回地址或 None"""
    devs = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for addr, (d, adv) in devs.items():
        if (getattr(adv, 'local_name', None) or getattr(d, 'name', None) or '') == DEVICE_NAME:
            return addr
    return None


if __name__ == '__main__':
    import sys, os
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from brb02 import protocol

    t = TransportBLE(verbose=True)
    if not t.connect(timeout=20):
        print('连接失败: 设备未广播? 请长按散热器按键 3-5 秒进入配对。')
        sys.exit(1)
    print('serial =', t.serial)

    # 读版本
    f = protocol.get_firmware_version()
    t.write(f)
    for _ in range(3):
        try:
            rx = t.read(500)
            p = protocol.parse_frame(rx)
            if p and p[0] == 0x01:
                print('固件版本:', protocol.parse_firmware_version(p[1]))
                break
        except TimeoutError:
            break

    # 状态上报
    st = None
    for _ in range(4):
        try:
            rx = t.read(600)
            p = protocol.parse_frame(rx)
            if p and p[0] == protocol.Cmd.SYSTEM_INFO_REPORT:
                st = protocol.parse_status_report(p[1])
                print('状态:', st)
        except TimeoutError:
            pass

    # 转速控制走 BLE!
    print('\nBLE 设定 1600 RPM...')
    t.write(protocol.set_cooling_fixed(1600))
    time.sleep(2.5)
    t.write(protocol.set_cooling_fixed(1200))
    for _ in range(6):
        try:
            rx = t.read(600)
            p = protocol.parse_frame(rx)
            if p and p[0] == protocol.Cmd.SYSTEM_INFO_REPORT:
                print('状态:', protocol.parse_status_report(p[1]))
        except TimeoutError:
            pass
    t.close()
    print('BLE 测试完成')
