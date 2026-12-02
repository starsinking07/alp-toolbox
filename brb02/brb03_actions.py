"""Manual BRB03 controls using captured layouts and independent readback."""
from . import brb03_protocol as wire, diagnostics
from .brb03_cooling import CURVE_TEMPERATURE_SOURCES
from .lighting_specs import strip_spec

READ_ACTIONS=frozenset(('refresh','curve_preset','fixed_preset','read_logo','read_gear_light','read_rgb_preset','read_power_good','read_extended_status'))
ACTIONS=frozenset(('curve_preset','fixed_preset','read_logo','read_gear_light','read_rgb_preset','read_power_good','read_extended_status','logo_profile','refresh','curve','fixed','switches','scene_lock','fan_switch','temperature_source','rgb_switch','rgb_effect','decorative','gear_light'))

def _cooling(p):
    from .brb03_cooling import decode
    return decode(p)

def _light(p,decor=False):
    return {'page':p[0],'brightness':p[5] if decor else p[3],'rgb':list(p[6:9] if decor else p[5:8]),
            **({'mode':p[2],'speed':int.from_bytes(p[3:5],'little'),'group':p[1]&3,'slot':(p[1]>>2)&7,'packed':p[1]}
               if decor else {'speed':int.from_bytes(p[1:3],'little'),'color_mode':p[4]})}

def execute(device,action,values):
    if action not in ACTIONS:raise ValueError('未知控制操作')
    if not diagnostics.BRB03_LOGO_WRITES_ENABLED and action in ('logo_profile', 'decorative'):
        raise ValueError('此测试版标志灯只读；未发送设置命令')
    def query(c,*args):return device.brb03_request(wire.query(c,*args)).payload
    def snapshot(name,p):
        if name=='cooling':
            result=_cooling(p);device.last_cooling=result;return {name:result}
        if name=='switches':
            if len(p)!=2 or any(v not in (0,1) for v in p):raise ValueError('开关状态未确认')
            device.last_switches={'smart_startstop':bool(p[0]),'power_on':bool(p[1])}
            return {name:device.last_switches}
        if name=='rgb_effect':
            result={'effect':p[0],**_light(p)}
            device.last_rgb_effect=result
            return {name:result}
        if name=='decorative':
            result=_light(p,True)
            device.last_decorative=result
            return {name:result}
        if name=='rgb_on':return {name:bool(p[0])}
        if name=='gear_light':return {name:{'slot':p[1],'brightness':p[2],'speed':int.from_bytes(p[3:5],'little'),'rgb':list(p[5:8])}}
        if name=='scene_lock':
            if len(p)!=1 or p[0] not in (0,1):raise ValueError('场景锁状态未确认')
            return {name:bool(p[0])}
        if name=='fan_on':
            if len(p)!=1 or p[0] not in (0,1):raise ValueError('风扇开关状态未确认')
            return {name:bool(p[0])}
        if name=='temperature_source':
            if len(p)!=1 or p[0] not in (0,1):raise ValueError('温源状态未确认')
            return {name:CURVE_TEMPERATURE_SOURCES[p[0]]}
        return {}
    if action=='read_power_good':
        p=query(0x0A)
        if len(p)!=1:raise ValueError('供电判定长度不匹配')
        pg=(p[0]==1) if p[0] in (0,1) else None
        if hasattr(device,'last_power_good'):device.last_power_good=pg
        return {'ok':True,'snapshot':{'power_good':pg},'message':'供电正常' if pg is True else ('检测到供电不足' if pg is False else f'供电状态未知(0x{p[0]:02X})')}
    if action=='read_extended_status':
        s_lock=query(0x09);s_pwr=query(0x0A);s_fan=query(0x21);s_src=query(0x23)
        if any(len(x)!=1 for x in (s_lock,s_pwr,s_fan,s_src)):raise ValueError('扩展状态长度不匹配')
        pg=(s_pwr[0]==1) if s_pwr[0] in (0,1) else None
        if hasattr(device,'last_power_good'):device.last_power_good=pg
        data={
            'scene_lock':bool(s_lock[0]),
            'power_good':pg,
            'fan_on':bool(s_fan[0]),
            'temperature_source':CURVE_TEMPERATURE_SOURCES.get(s_src[0],f'未知({s_src[0]})'),
        }
        return {'ok':True,'snapshot':data,'message':'已读取场景锁、供电、风扇开关与温源状态'}
    if action=='read_rgb_preset':
        preset=wire.integer(values['preset'],1,8,'preset');p=query(0x14,preset)
        if len(p)!=8 or p[0]!=preset:raise ValueError('RGB预设返回不匹配')
        return {'ok':True,'snapshot':{'rgb_effect':{'effect':preset,**_light(p)}},'message':'已读取RGB预设；点击应用后生效'}
    if action=='curve_preset':
        p=query(0x26,1,4);c=_cooling(p)
        if c.get('mode')!='curve' or c.get('level')!=4:raise ValueError('智享曲线预设返回不匹配，未加载')
        return {'ok': True, 'snapshot': {'curve_preset': c},
                'message': f'已读取智享四点曲线，温源为 {c["temperature_source"]}；编辑后点击应用曲线'}
    if action=='fixed_preset':
        gear=wire.integer(values['gear'],1,3,'gear');p=query(0x26,0,gear)
        if len(p)!=5 or p[1]!=0 or p[2]!=gear:raise ValueError('风扇档位预设不匹配，未加载')
        return {'ok':True,'snapshot':{'fixed_preset':_cooling(p)},'message':f'已加载档位{gear}的预设转速；点击应用后生效'}
    if action in ('read_logo','read_gear_light'):
        current=query(0x29)
        if len(current)!=9:raise ValueError('LOGO配置页未确认')
        if action=='read_logo':
            group=values['group'];slot=values['slot']
            if group not in (0,1,2):raise ValueError('未知LOGO配置类别')
            wire.integer(slot,0,wire.DECORATIVE_GROUP_SIZES[group]-1,'slot');p=query(0x18,current[0],group|(slot<<2))
            if len(p)!=9 or p[0]!=current[0] or p[1]&0x1f!=group|(slot<<2):raise ValueError('LOGO配置返回的类别/档位不匹配')
            return {'ok':True,'snapshot':{'logo_profile':_light(p,True)},'message':'LOGO配置已读取'}
        slot=wire.integer(values['slot'],0,3,'slot');p=query(0x28,current[0],slot)
        if len(p)!=8 or p[0]!=current[0] or p[1]!=slot:raise ValueError('档位灯配置不匹配')
        return {'ok':True,'snapshot':{'gear_light':{'slot':slot,'brightness':p[2],'speed':int.from_bytes(p[3:5],'little'),'rgb':list(p[5:8])}},'message':'档位指示灯配置已读取'}
    if action=='refresh':
        data={}
        for name,c,args in [('cooling',0x25,()),('switches',3,()),('rgb_effect',0x13,()),('decorative',0x29,()),('rgb_on',0x11,(0,))]:
            data.update(snapshot(name,query(c,*args)))
        gear=data['cooling'].get('level')
        if gear in (1,2,3,4):
            page=data['decorative']['page'];p=query(0x28,page,gear-1)
            if len(p)!=8 or p[0]!=page or p[1]!=gear-1:raise ValueError('当前档位灯配置不匹配')
            data.update(snapshot('gear_light',p))
        device.brb03_temperature_sync=data['decorative'].get('group')==0
        return {'ok':True,'verified':False,'snapshot':data,'message':'当前配置已读取；转速读数以心跳为准'}
    if not device.allow_controls:raise ValueError('请先启用本次连接的测试控制')
    if action in ('fixed','curve'):
        current=query(0x25);current_state=_cooling(current)
        if current_state.get('mode') not in ('fixed','curve'):raise ValueError('当前散热配置形态尚未确认，未下发')
        # RX 0x25 may start with 0 (real 2026-11-09 report). TX 0x24
        # keeps captured leading 1; these fields are not interchangeable.
        if action == 'curve':
            source = wire.integer(values.get('temperature_source', current_state['index']),
                                  0, 1, 'temperature_source')
            packet = wire.cooling_curve(source, values['points'], gear=4)
        else:
            gear=wire.integer(values['gear'],1,3,'gear')
            packet=wire.cooling_fixed(current_state['index'],values['rpm'],gear=gear)
        verify=(0x25,());name='cooling'
    elif action=='switches':
        packet=wire.on_off_settings(values['smart_startstop'],values['power_on']);verify=(3,());name='switches'
    elif action=='scene_lock':
        packet=wire.scene_lock(bool(values['locked']));verify=(0x09,());name='scene_lock'
    elif action=='fan_switch':
        packet=wire.fan_switch(bool(values['on']));verify=(0x21,());name='fan_on'
    elif action=='temperature_source':
        source=wire.integer(values['source'],0,1,'temperature_source')
        packet=wire.temperature_source(source);verify=(0x23,());name='temperature_source'
    elif action=='rgb_switch':
        packet=wire.rgb_switch(0,values['on']);verify=(0x11,(0,));name='rgb_on'
    elif action=='rgb_effect':
        preset=wire.integer(values['preset'],1,8,'preset');p=bytearray(query(0x14,preset))
        if len(p)!=8 or p[0]!=preset:raise ValueError('RGB预设返回不匹配，未下发')
        spec=strip_spec(preset)
        p[3]=wire.integer(values['brightness'],0,100,'brightness')
        if spec['force_single_color']:
            # 固件实锤：常亮(preset=4) 下 color_flag=0x0A 会锁定固定绿光且亮度死锁 80%，必须强制 0x01。
            p[4] = 1
        elif 'color_mode' in values and values['color_mode'] is not None:
            cm = int(values['color_mode'])
            if cm not in (1, 0x0A):
                raise ValueError('RGB颜色模式仅支持单色(0x01)或彩色(0x0A)')
            p[4] = cm
        elif p[4] not in (1, 0x0A):
            p[4] = 1
        if 'speed' in values and values['speed'] is not None:
            p[1:3] = wire.integer(int(values['speed']), 250, 15000, 'speed').to_bytes(2, 'little')
        p[5:8]=wire._rgb(values['rgb'])
        packet=wire.build(0x12,p);verify=(0x13,());name='rgb_effect'
    elif action=='logo_profile':
        current=query(0x29);group=values['group'];slot=values['slot']
        if group not in (0,1,2):raise ValueError('未知LOGO配置类别')
        wire.integer(slot,0,wire.DECORATIVE_GROUP_SIZES[group]-1,'slot');p=bytearray(query(0x18,current[0],group|(slot<<2)))
        if len(p)!=9 or p[0]!=current[0] or p[1]&0x1f!=group|(slot<<2):raise ValueError('LOGO配置不匹配，未下发')
        mode = wire.integer(values['mode'], 0, 4, 'mode')
        p[2] = mode
        if 'speed' in values and values['speed'] is not None:
            min_speed = 1 if mode == 4 else 0
            p[3:5] = wire.integer(int(values['speed']), min_speed, 65535, 'speed').to_bytes(2, 'little')
        p[5]=wire.integer(values['brightness'],0,100,'brightness');p[6:9]=wire._rgb(values['rgb'])
        packet=wire.build(0x17,p);verify=(0x18,(p[0],p[1]&0x1f));name='decorative'
    elif action=='decorative':
        p=bytearray(query(0x29))
        if len(p)!=9:raise ValueError('装饰灯配置未确认')
        p[5]=wire.integer(values['brightness'],0,100,'brightness');p[6:9]=wire._rgb(values['rgb'])
        packet=wire.build(0x17,p);verify=(0x18,(p[0],p[1]&0x1f));name='decorative'
    else:
        current=query(0x29)
        if len(current)!=9 or current[0]==0:raise ValueError('当前灯效页未确认')
        slot=wire.integer(values['slot'],0,3,'slot');p=bytearray(query(0x28,current[0],slot))
        if len(p)!=8 or p[0]!=current[0] or p[1]!=slot:raise ValueError('档位灯页或槽位不匹配，未下发')
        p[2]=wire.integer(values['brightness'],0,100,'brightness');p[5:8]=wire._rgb(values['rgb'])
        if slot==3 and 'speed' in values and values['speed'] is not None:
            p[3:5]=wire.integer(int(values['speed']),0,65535,'speed').to_bytes(2,'little')
        packet=wire.build(0x19,p);verify=(0x28,(p[0],slot));name='gear_light'
    ack=device.brb03_request(packet,allow_control=True)
    ack_rejected = (len(ack.payload) == 1 and ack.payload[0] == 1)
    wanted=wire.parse(packet).payload
    expected=wanted[1:2] if action=='rgb_switch' else wanted
    reply=query(verify[0],*verify[1]);verified=(not ack_rejected) and (reply==expected)
    if action=='fixed' and not ack_rejected:
        verified=len(reply)==5 and reply[0] in (0,1) and reply[1:]==wanted[1:]
    data=snapshot(name,reply)
    if verified and action=='logo_profile':device.brb03_temperature_sync=values['group']==0
    evidence = {}
    if ack_rejected:
        message = '设备固件拒绝参数（ACK=0x01），配置未生效；请保留诊断报告'
    else:
        message = '配置回读一致' if verified else '收到应答，但配置回读不一致；未重复发送，请保留诊断报告'
    if action == 'curve':
        requested_source = CURVE_TEMPERATURE_SOURCES[source]
        observed_source = data['cooling'].get('temperature_source')
        evidence = dict(requested_temperature_source=requested_source,
                        readback_temperature_source=observed_source)
        if verified:
            message = f'智享曲线回读一致，温源为 {requested_source}；请保持电脑温度同步'
        else:
            message = (f'智享配置回读不一致（请求 {requested_source}，回读 {observed_source or "未知"}）；'
                       '未重复发送，请保留诊断报告')
    elif action == 'fixed' and verified:
        message = '档位与目标转速回读一致；实际RPM请查看首页心跳读数'
    elif action == 'fan_switch' and verified and not values['on']:
        decor = getattr(device, 'last_decorative', None)
        if isinstance(decor, dict) and decor.get('group') == 2:
            message = '已关闭独立风扇开关（注意：标志灯处于档位联动模式时固件可能会重新开启风扇，请核对首页实时转速）'
    device.trace.event('manual_control_readback', action=action, verified=verified,
                       requested=wanted.hex(' '), readback=reply.hex(' '), ack=ack.payload.hex(' '),
                       **evidence)
    return {'ok':verified,'verified':verified,'snapshot':data,'ack':ack.raw.hex(' '),
            'readback':reply.hex(' '),'message':message}


def temperature_packet(cpu,gpu):
    import math
    entries=[]
    for tag,value in ((0,cpu),(1,gpu)):
        if isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and 0<=value<=100:
            entries.append((tag,round(value)))
    return wire.system_info(entries) if entries else None
