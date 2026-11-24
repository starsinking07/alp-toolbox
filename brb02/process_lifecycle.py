"""Independent frozen restarts must own their extraction directory."""
from contextlib import contextmanager
import ctypes
import os
import subprocess
import sys
import threading

_ENV_LOCK = threading.Lock()
RESET_ENV = 'PYINSTALLER_RESET_ENVIRONMENT'


def independent_environment(environment=None):
    result = dict(os.environ if environment is None else environment)
    result[RESET_ENV] = '1'
    return result


@contextmanager
def independent_restart_environment():
    # ShellExecuteW has no env argument; change only around process creation.
    with _ENV_LOCK:
        previous = os.environ.get(RESET_ENV)
        os.environ[RESET_ENV] = '1'
        try:
            yield
        finally:
            if previous is None: os.environ.pop(RESET_ENV, None)
            else: os.environ[RESET_ENV] = previous


def restart_as_admin(executable=None, arguments=None):
    executable = executable or sys.executable
    arguments = sys.argv[1:] if arguments is None else arguments
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    execute = shell.ShellExecuteW
    execute.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                        ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
    execute.restype = ctypes.c_void_p
    with independent_restart_environment():
        result = execute(None, 'runas', executable, subprocess.list2cmdline(arguments), None, 1)
    return bool(result and result > 32)
