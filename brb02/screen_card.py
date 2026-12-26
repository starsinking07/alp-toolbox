# -*- coding: utf-8 -*-
"""屏幕信息卡渲染器 (生产模块, v3.20/v3.21)。

屏上默认内容 = **长时间不需要刷新**的信息: 日期 + 星期 + CPU/GPU 型号。
上传策略 (service): 连接/恢复时一次 + 日期轮转时一次 (≤2 次/天) → 闪存磨损与
16s 独占窗口可忽略。动态仪表方案已搁置 (tools/render_monitor_canvas.py 留档)。

色彩与 brb02/gui/theme.py (LIGHT) 同源: 白卡底; 型号用 UI 身份色
(CPU=主题蓝 #2f6df6 / GPU=图表橙 #f97316)。中文星期优先雅黑/黑体, 缺失退化英文缩写。
全部渲染在内存完成 (QImage → screen_upload.qimage_to_rgb565_be 量化), 不落盘。
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import os
import threading
import time

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QImage, QPainter

W, H = 428, 142

PAL = {
    'bg': '#ffffff', 'fg': '#16181d', 'muted_fg': '#7a8494', 'border': '#e4e8ef',
    'primary': '#2f6df6', 'gpu_orange': '#f97316',
}
WEEKDAY_CN = '一二三四五六日'          # datetime.weekday(): 0=周一
WEEKDAY_EN = 'MON TUE WED THU FRI SAT SUN'.split()

_fonts = None
_gdi_lock = threading.Lock()
_gdi_fonts_loaded = False
_gdi_font_families: tuple[str, str, str] | None = None


@dataclass(frozen=True)
class _GdiFontSet:
    mono: str
    sans: str
    cjk: str | None


def _has_gui_app() -> bool:
    return isinstance(QGuiApplication.instance(), QGuiApplication)


class _Fonts:
    def __init__(self):
        for f in os.listdir(os.path.join(os.path.dirname(__file__), 'gui', 'fonts')):
            if f.lower().endswith(('.ttf', '.otf')):
                QFontDatabase.addApplicationFont(os.path.join(
                    os.path.dirname(__file__), 'gui', 'fonts', f))
        fams = list(QFontDatabase.families())
        self.mono = next((f for f in fams if 'geist' in f.lower()), fams[0])
        self.sans = next((f for f in fams if 'manrope' in f.lower()), self.mono)
        self.cjk = next((f for f in fams if 'yahei' in f.lower()
                         or 'simhei' in f.lower() or 'noto sans cjk' in f.lower()), None)


def _prepare_gdi_fonts() -> _GdiFontSet:
    global _gdi_fonts_loaded, _gdi_font_families
    with _gdi_lock:
        if _gdi_fonts_loaded and _gdi_font_families is not None:
            return _GdiFontSet(*_gdi_font_families)
        if os.name == 'nt':
            import ctypes
            gdi32 = ctypes.windll.gdi32
            fonts_dir = os.path.join(os.path.dirname(__file__), 'gui', 'fonts')
            if os.path.isdir(fonts_dir):
                for fname in sorted(os.listdir(fonts_dir)):
                    if fname.lower().endswith(('.ttf', '.otf')):
                        fpath = os.path.join(fonts_dir, fname)
                        try:
                            gdi32.AddFontResourceExW(ctypes.c_wchar_p(fpath), 0x10, 0)
                        except OSError:
                            pass
        _gdi_fonts_loaded = True
        _gdi_font_families = ('Geist Mono', 'Manrope', 'Microsoft YaHei')
        return _GdiFontSet(*_gdi_font_families)


def prepare():
    """预载字体 (GUI 线程走 QFontDatabase；无 QGuiApplication 走私有 GDI 字体)。"""
    global _fonts
    if not _has_gui_app():
        return _prepare_gdi_fonts()
    if _fonts is None:
        _fonts = _Fonts()
    return _fonts


def _hex_to_colorref(hex_color: str) -> int:
    s = hex_color.lstrip('#')
    r = int(s[0:2], 16)
    g = int(s[2:4], 16)
    b = int(s[4:6], 16)
    return (b << 16) | (g << 8) | r


class _GdiSurface:
    """无 QGuiApplication 引擎进程用的纯 Win32 GDI 离屏 428x142 RGB888 渲染器。"""

    def __init__(self, width: int, height: int, bg_hex: str):
        import ctypes
        from ctypes import wintypes

        if os.name != 'nt':
            raise RuntimeError('headless card GDI renderer requires Windows')

        class _BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ('biSize', wintypes.DWORD),
                ('biWidth', wintypes.LONG),
                ('biHeight', wintypes.LONG),
                ('biPlanes', wintypes.WORD),
                ('biBitCount', wintypes.WORD),
                ('biCompression', wintypes.DWORD),
                ('biSizeImage', wintypes.DWORD),
                ('biXPelsPerMeter', wintypes.LONG),
                ('biYPelsPerMeter', wintypes.LONG),
                ('biClrUsed', wintypes.DWORD),
                ('biClrImportant', wintypes.DWORD),
            ]

        class _BITMAPINFO(ctypes.Structure):
            _fields_ = [
                ('bmiHeader', _BITMAPINFOHEADER),
                ('bmiColors', wintypes.DWORD * 3),
            ]

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._gdi32 = ctypes.windll.gdi32
        self._user32 = ctypes.windll.user32
        self._w = int(width)
        self._h = int(height)
        self._hdc = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = ctypes.c_void_p()

        self._gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self._gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self._gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self._gdi32.DeleteDC.restype = wintypes.BOOL
        self._gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self._gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self._gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self._gdi32.DeleteObject.restype = wintypes.BOOL
        self._gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        self._gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        self._gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
        self._gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
        self._gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
        self._gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
        self._gdi32.CreateFontW.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.LPCWSTR,
        ]
        self._gdi32.CreateFontW.restype = wintypes.HFONT
        self._gdi32.GetTextExtentPoint32W.argtypes = [
            wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.SIZE),
        ]
        self._gdi32.GetTextExtentPoint32W.restype = wintypes.BOOL
        self._user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH]
        self._user32.DrawTextW.argtypes = [
            wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
            ctypes.POINTER(wintypes.RECT), wintypes.UINT,
        ]

        self._hdc = self._gdi32.CreateCompatibleDC(None)
        if not self._hdc:
            raise OSError('CreateCompatibleDC failed')
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self._w
        bmi.bmiHeader.biHeight = -self._h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        self._hbmp = self._gdi32.CreateDIBSection(
            self._hdc, ctypes.byref(bmi), 0, ctypes.byref(self._bits), None, 0
        )
        if not self._hbmp or not self._bits.value:
            self.close()
            raise OSError('CreateDIBSection failed')
        self._old_bmp = self._gdi32.SelectObject(self._hdc, self._hbmp)
        self._gdi32.SetBkMode(self._hdc, 1)  # TRANSPARENT
        brush = self._gdi32.CreateSolidBrush(_hex_to_colorref(bg_hex))
        try:
            rect = wintypes.RECT(0, 0, self._w, self._h)
            self._user32.FillRect(self._hdc, ctypes.byref(rect), brush)
        finally:
            if brush:
                self._gdi32.DeleteObject(brush)

    def _create_font(self, family: str, px: int, bold: bool):
        return self._gdi32.CreateFontW(
            -int(px), 0, 0, 0,
            700 if bold else 400,
            0, 0, 0,
            1,   # DEFAULT_CHARSET
            0, 0,
            4,   # ANTIALIASED_QUALITY
            0,
            family,
        )

    def measure_width(self, family: str, px: int, text: str, bold: bool = False) -> int:
        hfont = self._create_font(family, px, bold)
        old = self._gdi32.SelectObject(self._hdc, hfont)
        try:
            sz = self._wintypes.SIZE()
            self._gdi32.GetTextExtentPoint32W(self._hdc, text, len(text), self._ctypes.byref(sz))
            return int(sz.cx)
        finally:
            self._gdi32.SelectObject(self._hdc, old)
            if hfont:
                self._gdi32.DeleteObject(hfont)

    def draw_text(self, x: float, y: float, w: float, h: float, text: str,
                  *, family: str, px: int, color_hex: str, bold: bool = False,
                  align_right: bool = False):
        hfont = self._create_font(family, px, bold)
        old = self._gdi32.SelectObject(self._hdc, hfont)
        try:
            self._gdi32.SetTextColor(self._hdc, _hex_to_colorref(color_hex))
            rect = self._wintypes.RECT(int(round(x)), int(round(y)),
                                       int(round(x + w)), int(round(y + h)))
            flags = (0x00000002 if align_right else 0x00000000) | 0x00000004 | 0x00000020 | 0x00000800
            self._user32.DrawTextW(self._hdc, text, len(text), self._ctypes.byref(rect), flags)
        finally:
            self._gdi32.SelectObject(self._hdc, old)
            if hfont:
                self._gdi32.DeleteObject(hfont)

    def to_qimage(self) -> QImage:
        raw = self._ctypes.string_at(self._bits.value, self._w * self._h * 4)
        img = QImage(raw, self._w, self._h, self._w * 4, QImage.Format.Format_RGB32)
        return img.convertToFormat(QImage.Format.Format_RGB888)

    def close(self):
        if self._hdc and self._old_bmp:
            self._gdi32.SelectObject(self._hdc, self._old_bmp)
            self._old_bmp = None
        if self._hbmp:
            self._gdi32.DeleteObject(self._hbmp)
            self._hbmp = None
        if self._hdc:
            self._gdi32.DeleteDC(self._hdc)
            self._hdc = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _font(family, px, bold=False):
    f = QFont(family)
    f.setPixelSize(px)
    f.setBold(bold)
    return f


def clean_model_name(name: str, kind: str = 'cpu') -> str:
    """LHM 硬件名 → 画布短名。
    'AMD Ryzen 9 7845HX with Radeon Graphics' → 'Ryzen 9 7845HX' (剥厂商前缀 +
    剥 " with …" iGPU 尾巴 + 清 (R)/(TM) + 超长截断); 'NVIDIA GeForce RTX 5060' →
    'RTX 5060'。"""
    n = ' '.join((name or '').replace('(R)', '').replace('(TM)', '').split())
    n = n.split(' with ')[0].strip()                 # AMD LHM 名的 iGPU 尾巴
    for pre in ('NVIDIA GeForce', 'GeForce', 'NVIDIA', 'AMD', 'Intel'):
        if n == pre or n.startswith(pre + ' '):
            n = n[len(pre):].strip()
            break                                    # 只剥一层厂商前缀
    if len(n) > 30:                                  # 保险: 超长截断 (防未知固件命名)
        n = n[:30].rstrip() + '...'
    return n or ('CPU' if kind == 'cpu' else 'GPU')


def render_card(date_str: str | None = None, weekday_idx: int | None = None,
                cpu_model: str | None = None, gpu_model: str | None = None) -> QImage:
    """渲染 428×142 信息卡 (RGB888 QImage)。

    date_str 缺省=今天 (%Y-%m-%d); weekday_idx 缺省=今天 (0=周一);
    型号缺省 'CPU'/'GPU' (service 传 clean_model_name 结果)。
    """
    F = prepare()
    now = datetime.datetime.now()
    date_str = date_str or now.strftime('%Y-%m-%d')
    wd = now.weekday() if weekday_idx is None else int(weekday_idx) % 7
    cpu_model = cpu_model or 'CPU'
    gpu_model = gpu_model or 'GPU'
    LM = 22

    if not _has_gui_app():
        with _GdiSurface(W, H, PAL['bg']) as surf:
            w_date = surf.measure_width(F.mono, 18, date_str)
            surf.draw_text(LM, 10, w_date + 4, 22, date_str,
                           family=F.mono, px=18, color_hex=PAL['muted_fg'])
            wd_x = LM + w_date + 12
            if F.cjk:
                surf.draw_text(wd_x, 10, 80, 22, f'周{WEEKDAY_CN[wd]}',
                               family=F.cjk, px=16, color_hex=PAL['muted_fg'])
            else:
                surf.draw_text(wd_x, 10, 80, 22, WEEKDAY_EN[wd],
                               family=F.mono, px=16, color_hex=PAL['muted_fg'])
            for text, color_hex, y in ((cpu_model, PAL['primary'], 40),
                                       (gpu_model, PAL['gpu_orange'], 94)):
                px = 52
                while px > 16:
                    if surf.measure_width(F.mono, px, text, bold=True) <= W - 44:
                        break
                    px -= 2
                w = surf.measure_width(F.mono, px, text, bold=True)
                surf.draw_text(LM, y, w + 4, px + 8, text,
                               family=F.mono, px=px, color_hex=color_hex, bold=True)
            return surf.to_qimage()

    img = QImage(W, H, QImage.Format.Format_RGB888)
    img.fill(QColor(PAL['bg']))
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)

    # 日期行 (天级变更)
    p.setPen(QColor(PAL['muted_fg']))
    p.setFont(_font(F.mono, 18))
    w_date = p.fontMetrics().horizontalAdvance(date_str)
    p.drawText(QRectF(LM, 10, w_date + 4, 22), Qt.AlignLeft | Qt.AlignVCenter, date_str)
    wd_x = LM + w_date + 12
    if F.cjk:
        p.setFont(_font(F.cjk, 16))
        p.drawText(QRectF(wd_x, 10, 80, 22), Qt.AlignLeft | Qt.AlignVCenter,
                   f'周{WEEKDAY_CN[wd]}')
    else:
        p.setFont(_font(F.mono, 16))
        p.drawText(QRectF(wd_x, 10, 80, 22), Qt.AlignLeft | Qt.AlignVCenter,
                   WEEKDAY_EN[wd])

    # 型号两行 (UI 身份色), **每行独立** shrink-to-fit (一行过长不拖累另一行)
    rows = [(cpu_model, QColor(PAL['primary']), 40),
            (gpu_model, QColor(PAL['gpu_orange']), 94)]
    for text, color, y in rows:
        px = 52
        while px > 16:
            p.setFont(_font(F.mono, px, True))
            if p.fontMetrics().horizontalAdvance(text) <= W - 44:
                break
            px -= 2
        p.setFont(_font(F.mono, px, True))
        w = p.fontMetrics().horizontalAdvance(text)
        p.setPen(color)
        p.drawText(QRectF(LM, y, w + 4, px + 8), Qt.AlignLeft | Qt.AlignVCenter, text)
    p.end()
    return img


# ============ 情境卡片 (v3.32): 游戏模式 / 温度警报 ============

def render_game(proc: str = 'GAME', rpm: int = 0, level: int = 0) -> QImage:
    """游戏模式卡 (深底): GAME MODE + 前台进程名 + 转速/档位。"""
    F = prepare()
    name = (proc or 'GAME').upper()
    cooling_txt = f'COOLING L{level}' if level else 'COOLING ON'
    if not _has_gui_app():
        with _GdiSurface(W, H, '#101418') as surf:
            surf.draw_text(20, 10, 220, 20, 'GAME MODE',
                           family=F.mono, px=15, color_hex='#58a6ff', bold=True)
            surf.draw_text(W - 164, 10, 144, 20, f'FAN {rpm} RPM',
                           family=F.mono, px=13, color_hex='#8b98a5', align_right=True)
            px = 46
            while px > 18:
                if surf.measure_width(F.mono, px, name, bold=True) <= W - 44:
                    break
                px -= 2
            surf.draw_text(22, 44, W - 40, px + 12, name,
                           family=F.mono, px=px, color_hex='#eef2f7', bold=True)
            surf.draw_text(22, H - 32, 220, 22, cooling_txt,
                           family=F.sans, px=15, color_hex='#f97316', bold=True)
            return surf.to_qimage()

    img = QImage(W, H, QImage.Format.Format_RGB888)
    img.fill(QColor('#101418'))
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    p.setPen(QColor('#58a6ff'))
    p.setFont(_font(F.mono, 15, True))
    p.drawText(QRectF(20, 10, 220, 20), Qt.AlignLeft | Qt.AlignVCenter, 'GAME MODE')
    p.setPen(QColor('#8b98a5'))
    p.setFont(_font(F.mono, 13))
    p.drawText(QRectF(W - 164, 10, 144, 20), Qt.AlignRight | Qt.AlignVCenter,
               f'FAN {rpm} RPM')
    px = 46
    while px > 18:
        p.setFont(_font(F.mono, px, True))
        if p.fontMetrics().horizontalAdvance(name) <= W - 44:
            break
        px -= 2
    p.setFont(_font(F.mono, px, True))
    p.setPen(QColor('#eef2f7'))
    p.drawText(QRectF(22, 44, W - 40, px + 12), Qt.AlignLeft | Qt.AlignVCenter, name)
    p.setPen(QColor('#f97316'))
    p.setFont(_font(F.sans, 15, True))
    p.drawText(QRectF(22, H - 32, 220, 22), Qt.AlignLeft | Qt.AlignVCenter,
               cooling_txt)
    p.end()
    return img


def render_alarm(cpu: float = 0.0, gpu: float = 0.0) -> QImage:
    """温度警报卡 (红底白字): CPU/GPU 大数字。"""
    F = prepare()
    line = f'CPU {cpu:.0f}   GPU {gpu:.0f}'
    now_str = time.strftime('%H:%M')
    if not _has_gui_app():
        with _GdiSurface(W, H, '#b91c1c') as surf:
            surf.draw_text(20, 10, 240, 20, 'TEMP ALERT',
                           family=F.mono, px=15, color_hex='#ffe4e4', bold=True)
            surf.draw_text(W - 174, 10, 154, 20, now_str,
                           family=F.mono, px=13, color_hex='#ffd6d6', align_right=True)
            px = 44
            while px > 18:
                if surf.measure_width(F.mono, px, line, bold=True) <= W - 44:
                    break
                px -= 2
            surf.draw_text(22, 40, W - 40, px + 12, line,
                           family=F.mono, px=px, color_hex='#ffffff', bold=True)
            surf.draw_text(22, H - 34, W - 44, 22, 'OVERHEAT - CHECK COOLING',
                           family=F.sans, px=14, color_hex='#ffd6d6', bold=True)
            return surf.to_qimage()

    img = QImage(W, H, QImage.Format.Format_RGB888)
    img.fill(QColor('#b91c1c'))
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    p.setPen(QColor('#ffe4e4'))
    p.setFont(_font(F.mono, 15, True))
    p.drawText(QRectF(20, 10, 240, 20), Qt.AlignLeft | Qt.AlignVCenter, 'TEMP ALERT')
    p.setPen(QColor('#ffd6d6'))
    p.setFont(_font(F.mono, 13))
    p.drawText(QRectF(W - 174, 10, 154, 20), Qt.AlignRight | Qt.AlignVCenter,
               now_str)
    px = 44
    while px > 18:
        p.setFont(_font(F.mono, px, True))
        if p.fontMetrics().horizontalAdvance(line) <= W - 44:
            break
        px -= 2
    p.setFont(_font(F.mono, px, True))
    p.setPen(QColor('#ffffff'))
    p.drawText(QRectF(22, 40, W - 40, px + 12), Qt.AlignLeft | Qt.AlignVCenter, line)
    p.setPen(QColor('#ffd6d6'))
    p.setFont(_font(F.sans, 14, True))
    p.drawText(QRectF(22, H - 34, W - 44, 22), Qt.AlignLeft | Qt.AlignVCenter,
               'OVERHEAT - CHECK COOLING')
    p.end()
    return img


def decide_card(st: dict):
    """情境卡片纯函数决策 (可离线单测)。

    st 字段:
      mode ('card'|'custom'), usb, busy, pending, cards_enabled,
      cpu, gpu (°C, 可为 0), fullscreen (bool), proc (str, 已清洗),
      today ('YYYY-MM-DD'), custom_path (自定义图路径), custom_ok (自定义图文件存在),
      card_auto (自动上屏总闸: 信息卡与自定义恢复都受控; 情境卡片另有 cards_enabled),
      restore_done (本次进程已恢复过内容), names_ready (LHM 型号名就绪),
      since_connect, since_tec, since_upload (秒), fail_active (bool),
      last_key (上次成功上屏的内容 key, None = 尚未恢复)
    返回 (key, want) 或 None:
      want = ('info', today) | ('game', proc) | ('alarm', cpu, gpu) | ('custom', path)
    """
    if st.get('mode') not in ('card', 'custom'):
        return None
    if not st.get('usb') or st.get('busy') or st.get('pending'):
        return None
    if st.get('since_tec', 1e9) < 30 or st.get('fail_active'):
        return None                                  # 换档平静窗 / 失败冷却
    if not st.get('restore_done'):
        # 首次恢复: 等 LHM 型号名就绪 (≤15s), 防卡上写死占位名
        if not st.get('names_ready') and st.get('since_connect', 1e9) < 15:
            return None
    elif st.get('since_upload', 1e9) < 120:
        return None                                  # 磨损预算: 任意两次上屏 ≥120s
    mode = st['mode']
    if mode == 'custom':
        if st.get('restore_done'):
            return None                              # 用户的图保持显示
        if not st.get('card_auto', True):
            return None                              # 自动上屏总闸已关: 自定义图也不自动恢复
        if st.get('custom_ok'):
            return 'custom', ('custom', st.get('custom_path', ''))
        return f"info:{st.get('today')}", ('info', st['today'])   # key 与 info 卡对齐 (审计 G22)
    if not st.get('card_auto', True):
        return None                                  # 自动上屏总闸已关 (手动恢复按钮仍可用)
    # card 模式: 情境决策 (警报 > 游戏 > 信息)
    temp = max(st.get('cpu') or 0, st.get('gpu') or 0)
    if st.get('cards_enabled', True) and temp >= 85:
        key = 'alarm'
        # 同 key 600s 去重: 警报持续时不再反复上屏烧 flash (审计 G19)
        if st.get('restore_done') and key == st.get('last_key') \
                and st.get('since_upload', 1e9) < 600:
            return None
        return key, ('alarm', st.get('cpu') or 0, st.get('gpu') or 0)
    if st.get('cards_enabled', True) and st.get('fullscreen'):
        key = f"game:{st.get('proc') or 'GAME'}"
        # 同 key 600s 去重: 同一场游戏内不重复上屏 (审计 G19)
        if st.get('restore_done') and key == st.get('last_key') \
                and st.get('since_upload', 1e9) < 600:
            return None
        return key, ('game', st.get('proc') or 'GAME')
    key = f"info:{st.get('today')}"
    if st.get('restore_done') and key == st.get('last_key'):
        return None                                  # 同日信息卡已上过
    return key, ('info', st['today'])
