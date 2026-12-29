"""Build and verify Beta v8 unified-process User or Preview setup (without touching Alp.spec)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import win32api

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from brb02.diagnostics import APP_VERSION, IS_PREVIEW_BUILD
from brb02.overlay_extension import FILES as OVERLAY_FILES, INSTALLER_NAME, PRESENTMON_SHA256
from brb02.release_naming import setup_filename
from brb02.runtime import ENGINE_EXE, ROLE_DESCRIPTIONS
from qt_bundle_guard import clean_build_path, is_os_runtime

BUNDLE_DIR = 'Alp Toolbox'
EXE_NAME = ENGINE_EXE


def digest(path: Path) -> str:
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def _numeric_file_version(version: str) -> tuple[int, int, int, int]:
    match = re.fullmatch(
        r'(\d+)\.(\d+)\.(\d+)(?:-(?:beta(?:-v?(\d+))?|release)(?:-Preview)?|-Preview)?',
        version,
    )
    if match is None:
        raise ValueError(f'Unexpected onedir version: {version!r}')
    major, minor, patch, beta = match.groups()
    parts = (int(major), int(minor), int(patch), int(beta or '0'))
    if any(part > 65535 for part in parts):
        raise ValueError(f'Windows version field out of range: {version!r}')
    return parts


def _version_file_text(version: str, filename: str) -> str:
    description = ROLE_DESCRIPTIONS[filename]
    vt = _numeric_file_version(version)
    ver_str = '.'.join(str(x) for x in vt)
    return f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vt},
    prodvers={vt},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Alp Toolbox'),
          StringStruct('FileDescription', {description!r}),
          StringStruct('FileVersion', {ver_str!r}),
          StringStruct('InternalName', {description!r}),
          StringStruct('OriginalFilename', {filename!r}),
          StringStruct('ProductName', 'Alp Toolbox'),
          StringStruct('ProductVersion', {version!r}),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""


def _read_pe_strings(exe: Path) -> dict:
    trans = win32api.GetFileVersionInfo(str(exe), r'\VarFileInfo\Translation')
    lang, codepage = trans[0]
    prefix = f'\\StringFileInfo\\{lang:04X}{codepage:04X}\\'
    return {
        field: win32api.GetFileVersionInfo(str(exe), prefix + field)
        for field in ('FileDescription', 'FileVersion', 'ProductName', 'InternalName', 'OriginalFilename', 'ProductVersion')
    }


def _generate_recipe(work: Path, version: str) -> Path:
    version_files = {}
    for filename in ROLE_DESCRIPTIONS:
        basename = Path(filename).stem
        version_file = work / f'{basename}.version.txt'
        version_file.write_text(_version_file_text(version, filename), encoding='utf-8')
        version_files[basename] = str(version_file)
    recipe = work / 'alp_v8.spec'
    recipe.write_text(f"""# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path({str(ROOT)!r})
OVERLAY_FILES = {OVERLAY_FILES!r}
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))
from qt_bundle_guard import sanitize_binaries

icon_path = str(ROOT / 'assets' / 'app.ico')

datas = [
    (str(ROOT / 'assets'), 'assets'),
    (str(ROOT / 'LHM'), 'LHM'),
    (str(ROOT / 'brb02' / 'gui' / 'fonts'), 'brb02/gui/fonts'),
    (str(ROOT / 'brb02' / 'gui' / 'lens_assets'), 'brb02/gui/lens_assets'),
    (str(ROOT / 'brb02' / 'gui' / 'product_images'), 'brb02/gui/product_images'),
]
datas += collect_data_files('pythonnet')
datas += collect_data_files('clr_loader')
binaries = []
binaries += collect_dynamic_libs('pythonnet')
binaries += collect_dynamic_libs('clr_loader')

winrt_mods = [
    'winrt.runtime',
    'winrt.system',
    'winrt.windows.devices.bluetooth',
    'winrt.windows.devices.bluetooth.advertisement',
    'winrt.windows.devices.bluetooth.genericattributeprofile',
    'winrt.windows.devices.enumeration',
    'winrt.windows.devices.radios',
    'winrt.windows.foundation',
    'winrt.windows.foundation.collections',
    'winrt.windows.storage.streams',
]

a = Analysis(
    [str(ROOT / 'alp_main_entry.py')],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=[
        'main',
        'hid',
        *collect_submodules('bleak'),
        *winrt_mods,
        *collect_submodules('brb02'),
        'PySide6.QtWebEngineWidgets',
        'PySide6.QtWebEngineCore',
        'PySide6.QtWebChannel',
        'PySide6.QtSvg',
        'PySide6.QtSvgWidgets',
        'PIL.Image',
        'PIL.ImageFilter',
        'win32api',
        'win32con',
        'win32gui',
        'win32process',
        'pywintypes',
        'clr',
        'pythonnet',
        'clr_loader',
    ],
    excludes=['tkinter', 'unittest.mock.tests', 'pytest', 'matplotlib', 'scipy'],
    noarchive=False,
)
# The UI uses Qt Widgets and WebEngine Widgets, not QML controls.
def is_qml_resource(entry):
    return entry[0].replace(chr(92), '/').lower().startswith('pyside6/qml/')

a.datas = [entry for entry in a.datas if not is_qml_resource(entry)
           and Path(entry[0]).name not in OVERLAY_FILES]
# Analysis reclassifies executable data files as binaries.
a.binaries = sanitize_binaries(entry for entry in a.binaries
                               if not is_qml_resource(entry) and Path(entry[0]).name not in OVERLAY_FILES)

pyz = PYZ(a.pure)
executables = [
    EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name=basename,
        debug=False,
        strip=False,
        upx=False,
        console=False,
        icon=icon_path,
        version=version_file,
    )
    for basename, version_file in {version_files!r}.items()
]

coll = COLLECT(
    *executables,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name={BUNDLE_DIR!r},
    contents_directory='_internal',
)
""", encoding='utf-8')
    return recipe


def verify_bundle(bundle: Path, report_path: Path, expected_version: str) -> dict:
    internal = bundle / '_internal'
    exe = bundle / EXE_NAME
    all_rel = [str(p.relative_to(bundle)) for p in bundle.rglob('*') if p.is_file()]
    forbidden = [name for name in all_rel if is_os_runtime(name)]
    bundled_overlay = [name for name in all_rel if Path(name).name in OVERLAY_FILES]
    missing_exes = [name for name in ROLE_DESCRIPTIONS if not (bundle / name).is_file()]
    required_qt = ['PySide6/Qt6Core.dll', 'PySide6/QtCore.pyd', 'PySide6/Qt6Widgets.dll']
    missing_qt = [rel for rel in required_qt if not (internal / rel).is_file()]
    required_runtime = [
        'pythonnet/runtime/Python.Runtime.dll',
        'clr_loader/ffi/dlls/amd64/ClrLoader.dll',
        'LHM/LibreHardwareMonitorLib.dll',
        'assets/app.ico',
    ]
    missing_runtime = [rel for rel in required_runtime if not (internal / rel).is_file()]
    if not any(internal.glob('hid*.pyd')):
        missing_runtime.append('hid*.pyd')
    winrt_count = len(list((internal / 'winrt').glob('_winrt_windows_*.pyd'))) if (internal / 'winrt').is_dir() else 0
    if winrt_count < 5:
        missing_runtime.append(f'winrt_ble_pyd(found={winrt_count})')
    role_pe_strings = {}
    pe_errors = []
    expected_file_version = '.'.join(map(str, _numeric_file_version(expected_version)))
    for filename, description in ROLE_DESCRIPTIONS.items():
        if filename in missing_exes:
            continue
        strings = _read_pe_strings(bundle / filename)
        role_pe_strings[filename] = strings
        for key, expected in {
            'FileDescription': description, 'ProductName': BUNDLE_DIR,
            'FileVersion': expected_file_version,
            'OriginalFilename': filename, 'ProductVersion': expected_version,
        }.items():
            if strings.get(key) != expected:
                pe_errors.append(f'{filename}: {key}={strings.get(key)!r}, expected {expected!r}')
    result = {
        'ok': not (forbidden or bundled_overlay or missing_exes or missing_qt or missing_runtime or pe_errors),
        'layout': 'onedir-unified-lowmem',
        'version': expected_version,
        'preview': IS_PREVIEW_BUILD,
        'file_count': len(all_rel),
        'forbidden_os_dlls': forbidden,
        'unexpected_overlay_files': bundled_overlay,
        'missing_exes': missing_exes,
        'missing_qt_modules': missing_qt,
        'missing_runtime_files': missing_runtime,
        'pe_errors': pe_errors,
        'pe_strings': role_pe_strings.get(EXE_NAME, {}),
        'role_pe_strings': role_pe_strings,
        'exe_sha256': digest(exe) if exe.is_file() else '',
    }
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if not result['ok']:
        raise RuntimeError(f'Bundle verification failed: {json.dumps(result, ensure_ascii=False)}')
    return result


def verify_restart(exe: Path, report_path: Path, *, env=None) -> dict:
    with tempfile.TemporaryDirectory(prefix='alp-v8-restart-') as folder:
        parent_report = Path(folder) / 'parent.json'
        subprocess.run(
            [str(exe), '--restart-check', '--startup-report', str(parent_report)],
            check=True, timeout=30, env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        parent = json.loads(parent_report.read_text(encoding='utf-8'))
        child_report = Path(parent['child_report'])
        deadline = time.monotonic() + 45
        child = None
        while time.monotonic() < deadline:
            if child_report.is_file():
                try:
                    val = json.loads(child_report.read_text(encoding='utf-8'))
                    if val.get('phase') in ('complete', 'failed', 'managed_runtime_failed'):
                        child = val
                        break
                except (OSError, ValueError):
                    pass
            time.sleep(0.1)
        if child is None:
            raise TimeoutError('Restart child did not complete')
        ok = bool(child.get('ok') and child.get('managed_runtime', {}).get('ok')
                  and not child.get('device_modules_loaded'))
        result = {'ok': ok, 'parent': parent, 'child': child}
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if not ok:
            raise RuntimeError(f'Restart verification failed: {result}')
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--reuse-frozen', action='store_true')
    parser.add_argument('--keep-unpacked', action='store_true',
                        help='Keep pyinstaller-work, Alp Toolbox, and verified-payload in output-dir')
    args = parser.parse_args()
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    bundle = dest / BUNDLE_DIR
    setup = dest / setup_filename(APP_VERSION)
    extension_setup = dest / INSTALLER_NAME
    portable_zip = dest / f'Alp-toolbox-portable-v{APP_VERSION}.zip'
    for output in (setup, extension_setup, portable_zip):
        if output.exists():
            raise FileExistsError(f'Refusing to overwrite {output}')
    if args.reuse_frozen and not bundle.is_dir():
        raise FileNotFoundError(f'Missing frozen bundle for --reuse-frozen: {bundle}')
    if digest(ROOT / 'assets' / OVERLAY_FILES[0]) != PRESENTMON_SHA256:
        raise RuntimeError('PresentMon differs from the supported extension version')

    env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1')
    clean_build_path(env, Path(sys.executable).parent)

    def run(*command, cwd=ROOT, timeout=420):
        subprocess.run([str(x) for x in command], cwd=cwd, env=env, check=True, timeout=timeout)

    temp_ctx = None if args.keep_unpacked else tempfile.TemporaryDirectory(prefix='alp-v8-build-')
    try:
        work = (dest / 'pyinstaller-work') if temp_ctx is None else (Path(temp_ctx.name) / 'pyinstaller-work')
        work.mkdir(parents=True, exist_ok=True)
        if not args.reuse_frozen:
            recipe = _generate_recipe(work, APP_VERSION)
            run(sys.executable, '-B', '-m', 'PyInstaller', '--noconfirm', '--distpath', dest,
                '--workpath', work, recipe)

        verify_bundle(bundle, dest / 'bundle-check.json', APP_VERSION)
        exe = bundle / EXE_NAME
        startup = dest / 'startup-check.json'
        run(exe, '--startup-check', '--check-managed-runtime', '--startup-report', startup, timeout=60)
        res = json.loads(startup.read_text(encoding='utf-8'))
        if not res.get('ok') or res.get('device_modules_loaded') or not res.get('managed_runtime', {}).get('ok'):
            raise RuntimeError(f'Startup check failed: {res}')
        verify_restart(exe, dest / 'restart-check.json')

        compiler = ROOT / 'installer/nsis/nsis-3.10/makensis.exe'
        run(compiler, '/INPUTCHARSET', 'UTF8', f'/DAPP_VERSION={APP_VERSION}',
            f'/DDEVELOPER_PREVIEW={1 if IS_PREVIEW_BUILD else 0}',
            f'/DAPP_BUNDLE_DIR={bundle}', f'/DSETUP_OUT={setup}', 'Alp-v8-setup.nsi',
            cwd=ROOT / 'installer')

        run(compiler, '/INPUTCHARSET', 'UTF8', f'/DSETUP_OUT={extension_setup}',
            'Alp-performance-overlay.nsi', cwd=ROOT / 'installer')

        seven = shutil.which('7z') or Path(os.environ['ProgramFiles']) / '7-Zip/7z.exe'
        with tempfile.TemporaryDirectory(prefix='alp-extension-payload-') as extension_extract:
            run(seven, 't', extension_setup, timeout=30)
            run(seven, 'x', '-y', f'-o{extension_extract}', extension_setup, timeout=30)
            for name in OVERLAY_FILES:
                matches = list(Path(extension_extract).rglob(name))
                if len(matches) != 1 or digest(matches[0]) != digest(ROOT / 'assets' / name):
                    raise RuntimeError(f'Extension payload mismatch for {name}')
        extract = (dest / 'verified-payload') if temp_ctx is None else (Path(temp_ctx.name) / 'verified-payload')
        if extract.exists():
            shutil.rmtree(extract)
        run(seven, 't', setup, timeout=120)
        run(seven, 'x', '-y', f'-o{extract}', setup, timeout=120)
        role_files = [bundle / name for name in ROLE_DESCRIPTIONS]
        for file in role_files:
            matches = list(extract.rglob(file.name))
            if len(matches) != 1 or digest(file) != digest(matches[0]):
                raise RuntimeError(f'Setup payload mismatch for {file.name}')

        portable_root = f'Alp-toolbox-portable-v{APP_VERSION}'
        doc_inputs = [
            (ROOT / 'docs' / '便携版使用说明.txt', '便携版使用说明.txt'),
            (ROOT / 'README.md', 'README.md'),
            (ROOT / 'PRIVACY.md', 'PRIVACY.md'),
            (ROOT / 'LICENSE', 'LICENSE'),
            (ROOT / f'RELEASE-NOTES-v{APP_VERSION}.md', 'RELEASE-NOTES.md'),
        ]
        with zipfile.ZipFile(portable_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(bundle.rglob('*')):
                if file_path.is_file():
                    arcname = f'{portable_root}/{file_path.relative_to(bundle).as_posix()}'
                    zf.write(file_path, arcname)
            for src_path, arc_rel in doc_inputs:
                if not src_path.is_file():
                    raise FileNotFoundError(src_path)
                zf.write(src_path, f'{portable_root}/{arc_rel}')
        run(seven, 't', portable_zip, timeout=120)

        (dest / 'SHA256SUMS.txt').write_text(
            ''.join(f'{digest(p)}  {p.name}\n' for p in [setup, extension_setup, portable_zip, *role_files]),
            encoding='utf-8',
        )
        if not args.keep_unpacked and not args.reuse_frozen and bundle.exists():
            shutil.rmtree(bundle)
        print(f'{APP_VERSION} Setup 与便携包构建核验通过：{setup} / {portable_zip}', flush=True)
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


if __name__ == '__main__':
    main()
