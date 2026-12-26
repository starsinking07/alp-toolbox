# -*- coding: utf-8 -*-
"""黑鲨风神Pro 工具箱 — 入口。

用法: python main.py [--page status|curve|screen|control|devices|about]
管理员运行可读取 CPU 温度。
"""
import sys
import os
import time
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Diagnostic path runs before the GUI/controller imports, single-instance pipe,
# elevation and device connections. It also records Qt import failures.
if __name__ == '__main__' and any(flag in sys.argv for flag in ('--startup-check', '--restart-check')):
    from brb02.startup_check import run_cli
    raise SystemExit(run_cli())

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from brb02.config import Config
from brb02.gui.main_window import APP_NAME, MainWindow, _make_app_icon
from brb02.gui.theme import build_palette, build_qss

SINGLE_KEY = 'AlpToolbox-SingleInstance'    # 单实例命名管道 (托盘驻留防双开抢设备)


def load_fonts():
    """注册内嵌字体 (来自 FanControl, MIT): Manrope 静态字重族 (400-800)"""
    from PySide6.QtGui import QFontDatabase
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    fonts_dir = os.path.join(base, 'brb02', 'gui', 'fonts')
    if os.path.isdir(fonts_dir):
        for name in sorted(os.listdir(fonts_dir)):
            if name.lower().endswith('.ttf'):
                QFontDatabase.addApplicationFont(os.path.join(fonts_dir, name))


def _ensure_admin():
    """打包运行时请求管理员权限 (CPU 温度需 PawnIO); 用户拒绝 UAC 则普通权限继续。"""
    if not getattr(sys, 'frozen', False) or '--no-elevate' in sys.argv:
        return
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return
        from brb02.process_lifecycle import restart_as_admin
        if restart_as_admin():
            sys.exit(0)
    except Exception:
        pass  # 提权失败 → 普通权限继续 (GPU 温度可用, CPU 显示 --)


def _err_log(msg: str):
    try:
        d = os.path.join(os.environ.get('APPDATA', '.'), 'Brb02Toolbox')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'startup_err.log'), 'a', encoding='utf-8') as f:
            f.write(msg + '\n')
    except Exception:
        pass


def _preview_enabled() -> bool:
    """Developer preview UI and CLI entrypoints are restricted to -Preview builds."""
    from brb02.diagnostics import IS_PREVIEW_BUILD
    return bool(IS_PREVIEW_BUILD)


def main():
    # ALP_RHI=1: 控件走 GPU 合成 (Qt6 RHI)。此前不敢开是因为 QGraphicsEffect
    # 与 RHI 不兼容 —— 现在阴影已烘焙、effect 全部退出热路径, 可以 A/B 了。
    if os.environ.get('ALP_RHI') == '1':
        os.environ['QT_WIDGETS_RHI'] = '1'
    if '--developer-preview' in sys.argv and _preview_enabled():
        from brb02.gui.developer_preview import run_preview
        raise SystemExit(run_preview(load_fonts))

    page = None
    if '--page' in sys.argv:
        page = sys.argv[sys.argv.index('--page') + 1]

    global T0
    T0 = time.perf_counter()
    try:
        _run(page)
    except SystemExit:
        raise
    except Exception:
        import traceback
        _err_log(traceback.format_exc())
        raise


class _PerfLog(QObject):
    """--perf-log: 记录真实帧间隔 (>25ms 判肥帧), 退出时写文件让用户回传。

    用法: Alp工具箱.exe --perf-log     → 切几页、悬停、等几秒, 退出后
    %APPDATA%/Brb02Toolbox/perf_log.txt 即真实绘制节奏 (_widget 列为肥帧元凶)。"""

    def __init__(self):
        super().__init__()
        self._last = None
        self.rows = deque(maxlen=400)
        self.n_long_gaps = 0
        self.n_paints = 0

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Paint:
            self.n_paints += 1
            now = time.perf_counter()
            if self._last is not None:
                gap = now - self._last
                if gap > 0.025:
                    self.n_long_gaps += 1
                    self.rows.append(f'{now - T0:8.3f}s  gap={gap * 1000:6.1f}ms  '
                                     f'{type(obj).__name__}')
            self._last = now
        return False


def _run(page):
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyle('Fusion')
    perf = _PerfLog() if '--perf-log' in sys.argv else None
    if perf is not None:
        app.installEventFilter(perf)
    app.setWindowIcon(_make_app_icon())
    load_fonts()
    _ensure_admin()        # 提权最先做: 提权重启的新实例不能撞见旧实例的单实例管道

    # 运行日志: stderr 分流 (异常 traceback 进关于页日志, 可复制)
    # 0.2.1: 同时落盘到 %APPDATA%\Brb02Toolbox\app.log —— 打包后没有控制台,
    # 用户反馈"某个功能不工作"时, 这个文件就是唯一的一手现场。
    from brb02.logbuf import LOGBUF
    LOGBUF.enable_file()
    LOGBUF.write(f'{APP_NAME} 启动')
    LOGBUF.write(f'[环境] frozen={getattr(sys, "frozen", False)} '
                 f'admin={bool(__import__("ctypes").windll.shell32.IsUserAnAdmin())} '
                 f'dpr={app.primaryScreen().devicePixelRatio() if app.primaryScreen() else "?"}')
    LOGBUF.install_stderr_tee()

    # 单实例守卫 (两段式): 托盘驻留时再双击 exe → 唤醒已有窗口后退出。
    # 第二次探测是为了放行 UAC 提权重启的竞态 (旧实例管道尚未完全关闭)。
    def _already_running() -> bool:
        sock = QLocalSocket()
        sock.connectToServer(SINGLE_KEY)
        if not sock.waitForConnected(300):
            return False
        sock.write(b'collection\n' if '--brb03-collection' in sys.argv else b'capture\n' if '--protocol-capture' in sys.argv else b'show\n')
        sock.flush()
        sock.waitForBytesWritten(300)
        sock.disconnectFromServer()
        return True

    if _already_running():
        time.sleep(1.5)
        if _already_running():
            print('Alp 工具箱已在运行 (托盘驻留) — 已唤醒现有窗口')
            return
    server = QLocalServer()
    QLocalServer.removeServer(SINGLE_KEY)      # 清理上次异常退出的残留命名管道
    server.listen(SINGLE_KEY)

    cfg = Config.load()
    if '--brb03-collection' in sys.argv:
        from brb02.brb03_collection import collection_config
        cfg=collection_config(cfg)
    app.setStyleSheet(build_qss(cfg.dark))
    app.setPalette(build_palette(cfg.dark))   # 裸 QLabel 文字兜底 (深色防黑字)

    from brb02.service import DeviceWorker
    worker = DeviceWorker(cfg)
    win = MainWindow(cfg, worker)
    if '--brb03-retest' in sys.argv:
        from brb02.brb03_retest import install
        install(win, worker)
    if _preview_enabled():
        from brb02.gui.developer_preview import add_preview_entry
        add_preview_entry(win)
    if page:
        win.switch_page(page)
    from brb02.official_guard import OfficialStartupGuard
    win._startup_guard=OfficialStartupGuard(worker,cfg,win)
    win._startup_guard.start()
    if '--tray' in sys.argv:
        win.hide_to_tray()   # 开机自启动静默驻留: 不弹主窗口 (托盘气泡提示一次)
    else:
        win.show()

    def _wake_second():
        """Receive launcher requests asynchronously; never stall GUI for IPC."""
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            def received(sock=socket):
                if not sock.canReadLine(): return
                command=bytes(sock.readLine(128)).strip()
                if command==b'collection':
                    win.pages['control'].brb03_panel.open_collection()
                if command==b'capture':
                    win.switch_page('control')
                    win.pages['control'].brb03_panel.open_capture()
                sock.disconnectFromServer()
            socket.readyRead.connect(received)
            socket.disconnected.connect(socket.deleteLater)
            if socket.canReadLine(): received()
            timeout = QTimer(socket)
            timeout.setSingleShot(True)
            timeout.timeout.connect(socket.disconnectFromServer)
            timeout.start(1500)
        win._show()

    server.newConnection.connect(_wake_second)
    if '--brb03-collection' in sys.argv:
        QTimer.singleShot(0,win.pages['control'].brb03_panel.open_collection)
    if '--protocol-capture' in sys.argv:
        win.switch_page('control')
        QTimer.singleShot(0,win.pages['control'].brb03_panel.open_capture)
    # Fan targets on connection are chosen by the worker's control loop.
    # Do not replay a manual target on a timer: that bypasses thermal protection
    # and can overwrite a scene or gear selection made after the app starts.

    # --snap N [页名]: N 秒后自截 UI (验证用), 可选 --snap-quit 截完退出
    if '--snap' in sys.argv:
        secs = int(sys.argv[sys.argv.index('--snap') + 1])
        if getattr(sys, 'frozen', False):
            out = os.path.join(os.environ.get('APPDATA', '.'), 'Brb02Toolbox', 'ui_self.png')
        else:
            out = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tools', 'ui_self.png')

        def _snap():
            win.grab().save(out)
            print('UI 已保存:', out)
            if '--snap-quit' in sys.argv:
                win.real_quit()
        QTimer.singleShot(secs * 1000, _snap)

    rc = app.exec()
    if perf is not None:
        try:
            import os as _os
            out = _os.path.join(_os.environ.get('APPDATA', '.'), 'Brb02Toolbox', 'perf_log.txt')
            _os.makedirs(_os.path.dirname(out), exist_ok=True)
            with open(out, 'a', encoding='utf-8') as f:
                f.write('\n==== session ' + time.strftime('%Y-%m-%d %H:%M:%S') + ' ====\n')
                f.write('paints=%d fat_frames(>25ms)=%d\n' % (perf.n_paints, perf.n_long_gaps))
                if perf.rows:
                    f.write(chr(10).join(perf.rows) + '\n')
            print(f'perf log: {out}')
        except Exception:
            pass
    sys.exit(rc)


if __name__ == '__main__':
    main()
