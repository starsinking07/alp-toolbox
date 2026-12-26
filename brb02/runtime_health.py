"""Managed-runtime health without opening hardware or installing drivers."""
import importlib.util
from pathlib import Path
import re
import sys
import sysconfig
import traceback


def is_motw_load_error(error_text: str) -> bool:
    return bool(re.search(r'(?<![a-z0-9])(?:0x)?80131515(?![a-z0-9])|loadfromremotesources|'
                          r'来自远程源|(?<![a-z])remote sources?\b',
                          error_text or '', re.I))


def has_zone_identifier(path: str | Path, *, reader=None) -> bool | None:
    """只读下载区域。无法判断时保留未知状态。"""
    if sys.platform != 'win32':
        return None
    try:
        path = Path(path)
        if not path.is_file():
            return None
        stream = f'{path}:Zone.Identifier'
        try:
            if reader is None:
                with open(stream, 'rb') as source:
                    data = source.read(16384)
            else:
                data = reader(stream)
        except FileNotFoundError:
            return False if path.is_file() else None
        if isinstance(data, bytes):
            for encoding in ('utf-8-sig', 'mbcs', 'latin-1'):
                try:
                    data = data.decode(encoding)
                    break
                except (UnicodeError, LookupError):
                    continue
        match = re.search(r'^\s*ZoneId\s*=\s*([0-4])\s*$', data, re.I | re.M)
        return match[1] in '34' if match else None
    except Exception:
        return None


def find_motw_blocked_dlls(lhm_directory=None, *, runtime_status=None, checker=None) -> list[str]:
    """优先检查三个入口 DLL，再检查同目录依赖，不递归扫描用户目录。"""
    status = runtime_files(lhm_directory) if runtime_status is None else runtime_status
    entries = {Path(item['path']): item for item in status.values() if item.get('path')}
    directories = {path.parent for path in entries}
    if lhm_directory:
        directories.add(Path(lhm_directory))
    candidates = dict.fromkeys(sorted(path for path in entries if path.suffix.lower() == '.dll'))
    for folder in sorted(directories):
        try:
            for path in sorted(folder.glob('*.dll')):
                if len(candidates) >= 64:
                    break
                if path.is_file():
                    candidates[path] = None
        except OSError:
            continue
    blocked = {}
    for path in list(candidates)[:64]:
        item = entries.get(path, {})
        try:
            flag = (item['zoneBlocked'] if checker is None and 'zoneBlocked' in item
                    else (checker or has_zone_identifier)(path))
            if flag is True:
                blocked[path.name.casefold()] = path.name
        except Exception:
            continue
    return sorted(blocked.values(), key=str.casefold)


def describe_load_failure(directory, error):
    """二次探测失败时仍保留原始异常和错误码。"""
    status = {}
    blocked = []
    try:
        status = runtime_files(directory)
        blocked = find_motw_blocked_dlls(directory, runtime_status=status)
    except Exception:
        pass
    detail = f'{type(error).__name__}: {error}'
    if blocked or is_motw_load_error(str(error)):
        names = ', '.join(blocked) or '未定位'
        return status, f'[MOTW/0x80131515] 受影响DLL={names} | {detail}', ' (检测到 Windows 下载来源锁定 0x80131515)'
    if '运行库探测' not in detail:
        summary = ', '.join(f'{key}={"有" if item.get("exists") else "缺"}' for key, item in status.items())
        detail += ' | 运行库探测: ' + (summary or '未知')
    return status, detail, ''


def cpu_control_hint(lhm_failed, gpu_available, *, dialog=False):
    if dialog:
        if gpu_available and not lhm_failed:
            return '\n\n若暂时无法解决，可到「曲线」页把温控源改为「自动」，风扇会改用 GPU 温度继续自动调节。'
        cause = '当前监控库未加载，' if lhm_failed else '当前'
        return (f'\n\n{cause}CPU 与 GPU 温度均不可用；切到「自动」也无法靠主机温度调速。'
                '修复前请先改用固定转速或确认硬件自身档位。')
    if lhm_failed:
        return '监控库加载失败时 CPU/GPU 温度均不可用，主机曲线不会自动调节；固定转速仍可正常执行。'
    if not gpu_available:
        return '当前 CPU/GPU 温度均不可用，主机曲线不会自动调节。请先改用固定转速。'
    return 'GPU 温度仍可用，可按 GPU 温度调速或使用固定转速。'


def motw_banner_text():
    return '便携版监控 DLL 被 Windows 下载锁定（0x80131515）—— 点此查看解决办法'


def _dll_query(install_dir):
    if install_dir is None and getattr(sys, 'frozen', False):
        install_dir = Path(sys.executable).resolve().parent
    directory = str(install_dir or '<便携版解压目录>')
    if any(ch in directory for ch in '\r\n\x00'):
        directory = '<便携版解压目录>'
    literal = re.sub(r"['‘’‚‛]", lambda m: m[0] * 2, directory)
    return f"Get-ChildItem -LiteralPath '{literal}' -Recurse -File -Filter '*.dll'"


def motw_unblock_command(install_dir=None):
    return _dll_query(install_dir) + ' | ForEach-Object { Unblock-File -LiteralPath $_.FullName }'


def motw_check_command(install_dir=None):
    return (_dll_query(install_dir) + ' | ForEach-Object { Get-Item -LiteralPath $_.FullName '
            '-Stream Zone.Identifier -ErrorAction SilentlyContinue }')


def motw_remedy_text(error_text, install_dir=None):
    affected = re.search(r'受影响DLL=([^|\r\n]+)', error_text or '')
    names = affected[1].strip() if affected else '未定位'
    return (
        '即使 PawnIO 与管理员权限正常，网络下载的便携版 ZIP 解压后，监控 DLL 也可能保留 '
        'Zone.Identifier 下载标记，导致 .NET 拒绝加载（0x80131515）。\n'
        f'受影响 DLL：{names}\n\n'
        '请先退出工具箱并核实文件来自官方。来源不明请勿解除锁定。\n'
        '① 推荐改用正式安装包（Setup.exe）。\n'
        '② 或右键 ZIP → 属性 → 勾选「解除锁定」→ 应用，再解压到新的空目录。\n'
        '③ 或在管理员 PowerShell 中先只读检查，核对目录及子目录内所有 DLL 均可信后，'
        '再自行运行复制的解除命令并重启工具箱。请将占位符替换为实际解压目录。\n\n'
        f'只读检查：\n{motw_check_command(install_dir)}\n\n'
        f'解除命令（按钮仅复制）：\n{motw_unblock_command(install_dir)}')


def runtime_files(lhm_directory=None):
    frozen = getattr(sys, '_MEIPASS', None)
    if frozen:
        base = Path(frozen)
        net = base/'pythonnet'; loader = base/'clr_loader'
    else:
        def package_path(name):
            spec = importlib.util.find_spec(name)
            return Path(spec.origin).parent if spec and spec.origin else Path(sysconfig.get_path('purelib'))/name
        net = package_path('pythonnet')
        loader = package_path('clr_loader')
        base = Path(__file__).resolve().parents[1]
    architecture = 'amd64' if sys.maxsize > 2**32 else 'x86'
    paths = {'python_runtime': net/'runtime/Python.Runtime.dll',
             'clr_loader': loader/f'ffi/dlls/{architecture}/ClrLoader.dll',
             'lhm': Path(lhm_directory) / 'LibreHardwareMonitorLib.dll' if lhm_directory else base/'LHM/LibreHardwareMonitorLib.dll'}
    return {name: {'path': str(path), 'exists': path.is_file(),
                   'zoneBlocked': has_zone_identifier(path),
                   'bytes': path.stat().st_size if path.is_file() else None}
            for name,path in paths.items()}


def check_managed_runtime():
    result = {'ok': False, 'hardware_opened': False, 'phase': 'files'}
    try:
        result['files'] = runtime_files()
        missing = [name for name,value in result['files'].items() if not value['exists']]
        if missing: raise FileNotFoundError('Missing managed-runtime resources: '+', '.join(missing))
        result['phase'] = 'clr_import'
        import clr
        result['phase'] = 'assembly_load'
        lhm = Path(result['files']['lhm']['path'])
        if str(lhm.parent) not in sys.path: sys.path.append(str(lhm.parent))
        clr.AddReference(str(lhm))
        from System.Reflection import Assembly
        result['lhm_version'] = str(Assembly.LoadFrom(str(lhm)).GetName().Version)
        result.update(ok=True, phase='complete')
    except Exception:
        result['error'] = traceback.format_exc()
    return result
