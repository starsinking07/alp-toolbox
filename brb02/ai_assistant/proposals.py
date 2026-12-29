# -*- coding: utf-8 -*-
"""Pure, read-only validation of AI tool calls into reviewable ChangeProposals."""
from __future__ import annotations

from copy import deepcopy
import math
import uuid

from brb02.brb03_profiles import normalize_brb03_fixed_presets, normalize_brb03_points, normalize_brb03_source
from brb02.config import valid_theme_id
from brb02.device_models import model_info
from brb02.gui.theme_store import CARD_STYLES, ThemeStore
from brb02 import protocol
from brb02.lighting_specs import (
    STRIP_PRESET_SPECS,
    period_to_slider,
    slider_to_period,
    strip_spec,
)

from .client import AiToolCall
from .storage import AiSettingsStore, contains_secret, redact_secrets
from .context import current_lighting
from .theme_proposal import _build_theme_proposal, _contrast_ratio, check_new_theme
from .schema import (
    BRB02_ONLY_KEYS,
    BRB03_ONLY_KEYS,
    COMMON_CONFIG_KEYS,
    FIELD_LABELS,
    MUTEX_MODE_KEYS,
    ChangeProposal,
    DiffRow,
    brb03_rpm, rpm_limit, fmt_value,
    invalid_proposal, device_identity, validate_target,
)


def _validate_host_curve(points) -> list[list[int]]:
    if not isinstance(points, (list, tuple)) or not 2 <= len(points) <= 19:
        raise ValueError('主机曲线需要 2–19 个 [温度, 转速] 锚点')
    cleaned: list[list[int]] = []
    for pt in points:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2 or any(isinstance(v, bool) for v in pt):
            raise ValueError('每个曲线锚点须为 [温度, 转速]')
        t, rpm = int(round(float(pt[0]))), int(round(float(pt[1])))
        if not 0 <= t <= 110 or not 0 <= rpm <= 4800:
            raise ValueError('温度须在 0–110°C，转速须在 0–4800 RPM')
        if cleaned and (t <= cleaned[-1][0] or rpm < cleaned[-1][1]):
            raise ValueError('曲线温度须严格递增，转速须非递减')
        cleaned.append([t, rpm])
    return cleaned


def _parse_rgb(raw) -> list[int]:
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith('#') and len(s) == 7:
            return [int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16)]
    if isinstance(raw, (list, tuple)) and len(raw) == 3 and not any(isinstance(c, bool) for c in raw):
        vals = [int(round(float(c))) for c in raw]
        if all(0 <= c <= 255 for c in vals):
            return vals
    raise ValueError('RGB 颜色须为 [r,g,b] (0..255) 或 #RRGGBB')


def _int_temp(val, lo: int, hi: int, label: str) -> float:
    if isinstance(val, bool):
        raise ValueError(f'{label}须在 {lo}–{hi}°C')
    raw = float(val)
    if not math.isfinite(raw) or not lo <= raw <= hi:
        raise ValueError(f'{label}须在 {lo}–{hi}°C')
    return float(int(round(raw)))


def _validate_config_entry(key: str, val, model, limit):
    if key in ('curve_enabled', 'button_follow_enabled',
               'tec_auto_enabled', 'start_stop_enabled', 'temp_wall_enabled',
               'sleep_quiet_enabled', 'sleep_rgb_off', 'dark', 'brb03_curve_temperature'):
        return bool(val)
    if key == 'curve_source':
        s = str(val).strip().lower()
        if s not in ('auto', 'cpu', 'gpu'):
            raise ValueError('curve_source 须为 auto / cpu / gpu')
        return s
    if key == 'curve':
        return _validate_host_curve(val)
    if key == 'curve_active':
        return str(val or '默认').strip() or '默认'
    if key == 'brb02_smart_engine':
        s = str(val).strip().lower()
        if s not in ('host', 'onboard'):
            raise ValueError('brb02_smart_engine 须为 host / onboard')
        return s
    if key == 'start_stop_off_below':
        return _int_temp(val, 30, 80, '停转温度')
    if key == 'start_stop_on_above':
        return _int_temp(val, 35, 90, '恢复温度')
    if key == 'temp_wall_temp':
        return _int_temp(val, 70, 100, '温度墙')
    if key == 'gpu_read_mode':
        s = str(val).strip().lower()
        if s not in ('auto', 'always', 'never'):
            raise ValueError('gpu_read_mode 须为 auto / always / never')
        return s
    if key == 'appearance_accent':
        s = str(val).strip().lower()
        if s not in ('default', 'blue', 'teal', 'violet', 'orange'):
            raise ValueError('appearance_accent 须为 default/blue/teal/violet/orange')
        return s
    if key == 'appearance_card_style':
        s = str(val).strip().lower()
        if s not in CARD_STYLES:
            raise ValueError('appearance_card_style 须为 solid / soft / liquid')
        return s
    if key == 'appearance_theme_id':
        s = str(val or '').strip()
        if s and not valid_theme_id(s):
            raise ValueError('appearance_theme_id 格式无效')
        return s
    if key == 'screen_mode':
        s = str(val).strip().lower()
        if s not in ('card', 'custom'):
            raise ValueError('screen_mode 须为 card / custom')
        return s
    if key == 'brb03_default_curve':
        pts = [[int(round(float(p[0]))), brb03_rpm(p[1], limit)] for p in val]
        if len(pts) != 4:
            raise ValueError('BRB03 曲线须为 4 个锚点')
        return normalize_brb03_points(pts)
    if key == 'brb03_default_curve_source':
        return normalize_brb03_source(val)
    if key == 'brb03_fixed_presets':
        if not isinstance(val, dict):
            raise ValueError('brb03_fixed_presets 须为字典')
        presets = {}
        for gear, rpm in val.items():
            if gear not in ('1', '2', '3'):
                raise ValueError('BRB03 固定档位须为 1 / 2 / 3')
            presets[gear] = brb03_rpm(rpm, limit)
        return presets
    raise ValueError(f'不支持的配置项: {key}')


def _build_config_proposal(args: dict, cfg, model: str, limit) -> ChangeProposal:
    summary = str(args.get('summary') or '修改工具箱配置').strip()
    raw_changes = args.get('changes')
    if not isinstance(raw_changes, dict) or not raw_changes:
        return invalid_proposal('config', '配置修改提案', summary, '未提供任何可修改的配置项')

    is_brb03 = (model == 'BRB03')
    blocked_brb03 = sorted(
        k for k in raw_changes
        if is_brb03 and (k in BRB02_ONLY_KEYS or k.startswith(('screen_', 'brb02_', 'button_', 'tec_')))
    )
    if blocked_brb03:
        return invalid_proposal(
            'config', '配置修改提案（机型不兼容）', summary,
            f'当前机型为 BRB03 标准版（无屏幕/无扩展坞/无 BRB02 专属控制），已拦截不支持的参数：{", ".join(blocked_brb03)}',
        )
    blocked_brb02 = sorted(k for k in raw_changes if not is_brb03 and k in BRB03_ONLY_KEYS)
    if blocked_brb02:
        return invalid_proposal(
            'config', '配置修改提案（机型不兼容）', summary,
            f'当前机型为 BRB02 Pro，已拦截 BRB03 专属参数：{", ".join(blocked_brb02)}',
        )

    allowed = COMMON_CONFIG_KEYS | (BRB03_ONLY_KEYS if is_brb03 else BRB02_ONLY_KEYS)
    unknown = sorted(k for k in raw_changes if k not in allowed)
    if unknown:
        return invalid_proposal(
            'config', '配置修改提案（含未授权字段）', summary,
            f'以下字段不在 AI 白名单内，已拦截：{", ".join(unknown)}',
        )

    updates: dict = {}
    warnings: list[str] = []
    profile_save_name = ''
    try:
        for key, val in raw_changes.items():
            if key == 'save_curve_profile_name':
                profile_save_name = str(val or '').strip()[:40]
                continue
            updates[key] = _validate_config_entry(key, val, model, limit)
            if (key in ('start_stop_off_below', 'start_stop_on_above', 'temp_wall_temp')
                    and abs(float(val) - updates[key]) > 1e-6):
                warnings.append(f'{FIELD_LABELS.get(key, key)}已按界面整数精度取整为 {int(updates[key])}°C。')
        expected_profile = None
        active = updates.get('curve_active', '默认')
        if profile_save_name == '默认':
            raise ValueError('不能覆盖默认曲线方案')
        if profile_save_name and 'curve' not in updates:
            raise ValueError('另存曲线方案须同时提供曲线锚点')
        if active != '默认' and active != profile_save_name:
            if active not in cfg.curve_profiles:
                raise ValueError('目标曲线方案不存在，请重新选择')
            expected_profile = deepcopy(cfg.curve_profiles[active])
            points = _validate_host_curve(expected_profile)
            if updates.setdefault('curve', points) != points:
                raise ValueError('曲线锚点与所选方案不一致')
        if profile_save_name:
            updates['curve_active'] = profile_save_name
        elif 'curve' in updates and 'curve_active' not in updates and getattr(cfg, 'curve_active', '默认') != '默认':
            updates['curve_active'] = '默认'
    except (TypeError, ValueError) as exc:
        return invalid_proposal('config', '配置修改提案（参数无效）', summary, str(exc))

    eff_off = updates.get('start_stop_off_below', getattr(cfg, 'start_stop_off_below', 45.0))
    eff_on = updates.get('start_stop_on_above', getattr(cfg, 'start_stop_on_above', 50.0))
    if eff_on < eff_off + 2.0:
        updates['start_stop_on_above'] = float(min(90, math.ceil(eff_off) + 5))
        warnings.append('恢复温度须至少高于停转温度 2°C，已自动拉大滞回区间。')

    eff_gpu = updates.get('gpu_read_mode', getattr(cfg, 'gpu_read_mode', 'auto'))
    eff_src = updates.get('curve_source', getattr(cfg, 'curve_source', 'auto'))
    if model == 'BRB02' and eff_gpu == 'never' and eff_src == 'gpu':
        updates['curve_source'] = 'cpu'
        warnings.append('独显读温已设为 never，温控源已自动回退为 CPU。')

    if 'brb02_smart_engine' in updates:
        eff_curve = updates.get('curve_enabled', getattr(cfg, 'curve_enabled', False))
        eff_onboard = getattr(cfg, 'brb02_onboard_curve_enabled', False)
        if (eff_curve and updates['brb02_smart_engine'] != 'host') or (eff_onboard and updates['brb02_smart_engine'] != 'onboard'):
            return invalid_proposal('config', '配置修改提案', summary, '智能曲线运行中不可单独切换底层引擎，请先关闭当前曲线')
    enabled = next((k for k in MUTEX_MODE_KEYS if updates.get(k)), None)
    guards = {}
    if 'brb02_smart_engine' in updates:
        guards.setdefault('brb02_onboard_curve_enabled', bool(getattr(cfg, 'brb02_onboard_curve_enabled', False)))
        if 'curve_enabled' not in updates:
            guards.setdefault('curve_enabled', bool(getattr(cfg, 'curve_enabled', False)))
    if enabled:
        if getattr(cfg, 'brb02_onboard_curve_enabled', False):
            return invalid_proposal(
                'config', '配置修改提案', summary,
                '当前正在使用 BRB02 板载曲线，请先在曲线页手动关闭板载曲线后再切换控制模式',
            )
        if enabled == 'curve_enabled':
            updates.setdefault('brb02_smart_engine', 'host')
        for key in MUTEX_MODE_KEYS:
            if key != enabled:
                if key == 'brb02_onboard_curve_enabled':
                    guards[key] = False
                    continue
                updates[key] = False
                if not getattr(cfg, key):
                    guards[key] = False

    payload = {'guard_values': guards, 'save_curve_profile_name': profile_save_name}
    diffs = []
    requested = updates.pop('brb03_fixed_presets', {})
    if requested:
        old = normalize_brb03_fixed_presets(cfg.brb03_fixed_presets)
        changed = {k: v for k, v in requested.items() if old[k] != v}
        if changed:
            payload.update(preset_fields=changed, preset_before={k: old[k] for k in changed})
            diffs.extend(DiffRow(f'BRB03 固定转速 {k} 档', fmt_value(old[k]), fmt_value(v))
                         for k, v in changed.items())
    if expected_profile is not None:
        payload.update(expected_profile=expected_profile, expected_profile_name=active)
    switching = 'curve_active' in updates and updates['curve_active'] != cfg.curve_active
    if switching:
        updates.setdefault('curve', deepcopy(cfg.curve))
    for key, value in list(updates.items()):
        old = getattr(cfg, key)
        if old != value:
            diffs.append(DiffRow(FIELD_LABELS.get(key, key), fmt_value(old), fmt_value(value)))
        elif key != 'curve' or not (profile_save_name or switching):
            del updates[key]
            if ((key == 'brb02_smart_engine' and enabled)
                    or (key == 'curve_active' and (profile_save_name or expected_profile))):
                guards[key] = old
    for left, right in (('start_stop_off_below', 'start_stop_on_above'), ('start_stop_on_above', 'start_stop_off_below'),
                        ('gpu_read_mode', 'curve_source'), ('curve_source', 'gpu_read_mode')):
        if left in updates and right not in updates:
            guards.setdefault(right, getattr(cfg, right))
    if 'curve' in updates and 'curve_active' not in updates:
        guards.setdefault('curve_active', cfg.curve_active)
    payload.update(updates=updates, before_values=deepcopy({k: getattr(cfg, k) for k in updates}))
    if profile_save_name:
        exists = profile_save_name in cfg.curve_profiles
        payload['save_profile_before'] = (exists, deepcopy(cfg.curve_profiles.get(profile_save_name)))
        diffs.append(DiffRow('覆盖曲线方案' if exists else '另存曲线方案', '—', profile_save_name))
    if not diffs:
        return invalid_proposal('config', '配置修改提案', summary, '提议的值与当前配置完全一致，无需改动')

    return ChangeProposal(
        proposal_id=uuid.uuid4().hex[:10],
        kind='config',
        title='配置与温控修改提案',
        summary=summary,
        diffs=diffs,
        payload=payload,
        warnings=warnings,
    )


def _build_lighting_proposal(args: dict, cfg, worker) -> ChangeProposal:
    summary = str(args.get('summary') or '修改设备灯效').strip()
    cur_rgb_on, cached = current_lighting(worker, cfg)
    if args.get('rgb_on') is not None and cur_rgb_on is None:
        return invalid_proposal('lighting', '灯效调整', summary, '请先读取设备灯效开关')
    if not cached and any(args.get(k) is not None for k in ('mode', 'brightness', 'speed', 'color_mode', 'rgb')):
        return invalid_proposal('lighting', '灯效调整', summary, '缺少可信灯效缓存，请先读取当前灯带参数')

    payload: dict = {}
    diffs: list[DiffRow] = []
    try:
        if 'rgb_on' in args and args['rgb_on'] is not None:
            new_on = bool(args['rgb_on'])
            if new_on != cur_rgb_on:
                payload['rgb_on'] = new_on
                payload['before_rgb_on'] = cur_rgb_on
                diffs.append(DiffRow('灯效总开关', fmt_value(cur_rgb_on), fmt_value(new_on)))

        if any(args.get(k) is not None for k in ('mode', 'brightness', 'speed', 'color_mode', 'rgb')):
            cur_mode = cached['mode'] & 0x0F
            cur_bright, cur_speed_ms = cached['brightness'], cached['speed']
            cur_speed_pct = period_to_slider(cur_speed_ms, strip_spec(cur_mode).get('period_range'))
            cur_cmode, cur_rgb = cached['color_mode'], cached['rgb']
            new_mode = int(args.get('mode', cur_mode))
            if new_mode not in STRIP_PRESET_SPECS:
                raise ValueError('灯带模式须为 1..8')
            spec = strip_spec(new_mode)
            new_bright = max(0, min(100, int(round(float(args.get('brightness', cur_bright))))))
            new_speed_pct = max(0, min(100, int(round(float(args.get('speed', cur_speed_pct))))))
            new_speed_ms = slider_to_period(new_speed_pct, spec.get('period_range'), default=3000)
            raw_cmode = args.get('color_mode')
            if spec.get('force_single_color') or not spec.get('supports_color_mode'):
                new_cmode = protocol.RGB_COLOR_SINGLE
            elif raw_cmode is None:
                new_cmode = cur_cmode if cur_cmode in (protocol.RGB_COLOR_SINGLE, protocol.RGB_COLOR_MULTI) else protocol.RGB_COLOR_SINGLE
            else:
                new_cmode = protocol.RGB_COLOR_MULTI if int(raw_cmode) == 1 else protocol.RGB_COLOR_SINGLE
            new_rgb = _parse_rgb(args['rgb']) if args.get('rgb') is not None else cur_rgb

            if new_mode == cur_mode:
                new_mode = cached['mode']
                if args.get('speed') is None:
                    new_speed_ms = cur_speed_ms
                if raw_cmode is None:
                    new_cmode = cur_cmode
            payload['before_strip'] = cached
            payload['strip'] = {
                'mode': new_mode, 'brightness': new_bright, 'speed': new_speed_ms,
                'color_mode': new_cmode, 'rgb': new_rgb,
            }
            if payload['strip'] == cached:
                payload.pop('strip')
                payload.pop('before_strip')
            else:
                old_name = STRIP_PRESET_SPECS.get(cur_mode, {}).get('name', str(cur_mode))
                diffs.append(DiffRow('灯带模式', old_name, spec['name']))
                diffs.append(DiffRow('亮度 / 速度', f'{cur_bright}% / {cur_speed_pct}%', f'{new_bright}% / {new_speed_pct}%'))
                if spec.get('supports_color_mode') and not spec.get('force_single_color') and new_cmode != cur_cmode:
                    diffs.append(DiffRow('颜色模式', '多色' if cur_cmode == protocol.RGB_COLOR_MULTI else '单色',
                                         '多色' if new_cmode == protocol.RGB_COLOR_MULTI else '单色'))
                if spec.get('supports_rgb'):
                    diffs.append(DiffRow('灯光颜色', '#{:02x}{:02x}{:02x}'.format(*cur_rgb),
                                         '#{:02x}{:02x}{:02x}'.format(*new_rgb)))
    except (TypeError, ValueError) as exc:
        return invalid_proposal('lighting', '灯效修改提案（参数无效）', summary, str(exc))

    if not payload:
        return invalid_proposal('lighting', '灯效修改提案', summary, '未检测到有效的灯效改动')

    warnings = []
    preview = [f'#{payload["strip"]["rgb"][0]:02x}{payload["strip"]["rgb"][1]:02x}{payload["strip"]["rgb"][2]:02x}'] if 'strip' in payload else []
    return ChangeProposal(
        proposal_id=uuid.uuid4().hex[:10],
        kind='lighting',
        title='灯效调整提案',
        summary=summary,
        diffs=diffs,
        payload=payload,
        preview_colors=preview,
        warnings=warnings,
    )


def _build_scene_proposal(args: dict, cfg, model, limit) -> ChangeProposal:
    summary = str(args.get('summary') or '修改情景规则').strip()
    diffs: list[DiffRow] = []
    payload: dict = {}

    if args.get('scene_enabled') is not None:
        new_en = bool(args['scene_enabled'])
        old_en = bool(getattr(cfg, 'scene_enabled', False))
        if new_en != old_en:
            payload.update(scene_enabled=new_en, scene_enabled_before=old_en)
            diffs.append(DiffRow('情景联动总开关', fmt_value(old_en), fmt_value(new_en)))

    if args.get('slot') is not None:
        try:
            slot = int(args['slot'])
            if slot not in (1, 2, 3, 4):
                raise ValueError('情景槽位须为 1..4')
            profiles = list(getattr(cfg, 'scene_profiles', []) or [])
            while len(profiles) < 4:
                profiles.append({'name': f'配置{chr(65 + len(profiles))}', 'enabled': False,
                                 'rpm': 0, 'scheme': '', 'light_mode': -1, 'processes': []})
            old_slot = dict(profiles[slot - 1])
            new_slot = dict(old_slot)
            if args.get('name') is not None:
                new_slot['name'] = str(args['name']).strip()[:30] or old_slot['name']
            if args.get('enabled') is not None:
                new_slot['enabled'] = bool(args['enabled'])
            if args.get('rpm') is not None:
                rpm = (brb03_rpm(args['rpm'], limit, scene=True) if model == 'BRB03'
                       else int(round(float(args['rpm']))))
                if rpm != 0 and not 1000 <= rpm <= 4800:
                    raise ValueError('情景转速须为 0（不改）或 1000–4800 RPM')
                new_slot['rpm'] = rpm
            if args.get('scheme') is not None:
                new_slot['scheme'] = str(args['scheme']).strip()[:40]
            if args.get('light_mode') is not None:
                lm = int(args['light_mode'])
                if lm != -1 and lm not in STRIP_PRESET_SPECS:
                    raise ValueError('情景灯效模式须为 -1（不改）或 1..8')
                new_slot['light_mode'] = lm
            if args.get('processes') is not None:
                if not isinstance(args['processes'], list):
                    raise ValueError('processes 须为进程名字符串数组')
                new_slot['processes'] = list(dict.fromkeys(str(p).strip() for p in args['processes'] if str(p).strip()))[:16]
            fields = {k: v for k, v in new_slot.items() if old_slot.get(k) != v}
            if fields:
                payload.update(slot=slot, slot_fields=fields,
                               slot_before=deepcopy({k: old_slot.get(k) for k in fields}))
            for key, label in (('name', '名称'), ('enabled', '启用'), ('rpm', '固定转速'),
                               ('scheme', '曲线方案'), ('light_mode', '灯效模式'), ('processes', '进程列表')):
                if old_slot.get(key) != new_slot.get(key):
                    diffs.append(DiffRow(f'槽位{slot} {label}', fmt_value(old_slot.get(key)), fmt_value(new_slot.get(key))))
        except (TypeError, ValueError) as exc:
            return invalid_proposal('scene', '情景规则提案（参数无效）', summary, str(exc))

    if not diffs:
        return invalid_proposal('scene', '情景规则提案', summary, '未检测到情景配置改动')
    return ChangeProposal(
        proposal_id=uuid.uuid4().hex[:10],
        kind='scene',
        title='情景规则修改提案',
        summary=summary,
        diffs=diffs,
        payload=payload,
    )


def build_proposal(tool_call: AiToolCall, cfg, worker, *, theme_store=None, extra_secrets=(), main=None) -> ChangeProposal:
    secrets = (*extra_secrets, *AiSettingsStore().all_secrets())
    device = getattr(worker, 'device', None)
    model = model_info(device)['model']
    identity = device_identity(worker)
    args = dict(tool_call.arguments) if isinstance(tool_call.arguments, dict) else {}
    summary = redact_secrets(args.pop('summary', ''), secrets)
    if tool_call.parse_error:
        return invalid_proposal('config', '提案解析失败', summary, redact_secrets(tool_call.parse_error, secrets))
    if contains_secret(args, secrets):
        return invalid_proposal('config', '参数已拦截', summary, '禁止把密钥写入配置或主题')
    args['summary'] = summary
    try:
        if tool_call.name == 'propose_config_change':
            prop = _build_config_proposal(args, cfg, model, rpm_limit(device))
        elif tool_call.name == 'propose_lighting_change':
            prop = _build_lighting_proposal(args, cfg, worker)
        elif tool_call.name == 'propose_scene_change':
            prop = _build_scene_proposal(args, cfg, model, rpm_limit(device))
        elif tool_call.name == 'propose_theme_pack':
            prop = _build_theme_proposal(args, cfg)
            if prop.status == 'pending':
                check_new_theme(theme_store or ThemeStore(), prop.payload['theme_id'])
        else:
            raise ValueError('工具不在白名单内')
        prop.target_model, prop.target_identity = model, identity
        if prop.status == 'pending':
            validate_target(prop, worker, main=main)
            if contains_secret(prop.payload, secrets):
                raise ValueError('提案含密钥，已拒绝写入')
        prop.error = redact_secrets(prop.error, secrets)
        for row in prop.diffs:
            row.before = redact_secrets(row.before, secrets)
            row.after = redact_secrets(row.after, secrets)
        return prop
    except (ValueError, TypeError, IndexError, KeyError, OSError, OverflowError) as exc:
        return invalid_proposal('config', '提案已拦截', summary, redact_secrets(str(exc), secrets))
