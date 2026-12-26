"""Simple capture workflow: existing-session reads, then official-app recording."""
from pathlib import Path
from datetime import datetime
import json
import threading
import time
import uuid
import zipfile
from PySide6.QtCore import QObject, Signal, QTimer, QStandardPaths, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox, QPlainTextEdit
from brb02.official_capture import OfficialCapture


class _Results(QObject):
    ready = Signal(dict)


class ProtocolCaptureDialog(QDialog):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx,self.worker = ctx,ctx['worker']
        self.setWindowTitle('黑鲨风神一键通信采集')
        self.resize(690,500)
        self.busy = ''
        self.full_flow = False
        self.close_wanted = False
        self.known_path = None
        self.recorder = None
        self.last_path = None
        self._jobs = []
        self.root = Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation) or str(Path.home()))/'Alp协议采集'
        self._results = _Results(self)
        self._results.ready.connect(self._operation_done)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.stop_capture)
        progress = getattr(self.worker,'protocolCaptureProgress',None)
        finished = getattr(self.worker,'protocolCaptureFinished',None)
        if hasattr(progress,'connect'):progress.connect(self._known_progress)
        if hasattr(finished,'connect'):finished.connect(self._known_finished)
        layout = QVBoxLayout(self)
        note=QLabel('自动读取已知配置，并可录制官方黑鲨软件的操作通信。结果自动保存到下载目录，不需要填写协议参数。')
        note.setWordWrap(True);layout.addWidget(note)
        self.mode=QComboBox();self.mode.addItem('官方软件通过蓝牙连接','bluetooth');self.mode.addItem('官方软件通过 USB 连接','usb')
        layout.addWidget(self.mode)
        self.full_button=QPushButton('完整采集：先读取配置，再录制官方软件')
        self.full_button.setObjectName('Primary');self.full_button.clicked.connect(self.start_full);layout.addWidget(self.full_button)
        row=QHBoxLayout()
        self.read_button=QPushButton('只读取并打包');self.read_button.clicked.connect(lambda:self.start_known(False))
        self.observe_button=QPushButton('记录机身切档 / 切灯（60秒）');self.observe_button.clicked.connect(lambda:self.start_known(True))
        row.addWidget(self.read_button);row.addWidget(self.observe_button);layout.addLayout(row)
        row=QHBoxLayout()
        self.official_button=QPushButton('只录制官方软件');self.official_button.clicked.connect(self.start_official)
        self.stop_button=QPushButton('停止并保存');self.stop_button.clicked.connect(self.stop_capture)
        row.addWidget(self.official_button);row.addWidget(self.stop_button);layout.addLayout(row)
        self.status=QLabel('读取配置前请先在首页连接黑鲨风神。官方录制会暂时断开工具箱，由官方软件连接。')
        self.status.setWordWrap(True);layout.addWidget(self.status)
        self.output=QPlainTextEdit();self.output.setReadOnly(True);self.output.setMaximumBlockCount(250);layout.addWidget(self.output,1)
        row=QHBoxLayout()
        self.mark_button=QPushButton('标记：刚刚调整了设置');self.mark_button.clicked.connect(self.mark)
        self.open_button=QPushButton('打开采集文件夹');self.open_button.clicked.connect(self.open_folder)
        row.addWidget(self.mark_button);row.addWidget(self.open_button);layout.addLayout(row)
        hint=QLabel('官方录制开始后：打开官方软件连接设备，正常调一次转速、档位和灯效，再点“停止并保存”。最多录制3分钟；未操作的功能不会自动被抓到。系统跟踪可能包含同机其他蓝牙/USB设备事件。')
        hint.setWordWrap(True);layout.addWidget(hint)
        self._sync()

    def _unique(self,label,suffix=''):
        return self.root/(datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+label+'-'+uuid.uuid4().hex[:6]+suffix)

    def _sync(self):
        idle = not self.busy
        for b in (self.full_button,self.read_button,self.observe_button,self.official_button):b.setEnabled(idle)
        self.mode.setEnabled(idle)
        self.stop_button.setEnabled(self.busy in ('known','official'))
        self.mark_button.setEnabled(self.busy in ('known','official'))

    def start_full(self):
        self.full_flow=True
        self.start_known(False)

    def start_known(self,observe=False):
        if self.busy:return
        path=self._unique('配置与按键' if observe else '配置','.zip')
        method=getattr(self.worker,'request_protocol_capture',None)
        if method is None or not method(str(path),60 if observe else 0):
            self.full_flow=False
            self.status.setText('暂时不能开始：请先连接黑鲨风神，并等待上一项查询完成。也可直接选择“只录制官方软件”。')
            return
        self.busy='known';self.output.clear()
        self.status.setText('正在自动读取。'+('可按机身按钮切档、双击切灯；脚本只读取和记录。' if observe else '无需逐条操作。'))
        self._sync()

    def _known_progress(self,result):
        if self.busy=='known':self.output.appendPlainText(f'{result.get("count",0)}. {result.get("message","")}')

    def _known_finished(self,result):
        if self.busy!='known':return
        self.busy='';self.known_path=result.get('path');self.last_path=self.known_path
        self.status.setText(result.get('message','读取结束')+('\n文件：'+self.last_path if self.last_path else ''))
        self._sync()
        if self.close_wanted:self.close();return
        if self.full_flow and result.get('ok'):
            self.start_official()
        else:self.full_flow=False

    def _combine_results(self,path):
        if not self.full_flow or not self.known_path:return path
        combined=self._unique('完整采集','.zip')
        with zipfile.ZipFile(combined,'x',zipfile.ZIP_DEFLATED) as z:
            z.write(self.known_path,'工具箱配置.zip');z.write(path,'官方软件录制.zip')
            z.writestr('说明.txt','包含已知配置查询及官方软件操作系统跟踪或失败报告。录制范围与完整性见各子包报告。')
        return str(combined)

    def _background(self,action,operation):
        def run():
            result={'action':action,'ok':False}
            try:result.update(operation(),ok=True)
            except Exception as error:
                result['message']=str(error)
                if action=='official_start' and self.recorder:
                    try: result['path']=self._combine_results(self.recorder.stop_and_pack()[0])
                    except Exception: pass
            try:self._results.ready.emit(result)
            except RuntimeError:pass
        job=threading.Thread(target=run,name='Protocol-'+action,daemon=True)
        self._jobs=[t for t in self._jobs if t.is_alive()];self._jobs.append(job);job.start()

    def start_official(self):
        if self.busy:return
        if self.worker.pause_connection() is False:
            self.full_flow=False
            self.status.setText('设备正在处理其他任务，请稍后再开始录制。');return
        self.busy='official_start';self._sync()
        self.status.setText('正在释放工具箱连接并准备系统录制…')
        self.recorder=OfficialCapture(self._unique('官方-'+self.mode.currentData()),self.mode.currentData())
        def start():
            deadline=time.monotonic()+10
            released = getattr(self.worker, 'is_transport_released', None)
            while not (released() if released else getattr(self.worker.device, '_t', None) is None):
                if time.monotonic()>=deadline:raise TimeoutError('工具箱连接尚未释放，请稍后重试')
                time.sleep(.05)
            self.recorder.start()
            return {'directory':str(self.recorder.directory)}
        self._background('official_start',start)

    def _operation_done(self,result):
        action=result['action']
        if not result['ok']:
            self.busy='';self.full_flow=False
            self.status.setText('未完成：'+result.get('message','未知错误'))
            if result.get('path'):
                self.last_path=result['path'];self.output.appendPlainText('失败信息也已打包：'+self.last_path)
            elif self.recorder:self.output.appendPlainText('状态文件位置：'+str(self.recorder.directory))
        elif action=='official_start':
            self.busy='official';self._timer.start(175000)
            self.status.setText('录制已开始。现在在官方软件中连接设备，调整转速、档位和灯效，再点“停止并保存”。')
            self.output.appendPlainText('本轮录制系统跟踪，是否包含完整控制载荷取决于系统驱动；原始数据会保留。')
        else:
            self.busy='';self.last_path=result['path']
            state=result.get('state',{}).get('status')
            detail=('系统未生成非空跟踪，失败信息已保留。' if state=='no_trace' else
                    '停止状态未确认，请查看包内状态文件。' if state=='stop_unconfirmed' else
                    '原始跟踪已保留，是否包含完整指令仍需分析。')
            self.status.setText('已打包：'+self.last_path+'\n'+detail+'\n后续连接工具箱前，请先退出官方软件。')
            self.full_flow=False
        self._sync()
        if self.close_wanted:
            if self.busy=='official':self.stop_capture()
            elif not self.busy:self.close()

    def stop_capture(self):
        if self.busy=='known':
            self.full_flow=False;self.worker.cancel_protocol_capture();self.status.setText('正在停止并保存已采集内容…')
        elif self.busy=='official':
            self._timer.stop();self.busy='official_stop';self._sync();self.status.setText('正在停止系统录制并打包…')
            def stop():
                path,state=self.recorder.stop_and_pack()
                path=self._combine_results(path)
                return {'path':path,'state':state}
            self._background('official_stop',stop)

    def mark(self):
        if self.busy=='official':self.recorder.mark('用户标记：刚刚调整设置')
        elif self.busy == 'known':
            send_mark = getattr(self.worker, 'mark_protocol_capture', None)
            if send_mark is not None:
                send_mark()
            elif self.worker._protocol_capture:
                self.worker._protocol_capture.mark('用户标记：刚刚按键')
        self.output.appendPlainText('已记录操作时间标记')

    def open_folder(self):
        self.root.mkdir(parents=True,exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def shutdown_pending(self):
        return bool(self.busy) or any(t.is_alive() for t in self._jobs)

    def begin_shutdown(self):
        self.close_wanted=True;self._timer.stop()
        if self.busy:self.stop_capture()
        else:self.close()

    def closeEvent(self,event):
        if self.busy:
            self.close_wanted=True
            self.stop_capture();event.ignore()
        else:super().closeEvent(event)
