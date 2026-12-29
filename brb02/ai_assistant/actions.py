# -*- coding: utf-8 -*-
"""Confirmed execution and one-click rollback for AI Assistant change proposals."""
from __future__ import annotations

import copy
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import zipfile

from brb02.brb03_profiles import normalize_brb03_fixed_presets
from brb02.gui.theme_store import _LOCK as theme_lock, delete_user_theme, install_theme_zip
from brb02.logbuf import LOGBUF

from .lighting import LightSequence, PanelLightSequence, dispatch_brb02, light_changes
from .storage import AiSettingsStore, contains_secret, redact_secrets
from .proposals import build_proposal, check_new_theme
from .schema import MUTEX_MODE_KEYS, TOOL_DEFINITIONS, ChangeProposal, DiffRow, validate_target

__all__ = [
    'TOOL_DEFINITIONS',
    'DiffRow',
    'ChangeProposal',
    'build_proposal',
    'apply_proposal',
    'undo_proposal',
]


def _save_and_flush(cfg, worker):
    if cfg.save() is False:
        raise RuntimeError('本地配置保存失败')
    flush = getattr(worker, 'flush_config', None)
    if callable(flush) and flush() is False:
        raise RuntimeError('远端拒绝配置同步')


def _sync_after_config_change(cfg, worker, main, changed_keys: set[str]) -> None:
    if 'gpu_read_mode' in changed_keys and hasattr(worker, 'set_gpu_read_mode'):
        worker.set_gpu_read_mode(cfg.gpu_read_mode)
    if main is not None:
        if changed_keys & {'dark', 'appearance_accent', 'appearance_card_style', 'appearance_theme_id'}:
            if hasattr(main, 'apply_theme'):
                main.apply_theme(bool(cfg.dark))
        if hasattr(main, 'sync_mode_exclusivity'):
            main.sync_mode_exclusivity()
        pages = getattr(main, 'pages', {}) or {}
        page = pages.get('curve')
        if changed_keys & {'curve', 'curve_active', 'curve_profiles', 'curve_source', 'gpu_read_mode',
                           'curve_enabled', 'brb02_smart_engine'}:
            if hasattr(main, 'refresh_curve_cache'):
                main.refresh_curve_cache()
            if callable(getattr(getattr(page, 'curve', None), 'set_curve', None)):
                _quiet_set(page.curve, page.curve.set_curve, copy.deepcopy(cfg.curve))
            if callable(getattr(page, '_reload_profiles', None)):
                page._reload_profiles()
            if callable(getattr(getattr(page, 'source_bar', None), 'sync_from_config', None)):
                page.source_bar.sync_from_config()
        # 档位、温源、四点均可能是尚未应用的草稿，不能重载板载方案。
        onboard = getattr(page, 'onboard', None)
        if ('gpu_read_mode' in changed_keys and getattr(onboard, 'temps', None) is not None
                and callable(getattr(onboard, 'on_temps', None))):
            onboard.on_temps(*onboard.temps)
        if (changed_keys & {*MUTEX_MODE_KEYS, 'brb02_smart_engine'}
                and callable(getattr(onboard, '_sync_toggle', None))):
            onboard._sync_toggle()
        cmb = getattr(pages.get('about'), 'cmb_gpu_guard', None)
        if callable(getattr(cmb, 'findData', None)) and 'gpu_read_mode' in changed_keys:
            idx = cmb.findData(cfg.gpu_read_mode)
            if idx >= 0:
                _set_control(cmb, 'setCurrentIndex', idx)
        ctrl = pages.get('control')
        controls = getattr(getattr(ctrl, 'brb03_panel', None), 'controls', None)
        for owner, name, key in (
                (page, 'tgl_ss', 'start_stop_enabled'),
                (ctrl, 'tgl_wall', 'temp_wall_enabled'),
                (ctrl, 'tgl_sleep_quiet', 'sleep_quiet_enabled'),
                (ctrl, 'tgl_sleep_rgb_off', 'sleep_rgb_off'),
                (ctrl, 'tgl_light_on', 'rgb_on'),
                (ctrl, 'tgl_scene', 'scene_enabled'),
                (controls, 'temperature_feed', 'brb03_curve_temperature'),
                (controls, 'tgl_scene_brb03', 'scene_enabled')):
            if key in changed_keys:
                _set_control(getattr(owner, name, None), 'setChecked', bool(getattr(cfg, key)))
        if changed_keys & {'sleep_quiet_enabled', 'sleep_rgb_off'}:
            _set_control(getattr(ctrl, 'tgl_sleep_rgb_off', None), 'setEnabled', bool(cfg.sleep_quiet_enabled))
        for owner, name, key in ((page, 'spin_off', 'start_stop_off_below'),
                                 (page, 'spin_on', 'start_stop_on_above'),
                                 (ctrl, 'spin_wall', 'temp_wall_temp')):
            if key in changed_keys:
                _set_control(getattr(owner, name, None), 'setValue', round(getattr(cfg, key)))
        if 'curve_profiles' in changed_keys and callable(getattr(ctrl, 'sync_scene_curve_choices', None)):
            ctrl.sync_scene_curve_choices()
        if changed_keys & {'brb03_default_curve', 'brb03_default_curve_source'}:
            if callable(getattr(controls, 'reload_curve_profiles', None)):
                controls.reload_curve_profiles()
        if 'scene_profiles' in changed_keys:
            _sync_scenes(ctrl, cfg.scene_profiles, brb03=False)
            _sync_scenes(controls, cfg.scene_profiles, brb03=True)
        tb = getattr(main, 'titlebar', None)
        if hasattr(tb, 'on_mode'):
            tb.on_mode(bool(getattr(cfg, 'curve_enabled', False) or getattr(cfg, 'brb02_onboard_curve_enabled', False)))


def _quiet_set(widget, setter, value):
    block = getattr(widget, 'blockSignals', None)
    old = block(True) if callable(block) else None
    try:
        setter(value)
    finally:
        if callable(block):
            block(bool(old))


def _set_control(widget, method, value):
    setter = getattr(widget, method, None)
    if callable(setter):
        _quiet_set(widget, setter, value)


def _sync_scenes(owner, profiles, *, brb03):
    for row, profile in zip(getattr(owner, 'scene_edits', None) or (), profiles or ()):
        if not row or len(row) != 5 or not isinstance(profile, dict):
            continue
        toggle, procs, rpm, scheme, light = row
        _set_control(toggle, 'setChecked', bool(profile.get('enabled')))
        _set_control(procs, 'setText', ', '.join(profile.get('processes') or []))
        _set_control(rpm, 'setValue', int(profile.get('rpm') or 0))
        mode = profile.get('light_mode', -1)
        if brb03 and mode == 0x11:
            mode = 1
        for combo, value in ((scheme, profile.get('scheme') or ''), (light, mode)):
            if callable(getattr(combo, 'findData', None)):
                _set_control(combo, 'setCurrentIndex', max(0, combo.findData(value)))


def _snapshot(cfg, proposal):
    data = proposal.payload
    fields = {}
    snap = {'kind': proposal.kind}
    if proposal.kind == 'config':
        for group in ('before_values', 'guard_values'):
            if any(getattr(cfg, k) != v for k, v in data.get(group, {}).items()):
                raise ValueError('配置或互斥模式已变化，拒绝覆盖，请重新生成提案')
        fields.update(data['updates'])
        if data.get('preset_fields'):
            snap['preset_keys'] = tuple(data['preset_fields'])
        if data.get('expected_profile') is not None:
            active = data['expected_profile_name']
            if cfg.curve_profiles.get(active) != data['expected_profile']:
                raise ValueError('目标曲线方案已删除或修改，请重新生成提案')
        if (proposal.target_model == 'BRB03' and fields.get('gpu_read_mode') == 'never'
                and getattr(cfg, 'curve_source', None) == 'gpu'):
            snap['implicit_before'] = {'curve_source': 'gpu'}
            snap['implicit_after'] = {'curve_source': 'cpu'}
        name = data.get('save_curve_profile_name')
        if name and 'curve' in fields:
            if (name in cfg.curve_profiles, cfg.curve_profiles.get(name)) != data['save_profile_before']:
                raise ValueError('同名曲线方案已新建、删除或修改，拒绝覆盖')
            snap['profile'] = name
            fields['curve_active'] = name
        if 'curve_active' in fields and fields['curve_active'] != cfg.curve_active and cfg.curve_active != '默认':
            snap['before_active_profile'] = (cfg.curve_active, copy.deepcopy(cfg.curve_profiles.get(cfg.curve_active)))
    elif proposal.kind == 'scene':
        if 'slot' in data:
            snap['index'] = data['slot'] - 1
            snap['slot_keys'] = tuple(data['slot_fields'])
        if 'scene_enabled' in data:
            if bool(cfg.scene_enabled) != data['scene_enabled_before']:
                raise ValueError('情景总开关已变化，拒绝覆盖')
            fields['scene_enabled'] = data['scene_enabled']
    elif proposal.kind == 'lighting':
        if 'rgb_on' in data:
            fields['rgb_on'] = data['rgb_on']
    elif proposal.kind == 'theme':
        manifest = data['manifest']
        fields.update(appearance_theme_id=data['theme_id'], dark=manifest['base'] == 'dark',
                      appearance_card_style=manifest['card_style'])
    else:
        raise ValueError('未知提案类型')
    snap['keys'] = [k for k, v in fields.items() if getattr(cfg, k) != v]
    if 'profile' in snap or 'curve_active' in snap['keys'] or 'curve' in snap['keys']:
        fields.setdefault('curve', cfg.curve)
        fields.setdefault('curve_active', cfg.curve_active)
        snap['keys'] = sorted(set(snap['keys']) | {'curve_active', 'curve'})
    snap['before'] = _capture(cfg, snap)
    after = {'values': {k: fields[k] for k in snap['keys']}}
    if 'profile' in snap:
        after['profile'] = (True, fields['curve'])
    if 'preset_keys' in snap:
        if snap['before']['presets'] != data['preset_before']:
            raise ValueError('目标转速档位已修改，拒绝覆盖')
        after['presets'] = data['preset_fields']
    if 'index' in snap:
        if snap['before']['slot'] != data['slot_before']:
            raise ValueError('目标槽位字段已被修改，拒绝覆盖，请重新生成提案')
        after['slot'] = data['slot_fields']
    snap['after'] = copy.deepcopy(after)
    return snap


def _capture(cfg, snap):
    state = {'values': {k: getattr(cfg, k) for k in snap['keys']}}
    if 'profile' in snap:
        name = snap['profile']
        state['profile'] = (name in cfg.curve_profiles, cfg.curve_profiles.get(name))
    if 'preset_keys' in snap:
        presets = cfg.brb03_fixed_presets or {}
        defaults = normalize_brb03_fixed_presets(presets)
        state['presets'] = {k: presets.get(k, defaults[k]) for k in snap['preset_keys']}
    if 'index' in snap:
        slot = cfg.scene_profiles[snap['index']]
        state['slot'] = {k: slot.get(k) for k in snap['slot_keys']}
    return copy.deepcopy(state)


def _restore(cfg, snap, state):
    state = copy.deepcopy(state)
    for key, value in state['values'].items():
        setattr(cfg, key, value)
    keys = set(state['values'])
    if 'profile' in state:
        profiles = dict(cfg.curve_profiles)
        exists, value = state['profile']
        if exists:
            profiles[snap['profile']] = value
        else:
            profiles.pop(snap['profile'], None)
        cfg.curve_profiles = profiles
        keys.add('curve_profiles')
    if 'presets' in state:
        presets = cfg.brb03_fixed_presets or {}
        cfg.brb03_fixed_presets = {**normalize_brb03_fixed_presets(presets), **presets, **state['presets']}
        keys.add('brb03_fixed_presets')
    if 'slot' in state:
        slots = list(cfg.scene_profiles)
        slots[snap['index']] = {**slots[snap['index']], **state['slot']}
        cfg.scene_profiles = slots
        keys.add('scene_profiles')
    return keys


def _commit(cfg, worker, main, proposal, snap, undo, final_step=None):
    old, new = (snap['after'], snap['before']) if undo else (snap['before'], snap['after'])
    if _capture(cfg, snap) != old:
        raise ValueError('目标字段、槽位或方案已被修改，拒绝覆盖，请重新生成提案')
    if proposal.kind == 'config':
        projected = lambda k: new['values'].get(k, getattr(cfg, k, None))
        if (set(new['values']) & set(MUTEX_MODE_KEYS)) and sum(bool(projected(k)) for k in MUTEX_MODE_KEYS) > 1:
            raise ValueError('控制模式已变更，继续操作会导致互斥模式同时开启，拒绝覆盖')
        if ('brb02_smart_engine' in new['values']
                and ((projected('curve_enabled') and projected('brb02_smart_engine') != 'host')
                     or (projected('brb02_onboard_curve_enabled') and projected('brb02_smart_engine') != 'onboard'))):
            raise ValueError('智能曲线状态已变更，继续操作会导致底层引擎与运行模式不一致，拒绝覆盖')
        if ({'start_stop_off_below', 'start_stop_on_above'} & set(new['values'])
                and projected('start_stop_on_above') < projected('start_stop_off_below') + 2):
            raise ValueError('启停阈值已变更，继续操作会违反滞回区间约束，拒绝覆盖')
        if (proposal.target_model == 'BRB02' and {'gpu_read_mode', 'curve_source'} & set(new['values'])
                and projected('gpu_read_mode') == 'never' and projected('curve_source') == 'gpu'):
            raise ValueError('独显策略与温控源已冲突，拒绝覆盖')
    mirrors = [(obj, key, copy.deepcopy(getattr(obj, key)))
               for obj, key in ((cfg, '_last_synced'), (worker, '_pending_config')) if hasattr(obj, key)]
    timer = getattr(worker, '_sync_timer', None)
    scheduled = timer is not None and timer.isActive()
    # _normalize 可能重建其他配置容器，仅在涉及隐式回退时保存完整配置。
    original = asdict(cfg) if 'implicit_before' in snap else None
    synced = False
    try:
        keys = _restore(cfg, snap, new)
        if original is not None:
            if not undo:
                cfg._normalize()
                keys.add('curve_source')
            elif cfg.curve_source == snap['implicit_after']['curve_source']:
                cfg.curve_source = snap['implicit_before']['curve_source']
                keys.add('curve_source')
        if keys:
            _save_and_flush(cfg, worker)
            synced = True
            _sync_after_config_change(cfg, worker, main, keys)
        if final_step:
            final_step()
    except Exception as exc:
        if original is None:
            _restore(cfg, snap, old)
        else:
            for key, value in original.items():
                setattr(cfg, key, value)
        if not synced:
            # 发送前失败时，不能再次 flush 而误发用户原有的补丁。
            for obj, key, value in mirrors:
                setattr(obj, key, value)
            if timer is not None:
                timer.start() if scheduled else timer.stop()
            if not hasattr(cfg, '_last_synced'):
                try:
                    cfg.save()
                except Exception as save_error:
                    raise RuntimeError(f'同步失败，内存已恢复，持久化未确认：{save_error}') from exc
            raise RuntimeError(f'配置同步失败，内存已恢复：{exc}') from exc
        try:
            _save_and_flush(cfg, worker)
        except Exception:
            raise RuntimeError(f'内存配置已恢复，持久化或远端同步未确认：{exc}') from exc
        raise
    proposal.rollback_snapshot = None if undo else snap
    proposal.status = 'undone' if undo else 'applied'


def _theme(cfg, worker, main, store, proposal, snap, undo):
    if store is None:
        raise ValueError('主题存储不可用')
    theme_id = proposal.payload['theme_id']
    path = store.directory / theme_id / 'theme.json'

    def verify_installed():
        if (not path.is_file() or snap['path'] != path.resolve()
                or path.stat().st_size != snap['size'] or sha256(path.read_bytes()).hexdigest() != snap['digest']
                or set(path.parent.iterdir()) != {path}):
            raise ValueError('主题内容已被修改，拒绝删除')

    def remove():
        verify_installed()
        if not delete_user_theme(theme_id, themes_dir=store.directory):
            raise ValueError('主题已不存在')

    with theme_lock:
        if undo:
            verify_installed()
            _commit(cfg, worker, main, proposal, snap, True, remove)
            return
        check_new_theme(store, theme_id)
        raw = json.dumps(proposal.payload['manifest'], ensure_ascii=False, indent=2).encode('utf-8')
        with tempfile.TemporaryDirectory(prefix='alp-ai-theme-') as td:
            zpath = Path(td) / 'theme.zip'
            with zipfile.ZipFile(zpath, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('theme.json', raw)
            install_theme_zip(zpath, themes_dir=store.directory, expected_id=theme_id)
        snap.update(path=path.resolve(), size=len(raw), digest=sha256(path.read_bytes()).hexdigest())
        if snap['digest'] != sha256(raw).hexdigest():
            raise ValueError('安装后的主题摘要不一致，请核对主题目录')
        try:
            _commit(cfg, worker, main, proposal, snap, False)
        except Exception:
            remove()
            raise


def _execute(proposal, cfg, worker, main, theme_store, extra_secrets, on_finished, undo):
    if proposal.busy or proposal.uncertain:
        return False, '操作正在确认或结果不明，请先刷新设备'
    if proposal.status != ('applied' if undo else 'pending'):
        return False, '当前状态不可撤销' if undo else '当前状态不可应用'
    secrets = (*AiSettingsStore().all_secrets(), *extra_secrets)
    verb = '撤销' if undo else '应用'

    def report(error='', notice=None):
        msg = f'{verb}失败：{error}' if error else notice or f'已{verb}本次修改。'
        msg = redact_secrets(msg, secrets)
        LOGBUF.write(redact_secrets(f'[AI助手] {msg} {proposal.summary}', secrets))
        return not error, msg

    try:
        validate_target(proposal, worker, main=main)
        if contains_secret(proposal.payload, secrets):
            return report('提案字段含密钥')
        snap = proposal.rollback_snapshot if undo else _snapshot(cfg, proposal)
        if not snap or snap['kind'] != proposal.kind:
            return report('没有有效撤销记录')
        if undo:
            before = snap['before']
            if 'before_active_profile' in snap:
                name, points = snap['before_active_profile']
                if name not in cfg.curve_profiles or cfg.curve_profiles[name] != points:
                    return report('原曲线方案已删除或修改，拒绝撤销')
            if proposal.kind in ('config', 'scene'):
                validate_target(proposal, worker, updates=before['values'] if proposal.kind == 'config' else {},
                                slot=before.get('slot', {}), presets=before.get('presets', {}), main=main)
            if contains_secret(before, secrets):
                return report('原配置含密钥，请手动检查')
            if _capture(cfg, snap) != snap['after']:
                return report('目标字段、槽位或方案已被修改，拒绝覆盖')
        if proposal.kind == 'theme':
            _theme(cfg, worker, main, theme_store or getattr(main, 'theme_store', None), proposal, snap, undo)
        elif proposal.kind == 'lighting':
            changes = light_changes(proposal, worker, cfg, undo)

            def finish(error):
                if not error:
                    try:
                        _commit(cfg, worker, main, proposal, snap, undo)
                    except Exception as exc:
                        proposal.uncertain = True
                        error = f'设备操作已执行，本地同步失败，请核对：{exc}'
                result = report(error)
                if on_finished:
                    on_finished(proposal, result[1])
                return result

            if proposal.target_model == 'BRB03':
                return LightSequence(proposal, worker, changes, finish, cfg).start()
            if hasattr(worker, '_pending_light') and hasattr(worker, '_engine_session'):
                return PanelLightSequence(proposal, worker, changes, finish, cfg).start()
            dispatch_brb02(worker, changes, proposal)
            return finish('')
        else:
            proposal.busy = True
            try:
                notice = _commit(cfg, worker, main, proposal, snap, undo)
            finally:
                proposal.busy = False
            return report(notice=notice)
        return report()
    except Exception as exc:
        return report(str(exc))


def apply_proposal(proposal: ChangeProposal, cfg, worker, *, main=None, theme_store=None,
                   extra_secrets=(), on_finished=None) -> tuple[bool, str]:
    return _execute(proposal, cfg, worker, main, theme_store, extra_secrets, on_finished, False)


def undo_proposal(proposal: ChangeProposal, cfg, worker, *, main=None, theme_store=None,
                  extra_secrets=(), on_finished=None) -> tuple[bool, str]:
    return _execute(proposal, cfg, worker, main, theme_store, extra_secrets, on_finished, True)
