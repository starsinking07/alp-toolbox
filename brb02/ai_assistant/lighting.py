"""只消费设备缓存与现有 Worker 信号，不自行读写协议。"""
from copy import deepcopy
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer

from .context import current_lighting, normalize_lighting
from .schema import validate_target

CONTROL_TIMEOUT_MS = 8000


def light_changes(proposal, worker, cfg, undo):
    """只合并本次实际修改字段。无完整基准、同字段冲突或待确认时停止。"""
    payload = proposal.payload
    switch, strip = current_lighting(worker, cfg)
    changes = {}
    pending = getattr(worker, '_pending_light', {})
    if 'rgb_on' in payload:
        before, after = payload['before_rgb_on'], payload['rgb_on']
        current = switch
        if 'rgb_on' in pending or current != (after if undo else before):
            raise ValueError('灯效开关已变化或未确认，请刷新后重试')
        changes['rgb_on'] = before if undo else after
    if 'strip' in payload:
        before, after = payload['before_strip'], payload['strip']
        current = strip
        if 'lighting' in pending or not current:
            raise ValueError('缺少可信灯带参数，请先读取设备')
        if current['mode'] != (after if undo else before)['mode']:
            raise ValueError('灯带模式已变化，请重新生成提案')
        for key in after:
            if before[key] == after[key]:
                continue
            if current[key] != (after if undo else before)[key]:
                raise ValueError('目标灯带参数已被修改，拒绝覆盖')
            current[key] = deepcopy((before if undo else after)[key])
        changes['strip'] = current
    return changes


def _write_brb02(worker, field, target):
    if field == 'rgb_on':
        return worker.set_rgb(target)
    return worker.set_lighting(target['mode'], target['speed'], target['brightness'],
                               target['color_mode'], target['rgb'])


def dispatch_brb02(worker, changes, proposal):
    completed = False
    for field, generation in (('rgb_on', '_rgb_switch_gen'), ('strip', '_lighting_gen')):
        if field not in changes:
            continue
        try:
            validate_target(proposal, worker)
            if getattr(worker, 'uploading', False) or getattr(worker, '_uploading', False):
                raise ValueError('设备正在上传，暂不能修改灯效')
            target = changes[field]
            previous = getattr(worker, generation, None)
            result = _write_brb02(worker, field, target)
            current = worker.device.rgb_on if field == 'rgb_on' else normalize_lighting(worker.device.lighting)
            if result is False or isinstance(result, str):
                raise ValueError('设备拒绝灯效请求')
            validate_target(proposal, worker)
            if current != target or (previous is not None and getattr(worker, generation) == previous):
                raise ValueError('灯效状态未确认，请刷新设备')
            completed = True
        except Exception as exc:
            if completed:
                proposal.uncertain = True
                raise RuntimeError(f'灯效部分完成，{exc}，请刷新设备后重新生成提案') from exc
            raise


class _LightSequence(QObject):
    """每次只允许一个在途请求。用回读结果驱动下一步，超时不重发。"""

    def __init__(self, proposal, worker, changes, finish, cfg):
        super().__init__()
        self.proposal = proposal
        self.cfg = cfg
        self.strip_baseline = current_lighting(worker, cfg)[1]
        self.worker = worker
        self.finish = finish
        self.connection = None
        self.index = 0
        self.waiting = False
        self.result = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.stop('等待设备回读超时，结果未确认', uncertain=True))

    def start(self):
        if getattr(self.worker, '_ai_lighting', None):
            return False, '灯效控制忙碌，请等待上一操作完成'
        if self.signal is None or not callable(getattr(self.signal, 'connect', None)):
            return False, '缺少实时回读通道，未发送灯效请求'
        self.signal.connect(self.receive)
        if self.connection is not None:
            self.connection.connect(self.on_connection)
        self.worker._ai_lighting = self
        self.proposal.busy = True
        self.send()
        return self.result or (False, '请求已提交，正在等待设备回读确认…')

    def stop(self, error, uncertain=False):
        if self.result is not None:
            return
        self.waiting = False
        self.timer.stop()
        try:
            self.signal.disconnect(self.receive)
        except Exception:
            pass
        if self.connection is not None:
            self.connection.disconnect(self.on_connection)
        self.worker._ai_lighting = None
        self.proposal.busy = False
        if uncertain and self.proposal.target_model == 'BRB03' and hasattr(self.worker, '_ai_rgb_cache'):
            self.worker._ai_rgb_cache = self.proposal.target_identity, {'on': None, 'strip': None}
        if error and (uncertain or self.index):
            self.proposal.uncertain = True
            error = ('部分完成，' if self.index else '') + error + '。请刷新设备后重新生成提案。'
        self.result = self.finish(error)
        self.deleteLater()


class LightSequence(_LightSequence):
    def __init__(self, proposal, worker, changes, finish, cfg):
        super().__init__(proposal, worker, changes, finish, cfg)
        self.signal = getattr(worker, 'brb03ControlFinished', None)
        self.steps = []
        if 'rgb_on' in changes:
            self.steps.append(('rgb_switch', {'on': changes['rgb_on']}, changes['rgb_on']))
        if 'strip' in changes:
            strip = changes['strip']
            values = dict(strip)
            values['preset'] = values.pop('mode')
            self.steps.append(('rgb_effect', values, strip))

    def send(self):
        if self.result is not None:
            return
        try:
            validate_target(self.proposal, self.worker)
            action, values, _ = self.steps[self.index]
            if self.index:
                # 第一步等回读期间可能有其他来源改变灯带，不用旧参数覆盖它。
                on, strip = current_lighting(self.worker, self.cfg)
                if on != self.steps[0][2] or strip != self.strip_baseline:
                    self.stop('回读期间灯效已变化，请刷新后重试')
                    return
            # Panel 广播多个来源的结果，原样回传的 request_values 用于关联本次请求。
            if hasattr(self.worker, '_engine_session') or hasattr(self.worker, '_brb03_lock'):
                values['_ai_request'] = uuid4().hex
            self.waiting = True
            self.early = None
            self.sending = True
            accepted = self.worker.request_brb03_control(action, deepcopy(values))
            self.sending = False
            if not accepted:
                self.stop('设备拒绝请求，请检查授权、忙碌或采集状态')
            elif self.early is not None:
                self.receive(self.early)
            else:
                self.timer.start(CONTROL_TIMEOUT_MS)
        except Exception as exc:
            self.stop(f'控制中断：{exc}', uncertain=True)

    def receive(self, result):
        if not self.waiting or not isinstance(result, dict):
            return
        action, values, expected = self.steps[self.index]
        if result.get('action') != action:
            return
        if result.get('request_values', {} if '_ai_request' in values else values) != values:
            return
        if self.sending:
            self.early = result
            return
        self.waiting = False
        self.timer.stop()
        try:
            validate_target(self.proposal, self.worker)
        except ValueError as exc:
            self.stop(str(exc), uncertain=True)
            return
        snap = result.get('snapshot')
        snap = snap if isinstance(snap, dict) else {}
        matches = (snap.get('rgb_on') is expected if action == 'rgb_switch'
                   else normalize_lighting(snap.get('rgb_effect')) == expected)
        if result.get('uncertain_write') or (result.get('ok') and (
                result.get('verified') is not True or not matches)):
            self.stop('已发送但回读未确认或状态已变化', uncertain=True)
        elif result.get('ok') is not True:
            self.stop('设备拒绝或控制失败：' + str(result.get('message', '请刷新核对')))
        else:
            self.index += 1
            if self.index == len(self.steps):
                self.stop('')
            else:
                QTimer.singleShot(0, self, self.send)


class PanelLightSequence(_LightSequence):
    # 面板先写本地镜像，只有 ingest 消除对应 pending 后才能核对引擎实际灯态。
    def __init__(self, proposal, worker, changes, finish, cfg):
        super().__init__(proposal, worker, changes, finish, cfg)
        self.signal = getattr(worker, 'statusChanged', None)
        self.connection = getattr(worker, 'connectionChanged', None)
        self.steps = [('rgb_on' if key == 'rgb_on' else 'lighting', changes[key])
                      for key in ('rgb_on', 'strip') if key in changes]
        self.sequences = {}
        self.sending = False

    def on_connection(self, connected, *_):
        if not connected:
            self.stop('设备断连，结果未确认', uncertain=True)

    def send(self):
        if self.result is not None:
            return
        w = self.worker
        field, target = self.steps[self.index]
        try:
            validate_target(self.proposal, w)
            if getattr(w, 'uploading', False) or getattr(w, '_uploading', False):
                self.stop('设备正在上传，暂不能修改灯效')
                return
            if field in w._pending_light or (self.index and normalize_lighting(w.device.lighting) != self.strip_baseline):
                self.stop('等待期间灯效已变化，请刷新后重试')
                return
            counters = getattr(w, '_light_write_seqs', {})
            next_seq = counters.get(field, 0) + 1
            self.sending = True
            self.early = False
            sent = _write_brb02(w, field, target)
            self.sending = False
            if self.result is not None:
                return
            if sent is not True:
                self.stop('面板拒绝灯效请求')
                return
            pending = w._pending_light.get(field)
            if pending is None and not self.early:
                self.stop('缺少灯效确认记录，结果未确认', uncertain=True)
                return
            # 同步回环的快照可能在 set_* 返回前已经清除了 pending。
            self.sequences[field] = pending.seq if pending is not None else next_seq
            if field in counters and counters[field] != next_seq:
                self.stop('灯效写入被覆盖，结果未确认', uncertain=True)
                return
            self.waiting = True
            self.timer.start(CONTROL_TIMEOUT_MS)
            if self.early:
                self.receive()
        except Exception as exc:
            self.stop(f'灯效控制中断：{exc}', uncertain=True)

    def receive(self, *_):
        if self.sending:
            self.early = True
            return
        if not self.waiting:
            return
        w = self.worker
        try:
            validate_target(self.proposal, w)
            for field, expected in self.steps[:self.index + 1]:
                pending = w._pending_light.get(field)
                seq = self.sequences[field]
                if (getattr(w, '_light_write_seqs', {}).get(field, seq) != seq
                        or (pending is not None and pending.seq != seq)):
                    self.stop('灯效写入被覆盖，结果未确认', uncertain=True)
                    return
                if pending is not None:
                    return
                matches = (w.device.rgb_on is expected if field == 'rgb_on'
                           else normalize_lighting(w.device.lighting) == expected)
                if not matches:
                    self.stop('引擎拒绝或设备灯态与目标不符')
                    return
            self.waiting = False
            self.timer.stop()
            self.index += 1
            if self.index == len(self.steps):
                self.stop('')
            else:
                self.send()
        except Exception as exc:
            self.stop(f'灯效结果未确认：{exc}', uncertain=True)
