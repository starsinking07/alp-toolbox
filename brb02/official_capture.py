"""Bounded Windows ETW recording of official-app Bluetooth or USB activity.

No driver/registry change, packet injection or remote-device control. Only the
unique session created by this recorder is stopped. ETL is raw evidence, not a
claim that a particular driver exposed every ATT/USB payload.
"""
from datetime import datetime
from pathlib import Path
import hashlib
import atexit
import json
import os
import subprocess
import threading
import uuid
import zipfile
from .capture_watchdog import CaptureWatchdog

BLUETOOTH_PROVIDER = '{8A1F9517-3A8C-4A9E-A018-4F17A200F277}'
SOURCES = {
 'bluetooth':'https://github.com/microsoft/busiotools/blob/master/bluetooth/tracing/BluetoothStack.wprp',
 'usb':'https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/how-to-capture-a-usb-event-trace',
 'logman':'https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/logman-create-trace',
}


class OfficialCapture:
    def __init__(self, directory, mode='bluetooth', *, runner=None, duration=180, watchdog_factory=None):
        if mode not in ('bluetooth','usb'): raise ValueError('Unknown capture mode')
        if not 10 <= duration <= 180: raise ValueError('Recording duration must be 10–180 seconds')
        self.directory = Path(directory)
        self.mode, self.duration = mode,duration
        self.runner = runner or self._run
        self.session = 'AlpProtocol_'+uuid.uuid4().hex
        self.active = False
        self.started_session = False
        self.closed = False
        self.commands = []
        self.markers = []
        self._lock = threading.Lock()
        self.trace = self.directory/'official.etl'
        self.started_at = None
        self.errors = []
        self._created_dir = False
        self.stop_confirmed = None
        self.watchdog_factory = watchdog_factory or CaptureWatchdog
        self.watchdog = None
        self.start_failure = None
        atexit.register(self.stop_at_exit)

    @staticmethod
    def _run(command):
        if command[0] not in ('logman','tracerpt'): raise ValueError('Unexpected system tool')
        command=list(command)
        command[0]=str(Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32'/(command[0]+'.exe'))
        result = subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                                timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return result.returncode,(result.stdout or b'').decode('mbcs','replace')

    def _call(self, args):
        code, output = self.runner(list(args))
        self.commands.append({'argv':list(args),'returncode':code,'output':str(output)[-12000:]})
        return code,output

    def mark(self,label):
        with self._lock:
            self.markers.append({'at':datetime.now().astimezone().isoformat(),'label':str(label)[:120]})

    def start(self):
        if self.closed or self.started_session: raise RuntimeError('This recorder was already used')
        if self.directory.exists(): raise FileExistsError('请选择新的采集目录')
        if self.directory.with_suffix('.zip').exists(): raise FileExistsError('采集压缩包已存在')
        self.directory.mkdir(parents=True)
        self._created_dir = True
        self._save_status('starting')
        if self.mode == 'bluetooth':
            provider,keywords = BLUETOOTH_PROVIDER,'0xffffffffffffffff'
        else:
            provider,keywords = 'Microsoft-Windows-USB-USBXHCI','(Default,PartialDataBusTrace)'
        # -rf is a collector scheduling option and conflicts with direct -ets.
        # Arm an independent helper before starting this uniquely owned session.
        try:
            self.watchdog = self.watchdog_factory(self.directory,self.session,self.duration)
            self.watchdog.prepare()
            self.watchdog.arm()
        except Exception as error:
            self.start_failure = 'watchdog'
            self.errors.append(str(error))
            if self.watchdog:
                try:self.watchdog.disarm()
                except Exception as cleanup_error:self.errors.append(str(cleanup_error))
            self._save_status('watchdog_failed')
            raise
        command=['logman','create','trace',self.session,'-o',str(self.trace),
                 '-p',provider,keywords,'5','-nb','16','64','-bs','128',
                 '-f','bincirc','-max','64','-ets']
        try:
            code,output = self._call(command)
        except Exception as error:
            self.start_failure = 'native_start_unconfirmed'
            self.errors.append('启动结果不确定：'+str(error))
            try:
                cleanup_code,_ = self._call(['logman','stop',self.session,'-ets'])
                if cleanup_code == 0:self.watchdog.disarm()
            except Exception as cleanup_error: self.errors.append(str(cleanup_error))
            self._save_status('start_unconfirmed')
            raise
        if code:
            self.start_failure = 'native_start'
            self.watchdog.disarm()
            self.errors.append('开始录制失败：'+str(output)[-2000:])
            self._save_status('start_failed')
            hint = '请以管理员身份运行。' if (code & 0xffffffff) in (5,0x80070005) else ''
            raise RuntimeError(f'系统录制未启动（错误代码 {code}）。{hint}\n{str(output).strip()[:2000]}')
        self.active = self.started_session = True
        self.started_at = datetime.now().astimezone().isoformat()
        self._save_status('recording')
        self.mark('开始：请在官方软件中连接设备，再进行正常的调速/灯效操作')
        if self.mode == 'usb':
            # Additional documented providers improve coverage on older hosts.
            for provider in ('Microsoft-Windows-USB-UCX','Microsoft-Windows-USB-USBHUB3',
                             'Microsoft-Windows-USB-USBPORT','Microsoft-Windows-USB-USBHUB'):
                try:
                    flags = '(Default,PartialDataBusTrace)' if provider.endswith(('UCX','USBHUB3')) else '0xffffffffffffffff'
                    self._call(['logman','update','trace',self.session,'-p',provider,flags,'5','-ets'])
                except Exception as error: self.errors.append(str(error))
        return str(self.directory)

    def _save_status(self,status):
        state={'status':status,'session':self.session,'mode':self.mode,'started_at':self.started_at,
               'auto_stop_seconds':self.duration,'max_trace_mib':64,'commands':self.commands,
               'errors':self.errors,'markers':list(self.markers),'references':SOURCES,
               'stop_confirmed':self.stop_confirmed,'start_failure':self.start_failure,
               'auto_stop_method':'independent_watchdog',
               'watchdog':self.watchdog.snapshot() if self.watchdog else None,
               'payload_coverage':'unverified; driver-dependent; raw ETL retained',
               'scope':'本机相关蓝牙或 USB 系统跟踪，可能包含其他本机设备事件；未单独启用密钥提供程序；分享前请查看采集范围。',
               'recovery_stop_command':['logman','stop',self.session,'-ets'] if self.started_session else None}
        (self.directory/'recording-status.json').write_text(json.dumps(state,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        return state

    def stop_at_exit(self):
        if not self.active: return
        try:
            code,output=self._call(['logman','stop',self.session,'-ets'])
            self.stop_confirmed=(code==0)
            if self.stop_confirmed and self.watchdog:self.watchdog.disarm()
            self.active=False
            self._save_status('app_exit_raw_saved')
        except Exception:
            pass  # The separately armed helper can still stop this session.

    def stop_and_pack(self):
        if not self._created_dir: raise RuntimeError('没有本次创建的采集目录')
        if self.closed: raise RuntimeError('录制已结束')
        self.closed = True
        if self.active:
            try:
                code,output = self._call(['logman','stop',self.session,'-ets'])
                self.stop_confirmed=(code==0)
                if code and self.watchdog and self.watchdog.snapshot().get('state',{}).get('status')=='stopped':
                    self.stop_confirmed=True
                if not self.stop_confirmed:self.errors.append('停止返回非零（可能已自动结束）：'+str(output)[-1000:])
                if self.stop_confirmed and self.watchdog:self.watchdog.disarm()
            except Exception as error:
                self.stop_confirmed=False
                self.errors.append('停止结果不确定：'+str(error))
            finally: self.active=False
        if self.trace.is_file() and self.trace.stat().st_size:
            try:
                code,output=self._call(['tracerpt',str(self.trace),'-of','XML','-o',
                                        str(self.directory/'events.xml'),'-y'])
                if code: self.errors.append('事件转换未完成：'+str(output)[-1000:])
            except Exception as error: self.errors.append('事件转换失败：'+str(error))
        else: self.errors.append('未生成非空 ETL，不能判定抓包成功')
        state=self._save_status('stop_unconfirmed' if self.stop_confirmed is False else
                                'recorded_raw_unverified' if self.trace.is_file() and self.trace.stat().st_size else 'no_trace')
        note=('官方软件通信录制\n'
              '1. official.etl 是原始系统跟踪；events.xml 为可用时转换出的事件。\n'
              '2. 是否包含完整控制载荷需要维护人员分析，文件存在不等于协议已抓全。\n'
              '3. recording-status.json 记录操作标记、命令结果和异常。\n'
              '4. 录制期间只使用官方软件正常切档、调速和灯效；未执行的功能不会自动出现。\n'
              '5. 如系统驱动未提供载荷，可依据本包再选用 USBPcap/BTVS；没有自动安装驱动。\n')
        (self.directory/'先看这里.txt').write_text(note,encoding='utf-8')
        files=[p for p in self.directory.iterdir() if p.is_file()]
        sums={}
        for p in files:
            with p.open('rb') as stream: sums[p.name]=hashlib.file_digest(stream,'sha256').hexdigest()
        (self.directory/'SHA256.json').write_text(json.dumps(sums,indent=2)+'\n',encoding='utf-8')
        destination=self.directory.with_suffix('.zip')
        with zipfile.ZipFile(destination,'x',zipfile.ZIP_DEFLATED) as z:
            for p in self.directory.iterdir():
                if p.is_file():z.write(p,p.name)
        return str(destination),state
