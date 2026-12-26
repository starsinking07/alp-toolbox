"""BRB03 collection case, bounded evidence packaging and read-only host inventory."""
from pathlib import Path
from datetime import datetime
import base64,copy,hashlib,json,os,subprocess,time,uuid,zipfile

MAX_RECORDINGS=16
MAX_CASE_SECONDS=1800
MAX_CASE_BYTES=1024**3
STEPS=[
 ('connect','连接与风扇','bluetooth',[
  '打开官方黑鲨软件，连接 BS BRB03 Cooler，停留几秒',
  '依次选择低噪、平衡、强效、智享，每档等约3秒',
  '智享曲线可编辑时，只改一个低/中速点和一个温度节点，保存后恢复原值；不用升温',
  '外置PD供电已确认且低档稳定时，在官方界面选低、中、高三个转速；不必填写3999',
  '完成后回到低噪档']),
 ('switches','两个设备开关','bluetooth',[
  '智能启停：关闭一次，再恢复原值',
  '通电自启：关闭一次，再恢复原值（不用拔电验证）']),
 ('rgb','RGB 灯带','bluetooth',[
  'RGB总开关关闭、打开各一次，恢复原值',
  '官方界面中每一种RGB预设各选一次',
  '可选时，颜色依次选红、绿、蓝；亮度选低、中、高',
  '可选时，动画速度调低和调高各一次；最后恢复喜欢的设置',
  '有音乐/律动模式时，用无隐私短音频播放约5秒，系统音量低/中各一次；不启用麦克风']),
 ('logo_temp','BLACKSHARK LOGO：随温度','bluetooth',[
  '打开LOGO设置，选择“实时温度”',
  '常态、负载、峰值三个配置各保存一次（可用不同颜色区分）',
  '在其中一个配置依次保存常亮、呼吸、闪烁、响应、彩色循环；只操作官方实际提供的模式',
  '颜色红/绿/蓝、亮度低/中/高；动画速度可调时低/高各一次',
  '“全局修改”开/关各保存一次；不需要运行烤机或刻意升温']),
 ('logo_gear','BLACKSHARK LOGO：随档位','bluetooth',[
  '打开LOGO设置，选择“散热档位”',
  '低噪、平衡、强效、智享四个配置各保存一次，用不同颜色区分',
  '其中一个配置试一次各灯效模式；响应模式时按一下键盘/移动鼠标',
  '全局修改开/关各保存一次；无法选的项目不要强行操作']),
 ('led','三颗档位指示灯','bluetooth',[
  '打开“档位灯效”，四个档位配置各保存一次，不是四颗LED',
  '依次给低噪/平衡/强效/智享设不同颜色，亮度低/中/高各试一次',
  '全局修改开/关各保存一次，观察一灯/两灯/三灯/智享彩色循环']),
 ('buttons','机身按钮与配置保持','bluetooth',[
  '轻按机身按钮循环四个风扇档位，每次间隔约3秒',
  '按说明书双击切灯一次，观察官方界面与灯的变化',
  '退出官方主窗口，再打开并连接，检查刚才设置是否仍在',
  '回到低噪档；不做固件升级、恢复出厂或断电测试']),
 ('usb','USB 对照（无条件可跳过）','usb',[
  '只有具备安全供电的数据连接条件时再做；普通电脑USB口不要测高转速',
  '先关闭官方蓝牙连接，使用有数据功能的USB线连接，等官方识别',
  '仅低噪档、灯色、亮度各调整一次；不用重做全部灯效',
  '结束时恢复低噪，断开USB后改回外置PD供电与蓝牙模式'])]

INVENTORY_SCRIPT=r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
$r=@{errors=@()}
try {$r.os=Get-CimInstance Win32_OperatingSystem|Select-Object Caption,Version,BuildNumber,OSArchitecture} catch {$r.errors+=('os: '+$_.Exception.Message)}
try {$r.machine=Get-CimInstance Win32_ComputerSystem|Select-Object Manufacturer,Model} catch {$r.errors+=('machine: '+$_.Exception.Message)}
try {$r.drivers=@(Get-CimInstance Win32_PnPSignedDriver -Filter "DeviceClass='BLUETOOTH'"|Select-Object DeviceName,DriverVersion,DriverProviderName,DeviceID,InfName,IsSigned)} catch {$r.errors+=('bluetooth: '+$_.Exception.Message)}
try {$r.cooler=@(Get-CimInstance Win32_PnPEntity|Where-Object {$_.PNPDeviceID -like 'USB\VID_E2B7&PID_7002*' -or $_.Name -eq 'BS BRB03 Cooler'}|Select-Object Name,Status,PNPDeviceID,Service,ConfigManagerErrorCode)} catch {$r.errors+=('cooler: '+$_.Exception.Message)}
try {$r.usb_present=@(Get-CimInstance Win32_PnPEntity|Where-Object {$_.PNPDeviceID -like 'USB\*'}|Select-Object -First 128 Name,Status,PNPDeviceID,Service,ConfigManagerErrorCode)} catch {$r.errors+=('usb_present: '+$_.Exception.Message)}
try {$r.cooler_drivers=@(Get-CimInstance Win32_PnPSignedDriver|Where-Object {$_.DeviceID -like 'USB\VID_E2B7&PID_7002*' -or $_.DeviceName -match 'BRB03|BLACK.?SHARK|风神'}|Select-Object -First 32 DeviceName,DeviceID,DriverProviderName,DriverVersion,InfName,IsSigned)} catch {$r.errors+=('cooler_drivers: '+$_.Exception.Message)}
try {$r.usb_controllers=@(Get-CimInstance Win32_USBController|Select-Object Name,Status,PNPDeviceID)} catch {$r.errors+=('usb: '+$_.Exception.Message)}
try {$r.official_processes=@(Get-CimInstance Win32_Process -Filter "Name='BlackSharkEquipmentBox.exe' OR Name='Brb02Service.exe' OR Name='Brb03Service.exe'"|ForEach-Object {$v=$null;if($_.ExecutablePath){$v=(Get-Item -LiteralPath $_.ExecutablePath).VersionInfo};[pscustomobject]@{Name=$_.Name;ProcessId=$_.ProcessId;Path=$_.ExecutablePath;FileVersion=$v.FileVersion;ProductVersion=$v.ProductVersion}})} catch {$r.errors+=('official: '+$_.Exception.Message)}
try {$r.official_installed=@(Get-ItemProperty 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue|Where-Object {$_.DisplayName -match '黑鲨.*(装备|工具)|BlackShark.*(Equipment|Tool)'}|Select-Object DisplayName,DisplayVersion,InstallLocation)} catch {$r.errors+=('installed: '+$_.Exception.Message)}
$r|ConvertTo-Json -Depth 6 -Compress
"""

def collection_config(config):
    c=copy.deepcopy(config)
    for name,value in dict(device_model='BRB03',last_device_model='BRB03',conn_type='ble',auto_switch=False,restore_on_start=False,curve_enabled=False,tec_auto_enabled=False,button_follow_enabled=False,overlay_enabled=False,close_official_on_start=True,protocol_collection_only=True).items():setattr(c,name,value)
    c.save=lambda:None
    return c

def collect_inventory(runner=None):
    if runner is not None:return runner(INVENTORY_SCRIPT)
    exe=Path(os.environ.get('SystemRoot',r'C:\Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result=subprocess.run([str(exe),'-NoProfile','-NonInteractive','-WindowStyle','Hidden','-EncodedCommand',base64.b64encode(INVENTORY_SCRIPT.encode('utf-16le')).decode()],capture_output=True,timeout=25,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        data=json.loads(result.stdout.decode('utf-8-sig'));data['exitcode']=result.returncode;return data
    except Exception as e:return {'errors':[type(e).__name__+': '+str(e)],'status':'failed'}

def collect_usb_probe(prober=None):
    if prober is not None:return prober()
    report={'policy':'read_only; no set_configuration, detach, claim, endpoint writes or driver install','devices':[],'errors':[]}
    try:
        from .device_models import usb_candidates
        import usb.util
        candidates=usb_candidates();report['vendor_candidates']=len(candidates)
        for model,device in candidates:
            if model!='BRB03':continue
            row={'model':model,'vid':hex(device.idVendor),'pid':hex(device.idProduct),'interfaces':[]}
            try:
                config=device.get_active_configuration()
                for interface in config:
                    row['interfaces'].append({'number':interface.bInterfaceNumber,'alternate':interface.bAlternateSetting,'class':interface.bInterfaceClass,'subclass':interface.bInterfaceSubClass,'protocol':interface.bInterfaceProtocol,'endpoints':[{'address':hex(e.bEndpointAddress),'attributes':e.bmAttributes,'max_packet':e.wMaxPacketSize} for e in interface]})
            except Exception as e:row['error']=type(e).__name__+': '+str(e)
            finally:usb.util.dispose_resources(device)
            report['devices'].append(row)
        report['status']='found' if report['devices'] else 'not_found'
    except Exception as e:report.update(status='failed');report['errors'].append(type(e).__name__+': '+str(e))
    return report

def sha(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()

class CollectionCase:
    def __init__(self,root,metadata,clock=time.monotonic):
        self.directory=Path(root)/(datetime.now().strftime('%Y%m%d-%H%M%S')+'-BRB03-'+uuid.uuid4().hex[:8]);self.directory.mkdir(parents=True,exist_ok=False)
        self.clock=clock;self.started=clock();self.metadata=copy.deepcopy(metadata);self.parts=[];self.known={};self.steps={s[0]:{'title':s[1],'mode':s[2],'status':'pending','items':list(s[3]),'checks':[]} for s in STEPS};self.closed=False
        self.save('metadata.json',{'schemaVersion':1,**metadata,'power_information_source':'operator_declaration; not measured','privacy':'含本机路径、蓝牙地址及原始ETL，可能包含其他设备事件；请私下发维护者，不直接发公开群。'})
        self.event('created')
    def save(self,name,data):
        p=self.directory/name;temporary=p.with_name(p.name+'.tmp');temporary.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');os.replace(temporary,p)
    def event(self,name,**data):
        with (self.directory/'events.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'at':datetime.now().astimezone().isoformat(),'event':name,**data},ensure_ascii=False)+'\n')
        self.save('progress.json',{'steps':self.steps,'known':self.known,'recordings':self.parts})
    def add_known(self,key,path,outcome):
        path=self._inside(path);self.known[key]={'path':str(path.relative_to(self.directory)),'outcome':outcome};self.event('known_finished',phase=key,outcome=outcome)
    def add_part(self,key,path,state):
        path=self._inside(path);self.parts.append({'step':key,'path':str(path.relative_to(self.directory)),'status':state.get('status'),'stop_confirmed':state.get('stop_confirmed'),'payload_coverage':state.get('payload_coverage','unverified')});self.event('recording_saved',step=key,status=state.get('status'))
    def _inside(self,path):
        original=Path(path)
        if original.is_symlink():raise ValueError('不能使用链接证据')
        p=original.resolve();p.relative_to(self.directory.resolve())
        if not p.is_file() or p.is_symlink():raise ValueError('采集证据路径无效')
        return p
    def can_record(self):return len(self.parts)<MAX_RECORDINGS and self.clock()-self.started<MAX_CASE_SECONDS and sum(p.stat().st_size for p in self.directory.rglob('*') if p.is_file())<MAX_CASE_BYTES
    def known_summary(self,key):
        item=self.known.get(key)
        if not item:return {'status':'missing','successful_queries':0,'planned_queries':36,'gears_observed':[]}
        try:
            with zipfile.ZipFile(self.directory/item['path']) as z:
                rows=json.loads(z.read('capture/queries.json'));ok=[r for r in rows if r.get('ok')];gears={bytes.fromhex(r['payload'])[2] for r in ok if r.get('command')=='0x25' and len(bytes.fromhex(r.get('payload','')))==5}
                if 'capture/full-trace.jsonl' in z.namelist():
                    for line in z.read('capture/full-trace.jsonl').decode('utf-8-sig').splitlines():
                        r=json.loads(line);raw=bytes.fromhex(r.get('hex',''))
                        if r.get('direction')=='rx' and len(raw)>=9 and raw[:3]==bytes((0xa5,9,0x25)):gears.add(raw[5])
                gears=sorted(g for g in gears if g in (1,2,3,4))
                return {'status':item['outcome'],'successful_queries':len(ok),'planned_queries':36,'gears_observed':gears,'failed':[r.get('label') for r in rows if not r.get('ok')]}
        except Exception as e:return {'status':'unreadable','error':str(e),'successful_queries':0,'planned_queries':36,'gears_observed':[]}
    def report(self,reason):
        before,after=self.known_summary('before'),self.known_summary('after');missing=[]
        for name,data in [('初始配置',before),('最终配置',after)]:
            if data['status']!='complete' or data['successful_queries']<36:missing.append(name+'读取未完整完成')
        if not self.metadata.get('read_only') and set(before['gears_observed'])!={1,2,3,4}:missing.append('机身四档状态未读齐：'+str(before['gears_observed']))
        inventory=json.loads((self.directory/'inventory.json').read_text(encoding='utf-8')) if (self.directory/'inventory.json').exists() else {}
        if inventory.get('errors'):missing.append('部分系统信息读取失败：'+str(inventory['errors']))
        if not self.metadata.get('official_version_operator') and not any(x.get('FileVersion') for x in inventory.get('official_processes',[])) and not any(x.get('DisplayVersion') for x in inventory.get('official_installed',[])):missing.append('官方软件版本未自动识别且未手工填写')
        for key,item in self.steps.items():
            if item['status']!='confirmed':missing.append(item['title']+'：'+item['status'])
        for p in self.parts:
            if p['status']!='recorded_raw_unverified' or p['stop_confirmed'] is not True:missing.append('录制段未确认完整：'+p['step'])
        if not self.parts:missing.append('没有官方录制段')
        gaps=[json.loads(line) for line in (self.directory/'events.jsonl').read_text(encoding='utf-8').splitlines() if json.loads(line).get('event')=='rotation_gap']
        if gaps:missing.append('自动分段时存在短暂切换窗口：%d处，请核查对应步骤'%len(gaps))
        return {'schemaVersion':1,'rotation_gaps':gaps,'reason':reason,'workflow_complete':not missing,'all_protocols_captured':False,'payload_coverage':'unverified; maintainer must inspect ETL/XML','known_before':before,'known_after':after,'steps':self.steps,'recordings':self.parts,'missing':missing,'limitations':['未穷举未知命令、所有数值组合或固件/Flash/复位操作','勾选为操作者确认，不等于机器验证功能生效','未完成或跳过的USB/步骤明确列入missing','原始ETL非空不代表所有供应商载荷均已抓到']}
    def pack(self,reason='finished'):
        if self.closed:raise RuntimeError('本轮已打包')
        report=self.report(reason);self.save('coverage.json',report)
        summary=['BRB03完整采集结果','流程检查：'+('已完成' if report['workflow_complete'] else '存在缺项，已保留现有证据'),'协议载荷完整性：待维护者分析；不表示未知协议已抓全','',*['缺项：'+m for m in report['missing']],'','设备供电/官方版本：metadata.json','系统/蓝牙驱动：inventory.json','配置与原始收发：before.zip / after.zip','官方操作分段：official-*目录及其ZIP','操作时间线：events.jsonl','恢复位置：保留旁边同名文件夹，不需要重新采全部。']
        (self.directory/'先看结果.txt').write_text('\n'.join(summary),encoding='utf-8')
        packed_dirs={Path(p['path']).with_suffix('') for p in self.parts}
        files=[p for p in self.directory.rglob('*') if p.is_file() and p.suffix!='.tmp' and p.name!='SHA256.json' and not any(d in p.relative_to(self.directory).parents for d in packed_dirs)]
        if any(p.is_symlink() for p in files):raise ValueError('不能打包链接文件')
        if sum(p.stat().st_size for p in files)>MAX_CASE_BYTES:raise OSError('结果超过1GiB，原始目录已保留，请联系维护者分卷')
        self.save('SHA256.json',{str(p.relative_to(self.directory)):sha(p) for p in files})
        target=self.directory.with_suffix('.zip');temporary=target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            with zipfile.ZipFile(temporary,'x',zipfile.ZIP_DEFLATED) as z:
                for p in files+[self.directory/'SHA256.json']:z.write(p,str(p.relative_to(self.directory)))
            with zipfile.ZipFile(temporary) as z:
                if z.testzip() is not None:raise OSError('结果ZIP校验失败')
            if os.name=='nt':temporary.rename(target)
            else:
                os.link(temporary,target);temporary.unlink()
        except Exception as e:raise OSError('打包未完成，原始证据保留在 '+str(self.directory)+'：'+str(e)) from e
        self.closed=True;return str(target),report
