"""Read effective logon-task state from schtasks XML without OS mutations."""
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
import locale
from xml.etree import ElementTree as ET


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


def logon_task_enabled(xml: bytes | str) -> bool:
    task = ET.fromstring(decode_task_output(xml) if isinstance(xml, bytes) else xml)
    # Strip the documented Task Scheduler namespace for stable element access.
    for node in task.iter():
        node.tag = node.tag.rsplit('}', 1)[-1]
    if task.tag != 'Task':
        raise ValueError('not a Task Scheduler task')
    def enabled(node):
        value = node.findtext('Enabled')
        if value is None:
            return True  # Task Scheduler schema default.
        if value.strip().lower() not in ('true', 'false', '1', '0'):
            raise ValueError('invalid Enabled boolean')
        return value.strip().lower() in ('true', '1')
    settings = task.find('Settings')
    return (settings is None or enabled(settings)) and any(
        enabled(trigger) for trigger in task.findall('Triggers/LogonTrigger'))
