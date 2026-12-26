"""Step-by-step BRB03 evidence wizard. Device IO remains on the existing worker."""
from pathlib import Path
import json,threading,time
from PySide6.QtCore import QObject,Signal,QTimer,QStandardPaths,QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QComboBox,QLineEdit,QCheckBox,QPlainTextEdit,QScrollArea,QWidget
from brb02.brb03_collection import CollectionCase,STEPS,collect_inventory,collect_usb_probe,MAX_CASE_SECONDS
from brb02.official_capture import OfficialCapture
from brb02.official_guard import close_official

class _Result(QObject):ready=Signal(dict)

class Brb03CollectionWizard(QDialog):
    def __init__(self,ctx,parent=None,*,root=None,recorder_factory=OfficialCapture,inventory=collect_inventory,cleanup=close_official,usb_probe=collect_usb_probe):
        super().__init__(parent);self.setWindowTitle('BRB03 完整信息采集 · 按步骤完成');self.resize(820,640);self.setMinimumSize(680,520);self.setModal(True)
        self.ctx=ctx;self.worker=ctx['worker'];self.factory=recorder_factory;self.inventory=inventory;self.cleanup=cleanup;self.usb_probe=usb_probe
        self.root=Path(root) if root else Path(QStandardPaths.writableLocation(QStandardPaths.DownloadLocation) or str(Path.home()))/'Alp-BRB03-完整采集'
        self.case=None;self.recorder=None;self.busy='';self.index=-1;self.segment=0;self.close_wanted=False;self.abort_requested=False;self.last_path=None;self.pending='';self.checks=[];self.wait_started=0;self._jobs=[]
        self.results=_Result(self);self.results.ready.connect(self._done)
        self.rotate=QTimer(self);self.rotate.setSingleShot(True);self.rotate.timeout.connect(lambda:self._stop_segment('rotate'))
        self.poll=QTimer(self);self.poll.setInterval(500);self.poll.timeout.connect(self._poll);self.poll.start()
        self.worker.protocolCaptureProgress.connect(self._progress);self.worker.protocolCaptureFinished.connect(self._known_done)
        box=QVBoxLayout(self);self.title=QLabel('准备：只需做一轮操作，最后发一个ZIP');self.title.setObjectName('CardTitle');self.title.setWordWrap(True);box.addWidget(self.title)
        self.prep=QWidget();form=QVBoxLayout(self.prep);form.setContentsMargins(0,0,0,0)
        self.channel=QComboBox();self.channel.addItem('蓝牙：外置PD供电', 'ble');self.channel.addItem('USB有线：只读采集 / 排查驱动', 'usb');self.channel.currentIndexChanged.connect(self._channel_changed);form.addWidget(self.channel)
        self.usb_diag=QPushButton('有线连不上？一键导出USB只读诊断（无需先连成功）');self.usb_diag.clicked.connect(self.usb_diagnostic);form.addWidget(self.usb_diag)
        self.power=QComboBox();self.power.addItems(['请选择实际供电方式','已确认：外置 PD 27W 或以上充电头','笔记本USB口','其他 / 功率不确定']);form.addWidget(self.power)
        self.read_only=QCheckBox('供电条件不够：本轮只读采集，不做风扇/官方软件控制测试');form.addWidget(self.read_only)
        self.usb=QCheckBox('我还有供电安全的USB数据连接条件，额外做USB低档对照（否则跳过）');form.addWidget(self.usb)
        self.version=QLineEdit();self.version.setPlaceholderText('官方软件版本（可空着，脚本会尝试自动读取）');form.addWidget(self.version)
        self.symptom=QLineEdit();self.symptom.setPlaceholderText('问题简述 / 供电口或充电头型号（可选）');form.addWidget(self.symptom);box.addWidget(self.prep)
        self.note=QLabel('先退出官方软件。采集版会自动识别BRB03；等待首页连接成功。外置PD供电用蓝牙连接。\n脚本不会自动改设备配置，不升级固件、不恢复出厂。出现循环启停或闪灭时，立即结束并保存。结果可能含其他设备事件，请私下发维护者。');self.note.setWordWrap(True);box.addWidget(self.note)
        self.scroll=QScrollArea();self.scroll.setWidgetResizable(True);self.items=QWidget();self.items_box=QVBoxLayout(self.items);self.items_box.setContentsMargins(6,6,6,6);self.scroll.setWidget(self.items);box.addWidget(self.scroll,1)
        self.status=QLabel('等待黑鲨风神连接…');self.status.setWordWrap(True);box.addWidget(self.status)
        self.log=QPlainTextEdit();self.log.setReadOnly(True);self.log.setMaximumBlockCount(180);self.log.setMaximumHeight(95);box.addWidget(self.log)
        row=QHBoxLayout();self.go=QPushButton('开始：自动读取配置与机身按键记录');self.go.setObjectName('Primary');self.go.clicked.connect(self._go);row.addWidget(self.go,1)
        self.skip=QPushButton('跳过未完成项');self.skip.clicked.connect(self._skip);row.addWidget(self.skip);box.addLayout(row)
        row=QHBoxLayout();self.stop=QPushButton('异常 / 提前结束并保存');self.stop.clicked.connect(self.abort);row.addWidget(self.stop)
        self.open=QPushButton('打开结果文件夹');self.open.clicked.connect(self.open_folder);row.addWidget(self.open);box.addLayout(row);self._sync()
    def _sync(self):
        self.go.setEnabled(self.busy in ('','await','recording','finish_prompt') and not (self.case and self.case.closed))
        if self.busy=='recording':self.go.setEnabled(all(c.isChecked() for c in self.checks))
        self.usb_diag.setEnabled(self.case is None and not self.busy)
        self.skip.setEnabled(self.busy in ('await','recording'));self.stop.setEnabled(self.case is not None and not self.case.closed and self.busy!='packing')
        for c in self.checks:c.setEnabled(self.busy=='recording')
    def _background(self,action,fn):
        def work():
            try:r={'action':action,'ok':True,**fn()}
            except Exception as e:r={'action':action,'ok':False,'message':type(e).__name__+': '+str(e)}
            try:self.results.ready.emit(r)
            except RuntimeError:pass
        job=threading.Thread(target=work,name='BRB03-Collection-'+action,daemon=True)
        self._jobs=[t for t in self._jobs if t.is_alive()];self._jobs.append(job);job.start()
    def _go(self):
        if not self.case:self.begin()
        elif self.busy=='await':self._start_segment()
        elif self.busy=='recording':self._stop_segment('advance')
        elif self.busy=='finish_prompt':self._final_read()
    def _channel_changed(self,*_):
        if self.case:return
        channel=self.channel.currentData();self.worker.config.conn_type=channel
        self.worker.request_reconnect(channel)
        if channel=='usb':self.read_only.setChecked(True)
        self.read_only.setEnabled(channel!='usb')
        self.status.setText('正在切换到'+('USB有线。若仍失败，可直接点USB只读诊断。' if channel=='usb' else '蓝牙。'))
    def usb_diagnostic(self):
        if self.case or self.busy:return
        if not getattr(self.worker.config,'protocol_collection_only',False):self.status.setText('请先退出日常工具箱，用配套采集脚本启动。');return
        self.case=CollectionCase(self.root,{'power':self.power.currentText(),'external_pd_confirmed':self.power.currentIndex()==1,'read_only':True,'usb_requested':True,'primary_transport':'usb','diagnostic_only':True,'official_version_operator':self.version.text().strip()})
        self.prep.setEnabled(False);self.worker.pause_connection();self.busy='usb_probe';self.status.setText('正在只读检查USB身份、驱动、接口与端点；不改驱动、不发送控制。');self._sync()
        def probe():
            deadline=time.monotonic()+10
            while getattr(self.worker.device,'_t',None) is not None:
                if time.monotonic()>=deadline:raise TimeoutError('工具箱连接未释放，暂不打开USB描述符')
                time.sleep(.05)
            from brb02.diagnostics import export_diagnostics
            from brb02.logbuf import LOGBUF
            self.case.save('inventory.json',self.inventory());self.case.save('usb-probe.json',self.usb_probe())
            export_diagnostics(self.worker.config,self.worker,LOGBUF.text(),str(self.case.directory/'cached-diagnostic.zip'))
            return {}
        self._background('usb_probe',probe)
    def begin(self):
        if not getattr(self.worker.config,'protocol_collection_only',False):self.status.setText('请退出当前工具箱，再用配套“开始采集.cmd”启动；采集版隔离日常控制设置。');return
        if not (self.worker.device.model_id=='BRB03' and self.worker.device._connection_live and self.worker.device.conn_type==self.channel.currentData() and not getattr(self.worker,'_reconnect_req',None)):self.status.setText('正在等待BRB03连接；请打开设备蓝牙，保持供电。连接后再点开始。');return
        if self.power.currentIndex()==0:self.status.setText('请选择实际供电方式。');return
        if self.power.currentIndex()!=1 and not self.read_only.isChecked():self.status.setText('普通USB或未知供电请勾选“本轮只读”，或改用说明书推荐的外置PD电源。');return
        metadata={'power':self.power.currentText(),'external_pd_confirmed':self.power.currentIndex()==1,'read_only':self.read_only.isChecked(),'usb_requested':self.usb.isChecked(),'official_version_operator':self.version.text().strip(),'symptom':self.symptom.text().strip(),'collector_mode':True,'primary_transport':self.channel.currentData()}
        self.case=CollectionCase(self.root,metadata);self.channel.setEnabled(False);self.power.setEnabled(False);self.read_only.setEnabled(False);self.usb.setEnabled(False);self.busy='inventory';self.status.setText('正在记录系统、驱动和官方软件版本；不需要运行命令。');self._sync()
        self._background('inventory',lambda:{'inventory':self.inventory()})
    def _start_known(self,after=False):
        key='after' if after else 'before';observe=0 if after or self.case.metadata['read_only'] else 60
        if self.worker.request_protocol_capture(str(self.case.directory/(key+'.zip')),observe,comprehensive=True):
            self.busy='known_'+key;self.status.setText('正在读取36项已知配置…'+('读完后将记录60秒，请按下方提示操作机身。' if observe else ''));self.go.setText('自动读取中…');self._sync();return True
        return False
    def _progress(self,r):
        if not self.busy.startswith('known_'):return
        self.log.appendPlainText(str(r.get('count',0))+' '+str(r.get('message','')))
        if self.busy=='known_before' and r.get('count',0)>=36 and not self.case.metadata['read_only']:
            self.status.setText('现在记录机身60秒：轻按按钮依次切换低噪/平衡/强效/智享，各等约3秒；双击切灯一次。最后回到低噪。无需填写参数。')
    def _known_done(self,r):
        if self.busy not in ('known_before','known_after'):return
        key=self.busy.removeprefix('known_')
        if r.get('path'):self.case.add_known(key,r['path'],r.get('outcome','failed'))
        else:self.case.event('known_failed',phase=key,message=r.get('message',''))
        self.busy='';self.log.appendPlainText(r.get('message','读取结束'))
        if self.close_wanted or self.abort_requested:self._pack('user_stopped');return
        if key=='after':self._pack('finished');return
        if self.case.metadata['read_only']:
            for item in self.case.steps.values():item['status']='skipped_read_only_power'
            self._pack('read_only');return
        self._next_step()
    def _set_items(self,items):
        self.checks=[]
        while self.items_box.count():
            item=self.items_box.takeAt(0)
            if item.widget():item.widget().deleteLater()
        for text in items:
            row=QWidget();h=QHBoxLayout(row);h.setContentsMargins(0,4,0,4);c=QCheckBox();label=QLabel(text);label.setWordWrap(True);h.addWidget(c);h.addWidget(label,1);self.items_box.addWidget(row);self.checks.append(c);c.toggled.connect(self._sync);c.toggled.connect(lambda checked,i=len(self.checks)-1:self._checked(i,checked))
        self.items_box.addStretch(1)
    def _checked(self,index,checked):
        if self.case and self.busy=='recording':
            self.case.event('action_checked',step=STEPS[self.index][0],item=index,checked=checked)
            self.recorder.mark(('完成' if checked else '撤销')+'项目%d：'%(index+1)+STEPS[self.index][3][index])

    def _next_step(self):
        self.index+=1
        if self.index==len(STEPS)-1 and not self.case.metadata['usb_requested']:
            self.case.steps['usb']['status']='skipped_no_safe_usb';self.case.event('usb_skipped');self.index+=1
        if self.index>=len(STEPS):
            self.busy='finish_prompt';self.title.setText('最后：关闭官方后台，读取最终状态并合成一个ZIP');self.note.setText('确认官方设置已保存。点击下方按钮会关闭官方主程序和Brb02/03后台，再由工具箱读取最终配置。若本轮做过USB对照，请先恢复外置PD供电与蓝牙模式。');self._set_items([]);self.go.setText('关闭官方后台 → 最终读取与打包');self.status.setText('不需要自己结束后台进程，也不要恢复出厂。');self._sync();return
        key,title,mode,items=STEPS[self.index];self.busy='await';self.title.setText(f'{self.index+1}/{len(STEPS)}  {title}');self.note.setText('先点“开始录制本页”，等显示录制中，再在官方软件操作。完成一项勾一项；没有的功能用“跳过未完成项”。切页和自动分段保存时请暂停操作。')
        self._set_items(items);self.go.setText('开始录制本页');self.status.setText('本页尚未开始录制。'+('本页是USB对照：普通笔记本USB供电不做高转速测试。' if mode=='usb' else '当前使用外置PD供电＋蓝牙。'));self._sync()
    def _start_segment(self):
        if not self.case.can_record():self._pack('recording_limit');return
        if self.worker.pause_connection() is False:self.status.setText('工具箱尚有任务，请稍后再试。');return
        key,title,mode,items=STEPS[self.index];self.segment+=1;self.recorder=self.factory(self.case.directory/f'official-{self.segment:02d}-{key}',mode)
        self.busy='official_start';self.status.setText('正在释放工具箱连接并开始录制，请暂时不要操作官方软件…');self._sync()
        def start():
            deadline=time.monotonic()+10
            while getattr(self.worker.device,'_t',None) is not None:
                if time.monotonic()>=deadline:raise TimeoutError('主连接未释放，当前证据已保留')
                time.sleep(.05)
            self.recorder.start();self.recorder.mark('步骤开始：'+key);return {}
        self._background('official_start',start)
    def _stop_segment(self,pending):
        if self.busy!='recording':return
        self.rotate.stop();self.pending=pending;key=STEPS[self.index][0];checks=[c.isChecked() for c in self.checks]
        self.case.steps[key]['checks']=checks;self.recorder.mark('操作勾选：'+str(checks));self.busy='official_stop';self.status.setText('正在保存本段，请暂停官方操作…');self._sync()
        def stop():
            path,state=self.recorder.stop_and_pack();return {'path':path,'state':state,'step':key}
        self._background('official_stop',stop)
    def _skip(self):
        if self.busy=='recording':self._stop_segment('skip')
        elif self.busy=='await':self.case.steps[STEPS[self.index][0]]['status']='skipped';self.case.event('step_skipped',step=STEPS[self.index][0]);self._next_step()
    def _done(self,r):
        action=r['action']
        if not r['ok']:
            self.case.event('operation_failed',action=action,message=r.get('message',''));self.log.appendPlainText(r.get('message',''))
            if action=='official_start' and self.recorder and getattr(self.recorder,'_created_dir',False):
                self.pending='failed';self.busy='official_stop';self._sync();self._background('official_stop',lambda:dict(zip(('path','state'),self.recorder.stop_and_pack()),step=STEPS[self.index][0]));return
            if action=='packing':
                self.busy='failed';self.status.setText('打包未完成；原始目录已保留：'+str(self.case.directory));self._sync()
                from brb02.logbuf import LOGBUF
                LOGBUF.write('[采集] '+self.status.text()+'；'+r.get('message',''))
                return
            self.busy='';self._pack('operation_failed');return
        if action=='usb_probe':
            for item in self.case.steps.values():item['status']='skipped_usb_diagnostic_only'
            self.busy='';self._pack('usb_diagnostic_only')
        elif action=='inventory':
            self.case.save('inventory.json',r['inventory'])
            if self.close_wanted or self.abort_requested:self._pack('user_stopped')
            elif not self._start_known():self.busy='waiting_before';self.wait_started=time.monotonic();self.status.setText('正在等待连接与初始读取任务就绪…')
        elif action=='official_start':
            self.busy='recording';self.rotate.start(165000);self.status.setText('正在录制：现在操作官方软件，完成后勾选。每段自动保存，最多3分钟，整轮最多30分钟。');self.go.setText('本页已完成 → 下一项');self._sync()
            if self.close_wanted or self.abort_requested:self._stop_segment('abort')
        elif action=='official_stop':
            self.case.add_part(r['step'],r['path'],r['state']);self.busy=''
            if self.pending=='rotate' and not (self.close_wanted or self.abort_requested) and self.case.can_record():
                self.case.event('rotation_gap',step=r['step']);self._start_segment();return
            self.case.steps[r['step']]['status']='confirmed' if self.pending=='advance' and all(self.case.steps[r['step']]['checks']) else 'partial' if self.pending in ('skip','failed') else 'interrupted'
            self.case.event('step_finished',step=r['step'],status=self.case.steps[r['step']]['status'])
            if self.close_wanted or self.abort_requested or self.pending in ('abort','rotate','failed'):self._pack('user_stopped' if self.close_wanted or self.abort_requested else 'recording_limit_or_failure')
            else:self._next_step()
        elif action=='cleanup':
            self.case.save('official-exit.json',r['cleanup'])
            if self.close_wanted or self.abort_requested:self._pack('user_stopped');return
            self.worker.resume_connection();self.busy='waiting_after';self.wait_started=time.monotonic();self.status.setText('正在重新连接BRB03并读取最终配置，最多等45秒…');self._sync()
        elif action=='packing':
            self.busy='finished';self.last_path=r['path'];self.title.setText('本轮采集已打包：发这一个ZIP即可');self.status.setText(r['path']+'\n'+('有未覆盖项目，详见包内“先看结果.txt”和coverage.json。' if r['report']['missing'] else '流程项目已完成；原始协议载荷仍由维护者检查。'));self.go.setText('已完成');self._sync()
            if self.close_wanted:self.accept()
    def _final_read(self):
        self.busy='cleanup';self.status.setText('正在关闭明确的官方后台；不更改服务启动类型…');self._sync();self._background('cleanup',lambda:{'cleanup':self.cleanup()})
    def _poll(self):
        if not self.case:
            if self.worker.device.model_id=='BRB03' and self.worker.device._connection_live and self.worker.device.conn_type==self.channel.currentData() and not getattr(self.worker,'_reconnect_req',None):self.status.setText('黑鲨风神已连接。选择供电方式后点击开始。')
            return
        if self.busy in ('waiting_before','waiting_after'):
            if self.worker.device._connection_live and self.worker.device.model_id=='BRB03' and self._start_known(self.busy=='waiting_after'):return
            if time.monotonic()-self.wait_started>45:self._pack('final_connection_unavailable')
        if self.case and not self.case.closed and self.case.clock()-self.case.started>MAX_CASE_SECONDS and self.busy not in ('packing','finished','official_stop'):
            self.abort()
    def _pack(self,reason):
        if self.busy=='packing' or self.case.closed:return
        self.case.metadata.update(official_version_operator=self.version.text().strip(),symptom=self.symptom.text().strip())
        data=json.loads((self.case.directory/'metadata.json').read_text(encoding='utf-8'));data.update(self.case.metadata);self.case.save('metadata.json',data);self.prep.setEnabled(False)
        self.rotate.stop();self.busy='packing';self.status.setText('正在生成总ZIP并校验，请稍候；原始目录会保留。');self._sync()
        def pack():
            path,report=self.case.pack(reason);return {'path':path,'report':report}
        self._background('packing',pack)
    def abort(self):
        if not self.case or self.case.closed:return
        self.abort_requested=True
        if self.busy=='recording':self._stop_segment('abort')
        elif self.busy.startswith('known_'):self.worker.cancel_protocol_capture();self.status.setText('正在保存已读内容…')
        elif self.busy in ('official_start','official_stop','inventory','usb_probe','cleanup','packing'):return
        else:self._pack('user_stopped')
    def open_folder(self):
        folder=self.case.directory.parent if self.case else self.root;folder.mkdir(parents=True,exist_ok=True);QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
    def shutdown_pending(self):
        # The pack worker can exit before Qt delivers its result to _finished.
        return (self.busy=='packing' or any(t.is_alive() for t in self._jobs) or
                bool(self.case and not self.case.closed and self.busy!='failed'))

    def begin_shutdown(self):
        self.close_wanted=True;self.rotate.stop()
        if self.shutdown_pending():
            self.abort()
        else:
            self.poll.stop();self.close()

    def closeEvent(self,e):
        if self.shutdown_pending():self.close_wanted=True;self.abort();e.ignore()
        else:self.poll.stop();super().closeEvent(e)
