# -*- mode: python ; coding: utf-8 -*-
"""Alp 工具箱打包配置 (PyInstaller 6.x, onefile)。

构建: pyinstaller --clean -y Alp.spec
产物: dist/Alp工具箱.exe
"""
import os
import sys
from PyInstaller.utils.hooks import collect_all, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)

ROOT = os.path.abspath(SPECPATH)
sys.path.insert(0, ROOT)
from tools.qt_bundle_guard import clean_build_path, sanitize_binaries
from brb02.diagnostics import APP_VERSION
clean_build_path(os.environ, sys.base_prefix)
LHM_DIR = os.path.join(ROOT, 'LHM')
LHM_DLL = os.path.join(LHM_DIR, 'LibreHardwareMonitorLib.dll')

datas = [
    (os.path.join(ROOT, 'brb02', 'gui', 'fonts'), 'brb02/gui/fonts'),
    (os.path.join(ROOT, 'brb02', 'gui', 'product_images'), 'brb02/gui/product_images'),
    (os.path.join(ROOT, 'brb02', 'gui', 'lens_assets'), 'brb02/gui/lens_assets'),
    (os.path.join(ROOT, 'assets', 'app.ico'), 'assets'),      # 关于页图标
]
# PawnIO 安装器随包分发: LHM 0.9.6 起 CPU 温度依赖它, 应用内"一键安装"要用
PAWNIO_SETUP = os.path.join(ROOT, 'installer', 'pawnio', 'PawnIO_setup.exe')
if os.path.isfile(PAWNIO_SETUP):
    datas.append((PAWNIO_SETUP, 'assets'))
# PresentMon (0.2.1 性能浮窗 FPS 采集, Intel MIT 开源) 随包分发
for _pm_fn in ('PresentMon.exe', 'PresentMon-LICENSE.txt', 'PresentMon-NOTICE.txt'):
    _pm_p = os.path.join(ROOT, 'assets', _pm_fn)
    if os.path.isfile(_pm_p):
        datas.append((_pm_p, 'assets'))
for package in ('PySide6', 'shiboken6', 'bleak', 'pyusb', 'libusb-package', 'pythonnet', 'clr_loader', 'cffi', 'PyInstaller'):
    datas += copy_metadata(package)
binaries = []
if os.path.isfile(LHM_DLL):
    # 0.9.6 起 LHM 改用 PawnIO 驱动, 并新增 System.Memory / DiskInfoToolkit /
    # BlackSharp.Core 等托管依赖 —— 少任何一个都会在 Computer.Open() 抛
    # FileNotFoundException, 表现为 CPU 温度恒为 0, 所以整个目录一起打包。
    lhm_files = sorted(f for f in os.listdir(LHM_DIR) if f.lower().endswith('.dll'))
    for fn in lhm_files:
        binaries.append((os.path.join(LHM_DIR, fn), 'LHM'))
    if len(lhm_files) < 2:
        raise SystemExit('LHM 依赖不全: LHM/ 下应同时存在 LibreHardwareMonitorLib.dll '
                         '与 System.Memory / DiskInfoToolkit 等依赖')
else:
    # 静默跳过会导致成品 CPU 温度永远显示 "--", 必须让构建直接失败
    raise SystemExit('LHM dll 缺失: LHM/LibreHardwareMonitorLib.dll')

hiddenimports = ['pyaudiowpatch', 'pynput']   # 音频同步/响应灯效 (动态 import 于 audio_sync/keypress_sync)
for pkg in ('libusb_package', 'bleak'):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h


a = Analysis(
    ['main.py'],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

# Qt uses the Windows ICU API. A similarly named ICU from Poppler exports
# different entry points and causes error 127 on machines that load that copy.
a.binaries = sanitize_binaries(a.binaries)

# The app uses Qt Widgets and WebEngine Widgets. Qt Quick's QML controls
# are collected transitively, but their deeply nested assets can exceed
# the Windows extraction path limit in the onefile bootloader.
def is_qml_resource(entry):
    return entry[0].replace('\\', '/').lower().startswith('pyside6/qml/')

a.datas = [entry for entry in a.datas if not is_qml_resource(entry)]
a.binaries = [entry for entry in a.binaries if not is_qml_resource(entry)]
pyz = PYZ(a.pure)
numeric_version = (*map(int, APP_VERSION.split('-', 1)[0].split('.')), 0)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numeric_version, prodvers=numeric_version,
                      mask=0x3F, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)),
    kids=[
        StringFileInfo([StringTable('040904B0', [
            StringStruct('FileDescription', 'Alp Toolbox'),
            StringStruct('ProductName', 'Alp Toolbox'),
            StringStruct('FileVersion', APP_VERSION),
            StringStruct('ProductVersion', APP_VERSION),
            StringStruct('OriginalFilename', 'Alp工具箱.exe'),
        ])]),
        VarFileInfo([VarStruct('Translation', [0x0409, 1200])]),
    ],
)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Alp工具箱',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    version=version_info,
    icon=os.path.join(ROOT, 'assets', 'app.ico'),
)
