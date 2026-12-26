# -*- coding: utf-8 -*-
"""Read-only toolbox knowledge base and privacy-redacted telemetry/config context."""
from __future__ import annotations

import json
import re
from typing import Iterable

from brb02.device_models import model_info
from brb02.diagnostics import APP_VERSION, BUILD_LABEL
from brb02.lighting_specs import STRIP_PRESET_SPECS
from brb02.logbuf import LOGBUF

from .schema import device_identity
from .storage import redact_secrets

_MAC_RE = re.compile(r'\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b')
_WIN_USER_PATH_RE = re.compile(r'([A-Za-z]:\\Users\\)([^\\/:*?"<>|\r\n]+)')
_POSIX_USER_PATH_RE = re.compile(r'([A-Za-z]:/Users/)([^/:*?"<>|\r\n]+)')

TOOLBOX_KNOWLEDGE = """
【Alp 工具箱产品与排障要点】
1. 双机型能力边界：
   - BRB02（黑鲨风神 Pro）：支持 USB/蓝牙双通道、小屏幕（信息卡/自定义图片）、物理按键 4 档跟随、主机 19 点智能曲线（温控源支持 auto/cpu/gpu）、板载 4 点曲线（写入设备端 4 个锚点，温控源 cpu/gpu，档位 1~4）、8 种灯带预设、4 槽情景联动、智能启停、温度墙。
   - BRB03（黑鲨风神标准版）：支持 USB/蓝牙双通道、设备默认 4 点曲线（温控源 0=CPU / 1=GPU）、固定转速预设、灯带（8 种预设）与 LOGO 装饰灯、情景联动。BRB03 无屏幕、无扩展坞、无物理按键跟随，禁止对其提议屏幕或 BRB02 专属项。
2. 控制模式互斥关系（BRB02）：
   - 主机 19 点曲线（curve_enabled）、板载 4 点曲线（brb02_onboard_curve_enabled）、物理按键跟随（button_follow_enabled）、档位自动切换（tec_auto_enabled）互斥；开启其一时其余自动关闭。
   - 温度墙（temp_wall_enabled）优先级最高，达到阈值直接拉高转速；智能启停（start_stop_enabled）低于关停温度停转，高于恢复温度恢复。
3. 常见排障：
   - CPU 温度显示 "--"：通常需要管理员权限启动，或检查 PawnIO 驱动状态（设置 -> 系统设置可一键安装/修复）；便携版若遇到 DLL 0x80131515 锁定，需右键压缩包属性勾选“解除锁定”后重新解压。
   - 独显频繁唤醒耗电：在设置中将独显读温策略（gpu_read_mode）设为 auto（休眠保护）或 never（彻底禁用独显读温，此时主机曲线温控源自动回退 CPU）。
   - 灯带 8 种固件模式（1..8）：1=彩色流动, 2=彩色循环, 3=呼吸, 4=常亮, 5=闪烁, 6=响应, 7=音频律动, 8=刷新。亮度 0..100，速度 0..100。
4. 主题规范（alp-theme/v1）：
   - 支持声明式纯配色/卡片材质主题热加载，base 为 light/dark，card_style 为 solid/soft/liquid。
   - 正文 fg 与卡片 card 对比度须 >= 7:1，次要文字 muted_fg 与 card >= 4.5:1，按钮字色 primary_fg 与 primary 清晰可读。
""".strip()


def sanitize_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Remove local usernames, MAC addresses, and secrets before sending context to an LLM."""
    cleaned = redact_secrets(text, extra_secrets)
    cleaned = _WIN_USER_PATH_RE.sub(r'\1<user>', cleaned)
    cleaned = _POSIX_USER_PATH_RE.sub(r'\1<user>', cleaned)
    cleaned = _MAC_RE.sub('[已脱敏MAC]', cleaned)
    return cleaned


def _safe_float(val) -> float | None:
    try:
        if val is None:
            return None
        return round(float(val), 1)
    except (TypeError, ValueError):
        return None


def read_device_lighting(device) -> dict | None:
    """Return normalized cached strip lighting across BRB02 (`lighting`) and BRB03 (`last_rgb_effect`)."""
    if device is None:
        return None
    is_brb03 = model_info(device).get('model') == 'BRB03'
    raw = getattr(device, 'last_rgb_effect', None) if is_brb03 else getattr(device, 'lighting', None)
    if is_brb03 and not hasattr(device, 'last_rgb_effect'):
        raw = getattr(device, 'lighting', None)
    return normalize_lighting(raw)


def normalize_lighting(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    try:
        mode = int(raw.get('mode', raw.get('effect', raw.get('page'))))
        rgb = list(raw['rgb'])
        speed, brightness, color = int(raw['speed']), int(raw['brightness']), int(raw['color_mode'])
        if (mode not in STRIP_PRESET_SPECS and mode not in (0x11, 0x21, 0x31, 0x41)
                or len(rgb) != 3 or any(type(c) is not int or not 0 <= c <= 255 for c in rgb)
                or not 0 <= speed <= 65535 or not 0 <= brightness <= 100 or color not in (1, 10)):
            return None
        return dict(mode=mode, speed=speed, brightness=brightness, color_mode=color, rgb=rgb)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def read_device_rgb_on(device, cfg) -> bool | None:
    val = getattr(device, 'last_rgb_on', None) if model_info(device)['model'] == 'BRB03' else None
    if val is None:
        val = getattr(device, 'rgb_on', None)
    return bool(val) if val in (True, False) else None


def cache_panel_lighting(worker, result):
    # Panel 的一般快照可能没有 BRB03 灯带参数。只接受当前会话的实时读数，
    # 绝不把 read_rgb_preset 返回的存储槽当成当前灯效。
    device = getattr(worker, 'device', None)
    if not (hasattr(worker, '_engine_session') and getattr(device, 'connected', False)
            and model_info(device)['model'] == 'BRB03' and isinstance(result, dict)):
        return
    action = result.get('action')
    if action not in ('refresh', 'device_push', 'rgb_switch', 'rgb_effect'):
        return
    identity = device_identity(worker)
    cached_id, cached = getattr(worker, '_ai_rgb_cache', (None, {}))
    if identity != cached_id or action == 'refresh':
        cached = {}
    snapshot = result.get('snapshot')
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    valid = (result.get('ok') is True and not result.get('uncertain_write')
             and (action in ('refresh', 'device_push') or result.get('verified') is True))
    if 'rgb_on' in snapshot or action in ('rgb_switch', 'refresh'):
        val = snapshot.get('rgb_on')
        cached['on'] = val if valid and isinstance(val, bool) else None
    if 'rgb_effect' in snapshot or action in ('rgb_effect', 'refresh'):
        cached['strip'] = normalize_lighting(snapshot.get('rgb_effect')) if valid else None
    worker._ai_rgb_cache = identity, cached


def current_lighting(worker, cfg):
    device = getattr(worker, 'device', None)
    on = read_device_rgb_on(device, cfg)
    strip = read_device_lighting(device)
    if model_info(device)['model'] == 'BRB03':
        identity, cached = getattr(worker, '_ai_rgb_cache', (None, {}))
        if identity == device_identity(worker):
            return cached.get('on', on), normalize_lighting(cached.get('strip', strip))
    return on, strip


def _safe_int(val) -> int | None:
    try:
        if val is None:
            return None
        return int(val)
    except (TypeError, ValueError):
        return None


def _read_recent_logs(max_lines: int = 35, extra_secrets: Iterable[str] = ()) -> list[str]:
    text = ''
    for method_name in ('tail_text', 'text', 'get_text'):
        fn = getattr(LOGBUF, method_name, None)
        if callable(fn):
            try:
                text = str(fn() or '')
                break
            except Exception:
                pass
    if not text:
        lines_attr = getattr(LOGBUF, '_lines', None) or getattr(LOGBUF, 'lines', None)
        if lines_attr is not None:
            try:
                text = '\n'.join(str(x) for x in list(lines_attr)[-max_lines:])
            except Exception:
                text = ''
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()][-max_lines:]
    return [sanitize_text(line, extra_secrets)[:240] for line in raw_lines]


def collect_readonly_snapshot(
    cfg,
    worker,
    *,
    share_config: bool = True,
    share_logs: bool = False,
    theme_store=None,
    extra_secrets: Iterable[str] = (),
) -> dict:
    """Collect a strictly cached, read-only diagnostic snapshot (zero device I/O)."""
    if not share_config:
        return {'recent_logs': _read_recent_logs(extra_secrets=extra_secrets)} if share_logs else {}
    device = getattr(worker, 'device', None)
    temps = getattr(worker, 'temps', None)
    identity = model_info(device)
    model = identity['model']
    is_brb03 = (model == 'BRB03')

    last_status = dict(getattr(worker, '_last_status', None) or {})
    connected = bool(getattr(device, 'connected', False))
    channel = getattr(device, 'conn_type', None)

    snapshot: dict = {
        'app': {
            'version': APP_VERSION,
            'build_label': BUILD_LABEL,
        },
        'device': {
            'model': model,
            'device_name': str(identity.get('device_name') or model),
            'connected': connected,
            'channel': channel or 'offline',
            'supports_screen': model == 'BRB02',
            'supports_onboard_curve': model == 'BRB02',
            'supports_button_follow': model == 'BRB02',
            'current_rpm': _safe_int(last_status.get('rpm')),
            'last_sent_rpm': _safe_int(getattr(worker, '_last_sent_rpm', None)),
            'temp_wall_active': bool(getattr(worker, '_temp_wall_active', False)),
        },
        'telemetry': {
            'cpu_temp_c': _safe_float(getattr(temps, 'cpu', None)),
            'gpu_temp_c': _safe_float(getattr(temps, 'gpu', None)),
            'cpu_name': sanitize_text(str(getattr(temps, 'cpu_name', '') or ''), extra_secrets)[:80],
            'gpu_name': sanitize_text(str(getattr(temps, 'gpu_name', '') or ''), extra_secrets)[:80],
            'cpu_reason': sanitize_text(str(getattr(temps, 'cpu_reason', '') or ''), extra_secrets)[:160] or None,
            'gpu_temp_source': str(getattr(temps, 'gpu_temp_source', '') or '') or None,
            'gpu_temp_reason': sanitize_text(str(getattr(temps, 'gpu_temp_reason', '') or ''), extra_secrets)[:160] or None,
            'is_admin': getattr(temps, 'is_admin', None),
            'pawnio_version': getattr(temps, 'pawnio_version', None),
            'lhm_error': sanitize_text(str(getattr(temps, 'lhm_error', '') or ''), extra_secrets)[:180] or None,
        },
    }

    if share_config and cfg is not None:
        rgb_on, cached_light = current_lighting(worker, cfg)
        light_summary = None
        if isinstance(cached_light, dict):
            mode_val = int(cached_light.get('mode', 3)) & 0x0F
            light_summary = {
                'mode': mode_val,
                'mode_name': STRIP_PRESET_SPECS.get(mode_val, {}).get('name', str(mode_val)),
                'speed': _safe_int(cached_light.get('speed')),
                'brightness': _safe_int(cached_light.get('brightness')),
                'color_mode': _safe_int(cached_light.get('color_mode')),
                'rgb': list(cached_light.get('rgb', ()))[:3],
            }
        installed_themes = []
        if theme_store is not None:
            try:
                packs = theme_store.scan()
                installed_themes = [
                    {'id': tid, 'name': pack.name, 'base': pack.base, 'card_style': pack.card_style}
                    for tid, pack in list(packs.items())[:20]
                ]
            except Exception:
                installed_themes = []

        cfg_view: dict = {
            'fixed_rpm': _safe_int(getattr(cfg, 'fixed_rpm', 1200)),
            'curve_enabled': bool(getattr(cfg, 'curve_enabled', False)),
            'curve_source': str(getattr(cfg, 'curve_source', 'auto')),
            'curve_active': str(getattr(cfg, 'curve_active', '默认')),
            'curve': list(getattr(cfg, 'curve', []) or []),
            'curve_profiles': list((getattr(cfg, 'curve_profiles', {}) or {}).keys())[:16],
            'start_stop_enabled': bool(getattr(cfg, 'start_stop_enabled', False)),
            'start_stop_off_below': _safe_float(getattr(cfg, 'start_stop_off_below', 45.0)),
            'start_stop_on_above': _safe_float(getattr(cfg, 'start_stop_on_above', 50.0)),
            'temp_wall_enabled': bool(getattr(cfg, 'temp_wall_enabled', False)),
            'temp_wall_temp': _safe_float(getattr(cfg, 'temp_wall_temp', 92.0)),
            'gpu_read_mode': str(getattr(cfg, 'gpu_read_mode', 'auto')),
            'sleep_quiet_enabled': bool(getattr(cfg, 'sleep_quiet_enabled', True)),
            'rgb_on': rgb_on,
            'cached_lighting': light_summary,
            'scene_enabled': bool(getattr(cfg, 'scene_enabled', False)),
            'scene_profiles': list(getattr(cfg, 'scene_profiles', []) or [])[:4],
            'appearance': {
                'dark': bool(getattr(cfg, 'dark', False)),
                'accent': str(getattr(cfg, 'appearance_accent', 'default')),
                'card_style': str(getattr(cfg, 'appearance_card_style', 'solid')),
                'theme_id': str(getattr(cfg, 'appearance_theme_id', '')),
                'installed_themes': installed_themes,
            },
        }
        if not is_brb03:
            cfg_view.update({
                'brb02_smart_engine': str(getattr(cfg, 'brb02_smart_engine', 'onboard')),
                'brb02_onboard_curve_enabled': bool(getattr(cfg, 'brb02_onboard_curve_enabled', False)),
                'brb02_onboard_curve_source': str(getattr(cfg, 'brb02_onboard_curve_source', 'cpu')),
                'brb02_onboard_curve_level': _safe_int(getattr(cfg, 'brb02_onboard_curve_level', 4)),
                'brb02_onboard_curve': list(getattr(cfg, 'brb02_onboard_curve', []) or []),
                'button_follow_enabled': bool(getattr(cfg, 'button_follow_enabled', False)),
                'tec_auto_enabled': bool(getattr(cfg, 'tec_auto_enabled', False)),
            })
        else:
            cfg_view.update({
                'brb03_curve_active': str(getattr(cfg, 'brb03_curve_active', '默认')),
                'brb03_default_curve': list(getattr(cfg, 'brb03_default_curve', []) or []),
                'brb03_default_curve_source': _safe_int(getattr(cfg, 'brb03_default_curve_source', 0)),
                'brb03_fixed_presets': dict(getattr(cfg, 'brb03_fixed_presets', {}) or {}),
                'brb03_curve_temperature': bool(getattr(cfg, 'brb03_curve_temperature', True)),
            })
        snapshot['config'] = cfg_view

    if share_logs:
        snapshot['recent_logs'] = _read_recent_logs(extra_secrets=extra_secrets)

    def clean(value):
        if isinstance(value, str):
            return sanitize_text(value, extra_secrets)
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {clean(k): clean(v) for k, v in value.items()}
        return value
    return clean(snapshot)


def build_system_prompt(snapshot: dict) -> str:
    """Build the system instruction grounding the LLM in Alp Toolbox state and safety rules."""
    if 'device' not in snapshot:
        prompt = '你是 Alp 工具箱助手。请用简体中文回答，不要猜测本机状态。修改只能生成提案，须用户确认。'
        if 'recent_logs' in snapshot:
            prompt += '\n以下脱敏日志仅供分析：\n' + json.dumps(snapshot, ensure_ascii=False)
        return prompt
    snapshot_json = json.dumps(snapshot, ensure_ascii=False, indent=2)
    return (
        '你是 Alp 工具箱内置的 AI 助手（面向 Windows 黑鲨风神系列散热器控制软件）。\n'
        '请始终使用简体中文、简洁清晰地回答用户问题，避免编造未观测到的硬件数值或不支持的功能。\n\n'
        f'{TOOLBOX_KNOWLEDGE}\n\n'
        '【安全执行原则】\n'
        '1. 当用户仅询问原理、排障或当前状态时，直接基于下方只读快照回答，不要调用修改工具。\n'
        '2. 当用户明确要求调整设置/曲线/灯效/情景，或生成外观主题时，请调用对应工具生成“待确认提案”：\n'
        '   - propose_config_change：修改主机温控模式、主机曲线、温控源、智能启停、温度墙、独显读温策略、外观浅深/材质/强调色等。\n'
        '   - propose_lighting_change：开关灯效或设置灯带模式/亮度/速度/RGB 颜色。\n'
        '   - propose_scene_change：配置情景总开关或修改 1~4 号情景槽位（名称、进程列表、固定转速/曲线方案、灯效模式）。\n'
        '   - propose_theme_pack：生成符合 alp-theme/v1 的声明式纯配色/卡片材质主题包并预览热加载。\n'
        '3. 每次工具调用只会在界面展示前后对比卡片，必须等待用户点击“确认应用”才会生效；回答里请告知用户可在下方卡片核对后确认。\n'
        '4. 若你的接口不支持原生 tool_calls，可在回答末尾附加一个 ```alp-action\\n{"tool":"...","arguments":{...}}\\n``` 代码块。\n'
        '5. 固定转速与 BRB02 板载四点曲线仅支持只读查看；用户请求调整时请引导其在界面手动操作，不要调用配置修改工具。\n\n'
        f'【当前工具箱只读缓存快照（已脱敏）】\n{snapshot_json}\n'
    )
