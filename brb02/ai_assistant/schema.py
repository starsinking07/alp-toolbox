# -*- coding: utf-8 -*-
"""Tool schemas, whitelisted config keys, and proposal data structures."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import uuid

from brb02.brb03_protocol import MAX_RPM, MIN_RPM
from brb02.device_models import model_info

MUTEX_MODE_KEYS = (
    'curve_enabled',
    'brb02_onboard_curve_enabled',
    'button_follow_enabled',
    'tec_auto_enabled',
)

ONBOARD_CURVE_KEYS = (
    'brb02_onboard_curve',
    'brb02_onboard_curve_source',
    'brb02_onboard_curve_enabled',
    'brb02_onboard_curve_level',
)

BRB02_ONLY_KEYS = frozenset({
    'curve_enabled',
    'curve',
    'curve_source',
    'curve_active',
    'save_curve_profile_name',
    'brb02_smart_engine',
    'button_follow_enabled',
    'tec_auto_enabled',
    'screen_mode',
    'sleep_rgb_off',
})

BRB03_ONLY_KEYS = frozenset({
    'brb03_default_curve',
    'brb03_default_curve_source',
    'brb03_curve_temperature',
    'brb03_fixed_presets',
})

COMMON_CONFIG_KEYS = frozenset({
    'start_stop_enabled',
    'start_stop_off_below',
    'start_stop_on_above',
    'temp_wall_enabled',
    'temp_wall_temp',
    'gpu_read_mode',
    'sleep_quiet_enabled',
    'dark',
    'appearance_accent',
    'appearance_card_style',
    'appearance_theme_id',
})

FIELD_LABELS = {
    'curve_enabled': '主机 19 点智能曲线',
    'curve_source': '主机曲线温控源',
    'curve': '主机 19 点曲线锚点',
    'curve_active': '当前主机曲线方案',
    'brb02_smart_engine': 'BRB02 智能变频引擎',
    'brb02_onboard_curve_enabled': 'BRB02 板载四点曲线',
    'brb02_onboard_curve': 'BRB02 板载四点锚点',
    'brb02_onboard_curve_source': '板载曲线温控源',
    'button_follow_enabled': '物理按键跟随',
    'tec_auto_enabled': '档位自动切换',
    'start_stop_enabled': '智能启停',
    'start_stop_off_below': '停转温度阈值',
    'start_stop_on_above': '恢复温度阈值',
    'temp_wall_enabled': '温度墙保护',
    'temp_wall_temp': '温度墙触发阈值',
    'gpu_read_mode': '独显读温策略',
    'sleep_quiet_enabled': '睡眠静音保护',
    'sleep_rgb_off': '睡眠关灯',
    'dark': '深色模式',
    'appearance_accent': '主题强调色',
    'appearance_card_style': '卡片材质',
    'appearance_theme_id': '当前主题包',
    'brb03_default_curve': 'BRB03 默认四点曲线',
    'brb03_default_curve_source': 'BRB03 曲线温控源',
    'brb03_curve_temperature': 'BRB03 主机喂温',
    'brb03_fixed_presets': 'BRB03 固定转速预设',
    'rgb_on': '灯效总开关',
    'scene_enabled': '情景联动总开关',
}

TOOL_DEFINITIONS: list[dict] = [
    {
        'type': 'function',
        'function': {
            'name': 'propose_config_change',
            'description': '生成工具箱配置、温控曲线或基础外观的修改提案（须经用户确认才会应用）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'summary': {'type': 'string', 'description': '一句话中文说明本次修改目的'},
                    'changes': {
                        'type': 'object',
                        'description': '白名单配置键值对，如 curve_enabled, curve, curve_source, start_stop_enabled, temp_wall_enabled, temp_wall_temp, gpu_read_mode, dark, appearance_card_style, appearance_accent, brb03_default_curve 等。固定转速和 BRB02 板载曲线相关项只读，请引导用户在曲线页手动应用。',
                    },
                },
                'required': ['summary', 'changes'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'propose_lighting_change',
            'description': '生成设备灯效开关或灯带模式/亮度/速度/颜色的修改提案（须经用户确认才会应用）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'summary': {'type': 'string', 'description': '一句话中文说明灯效修改目的'},
                    'rgb_on': {'type': 'boolean', 'description': '是否开启灯效'},
                    'mode': {'type': 'integer', 'description': '灯带模式 1..8'},
                    'brightness': {'type': 'integer', 'description': '亮度 0..100'},
                    'speed': {'type': 'integer', 'description': '速度 0..100'},
                    'color_mode': {'type': 'integer', 'description': '颜色模式 0=单色 1=多色'},
                    'rgb': {'description': 'RGB 颜色，[r,g,b] 数组或 #RRGGBB 字符串'},
                },
                'required': ['summary'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'propose_scene_change',
            'description': '生成情景联动开关或 1..4 号情景槽位的修改提案（须经用户确认才会应用）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'summary': {'type': 'string'},
                    'scene_enabled': {'type': 'boolean'},
                    'slot': {'type': 'integer', 'description': '槽位编号 1..4'},
                    'name': {'type': 'string'},
                    'enabled': {'type': 'boolean'},
                    'rpm': {'type': 'integer', 'description': '0=不改，BRB02 为 1000..4800，BRB03 为 1200..4000，受设备上限约束'},
                    'scheme': {'type': 'string'},
                    'light_mode': {'type': 'integer', 'description': '-1=不改，或 1..8'},
                    'processes': {'type': 'array', 'items': {'type': 'string'}},
                },
                'required': ['summary'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'propose_theme_pack',
            'description': '生成符合 alp-theme/v1 规范的声明式外观主题包并等待用户确认热加载。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'summary': {'type': 'string'},
                    'id': {'type': 'string'},
                    'name': {'type': 'string'},
                    'base': {'type': 'string', 'enum': ['light', 'dark']},
                    'card_style': {'type': 'string', 'enum': ['solid', 'soft', 'liquid']},
                    'description': {'type': 'string'},
                    'author': {'type': 'string'},
                    'palette': {'type': 'object'},
                    'chart': {'type': 'object'},
                },
                'required': ['summary', 'id', 'name', 'base', 'card_style', 'palette'],
            },
        },
    },
]


@dataclass
class DiffRow:
    label: str
    before: str
    after: str


@dataclass
class ChangeProposal:
    proposal_id: str
    kind: str                   # config | lighting | scene | theme
    title: str
    summary: str
    diffs: list[DiffRow] = field(default_factory=list)
    payload: dict = field(default_factory=dict)
    preview_colors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ''
    status: str = 'pending'     # pending | applied | rejected | undone | invalid
    rollback_snapshot: dict | None = None
    target_model: str = ''
    target_identity: tuple = field(default_factory=tuple, repr=False)
    busy: bool = False
    uncertain: bool = False


def fmt_value(value) -> str:
    if isinstance(value, bool):
        return '开启' if value else '关闭'
    if value is None or value == '':
        return '默认 / 未设置'
    if isinstance(value, list):
        if value and all(isinstance(pt, (list, tuple)) and len(pt) == 2 for pt in value):
            return ' → '.join(f'{pt[0]}°C:{pt[1]}RPM' for pt in value)
        return ', '.join(str(x) for x in value) if value else '无'
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def invalid_proposal(kind: str, title: str, summary: str, error: str) -> ChangeProposal:
    return ChangeProposal(
        proposal_id=uuid.uuid4().hex[:10],
        kind=kind,
        title=title,
        summary=summary or title,
        error=error,
        status='invalid',
    )


def device_identity(worker) -> tuple:
    device = getattr(worker, 'device', None)
    return (id(device), id(getattr(device, '_session', None)), id(getattr(device, '_t', None)),
            getattr(worker, '_engine_session', None),
            getattr(worker, '_connection_epoch', None), getattr(device, 'model_id', None),
            getattr(worker, '_lcd_generation', None) if getattr(device, 'connected', False) else None,
            *(getattr(device, k, None) for k in (
                'connected', 'conn_type', 'serial', 'serial_number', 'device_id',
                'ble_address', 'address', 'session_id', 'connection_generation')))


def rpm_limit(device):
    maximum = model_info(device)['max_rpm']
    limits = (maximum, getattr(device, 'max_rpm', None), getattr(device, 'MAX_RPM', None))
    return min(limit for limit in limits if limit is not None)


def brb03_rpm(value, limit, *, scene=False):
    rpm = float(value)
    if scene and rpm == 0 and not isinstance(value, bool):
        return 0
    limit = min(MAX_RPM, limit)
    if not rpm.is_integer() or not MIN_RPM <= rpm <= limit:
        raise ValueError(f'BRB03 转速须为 {MIN_RPM}–{limit} RPM')
    return int(rpm)


def validate_target(proposal, worker, *, updates=None, slot=None, main=None, presets=None):
    device = getattr(worker, 'device', None)
    info = model_info(device)
    model = info['model']
    if proposal.target_model != model or proposal.target_identity != device_identity(worker):
        raise ValueError('设备机型、身份或连接会话已变化，请重新生成提案')
    allowed = COMMON_CONFIG_KEYS
    if model == 'BRB02':
        allowed |= BRB02_ONLY_KEYS
    elif model == 'BRB03':
        allowed |= BRB03_ONLY_KEYS
    if updates is None:
        updates = proposal.payload.get('updates', {})
    if slot is None:
        slot = proposal.payload.get('slot_fields', proposal.payload.get('slot_data', {}))
    if set(updates) - allowed or (proposal.payload.get('save_curve_profile_name') and model != 'BRB02'):
        raise ValueError('当前机型不支持这些配置项，请确认设备')
    if not model and proposal.kind in ('scene', 'lighting'):
        raise ValueError('未识别设备机型，请先连接设备')
    if proposal.kind == 'lighting' and not (info['capabilities']['rgb'] and getattr(device, 'connected', False)):
        raise ValueError('请先连接支持灯效的设备并读取灯效')
    if presets is None:
        presets = proposal.payload.get('preset_fields', {})
    if presets and (model != 'BRB03' or set(presets) - {'1', '2', '3'}):
        raise ValueError('固定档位仅支持 BRB03 的 1 / 2 / 3 档')
    limit = rpm_limit(device)
    speeds = []
    if 'rpm' in slot and slot['rpm'] != 0:
        speeds.append(slot['rpm'])
    speeds.extend(presets.values())
    speeds.extend(updates.get('brb03_fixed_presets', {}).values())
    for key in ('curve', 'brb03_default_curve'):
        speeds.extend(point[1] for point in updates.get(key, []))
    for rpm in speeds:
        if model == 'BRB03':
            brb03_rpm(rpm, limit)
        elif not 0 <= rpm <= limit:
            raise ValueError(f'{model} 转速上限为 {limit} RPM')
