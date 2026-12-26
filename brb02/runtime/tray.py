"""Lightweight Windows Win32 tray icon owned by Alp Cooler Engine (no QtWidgets).

Restores the complete v6 right-click tray menu structure, single-click window
activation, live telemetry info rows, curve-profile submenu, exclusive mode
toggles, overlay/admin/motion controls, and Win32 balloon notifications without
loading QtWidgets into the background engine process.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import sys
import time

import win32api
import win32con
import win32gui

from .dgpu_guard import GPU_STATE_NOT_POLLED
from brb02.brb03_profiles import DEFAULT_BRB03_FIXED_PRESETS


def _default_icon_path() -> Path | None:
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[2]))
    candidate = base / 'assets' / 'app.ico'
    return candidate if candidate.is_file() else None


@contextmanager
def _tray_dpi_context():
    set_context = getattr(ctypes.windll.user32, 'SetThreadDpiAwarenessContext', None)
    if set_context is None:
        yield
        return
    set_context.argtypes = (ctypes.c_void_p,)
    set_context.restype = ctypes.c_void_p
    per_monitor_v2 = ctypes.c_void_p(-4)
    previous = set_context(per_monitor_v2)
    try:
        yield
    finally:
        if previous:
            set_context(previous)


def _fmt_value(value, unit: str, *, sleeping: bool = False) -> str:
    if value and value > 0:
        return f'{value:.0f}{unit}'
    return '休眠中' if sleeping else '无数据'


class NativeTray:
    ICON_HEALTH_INTERVAL_S = 15.0
    LEFT_OPEN_DEBOUNCE_S = 0.35
    RESUME_DEBOUNCE_S = 2.0
    WM_POWERBROADCAST = getattr(win32con, 'WM_POWERBROADCAST', 0x0218)
    PBT_APMSUSPEND = 0x0004
    PBT_APMRESUMESUSPEND = 0x0007
    PBT_APMRESUMEAUTOMATIC = 0x0012
    EVENT = win32con.WM_APP + 42
    OPEN = 1001
    EXIT = 1002
    MODE_CURVE = 1003
    MODE_TEC = 1004
    MODE_ONBOARD = 1006
    MODE_FOLLOW = 1005
    TOGGLE_OVERLAY = 1007
    OPEN_CAPTURE = 1008
    RESTART_ADMIN = 1009
    TOGGLE_FAST_MODE = 1010
    TOGGLE_PAGE_PREVIEW = 1011
    DEV_PREVIEW = 1012
    INFO_BASE = 1100
    CURVE_PROFILE_BASE = 2000
    BRB03_GEAR_BASE = 2200

    # Keep legacy constant aliases for backward compatibility with callers/tests.
    TOGGLE_CURVE = MODE_CURVE

    def __init__(
        self,
        on_open,
        on_exit,
        on_toggle_curve=None,
        on_toggle_mode=None,
        on_select_curve_profile=None,
        on_select_brb03_gear=None,
        on_restart_admin=None,
        on_dev_preview=None,
        on_toggle_overlay=None,
        overlay_enabled_fn=None,
        on_open_capture=None,
        on_toggle_fast_mode=None,
        on_toggle_page_preview=None,
        menu_state_fn=None,
        on_power_suspend=None,
        on_power_resume=None,
        icon_path: Path | None = None,
        **_legacy_kwargs,
    ):
        self.actions = {self.OPEN: on_open, self.EXIT: on_exit}
        if on_toggle_mode is not None:
            self.actions[self.MODE_CURVE] = lambda: on_toggle_mode('curve')
            self.actions[self.MODE_TEC] = lambda: on_toggle_mode('tec')
            self.actions[self.MODE_ONBOARD] = lambda: on_toggle_mode('onboard')
            self.actions[self.MODE_FOLLOW] = lambda: on_toggle_mode('follow')
        elif on_toggle_curve is not None:
            self.actions[self.MODE_CURVE] = on_toggle_curve
        if on_toggle_overlay is not None:
            self.actions[self.TOGGLE_OVERLAY] = on_toggle_overlay
        if on_restart_admin is not None:
            self.actions[self.RESTART_ADMIN] = on_restart_admin
        if on_toggle_fast_mode is not None:
            self.actions[self.TOGGLE_FAST_MODE] = on_toggle_fast_mode
        if on_toggle_page_preview is not None:
            self.actions[self.TOGGLE_PAGE_PREVIEW] = on_toggle_page_preview
        if on_dev_preview is not None:
            self.actions[self.DEV_PREVIEW] = on_dev_preview
        if on_open_capture is not None:
            self.actions[self.OPEN_CAPTURE] = on_open_capture
        self._on_select_curve_profile = on_select_curve_profile
        self._on_select_brb03_gear = on_select_brb03_gear
        self._overlay_enabled_fn = overlay_enabled_fn
        self._menu_state_fn = menu_state_fn
        self._on_power_suspend = on_power_suspend
        self._on_power_resume = on_power_resume
        self.taskbar_created = win32gui.RegisterWindowMessage('TaskbarCreated')
        self.inst = win32api.GetModuleHandle(None)
        self.name = f'AlpToolboxTray-{os.getpid()}'
        wc = win32gui.WNDCLASS()
        wc.hInstance = self.inst
        wc.lpszClassName = self.name
        wc.lpfnWndProc = self._message
        win32gui.RegisterClass(wc)
        self.hwnd = 0
        self._tip = 'Alp 工具箱'
        self._owns_icon = False
        self._tray_added = False
        self._last_icon_update = 0.0
        self._last_left_open_ts = 0.0
        self._last_power_resume_ts = 0.0
        self.icon = self._load_icon(icon_path or _default_icon_path())
        try:
            # Windows dispatches tray callbacks in the owning window's DPI context.
            with _tray_dpi_context():
                self.hwnd = win32gui.CreateWindow(
                    self.name, self.name, 0, 0, 0, 0, 0, 0, 0, self.inst, None)
            self._add()
        except Exception:
            self.close()
            raise

    def _load_icon(self, path: Path | None):
        if path is not None and path.is_file():
            try:
                handle = win32gui.LoadImage(
                    0, str(path), win32con.IMAGE_ICON, 16, 16, win32con.LR_LOADFROMFILE)
                if handle:
                    self._owns_icon = True
                    return handle
            except win32gui.error:
                pass
        return win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def _add(self):
        if not self.hwnd:
            return
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        try:
            result = win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (self.hwnd, 1, flags, self.EVENT, self.icon, self._tip))
            self._tray_added = result is not False
        except win32gui.error:
            self._tray_added = False
        self._last_icon_update = time.monotonic()

    def set_tooltip(self, text: str):
        if not self.hwnd:
            return
        clean = str(text)[:127]
        changed = clean != self._tip
        self._tip = clean
        if not self._tray_added:
            self._add()
            return
        now = time.monotonic()
        if not changed and now - self._last_icon_update < self.ICON_HEALTH_INTERVAL_S:
            return
        try:
            result = win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, (self.hwnd, 1, win32gui.NIF_TIP, 0, 0, self._tip))
            if result is not False:
                self._last_icon_update = now
                return
        except win32gui.error:
            pass
        # Also recover if Explorer was recreated without reaching our window.
        self._add()

    def show_message(self, title: str, text: str, *, warning: bool = False):
        if not self.hwnd or not self._tray_added:
            return
        info_flags = getattr(win32gui, 'NIIF_WARNING', 2) if warning else getattr(win32gui, 'NIIF_INFO', 1)
        try:
            win32gui.Shell_NotifyIcon(
                win32gui.NIM_MODIFY,
                (
                    self.hwnd,
                    1,
                    win32gui.NIF_INFO,
                    0,
                    0,
                    '',
                    str(text or '')[:255],
                    3000,
                    str(title or 'Alp 工具箱')[:63],
                    info_flags,
                ),
            )
        except win32gui.error:
            pass

    def _read_state(self) -> dict:
        raw = self._menu_state_fn() if callable(self._menu_state_fn) else {}
        state = dict(raw) if isinstance(raw, dict) else {}
        if 'overlay_enabled' not in state and callable(self._overlay_enabled_fn):
            state['overlay_enabled'] = bool(self._overlay_enabled_fn())
        return state

    def build_menu_model(self) -> list[dict]:
        """Build the exact v6 right-click tray menu model (also used by unit tests)."""
        st = self._read_state()
        device_name = str(st.get('device_name') or '黑鲨风神 Pro')
        connected = bool(st.get('connected', False))
        rpm = int(st.get('rpm') or 0)
        model = str(st.get('model') or 'BRB02')
        curve_enabled = bool(st.get('curve_enabled', False))
        tec_auto_enabled = bool(st.get('tec_auto_enabled', False))
        button_follow_enabled = bool(st.get('button_follow_enabled', False))
        is_brb03 = (model == 'BRB03')
        active_mode = (
            'onboard' if not is_brb03 and st.get('brb02_onboard_curve_enabled') else
            'curve' if curve_enabled else
            'tec' if tec_auto_enabled else
            'follow' if button_follow_enabled else None
        )
        profile_src = st.get('brb03_curve_profiles') if is_brb03 else st.get('curve_profiles')
        onboard_profiles = not is_brb03 and (
            active_mode == 'onboard' or (not curve_enabled and st.get('brb02_smart_engine') == 'onboard'))
        if onboard_profiles:
            profile_src = st.get('brb02_onboard_curve_profiles')
        profiles = ['默认'] + sorted(str(k) for k in (profile_src or ()) if str(k) != '默认')
        curve_active = str(
            (st.get('brb03_curve_active') if is_brb03 else st.get('curve_active')) or '默认'
        )
        if onboard_profiles:
            curve_active = st.get('brb02_onboard_curve_active', '默认')
        if curve_active not in profiles:
            curve_active = '默认'

        gpu_sleeping = (st.get('gpu_source') == GPU_STATE_NOT_POLLED)

        items: list[dict] = [
            {'kind': 'item', 'id': self.OPEN, 'label': '打开 Alp 工具箱', 'checked': False, 'enabled': True},
            {'kind': 'separator'},
            {'kind': 'info', 'id': self.INFO_BASE + 0,
             'label': f'{device_name}: {"已连接" if connected else "未连接"}'},
            {'kind': 'info', 'id': self.INFO_BASE + 1,
             'label': f'CPU 温度: {_fmt_value(st.get("cpu"), "°C")}'},
            {'kind': 'info', 'id': self.INFO_BASE + 2,
             'label': f'GPU 温度: {_fmt_value(st.get("gpu"), "°C", sleeping=gpu_sleeping)}'},
            {'kind': 'info', 'id': self.INFO_BASE + 3,
             'label': f'CPU 功耗: {_fmt_value(st.get("cpu_power"), " W")}'},
            {'kind': 'info', 'id': self.INFO_BASE + 4,
             'label': f'GPU 功耗: {_fmt_value(st.get("gpu_power"), " W", sleeping=gpu_sleeping)}'},
            {'kind': 'info', 'id': self.INFO_BASE + 5,
             'label': f'风扇转速: {rpm} RPM' if rpm else '风扇转速: 无数据'},
            {'kind': 'separator'},
        ]
        if is_brb03:
            brb03_level = st.get('brb03_level')
            brb03_mode = str(st.get('brb03_mode') or '')
            presets = dict(DEFAULT_BRB03_FIXED_PRESETS)
            raw_presets = st.get('brb03_fixed_presets') or {}
            if isinstance(raw_presets, dict):
                for gk in ('1', '2', '3'):
                    if gk in raw_presets:
                        presets[gk] = int(raw_presets[gk])
                    elif int(gk) in raw_presets:
                        presets[gk] = int(raw_presets[int(gk)])
            gear_labels = (
                (1, f'低噪 ({presets["1"]} RPM)'),
                (2, f'平衡 ({presets["2"]} RPM)'),
                (3, f'强效 ({presets["3"]} RPM)'),
                (4, '智享 (温控曲线)'),
            )
            items.append({
                'kind': 'submenu',
                'label': '风扇档位',
                'items': [
                    {
                        'kind': 'brb03_gear',
                        'id': self.BRB03_GEAR_BASE + (gear - 1),
                        'gear': gear,
                        'label': label,
                        'checked': (brb03_level == gear),
                        'enabled': connected,
                    }
                    for gear, label in gear_labels
                ],
            })
        items.append({
            'kind': 'submenu',
            'label': '温控曲线',
            'items': [
                {
                    'kind': 'profile',
                    'id': self.CURVE_PROFILE_BASE + idx,
                    'name': name,
                    'label': name,
                    'checked': (name == curve_active),
                    'enabled': True,
                }
                for idx, name in enumerate(profiles)
            ],
        })
        items.append({
            'kind': 'item',
            'id': self.MODE_CURVE,
            'label': '智能变频',
            'checked': (st.get('brb03_mode') == 'curve') if is_brb03 else curve_enabled,
            'enabled': connected if is_brb03 else (active_mode in (None, 'curve')),
        })
        if not is_brb03:
            items.extend([
                {
                    'kind': 'item',
                    'id': self.MODE_ONBOARD,
                    'label': '板载四点曲线',
                    'checked': active_mode == 'onboard',
                    'enabled': active_mode in (None, 'onboard'),
                },
                {
                    'kind': 'item',
                    'id': self.MODE_TEC,
                    'label': '档位自动切换',
                    'checked': tec_auto_enabled,
                    'enabled': active_mode in (None, 'tec'),
                },
                {
                    'kind': 'item',
                    'id': self.MODE_FOLLOW,
                    'label': '物理按键控制',
                    'checked': button_follow_enabled,
                    'enabled': active_mode in (None, 'follow'),
                },
            ])
        items.extend([
            {'kind': 'separator'},
            {
                'kind': 'item',
                'id': self.RESTART_ADMIN,
                'label': '以管理员身份重启',
                'checked': False,
                'enabled': self.RESTART_ADMIN in self.actions,
            },
            {'kind': 'separator'},
            {
                'kind': 'item',
                'id': self.TOGGLE_FAST_MODE,
                'label': '流畅优先 (关闭全部动效)',
                'checked': bool(st.get('motion_fast_mode', False)),
                'enabled': self.TOGGLE_FAST_MODE in self.actions,
            },
            {
                'kind': 'item',
                'id': self.TOGGLE_PAGE_PREVIEW,
                'label': '丝滑切页（实验）',
                'checked': bool(st.get('page_motion_preview', False)),
                'enabled': self.TOGGLE_PAGE_PREVIEW in self.actions,
            },
            {'kind': 'separator'},
        ])
        if self.TOGGLE_OVERLAY in self.actions:
            admin_index = next(index for index, item in enumerate(items)
                               if item.get('id') == self.RESTART_ADMIN)
            items.insert(admin_index, {
                'kind': 'item',
                'id': self.TOGGLE_OVERLAY,
                'label': '性能浮窗 (Ctrl+Alt+F3)',
                'checked': bool(st.get('overlay_enabled', False)),
                'enabled': True,
            })
        if self.DEV_PREVIEW in self.actions:
            items.append({
                'kind': 'item',
                'id': self.DEV_PREVIEW,
                'label': '开发者模式（设备模拟）',
                'checked': False,
                'enabled': True,
            })
        items.append({
            'kind': 'item',
            'id': self.EXIT,
            'label': '退出 Alp 工具箱',
            'checked': False,
            'enabled': True,
        })
        return items

    def set_overlay_action(self, callback):
        """Dynamically attach or detach the Performance Overlay tray menu item."""
        if callback is not None:
            self.actions[self.TOGGLE_OVERLAY] = callback
        else:
            self.actions.pop(self.TOGGLE_OVERLAY, None)

    def _run_action(self, fn, *args):
        try:
            fn(*args)
        except Exception as exc:
            try:
                from brb02.logbuf import LOGBUF
                LOGBUF.write(f'[托盘] 菜单动作异常: {exc!r}')
            except Exception:
                pass

    def _message(self, hwnd, msg, wp, lp):
        if msg == self.EVENT:
            if lp in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
                now = time.monotonic()
                if now - getattr(self, '_last_left_open_ts', 0.0) >= self.LEFT_OPEN_DEBOUNCE_S:
                    self._last_left_open_ts = now
                    self._run_action(self.actions[self.OPEN])
            elif lp in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._menu()
            return 0
        if msg == self.taskbar_created:
            self._add()
            return 0
        if msg == win32con.WM_COMMAND:
            if action := self.actions.get(wp & 0xffff):
                self._run_action(action)
            return 0
        if msg == self.WM_POWERBROADCAST:
            if wp == self.PBT_APMSUSPEND:
                if callable(self._on_power_suspend):
                    try:
                        self._on_power_suspend()
                    except Exception:
                        pass
                return 1
            if wp in (self.PBT_APMRESUMEAUTOMATIC, self.PBT_APMRESUMESUSPEND):
                now = time.monotonic()
                if now - getattr(self, '_last_power_resume_ts', 0.0) >= self.RESUME_DEBOUNCE_S:
                    self._last_power_resume_ts = now
                    if callable(self._on_power_resume):
                        try:
                            self._on_power_resume()
                        except Exception:
                            pass
                return 1
        return win32gui.DefWindowProc(hwnd, msg, wp, lp)

    def _menu(self):
        menu = win32gui.CreatePopupMenu()
        submenus = []
        profile_map: dict[int, str] = {}
        gear_map: dict[int, int] = {}
        try:
            for entry in self.build_menu_model():
                kind = entry['kind']
                if kind == 'separator':
                    win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')
                elif kind == 'info':
                    win32gui.AppendMenu(menu, win32con.MF_STRING, entry['id'], entry['label'])
                elif kind == 'submenu':
                    sub = win32gui.CreatePopupMenu()
                    submenus.append(sub)
                    for child in entry['items']:
                        flags = win32con.MF_STRING
                        flags |= win32con.MF_CHECKED if child.get('checked') else win32con.MF_UNCHECKED
                        if not child.get('enabled', True):
                            flags |= win32con.MF_GRAYED
                        if child.get('kind') == 'brb03_gear':
                            gear_map[child['id']] = int(child['gear'])
                        else:
                            profile_map[child['id']] = child['name']
                        win32gui.AppendMenu(sub, flags, child['id'], child['label'])
                    win32gui.AppendMenu(menu, win32con.MF_POPUP, sub, entry['label'])
                elif kind == 'item':
                    flags = win32con.MF_STRING
                    if entry.get('checked'):
                        flags |= win32con.MF_CHECKED
                    if not entry.get('enabled', True):
                        flags |= win32con.MF_GRAYED
                    win32gui.AppendMenu(menu, flags, entry['id'], entry['label'])

            x, y = win32gui.GetCursorPos()
            self._focus(self.hwnd)
            action = win32gui.TrackPopupMenu(
                menu,
                win32con.TPM_RIGHTBUTTON | win32con.TPM_RETURNCMD,
                x, y, 0, self.hwnd, None,
            )
            if action in gear_map:
                if callable(self._on_select_brb03_gear):
                    self._run_action(self._on_select_brb03_gear, gear_map[action])
            elif action in profile_map:
                if callable(self._on_select_curve_profile):
                    self._run_action(self._on_select_curve_profile, profile_map[action])
            elif action in self.actions:
                self._run_action(self.actions[action])
        finally:
            for sub in submenus:
                try:
                    win32gui.DestroyMenu(sub)
                except win32gui.error:
                    pass
            win32gui.DestroyMenu(menu)
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)

    @staticmethod
    def _focus(hwnd):
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass

    @classmethod
    def foreground(cls, pid: int):
        import win32process

        def visit_window(hwnd, _arg):
            try:
                if win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
                    if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) in (
                        'Alp Toolbox - Control Panel',
                        'Alp Toolbox',
                    ):
                        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                        cls._focus(hwnd)
            except win32gui.error:
                pass
            return True

        try:
            win32gui.EnumWindows(visit_window, None)
        except win32gui.error:
            pass

    @classmethod
    def reopen(cls, hwnd: int, pid: int, *, capture: bool = False):
        import win32process

        if (win32gui.IsWindow(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.GetClassName(hwnd) == f'AlpToolboxTray-{pid}'):
            command = cls.OPEN_CAPTURE if capture else cls.OPEN
            win32gui.PostMessage(hwnd, win32con.WM_COMMAND, command, 0)

    def close(self):
        if self.hwnd:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 1))
            except win32gui.error:
                pass
            win32gui.DestroyWindow(self.hwnd)
            self.hwnd = 0
        if self._owns_icon and self.icon:
            try:
                win32gui.DestroyIcon(self.icon)
            except win32gui.error:
                pass
            self.icon = 0
            self._owns_icon = False
        win32gui.UnregisterClass(self.name, self.inst)
