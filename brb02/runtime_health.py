"""Managed-runtime health without opening hardware or installing drivers."""
import importlib.util
from pathlib import Path
import sys
import sysconfig
import traceback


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
