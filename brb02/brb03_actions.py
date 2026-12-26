"""Manual BRB03 controls using captured layouts and independent readback."""
from . import brb03_protocol as wire, diagnostics
from .brb03_cooling import CURVE_TEMPERATURE_SOURCES
from .lighting_specs import logo_spec, strip_spec

READ_ACTIONS=frozenset(('refresh','curve_preset','fixed_preset','read_logo','read_gear_light','read_rgb_preset','read_power_good','read_extended_status'))
ACTIONS=frozenset(('curve_preset','fixed_preset','read_logo','read_gear_light','read_rgb_preset','read_power_good','read_extended_status','logo_profile','refresh','curve','fixed','switches','scene_lock','fan_switch','temperature_source','rgb_switch','rgb_effect','decorative','gear_light'))

def _cooling(p):
    from .brb03_cooling import decode
    return decode(p)

def _light(p,decor=False):
    return {'page':p[0],'brightness':p[5] if decor else p[3],'rgb':list(p[6:9] if decor else p[5:8]),
            **({'mode':p[2],'speed':int.from_bytes(p[3:5],'little'),'group':p[1]&3,'slot':(p[1]>>2)&7,'packed':p[1]}
               if decor else {'speed':int.from_bytes(p[1:3],'little'),'color_mode':p[4]})}

def _rgb_effect(p):
    if len(p) != 8:
        raise ValueError('RGB 灯效回读长度异常')
    if not 1 <= p[0] <= 8:
        raise ValueError(f'RGB 预设号 {p[0]} 越界')
    if p[3] > 100:
        raise ValueError(f'RGB 亮度 {p[3]} 越界')
    if p[4] not in (1, 0x0A):
        raise ValueError(f'RGB 颜色模式 0x{p[4]:02X} 非法')
    effect = {'effect': p[0], **_light(p)}
    period = strip_spec(p[0])['period_range']
    if period is not None:
        lo, _, hi = period
        if not lo <= effect['speed'] <= hi:
            raise ValueError(f"RGB 预设 {p[0]} 周期 {effect['speed']}ms 越界（应为 {lo}–{hi}ms）")
    return effect


def _rgb_preset(payload, preset):
    if len(payload) != 8 or payload[0] != preset:
        raise ValueError('RGB预设返回不匹配，未下发')
    return _rgb_effect(payload)


def _gear_light(p):
    if len(p) != 8:
        raise ValueError('档位灯回读长度异常')
    if not 1 <= p[0] <= 8 or p[1] > 3:
        raise ValueError('档位灯页号或槽位越界')
    if p[2] > 100:
        raise ValueError(f'档位灯亮度 {p[2]} 越界')
    return {'slot': p[1], 'brightness': p[2], 'speed': int.from_bytes(p[3:5], 'little'),
            'rgb': list(p[5:8])}


def _check_logo_page(p):
    if len(p) != 9:
        raise ValueError('标志灯配置长度异常，未确认页号')
    if not 1 <= p[0] <= 8:
        raise ValueError(f'标志灯配置页号 {p[0]} 越界（应为 1–8），已跳过相关查询和写入')
    group = p[1] & 3
    slot = (p[1] >> 2) & 7
    if group >= 3 or slot >= wire.DECORATIVE_GROUP_SIZES[group]:
        raise ValueError(f'标志灯配置组 {group} 或槽位 {slot} 越界，已跳过相关查询和写入')
    if p[5] > 100:
        raise ValueError(f'标志灯亮度 {p[5]} 越界（应为 0–100），已跳过相关查询和写入')


def _set_logo_period(p, speed=None):
    mode = wire.integer(p[2], 0, 4, 'mode')
    period = logo_spec(mode)['period_range']
    if period is None:
        if speed is None:
            return
        lo, hi = 0, 65535
    else:
        lo, default, hi = period
        if speed is None:
            stored = int.from_bytes(p[3:5], 'little')
            speed = stored if lo <= stored <= hi else default
    p[3:5] = wire.integer(speed, lo, hi, 'speed').to_bytes(2, 'little')


def _commit_readback(device, name, value):
    commit = getattr(device, 'commit_brb03_readback', None)
    if commit is not None:
        commit(name, value)
    else:  # PreviewCooler has no pending physical pushes.
        setattr(device, 'last_' + name, value)
        if name == 'decorative':
            device.brb03_temperature_sync = bool(value and value['group'] == 0)


def invalidate_uncertain_cache(device, action):
    field = {'fixed': 'cooling', 'curve': 'cooling', 'rgb_effect': 'rgb_effect',
             'logo_profile': 'decorative', 'decorative': 'decorative',
             'gear_light': 'gear_light', 'rgb_switch': 'rgb_on', 'switches': 'switches'}.get(action)
    if field:
        _commit_readback(device, field, None)


def _decode_snapshot(name, p):
    if name == 'cooling':
        return _cooling(p)
    if name == 'switches':
        if len(p) != 2 or any(v not in (0, 1) for v in p):
            raise ValueError('开关状态未确认')
        return {'smart_startstop': bool(p[0]), 'power_on': bool(p[1])}
    if name == 'rgb_effect':
        return _rgb_effect(p)
    if name == 'decorative':
        _check_logo_page(p)
        return _light(p, True)
    if name == 'gear_light':
        return _gear_light(p)
    label = {'rgb_on': 'RGB 开关', 'scene_lock': '场景锁',
             'fan_on': '风扇开关', 'temperature_source': '温源'}[name]
    if len(p) != 1 or p[0] not in (0, 1):
        raise ValueError(f'{label}状态未确认')
    return CURVE_TEMPERATURE_SOURCES[p[0]] if name == 'temperature_source' else bool(p[0])


def _readback_problem(name, value, wanted, reply):
    if name == 'cooling' and value['mode'] == 'unknown':
        return '散热配置回读无法解析'
    if name == 'gear_light' and reply[:2] != wanted[:2]:
        return '档位灯页号或槽位不匹配'
    if name == 'rgb_effect' and value['effect'] != wanted[0]:
        return 'RGB 预设号不匹配'
    if name == 'decorative':
        if reply[0] != wanted[0] or (reply[1] & 0x1f) != (wanted[1] & 0x1f):
            return '标志灯页号或槽位不匹配'
        if value['mode'] > 4 or value['packed'] & 0xe0 not in (0, 0x40):
            return '标志灯模式或配置高位越界'
        if value['mode']:
            lo, _, hi = logo_spec(value['mode'])['period_range']
            if not lo <= value['speed'] <= hi:
                return '标志灯周期越界'
    return ''


def _verify_readback(action, name, wanted, reply, ack_rejected):
    try:
        value = _decode_snapshot(name, reply)
    except ValueError as exc:
        if name not in ('cooling', 'rgb_effect', 'gear_light'):
            raise
        return None, False, str(exc)
    problem = _readback_problem(name, value, wanted, reply)
    if action == 'fixed':
        matches = len(reply) == 5 and reply[0] in (0, 1) and reply[1:] == wanted[1:]
    else:
        matches = reply == (wanted[1:2] if action == 'rgb_switch' else wanted)
    return value, matches and not ack_rejected and not problem, problem


_PUSH_FIELDS = {0x25: 'cooling', 0x13: 'rgb_effect', 0x11: 'rgb_on',
                0x29: 'decorative', 0x28: 'gear_light'}


def execute(device,action,values):
    if action not in ACTIONS:raise ValueError('未知控制操作')
    if not diagnostics.BRB03_LOGO_WRITES_ENABLED and action in ('logo_profile', 'decorative'):
        raise ValueError('此测试版标志灯只读；未发送设置命令')
    write_started = False
    send_logo_rev = None
    read_revisions = {}

    def superseded(field):
        return (field in read_revisions
                and device.brb03_push_revision(field) != read_revisions[field])

    def newer_logo():
        return send_logo_rev is not None and device.logo_push_revision != send_logo_rev

    def mark_uncertain(exc):
        exc.brb03_write_sent = True
        exc.uncertain_write = True
        if not newer_logo() and not superseded(name):
            invalidate_uncertain_cache(device, action)

    def query(c,*args):
        field = _PUSH_FIELDS.get(c)

        def before_query():
            if (c in (0x18, 0x28) and not write_started and superseded('decorative')
                    and (device.last_decorative or {}).get('page') != args[0]):
                raise ValueError('灯效配置页已变更或未确认，请刷新后重试')
            # Earlier queued pushes have already been applied by the session.
            if field:
                read_revisions[field] = device.brb03_push_revision(field)

        try:
            packet = wire.query(c,*args)
            if (field or c == 0x18) and hasattr(device, 'brb03_push_revision'):
                p = device.brb03_request(packet, before_send=before_query).payload
            else:
                p = device.brb03_request(packet).payload
        except Exception as exc:
            if write_started:
                mark_uncertain(exc)
            else:
                exc.brb03_write_sent = False
            raise
        if c == 0x29:
            try:
                _check_logo_page(p)
            except ValueError:
                if not superseded('decorative'):
                    _commit_readback(device, 'decorative', None)
                raise
            # 0x29 is the current group even for read-only actions. The later
            # 0x18 slot read may describe a different, inactive profile.
            if not superseded('decorative'):
                _commit_readback(device, 'decorative', _light(p, True))
            if action in ('logo_profile', 'decorative') and p[1] & 0xe0 not in (0, 0x40):
                raise ValueError('标志灯配置高位未知，仅允许读取')
        return p
    def snapshot(name, p):
        if superseded(name):
            return {name: getattr(device, 'last_' + name)}
        result = _decode_snapshot(name, p)
        _commit_readback(device, name, result)
        return {name: result}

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
        return {'ok':True,'snapshot':{'rgb_effect':_rgb_preset(p, preset)},'message':'已读取RGB预设；点击应用后生效'}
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
        if action=='read_logo':
            group=values['group'];slot=values['slot']
            if group not in (0,1,2):raise ValueError('未知LOGO配置类别')
            wire.integer(slot,0,wire.DECORATIVE_GROUP_SIZES[group]-1,'slot');p=query(0x18,current[0],group|(slot<<2))
            if len(p)!=9 or p[0]!=current[0] or p[1]&0x1f!=group|(slot<<2):raise ValueError('LOGO配置返回的类别/档位不匹配')
            return {'ok':True,'snapshot':{'logo_profile':_light(p,True)},'message':'LOGO配置已读取'}
        slot=wire.integer(values['slot'],0,3,'slot');p=query(0x28,current[0],slot)
        if len(p)!=8 or p[0]!=current[0] or p[1]!=slot:raise ValueError('档位灯配置不匹配')
        return {'ok':True,'snapshot':snapshot('gear_light', p),'message':'档位指示灯配置已读取'}
    if action=='refresh':
        device.brb03_temperature_sync = False
        data = snapshot('cooling', query(0x25))
        data.update(snapshot('switches', query(0x03)))
        warnings = []

        def optional(name, command, *args):
            try:
                p = query(command, *args)
                if command == 0x28 and tuple(p[:2]) != args:
                    raise ValueError('档位灯页号或槽位不匹配')
                if command == 0x29:
                    data[name] = device.last_decorative
                else:
                    data.update(snapshot(name, p))
            except (ConnectionError, BufferError, InterruptedError):
                raise
            except Exception as error:
                if not device._connection_live:
                    raise
                device.trace.error('refresh_light', error, command=f'0x{command:02X}', field=name)
                warnings.append(f'0x{command:02X} {error or type(error).__name__}')

        optional('rgb_effect', 0x13)
        optional('decorative', 0x29)
        optional('rgb_on', 0x11, 0)
        # Each request harvests intervening pushes before returning. Use
        # the latest page/gear and never reapply the earlier 0x29 sync flag.
        gear = (device.last_cooling or {}).get('level')
        page = (device.last_decorative or {}).get('page')
        if 'decorative' in data and page is not None and gear in (1, 2, 3, 4):
            optional('gear_light', 0x28, page, gear - 1)
            if page != (device.last_decorative or {}).get('page') or gear != (device.last_cooling or {}).get('level'):
                data.pop('gear_light', None)
        if 'decorative' in data and device.last_decorative is None:
            data.pop('decorative')
            warnings.append('标志灯配置未收全，请刷新后重试')
        for field in data:
            data[field] = getattr(device, 'last_' + field)
        message = '当前配置已读取；转速读数以心跳为准'
        if warnings:
            message = '风扇配置已读取，灯效配置部分读取异常：' + '，'.join(warnings)
        return {'ok':True,'verified':False,'snapshot':data,'message':message}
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
        _rgb_preset(p, preset)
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
        if 'speed' in values and values['speed'] is not None:
            lo, _, hi = spec['period_range'] or (0, 0, 65535)
            p[1:3] = wire.integer(int(values['speed']), lo, hi, 'speed').to_bytes(2, 'little')
        p[5:8]=wire._rgb(values['rgb'])
        packet=wire.build(0x12,p);verify=(0x13,());name='rgb_effect'
    elif action=='logo_profile':
        current=query(0x29);group=values['group'];slot=values['slot']
        if group not in (0,1,2):raise ValueError('未知LOGO配置类别')
        wire.integer(slot,0,wire.DECORATIVE_GROUP_SIZES[group]-1,'slot');p=bytearray(query(0x18,current[0],group|(slot<<2)))
        if len(p)!=9 or p[0]!=current[0] or p[1]&0x1f!=group|(slot<<2):raise ValueError('LOGO配置不匹配，未下发')
        mode = wire.integer(values['mode'], 0, 4, 'mode')
        p[2] = mode
        _set_logo_period(p, values.get('speed'))
        p[5]=wire.integer(values['brightness'],0,100,'brightness');p[6:9]=wire._rgb(values['rgb'])
        packet=wire.build(0x17,p);verify=(0x18,(p[0],p[1]&0x1f));name='decorative'
    elif action=='decorative':
        p=bytearray(query(0x29))
        _set_logo_period(p)
        p[5]=wire.integer(values['brightness'],0,100,'brightness');p[6:9]=wire._rgb(values['rgb'])
        packet=wire.build(0x17,p);verify=(0x18,(p[0],p[1]&0x1f));name='decorative'
    else:
        current=query(0x29)
        slot=wire.integer(values['slot'],0,3,'slot');p=bytearray(query(0x28,current[0],slot))
        if len(p)!=8 or p[0]!=current[0] or p[1]!=slot:raise ValueError('档位灯页或槽位不匹配，未下发')
        p[2]=wire.integer(values['brightness'],0,100,'brightness');p[5:8]=wire._rgb(values['rgb'])
        if slot==3 and 'speed' in values and values['speed'] is not None:
            p[3:5]=wire.integer(int(values['speed']),0,65535,'speed').to_bytes(2,'little')
        packet=wire.build(0x19,p);verify=(0x28,(p[0],slot));name='gear_light'
    wanted = wire.parse(packet).payload
    # A prequery belongs to the old state. Only pushes after the write or
    # its verification query can supersede the new readback.
    read_revisions.clear()

    def check_page():
        nonlocal send_logo_rev
        target_page = wanted[0]
        page = (device.last_decorative or {}).get('page')
        if page != target_page:
            raise ValueError(f'灯效配置页已从 {target_page} 切换至 {page}，未发送，请刷新后重试')
        if name == 'decorative':
            send_logo_rev = device.logo_push_revision

    try:
        if name in ('decorative', 'gear_light') and hasattr(device, 'logo_push_revision'):
            ack = device.brb03_request(packet, allow_control=True, before_send=check_page)
        else:
            ack = device.brb03_request(packet, allow_control=True)
    except Exception as exc:
        if getattr(exc, 'brb03_write_sent', not isinstance(exc, ValueError)):
            mark_uncertain(exc)
        raise
    ack_rejected = (len(ack.payload) == 1 and ack.payload[0] == 1)
    write_started = True
    reply = query(verify[0], *verify[1])
    try:
        value, verified, problem = _verify_readback(action, name, wanted, reply, ack_rejected)
    except ValueError as exc:
        mark_uncertain(exc)
        raise
    data = {}
    state_changed = superseded(name) or newer_logo()
    if state_changed:
        # A reply documents the write. Only the newer state may populate the
        # snapshot, and losing that state must not cause a scene to write again.
        latest = getattr(device, 'last_' + name)
        if latest is None:
            verified = False
            problem = problem or '回读后设备状态已失效，请刷新确认'
        else:
            data[name] = latest
            if not verified:
                problem = problem or '回读后设备状态已变更，请刷新确认'
    elif problem:
        invalidate_uncertain_cache(device, action)
    elif name == 'decorative' and not verified:
        # A rejected or unverified slot cannot select a group.
        data[name] = device.last_decorative
    else:
        if name not in ('scene_lock', 'fan_on', 'temperature_source'):
            _commit_readback(device, name, value)
        data[name] = value
    uncertain_write = bool(problem)
    evidence = {}
    if action == 'curve':
        requested_source = CURVE_TEMPERATURE_SOURCES[source]
        observed_source = (value or {}).get('temperature_source')
        evidence = dict(requested_temperature_source=requested_source,
                        readback_temperature_source=observed_source)
    if problem:
        prefix = '设备固件拒绝参数（ACK=0x01），' if ack_rejected else ''
        message = f'{prefix}{problem}，未覆盖界面状态；未重复发送，请保留诊断报告'
    elif ack_rejected:
        message = '设备固件拒绝参数（ACK=0x01），配置未生效；请保留诊断报告'
    else:
        message = '配置回读一致' if verified else '收到应答，但配置回读不一致；未重复发送，请保留诊断报告'
    if state_changed and verified:
        message = '配置回读一致，已同步随后收到的设备状态'
    elif action == 'curve' and not problem:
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
                       uncertain_write=uncertain_write,
                       requested=wanted.hex(' '), readback=reply.hex(' '), ack=ack.payload.hex(' '),
                       **evidence)
    return {'ok':verified,'verified':verified,'uncertain_write':uncertain_write,'snapshot':data,'ack':ack.raw.hex(' '),
            'readback':reply.hex(' '),'message':message}


def temperature_packet(cpu,gpu):
    import math
    entries=[]
    for tag,value in ((0,cpu),(1,gpu)):
        if isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and 0<=value<=100:
            entries.append((tag,round(value)))
    return wire.system_info(entries) if entries else None
