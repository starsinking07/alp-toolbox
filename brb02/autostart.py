"""Manage and inspect the Windows logon scheduled task for Alp Toolbox."""
from __future__ import annotations

from codecs import BOM_UTF16_BE, BOM_UTF16_LE
import ctypes
from ctypes import wintypes
import locale
import os
import re
import subprocess
import tempfile
from xml.etree import ElementTree as ET

TASK_NAMESPACE = 'http://schemas.microsoft.com/windows/2004/02/mit/task'
TASK_DESCRIPTION = 'Alp 工具箱登录自启动'
HARDENED_TASK_SETTINGS = {
    'DisallowStartIfOnBatteries': 'false',
    'StopIfGoingOnBatteries': 'false',
    'ExecutionTimeLimit': 'PT0S',
}
NORMAL_TASK_PRIORITY = '5'
ALP_LAUNCHER_NAMES = frozenset({'alp toolbox.exe', 'alp工具箱.exe'})
ALLOWED_AUTOSTART_ARGS = frozenset({'', '--tray', '--minimized', '--tray-only'})


def decode_task_output(data: bytes) -> str:
    """Decode the redirected Windows stream before interpreting its XML declaration."""
    if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        return data.decode('utf-16')
    if data.startswith(b'<\x00'):
        return data.decode('utf-16-le')
    if data.startswith(b'\x00<'):
        return data.decode('utf-16-be')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode(locale.getencoding(), errors='replace')


def task_missing(returncode: int) -> bool:
    # HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND), as returned by schtasks /HRESULT.
    return (returncode & 0xffffffff) == 0x80070002


def _parse_task_root(xml: bytes | str) -> ET.Element:
    task = ET.fromstring(decode_task_output(xml) if isinstance(xml, bytes) else xml)
    # Strip the documented Task Scheduler namespace for stable element access.
    for node in task.iter():
        node.tag = node.tag.rsplit('}', 1)[-1]
    if task.tag != 'Task':
        raise ValueError('not a Task Scheduler task')
    return task


def _has_invalid_file_boundaries(path: str) -> bool:
    if not path or '"' in path:
        return True
    if path[0] in (' ', '\t', '\r', '\n') or path[-1] in (' ', '\t', '\r', '\n'):
        return True
    if path.endswith(('\\', '/')):
        return True
    return False


def _unwrap_xml_command(raw: str) -> str:
    """Strip at most one balanced outer quote pair from an XML <Command> path."""
    text = str(raw or '').strip(' \t\r\n')
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1]
    if _has_invalid_file_boundaries(text):
        return ''
    return text


def _has_untrusted_path_syntax(path: str) -> bool:
    """Reject unresolved variables and parent segments before normpath can hide them."""
    return re.search(r'%[^%\\/]+%', path) is not None or '..' in re.split(r'[\\/]', path)


def _norm_win_path(path: str) -> str:
    raw = str(path or '')
    if _has_invalid_file_boundaries(raw) or _has_untrusted_path_syntax(raw):
        return ''
    return os.path.normcase(os.path.normpath(raw.replace('/', '\\')))


def _node_enabled(node: ET.Element) -> bool:
    value = node.findtext('Enabled')
    if value is None:
        return True  # Task Scheduler schema default.
    if value.strip().lower() not in ('true', 'false', '1', '0'):
        raise ValueError('invalid Enabled boolean')
    return value.strip().lower() in ('true', '1')


def logon_task_enabled(xml: bytes | str) -> bool:
    task = _parse_task_root(xml)
    settings = task.find('Settings')
    return (settings is None or _node_enabled(settings)) and any(
        _node_enabled(trigger) for trigger in task.findall('Triggers/LogonTrigger'))


def logon_task_hardened(xml: bytes | str) -> bool:
    """Return True when neither task settings nor logon triggers can kill on battery/timeout."""
    task = _parse_task_root(xml)
    settings = task.find('Settings')
    if settings is None:
        return False
    for tag, expected in HARDENED_TASK_SETTINGS.items():
        value = settings.findtext(tag)
        if value is None or value.strip().lower() != expected.lower():
            return False
    triggers = task.findall('Triggers/LogonTrigger')
    if not triggers:
        return False
    for trigger in triggers:
        if not _node_enabled(trigger):
            continue
        limit = (trigger.findtext('ExecutionTimeLimit') or '').strip()
        if limit and limit.upper() != 'PT0S':
            return False
    return True


def allowed_alp_commands(expected_command: str, expected_script: str = '') -> tuple[frozenset[str], str]:
    """Return allowed normalized executable paths and optional script for this install."""
    exp_cmd = _norm_win_path(_unwrap_xml_command(expected_command))
    exp_script = _norm_win_path(expected_script)
    if not exp_cmd or (expected_script and not exp_script):
        return frozenset(), ''
    if exp_script:
        return frozenset({exp_cmd}), exp_script
    allowed = {exp_cmd}
    base = os.path.basename(exp_cmd).casefold()
    if base in ALP_LAUNCHER_NAMES:
        cmd_dir = os.path.dirname(exp_cmd)
        if cmd_dir:
            for name in ALP_LAUNCHER_NAMES:
                allowed.add(_norm_win_path(os.path.join(cmd_dir, name)))
            # Tidy v8 installs live in <inst>\app\; allow legacy flat launchers in <inst>\.
            if os.path.basename(cmd_dir).casefold() == 'app':
                parent_dir = os.path.dirname(cmd_dir)
                if parent_dir and parent_dir != cmd_dir:
                    for name in ALP_LAUNCHER_NAMES:
                        allowed.add(_norm_win_path(os.path.join(parent_dir, name)))
    return frozenset(allowed), ''


def _autostart_args_owned(raw_args: str, expected_script: str = '') -> bool:
    """Allow only Alp autostart flags (and expected script in source mode)."""
    clean = str(raw_args or '').strip(' \t\r\n')
    if expected_script:
        if not clean:
            return False
        try:
            first_arg, rest = split_task_command(clean)
        except ValueError:
            return False
        norm_arg = _norm_win_path(first_arg)
        if not norm_arg or norm_arg != expected_script:
            return False
        return rest.strip(' \t\r\n').lower() in ALLOWED_AUTOSTART_ARGS
    return clean.lower() in ALLOWED_AUTOSTART_ARGS


def logon_task_owned(
    xml: bytes | str,
    *,
    expected_command: str = '',
    expected_script: str = '',
    expected_user_id: str | None = None,
) -> bool:
    """Return True only when every trigger, action, and user scope belongs to Alp autostart."""
    task = _parse_task_root(xml)
    actions = task.find('Actions')
    if actions is None or len(actions) == 0:
        return False
    triggers = task.find('Triggers')
    if triggers is None or len(triggers) == 0:
        return False
    allowed_cmds, exp_script = allowed_alp_commands(expected_command, expected_script)
    if not allowed_cmds:
        return False
    expected_user = str(expected_user_id or '').strip().casefold()
    for principal in task.findall('Principals/Principal'):
        if (principal.findtext('GroupId') or '').strip():
            return False
        logon_type = (principal.findtext('LogonType') or '').strip().lower()
        if logon_type and logon_type not in ('interactivetoken', 'interactivetokenorpassword'):
            return False
        p_user = (principal.findtext('UserId') or '').strip().casefold()
        if p_user and (not expected_user or p_user != expected_user):
            return False
    for trigger in triggers:
        if trigger.tag != 'LogonTrigger':
            return False
        _node_enabled(trigger)
        t_user = (trigger.findtext('UserId') or '').strip().casefold()
        if t_user and (not expected_user or t_user != expected_user):
            return False
    for action in actions:
        if action.tag != 'Exec':
            return False
        cmd = _unwrap_xml_command(action.findtext('Command') or '')
        if not cmd:
            return False
        if _norm_win_path(cmd) not in allowed_cmds:
            return False
        if not _autostart_args_owned(action.findtext('Arguments') or '', exp_script):
            return False
    return True


def legacy_run_command_owned(
    cmdline: str,
    *,
    expected_command: str = '',
    expected_script: str = '',
) -> bool:
    """Return True only when a legacy HKCU Run command belongs to this Alp installation."""
    allowed_cmds, exp_script = allowed_alp_commands(expected_command, expected_script)
    if not allowed_cmds:
        return False
    try:
        exec_cmd, args = split_task_command(cmdline)
    except ValueError:
        return False
    norm_cmd = _norm_win_path(exec_cmd)
    if not norm_cmd or norm_cmd not in allowed_cmds:
        return False
    return _autostart_args_owned(args, exp_script)


def logon_task_matches(
    xml: bytes | str,
    *,
    command: str,
    arguments: str = '',
    user_id: str | None = None,
) -> bool:
    """Verify readback XML matches expected command, arguments, principal, trigger, and hardening."""
    task = _parse_task_root(xml)
    if not logon_task_enabled(xml) or not logon_task_hardened(xml):
        return False
    settings = task.find('Settings')
    if settings is None or (settings.findtext('Priority') or '').strip() != NORMAL_TASK_PRIORITY:
        return False
    actions = task.find('Actions')
    if actions is None or len(actions) != 1 or actions[0].tag != 'Exec':
        return False
    actual_cmd = _norm_win_path(_unwrap_xml_command(actions[0].findtext('Command') or ''))
    expected_cmd = _norm_win_path(_unwrap_xml_command(command))
    actual_args = (actions[0].findtext('Arguments') or '').strip(' \t\r\n')
    if not actual_cmd or actual_cmd != expected_cmd:
        return False
    if actual_args != str(arguments or '').strip(' \t\r\n'):
        return False
    if actual_args:
        try:
            first_arg, _ = split_task_command(actual_args)
        except ValueError:
            return False
        if _has_untrusted_path_syntax(first_arg):
            return False
    principal = task.find('Principals/Principal')
    if principal is None:
        return False
    if (principal.findtext('RunLevel') or '').strip().lower() != 'highestavailable':
        return False
    if (principal.findtext('LogonType') or '').strip().lower() != 'interactivetoken':
        return False
    if user_id is not None:
        expected_user = str(user_id).strip().casefold()
        if not expected_user:
            return False
        actual_user = (principal.findtext('UserId') or '').strip().casefold()
        if actual_user != expected_user:
            return False
    triggers = task.find('Triggers')
    if triggers is None or len(triggers) == 0 or any(t.tag != 'LogonTrigger' for t in triggers):
        return False
    enabled_triggers = [t for t in triggers if _node_enabled(t)]
    if not enabled_triggers:
        return False
    if user_id is not None:
        for trigger in enabled_triggers:
            trig_user = (trigger.findtext('UserId') or '').strip().casefold()
            if trig_user != expected_user:
                return False
    return True


def logon_task_restored_matches(actual_xml: bytes | str, original_xml: bytes | str) -> bool:
    """Compare the original operational definition, including legacy or disabled tasks."""
    def definition(node):
        # Ignore indentation, attribute order and scheduler-generated registration metadata.
        return (node.tag, node.attrib, (node.text or '').strip(' \t\r\n'),
                tuple(definition(child) for child in node))

    actual, original = _parse_task_root(actual_xml), _parse_task_root(original_xml)
    if original.find('Actions/Exec/Command') is None or original.find('Triggers/LogonTrigger') is None:
        return False
    return all(
        [definition(node) for node in actual.findall(section)]
        == [definition(node) for node in original.findall(section)]
        for section in ('Actions', 'Triggers', 'Settings', 'Principals')
    )


def current_user_sid() -> str | None:
    """Return the current interactive Windows user's SID string (S-1-5-...), or None."""
    if os.name != 'nt':
        return None
    TOKEN_QUERY = 0x0008
    TokenUser = 1
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
        kernel32.LocalFree.restype = wintypes.HLOCAL
        advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        )
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR))
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
            if not needed.value:
                return None
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(token, TokenUser, buf, needed.value, ctypes.byref(needed)):
                return None
            sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents
            sid_str = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str)):
                return None
            try:
                return str(sid_str.value or '') or None
            finally:
                if sid_str:
                    kernel32.LocalFree(sid_str)
        finally:
            kernel32.CloseHandle(token)
    except OSError:
        return None


def split_task_command(cmdline: str) -> tuple[str, str]:
    """Split a Windows command line into (executable_path, arguments_string).

    Follows Windows CommandLineToArgvW first-argument rules: only unquoted
    ASCII space/tab ends a token (so U+3000 is preserved and `"a".bak` stays
    one token `a.bak` rather than truncating at the closing quote).
    """
    text = str(cmdline or '').strip(' \t\r\n')
    if not text:
        raise ValueError('empty autostart command')
    out: list[str] = []
    in_quote = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch == '\\':
            slashes = 0
            while idx < length and text[idx] == '\\':
                slashes += 1
                idx += 1
            if idx < length and text[idx] == '"':
                out.append('\\' * (slashes // 2))
                if slashes % 2 == 1:
                    out.append('"')
                else:
                    in_quote = not in_quote
                idx += 1
            else:
                out.append('\\' * slashes)
            continue
        if ch == '"':
            if in_quote and idx + 1 < length and text[idx + 1] == '"':
                out.append('"')
                idx += 2
            else:
                in_quote = not in_quote
                idx += 1
            continue
        if not in_quote and ch in (' ', '\t'):
            break
        out.append(ch)
        idx += 1
    if in_quote:
        raise ValueError('unterminated quote in autostart command')
    command = ''.join(out)
    arguments = text[idx:].strip(' \t\r\n')
    if not command:
        raise ValueError('empty autostart executable path')
    return command, arguments


def build_logon_task_xml(
    command: str,
    arguments: str = '',
    *,
    user_id: str | None = None,
    description: str = TASK_DESCRIPTION,
) -> str:
    """Build a Task Scheduler 1.2 XML definition immune to battery/timeout kills."""
    clean_cmd = _unwrap_xml_command(command)
    if not _norm_win_path(clean_cmd):
        raise ValueError('invalid autostart executable path')
    clean_args = str(arguments or '').strip(' \t\r\n')
    if clean_args:
        first_arg, _ = split_task_command(clean_args)
        if _has_untrusted_path_syntax(first_arg):
            raise ValueError('untrusted autostart argument path')
    clean_user = str(user_id or '').strip()
    exec_cmd = f'"{clean_cmd}"' if any(ch in (' ', '\t') for ch in clean_cmd) else clean_cmd

    root = ET.Element('Task', {'version': '1.2', 'xmlns': TASK_NAMESPACE})
    reg = ET.SubElement(root, 'RegistrationInfo')
    ET.SubElement(reg, 'Description').text = description

    triggers = ET.SubElement(root, 'Triggers')
    logon = ET.SubElement(triggers, 'LogonTrigger')
    ET.SubElement(logon, 'Enabled').text = 'true'
    if clean_user:
        ET.SubElement(logon, 'UserId').text = clean_user

    principals = ET.SubElement(root, 'Principals')
    principal = ET.SubElement(principals, 'Principal', {'id': 'Author'})
    if clean_user:
        ET.SubElement(principal, 'UserId').text = clean_user
    ET.SubElement(principal, 'LogonType').text = 'InteractiveToken'
    ET.SubElement(principal, 'RunLevel').text = 'HighestAvailable'

    settings = ET.SubElement(root, 'Settings')
    ET.SubElement(settings, 'MultipleInstancesPolicy').text = 'IgnoreNew'
    ET.SubElement(settings, 'DisallowStartIfOnBatteries').text = 'false'
    ET.SubElement(settings, 'StopIfGoingOnBatteries').text = 'false'
    ET.SubElement(settings, 'AllowHardTerminate').text = 'true'
    ET.SubElement(settings, 'StartWhenAvailable').text = 'false'
    ET.SubElement(settings, 'RunOnlyIfNetworkAvailable').text = 'false'
    idle = ET.SubElement(settings, 'IdleSettings')
    ET.SubElement(idle, 'StopOnIdleEnd').text = 'false'
    ET.SubElement(idle, 'RestartOnIdle').text = 'false'
    ET.SubElement(settings, 'AllowStartOnDemand').text = 'true'
    ET.SubElement(settings, 'Enabled').text = 'true'
    ET.SubElement(settings, 'Hidden').text = 'false'
    ET.SubElement(settings, 'RunOnlyIfIdle').text = 'false'
    ET.SubElement(settings, 'WakeToRun').text = 'false'
    ET.SubElement(settings, 'ExecutionTimeLimit').text = 'PT0S'
    ET.SubElement(settings, 'Priority').text = NORMAL_TASK_PRIORITY

    actions = ET.SubElement(root, 'Actions', {'Context': 'Author'})
    exec_el = ET.SubElement(actions, 'Exec')
    ET.SubElement(exec_el, 'Command').text = exec_cmd
    if clean_args:
        ET.SubElement(exec_el, 'Arguments').text = clean_args

    ET.indent(root, space='  ')
    return '<?xml version="1.0" encoding="UTF-16"?>\r\n' + ET.tostring(root, encoding='unicode') + '\r\n'


def query_logon_task(
    task_name: str,
    *,
    runner=subprocess.run,
    expected_command: str = '',
    expected_script: str = '',
    expected_user_id: str | None = None,
    timeout: int = 8,
) -> tuple[str, str]:
    """Query the scheduled task and classify it as missing/owned/foreign/error."""
    result = runner(
        ['schtasks', '/Query', '/TN', task_name, '/XML', '/HRESULT'],
        capture_output=True, creationflags=0x08000000, timeout=timeout,
    )
    if result.returncode == 0:
        xml_text = decode_task_output(result.stdout)
        try:
            owned = logon_task_owned(
                xml_text,
                expected_command=expected_command,
                expected_script=expected_script,
                expected_user_id=expected_user_id,
            )
        except Exception as exc:
            return 'error', f'任务 XML 解析失败: {exc}'
        return ('owned' if owned else 'foreign'), xml_text
    if task_missing(result.returncode):
        return 'missing', ''
    detail = decode_task_output(result.stderr or result.stdout).strip()
    return 'error', f'HRESULT=0x{result.returncode & 0xffffffff:08X} {detail}'.strip()


def register_logon_task(
    task_name: str,
    cmdline: str | None = None,
    *,
    command: str | None = None,
    arguments: str = '',
    runner=subprocess.run,
    user_id: str | None = None,
    timeout: int = 10,
):
    """Register the logon scheduled task from a temporary UTF-16 XML file."""
    if command is not None:
        exec_cmd, exec_args = command, arguments
    elif cmdline is not None:
        exec_cmd, exec_args = split_task_command(cmdline)
    else:
        raise ValueError('command or cmdline is required')
    resolved_user = current_user_sid() if user_id is None else user_id
    # Validate both command forms before allocating the temporary XML.
    xml_text = build_logon_task_xml(exec_cmd, exec_args, user_id=resolved_user)
    if not str(resolved_user or '').strip():
        raise RuntimeError('无法获取当前用户 SID，已取消创建自启动计划任务')
    return register_task_xml(task_name, xml_text, runner=runner, timeout=timeout)


def register_task_xml(task_name: str, xml_text: str, *, runner=subprocess.run, timeout: int = 10):
    """Register a newly built or previously verified Task Scheduler definition."""
    tmp_path = ''
    try:
        fh = tempfile.NamedTemporaryFile(
            mode='wb', prefix='alp-autostart-', suffix='.xml', delete=False,
        )
        tmp_path = fh.name
        with fh:
            fh.write(xml_text.encode('utf-16'))
        cmd = ['schtasks', '/Create', '/F', '/TN', task_name, '/XML', tmp_path, '/HRESULT']
        return runner(cmd, capture_output=True, creationflags=0x08000000, timeout=timeout)
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError as exc:
                from .logbuf import LOGBUF
                LOGBUF.write(f'[自启动] 清理临时 XML 失败 ({tmp_path}): {exc!r}')


def task_snapshot_matches(status: str, detail: str, original_xml: str | None) -> bool:
    """None represents a confirmed missing task, never an unreadable one."""
    if original_xml is None:
        return status == 'missing'
    return status == 'owned' and logon_task_restored_matches(detail, original_xml)


def restore_logon_task(task_name: str, original_xml: str | None, *, user_id: str, query, runner=subprocess.run):
    """Recheck ownership before compensating, then verify the resulting task independently."""
    if not user_id or str(current_user_sid() or '').strip() != user_id:
        raise RuntimeError('无法核实当前用户身份')
    status, detail = query()
    if status == 'foreign':
        raise RuntimeError('检测到同名陌生计划任务，已停止操作')
    if status not in ('owned', 'missing'):
        raise RuntimeError(f'无法核实计划任务归属: {detail}')
    if task_snapshot_matches(status, detail, original_xml):
        return
    if original_xml is None:
        result = runner(['schtasks', '/Delete', '/F', '/TN', task_name, '/HRESULT'],
                        capture_output=True, creationflags=0x08000000, timeout=10)
        if result.returncode and not task_missing(result.returncode):
            raise RuntimeError(f'删除新任务失败: {result.returncode}')
    else:
        result = register_task_xml(task_name, original_xml, runner=runner)
        if result.returncode:
            raise RuntimeError(f'重新注册原任务失败: {result.returncode}')
    status, detail = query()
    if not task_snapshot_matches(status, detail, original_xml):
        raise RuntimeError(f'恢复后回读不一致: {status}')
