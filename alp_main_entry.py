"""Unified Beta v8 frozen entry point for Alp Toolbox.

Dispatches the engine and its two role executables using a common `_internal/`:
  - default / --role engine : Alp Cooler Engine (device session, curves, IPC, tray)
  - --role sensor           : Alp Sensor Monitor (isolated LHM/CLR + dGPU Sleep Guard)
  - --role panel            : Alp Control Panel (on-demand GUI, exits on close)
  - --developer-preview     : Developer simulation window (Preview builds only)
  - --protocol-capture      : Open capture in the current engine session
  - --startup-check / --restart-check : No-hardware frozen runtime checks
"""
import sys


def _forward_legacy_launcher() -> int | None:
    from pathlib import Path

    exe = Path(sys.executable)
    if not getattr(sys, 'frozen', False) or exe.name.casefold() != 'Alp工具箱.exe'.casefold():
        return None
    import os
    import subprocess

    try:
        process = subprocess.Popen(
            [str(exe.with_name('Alp Toolbox.exe')), *sys.argv[1:]],
            env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT='1'),
        )
    except OSError:
        return 2
    # Keep console-free startup checks and the caller's exit status predictable.
    if '--startup-check' in sys.argv or '--restart-check' in sys.argv:
        return process.wait()
    return 0


def _role_arg(argv: list[str]) -> str:
    for idx, token in enumerate(argv):
        if token == '--role' and idx + 1 < len(argv):
            return argv[idx + 1].strip().lower()
        if token.startswith('--role='):
            return token.split('=', 1)[1].strip().lower()
    if '--sensor' in argv or '--telemetry' in argv:
        return 'sensor'
    if '--panel' in argv or '--viewer' in argv:
        return 'panel'
    return 'engine'


if __name__ == '__main__':
    compatibility_exit = _forward_legacy_launcher()
    if compatibility_exit is not None:
        raise SystemExit(compatibility_exit)
    if '--startup-check' in sys.argv or '--restart-check' in sys.argv:
        from brb02.startup_check import run_cli
        raise SystemExit(run_cli())

    if '--developer-preview' in sys.argv:
        from brb02.diagnostics import IS_PREVIEW_BUILD
        if IS_PREVIEW_BUILD:
            from main import load_fonts
            from brb02.gui.developer_preview import run_preview
            raise SystemExit(run_preview(load_fonts))
        raise SystemExit(0)

    from pathlib import Path

    from brb02.runtime import CHILD_ROLE_EXES

    filename = Path(sys.executable).name.casefold()
    role = next((key for key, name in CHILD_ROLE_EXES.items() if name.casefold() == filename), None)
    if role is None:
        role = _role_arg(sys.argv[1:])
    if role in ('sensor', 'telemetry'):
        from brb02.runtime.sensor_monitor import main as run_sensor_main
        raise SystemExit(run_sensor_main())
    if role == 'panel':
        from brb02.runtime.panel import main as run_panel_main
        raise SystemExit(run_panel_main())

    from brb02.runtime.engine import main as run_engine_main
    raise SystemExit(run_engine_main())
