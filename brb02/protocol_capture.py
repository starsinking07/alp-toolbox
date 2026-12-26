"""Explicit read-only BRB03 collection on the existing worker-owned session."""
from collections import deque
from datetime import datetime
from pathlib import Path
import copy
import json
import os
import threading
import time
import uuid
import zipfile
from . import brb03_protocol as wire
from .brb03_connection import Brb03Session


def describe_reply(packet, reply):
    data, command = reply.payload, reply.command
    if command == 1:
        return '固件版本：'+wire.firmware_version(reply)
    if command == 3 and len(data) == 2:
        return f'智能启停：{"开启" if data[0] else "关闭"}；通电自启：{"开启" if data[1] else "关闭"}'
    if command == 0x25 and len(data) == 5:
        rpm = int.from_bytes(data[3:5],'little')
        return (f'散热配置：档位字段 {data[2]}，转速字段 {rpm} RPM。'
                + ('设备返回 0，不能据此认定此前下发的转速已生效。' if rpm == 0 else '实时转速请对照心跳上报。'))
    if command == 0x26 and len(data) in (5,15):
        if len(data)==5:return f'配置 {data[2]} 固定转速：{int.from_bytes(data[3:5],"little")} RPM'
        anchors=' / '.join(f'{data[i]}℃→{int.from_bytes(data[i+1:i+3],"little")}RPM' for i in range(3,15,3))
        return f'配置 {data[2]} 温控曲线：'+anchors
    if command == 0x23 and len(data) == 1:
        return f'控制来源字段：{data[0]}（保留设备原值）'
    if command == 0x11 and len(data) == 1:
        return 'RGB 灯：'+('开启' if data[0] else '关闭')
    if command in (0x13,0x14) and len(data) == 8:
        return f'RGB 效果编号 {data[0]}，亮度 {data[3]}%，原始速度参数 {int.from_bytes(data[1:3],"little")}'
    if command in (0x18,0x29) and len(data) == 9:
        return f'装饰灯配置页 {data[0]}，亮度 {data[5]}%，颜色 #{data[6:9].hex().upper()}'
    if command == 0x24:
        return '设备已返回 ACK；这不代表转速已改变，需要核对实时转速及散热配置。'
    return f'已读取配置（{len(data)} 字节），原始数据已保存，部分字段待维护分析。'


class KnownCapture:
    """One bounded query per worker tick; callbacks only copy bounded evidence."""
    def __init__(self, device, path, observe_seconds=0, clock=time.monotonic, *, comprehensive=False):
        if device.model_id != 'BRB03' or not device._connection_live:
            raise ConnectionError('请先在首页连接黑鲨风神')
        if not 0 <= observe_seconds <= 120:
            raise ValueError('记录时长必须在 0–120 秒内')
        self.device, self.path, self.clock = device, str(path), clock
        self.observe_seconds = observe_seconds
        self.comprehensive=bool(comprehensive);self.planned_queries=36 if comprehensive else 30
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self.records = deque(maxlen=12000)
        self.total_records = 0
        self.results = []
        self.started = datetime.now().astimezone().isoformat()
        self.started_mono = clock()
        self.deadline = None
        self.due = clock()
        self.done = False
        self.outcome = 'running'
        self.message = ''
        self.plan = deque((label,wire.query(cmd)) for label,cmd in (
            ('固件版本',1),('当前散热配置',0x25),('控制来源',0x23),
            ('双开关状态',3),('当前装饰灯',0x29),('当前 RGB',0x13)))
        self.initial = True
        self.decor_page = 1
        self.decor_slot = 0
        self._unsubscribe = device.trace.subscribe(self._record)
        device.trace.event('capture_started', mode='known_queries', observe_seconds=observe_seconds)

    def _record(self, kind, row):
        with self._lock:
            self.records.append({'kind':kind,**copy.deepcopy(row)})
            self.total_records += 1

    def mark(self, label):
        self.device.trace.event('capture_marker',label=str(label)[:120])

    def _indexed(self):
        # Only parameters supported by supplied captures. Not an unknown-index sweep.
        if not 1 <= self.decor_page <= 8:
            raise ValueError(f'标志灯配置页号 {self.decor_page} 越界（应为 1–8）')
        decor=[('LOGO组%d/配置%d'%(group,slot),wire.query(0x18,self.decor_page,group|(slot<<2))) for group in (0,2) for slot in range(wire.DECORATIVE_GROUP_SIZES[group])] if self.comprehensive else [('当前装饰灯页',wire.query(0x18,self.decor_page,self.decor_slot))]
        return ([(f'灯光通道 {zone}',wire.query(0x11,zone)) for zone in range(3)]
                +[(f'RGB 预设 {index}',wire.query(0x14,index)) for index in range(1,9)]
                +[(f'档位灯配置 {slot+1}',wire.query(0x28,self.decor_page,slot)) for slot in range(4)]
                +[(f'配置 {gear} '+('固定参数' if form==0 else '温控曲线'),wire.query(0x26,form,gear)) for gear in range(1,5) for form in (0,1)] + decor)

    def step(self):
        if self.done: return False
        now = self.clock()
        if self.cancel.is_set():
            self.finish('cancelled','已停止，保留已采集内容')
            return True
        if not self.device._connection_live or self.device.model_id != 'BRB03':
            self.finish('partial','连接已断开，保留已采集内容')
            return True
        if now < self.due: return False
        if not self.plan:
            if self.initial:
                self.initial = False
                self.plan.extend(self._indexed())
            elif self.deadline is None:
                if not self.observe_seconds:
                    self.finish('complete',f'已完成 11 类、{self.planned_queries} 项已知配置查询')
                    return True
                self.deadline = now+self.observe_seconds
                self.due = now+2
                return False
            elif now >= self.deadline:
                self.finish('complete','已完成已知查询和按键变化记录')
                return True
            else:
                self.plan.extend((label,wire.query(cmd)) for label,cmd in
                    [('散热变化',0x25),('控制来源变化',0x23),('装饰灯变化',0x29),('RGB 变化',0x13)])
        label, packet = self.plan.popleft()
        Brb03Session.validate(packet,False)
        row = {'at':datetime.now().astimezone().isoformat(), 'label':label,
               'command':f'0x{packet[2]:02X}','tx':packet.hex(' ')}
        try:
            reply = self.device.brb03_request(packet)
            row.update(rx=reply.raw.hex(' '),payload=reply.payload.hex(' '))
            if reply.command == 0x29:
                if len(reply.payload) != 9:
                    raise ValueError('标志灯配置长度异常，未确认页号')
                page, packed = reply.payload[:2]
                if not 1 <= page <= 8:
                    raise ValueError(f'标志灯配置页号 {page} 越界（应为 1–8）')
                group, slot = packed & 3, (packed >> 2) & 7
                if group >= 3 or slot >= wire.DECORATIVE_GROUP_SIZES[group]:
                    raise ValueError(f'标志灯配置组 {group} 或槽位 {slot} 越界')
                self.decor_page, self.decor_slot = page, packed & 0x1f
            if packet[2] in (0x14,0x18,0x26,0x28):
                p=reply.payload;args=packet[3:-1];c=packet[2]
                matches=(p[0]==args[0] if c==0x14 else p[0]==args[0] and p[1]&31==args[1] if c==0x18 else p[1]==args[0] and p[2]==args[1] if c==0x26 else p[0]==args[0] and p[1]==args[1])
                if not matches:raise ValueError('查询配置号/类别与返回不一致，保留原帧并停止本轮读取')
            row.update(ok=True,rx=reply.raw.hex(' '),payload=reply.payload.hex(' '),
                       description=describe_reply(packet,reply))
        except Exception as error:
            row.update(ok=False,error_type=type(error).__name__,description=str(error))
            self.results.append(row)
            self.finish('partial','某项查询未完成，已保存成功项和错误；未在不确定会话中继续发送')
            return True
        self.results.append(row)
        self.due = now+.15 if self.deadline is None or self.plan else now+2
        return True

    def finish(self, outcome, message):
        if self.done: return
        self.device.trace.event('capture_finished',outcome=outcome,message=message)
        self._unsubscribe()
        self.done, self.outcome, self.message = True,outcome,message

    def snapshot(self):
        with self._lock:
            rows = copy.deepcopy(list(self.records))
            total = self.total_records
        return {'started_at':self.started,'outcome':self.outcome,'message':self.message,
                'read_only':True,'results':copy.deepcopy(self.results),'records':rows,
                'total_records':total,'discarded_records':total-len(rows),
                'known_query_classes':11,'planned_queries':self.planned_queries,'comprehensive':self.comprehensive,
                'coverage_note':'采集已知查询和本次操作期间的变化；未穷举未知命令/索引，不代表全部协议已解析。'}

    def save(self, cfg, worker):
        from .diagnostics import export_diagnostics
        from .logbuf import LOGBUF
        if not self.done: self.finish('cancelled','采集结束，保存当前结果')
        report = self.snapshot()
        target = Path(self.path)
        target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists():
            raise FileExistsError('采集文件已存在，请选择新的文件名')
        temporary = target.with_name(target.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            export_diagnostics(cfg,worker,LOGBUF.text(),str(temporary),extra={'protocolCapture':
                {k:v for k,v in report.items() if k not in ('records','results')}})
            summary = ['黑鲨风神一键采集报告',report['message'],report['coverage_note'],'']
            summary += [f'{n+1}. {r["label"]}：{r["description"]}' for n,r in enumerate(report['results'])]
            summary += ['',f'全程记录 {report["total_records"]} 条，容量超限丢弃 {report["discarded_records"]} 条。',
                        '原始数据在 capture/full-trace.jsonl，逐条查询在 capture/queries.json。']
            with zipfile.ZipFile(temporary,'a',zipfile.ZIP_DEFLATED) as z:
                z.writestr('capture/summary.txt','\n'.join(summary))
                z.writestr('capture/queries.json',json.dumps(report['results'],ensure_ascii=False,indent=2))
                z.writestr('capture/full-trace.jsonl','\n'.join(json.dumps(r,ensure_ascii=False) for r in report['records']))
            # Windows rename fails if the destination exists and is atomic on
            # the same filesystem. Preserve the temporary ZIP on export failure.
            if os.name == 'nt':
                temporary.rename(target)
            else:
                os.link(temporary,target)
                temporary.unlink()
        except Exception as error:
            if temporary.is_file():
                raise OSError(f'导出未完成，临时采集文件已保留：{temporary}；{error}') from error
            raise
        return str(target)
