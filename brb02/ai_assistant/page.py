# -*- coding: utf-8 -*-
"""Sidebar AI Assistant page with chat timeline and preview-first proposal diff cards."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from brb02.device_models import model_info
from brb02.gui.glass import GlassFrame

from .actions import (
    TOOL_DEFINITIONS,
    ChangeProposal,
    apply_proposal,
    build_proposal,
    undo_proposal,
)
from .client import AiClient, AiResponse
from .context import build_system_prompt, cache_panel_lighting, collect_readonly_snapshot
from .schema import device_identity, invalid_proposal
from .storage import AiSettingsStore, credential_scope, redact_secrets

QUICK_PROMPTS = (
    ('🔍 诊断当前状态', '请结合当前只读快照，帮我诊断工具箱、温度传感器和散热器的运行状态，有没有需要注意的地方？'),
    ('🌀 配静音游戏曲线', '请根据我当前的机型，帮我提案一条“60°C 以下静音低转、75°C 以上强效降温”的智能温控曲线。'),
    ('💡 调整灯效方案', '请帮我提案一套柔和的青蓝色呼吸灯效（亮度 65%，速度 45%）。'),
    ('🎨 生成暗色主题', '请按 alp-theme/v1 规范为我生成一个高对比度的深色液态玻璃主题“深海极光”，配色以深蓝底与青蓝高光为主。'),
)


class ProposalCard(QFrame):
    """Inline before/after comparison card requiring explicit user confirmation."""

    def __init__(
        self,
        proposal: ChangeProposal,
        *,
        on_apply,
        on_reject,
        on_undo,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.proposal = proposal
        self._on_apply = on_apply
        self._on_reject = on_reject
        self._on_undo = on_undo
        self.setProperty('card', True)
        self.setObjectName('AiProposalCard')

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lbl_title = QLabel(proposal.title)
        self.lbl_title.setObjectName('CardTitle')
        self.lbl_badge = QLabel()
        self.lbl_badge.setObjectName('ExtStatusPill')
        head.addWidget(self.lbl_title, 1)
        head.addWidget(self.lbl_badge)
        lay.addLayout(head)

        if proposal.summary:
            lbl_sum = QLabel(proposal.summary)
            lbl_sum.setObjectName('RowDesc')
            lbl_sum.setWordWrap(True)
            lay.addWidget(lbl_sum)

        if proposal.preview_colors:
            swatch_row = QHBoxLayout()
            swatch_row.setSpacing(6)
            lbl_sw = QLabel('配色预览')
            lbl_sw.setObjectName('RowDesc')
            swatch_row.addWidget(lbl_sw)
            for color in proposal.preview_colors[:6]:
                dot = QLabel()
                dot.setFixedSize(22, 14)
                dot.setToolTip(color)
                dot.setStyleSheet(
                    f'background: {color}; border: 1px solid rgba(128,128,128,0.45); border-radius: 4px;'
                )
                swatch_row.addWidget(dot)
            swatch_row.addStretch(1)
            lay.addLayout(swatch_row)

        if proposal.error:
            err_lbl = QLabel(f'已拦截：{proposal.error}')
            err_lbl.setWordWrap(True)
            err_lbl.setStyleSheet('color: #e05252; font-weight: 600;')
            lay.addWidget(err_lbl)

        for row in proposal.diffs:
            diff_box = QFrame()
            diff_box.setObjectName('ExtNoticeBox')
            dh = QHBoxLayout(diff_box)
            dh.setContentsMargins(10, 6, 10, 6)
            dh.setSpacing(8)
            lbl_k = QLabel(row.label)
            lbl_k.setObjectName('RowTitle')
            lbl_k.setMinimumWidth(110)
            lbl_v = QLabel(f'{row.before}  →  {row.after}')
            lbl_v.setObjectName('RowDesc')
            lbl_v.setWordWrap(True)
            lbl_v.setTextInteractionFlags(Qt.TextSelectableByMouse)
            dh.addWidget(lbl_k)
            dh.addWidget(lbl_v, 1)
            lay.addWidget(diff_box)

        for warn in proposal.warnings:
            w_lbl = QLabel(f'提示：{warn}')
            w_lbl.setObjectName('CardHint')
            w_lbl.setWordWrap(True)
            lay.addWidget(w_lbl)

        self.lbl_feedback = QLabel('')
        self.lbl_feedback.setObjectName('RowDesc')
        self.lbl_feedback.setWordWrap(True)
        self.lbl_feedback.hide()
        lay.addWidget(self.lbl_feedback)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        self.btn_confirm = QPushButton('✓ 确认应用')
        self.btn_confirm.setObjectName('ExtPrimaryBtn')
        self.btn_confirm.setCursor(Qt.PointingHandCursor)
        self.btn_confirm.clicked.connect(self._handle_confirm)
        self.btn_reject = QPushButton('取消')
        self.btn_reject.setObjectName('ExtActionBtn')
        self.btn_reject.setCursor(Qt.PointingHandCursor)
        self.btn_reject.clicked.connect(self._handle_reject)
        self.btn_undo = QPushButton('↺ 撤销本次修改')
        self.btn_undo.setObjectName('ExtActionBtn')
        self.btn_undo.setCursor(Qt.PointingHandCursor)
        self.btn_undo.clicked.connect(self._handle_undo)
        btn_row.addWidget(self.btn_confirm)
        btn_row.addWidget(self.btn_reject)
        btn_row.addWidget(self.btn_undo)
        lay.addLayout(btn_row)
        self.refresh_state()

    def _handle_confirm(self) -> None:
        ok, msg = self._on_apply(self.proposal)
        self.lbl_feedback.setText(msg)
        self.lbl_feedback.show()
        self.refresh_state()

    def _handle_reject(self) -> None:
        self._on_reject(self.proposal)
        self.lbl_feedback.setText('已取消本次提案，未作任何改动。')
        self.lbl_feedback.show()
        self.refresh_state()

    def _handle_undo(self) -> None:
        ok, msg = self._on_undo(self.proposal)
        self.lbl_feedback.setText(msg)
        self.lbl_feedback.show()
        self.refresh_state()

    def refresh_state(self) -> None:
        status = self.proposal.status
        labels = {
            'pending': '待你确认',
            'applied': '已应用',
            'rejected': '已取消',
            'undone': '已撤销',
            'invalid': '已拦截',
        }
        if self.proposal.busy or self.proposal.uncertain:
            status = '等待回读' if self.proposal.busy else '请刷新核对'
        self.lbl_badge.setText(labels.get(status, status))
        self.btn_confirm.setVisible(status == 'pending')
        self.btn_reject.setVisible(status == 'pending')
        self.btn_undo.setVisible(status == 'applied')


class AiAssistantPage(QWidget):
    """Main AI Assistant conversation & confirmation workspace."""

    def __init__(self, ctx: dict, store: AiSettingsStore, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self.store = store
        self.history: list[dict] = []
        self.proposal_cards: list[ProposalCard] = []

        self._history_scope = None
        self._request_target = None
        self.client = AiClient(self, store=store, simulated=bool(ctx.get('simulated')))
        self.client.chatFinished.connect(self._on_chat_finished)
        self.client.chatFailed.connect(self._on_chat_failed)
        worker = ctx.get('worker')
        if hasattr(worker, '_engine_session') and hasattr(worker, 'brb03ControlFinished'):
            worker.brb03ControlFinished.connect(self._cache_lighting)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 18)
        root.setSpacing(12)

        # Top header card
        header_card = GlassFrame()
        header_card.setProperty('card', True)
        hl = QVBoxLayout(header_card)
        hl.setContentsMargins(18, 14, 18, 14)
        hl.setSpacing(8)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        title = QLabel('AI 助手')
        title.setObjectName('PageTitle')
        self.lbl_meta = QLabel('')
        self.lbl_meta.setObjectName('RowDesc')
        self.lbl_meta.setWordWrap(True)
        self.btn_open_settings = QPushButton('接口设置')
        self.btn_open_settings.setObjectName('ExtActionBtn')
        self.btn_open_settings.setCursor(Qt.PointingHandCursor)
        self.btn_open_settings.clicked.connect(self._jump_to_settings)
        self.btn_clear = QPushButton('清空对话')
        self.btn_clear.setObjectName('ExtActionBtn')
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        self.btn_clear.clicked.connect(self.clear_conversation)
        top_row.addWidget(title)
        top_row.addStretch(1)
        top_row.addWidget(self.btn_open_settings)
        top_row.addWidget(self.btn_clear)
        hl.addLayout(top_row)
        hl.addWidget(self.lbl_meta)

        # Quick prompt bar
        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        for label, prompt in QUICK_PROMPTS:
            btn = QPushButton(label)
            btn.setObjectName('ExtActionBtn')
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, p=prompt: self.send_user_message(p))
            quick_row.addWidget(btn)
        quick_row.addStretch(1)
        hl.addLayout(quick_row)
        root.addWidget(header_card)

        # Scrollable chat timeline
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.timeline_host = QWidget()
        self.timeline_lay = QVBoxLayout(self.timeline_host)
        self.timeline_lay.setContentsMargins(0, 0, 4, 0)
        self.timeline_lay.setSpacing(10)
        self.timeline_lay.addStretch(1)
        self.scroll.setWidget(self.timeline_host)
        root.addWidget(self.scroll, 1)

        # Composer bar
        composer = GlassFrame()
        composer.setProperty('card', True)
        cl = QVBoxLayout(composer)
        cl.setContentsMargins(14, 10, 14, 10)
        cl.setSpacing(6)
        in_row = QHBoxLayout()
        in_row.setSpacing(8)
        self.edt_input = QLineEdit()
        self.edt_input.setPlaceholderText('向 AI 了解工具箱、诊断异常，或让它提案修改曲线/灯效/情景/主题…（回车发送）')
        self.edt_input.returnPressed.connect(self._on_send_clicked)
        self.btn_send = QPushButton('发送')
        self.btn_send.setObjectName('ExtPrimaryBtn')
        self.btn_send.setMinimumWidth(76)
        self.btn_send.setCursor(Qt.PointingHandCursor)
        self.btn_send.clicked.connect(self._on_send_clicked)
        self.btn_stop = QPushButton('停止')
        self.btn_stop.setObjectName('ExtActionBtn')
        self.btn_stop.setCursor(Qt.PointingHandCursor)
        self.btn_stop.clicked.connect(self._on_stop_clicked)
        self.btn_stop.hide()
        in_row.addWidget(self.edt_input, 1)
        in_row.addWidget(self.btn_send)
        in_row.addWidget(self.btn_stop)
        cl.addLayout(in_row)

        self.lbl_status = QLabel('')
        self.lbl_status.setObjectName('CardHint')
        self.lbl_status.hide()
        cl.addWidget(self.lbl_status)
        root.addWidget(composer)

        self._append_welcome()
        self.refresh_status()

    def set_mock_transport(self, transport) -> None:
        self.client.set_mock_transport(transport)

    def refresh_status(self) -> None:
        settings = self.store.load_settings()
        worker = self.ctx.get('worker')
        device = getattr(worker, 'device', None)
        ident = model_info(device) if device is not None else {'model': 'BRB02', 'device_name': '未知'}
        key_state = '已配置加密密钥' if self.store.has_api_key() else '未填密钥'
        priv = []
        if settings.share_config:
            priv.append('只读配置/状态')
        if settings.share_logs:
            priv.append('脱敏日志')
        priv_text = ' + '.join(priv) if priv else '仅纯问答（不附带本机上下文）'
        self.lbl_meta.setText(
            f'模型：{settings.model or "未填写"} · {key_state} · 机型：{ident.get("model", "BRB02")} · '
            f'附带上下文：{priv_text} · 所有修改均需你点击「确认应用」才生效'
        )

    def _jump_to_settings(self) -> None:
        main = self.ctx.get('main')
        if main is not None and hasattr(main, 'switch_page'):
            main.switch_page('control')
            control = getattr(main, 'pages', {}).get('control')
            tabs = getattr(control, 'tabs', None)
            if tabs is not None:
                for i in range(tabs.count()):
                    if tabs.tabText(i) == '扩展':
                        tabs.setCurrentIndex(i)
                        break

    def _insert_widget(self, widget: QWidget) -> None:
        self.timeline_lay.insertWidget(self.timeline_lay.count() - 1, widget)
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _append_welcome(self) -> None:
        box = QFrame()
        box.setProperty('card', True)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(4)
        t = QLabel('你好，我是 Alp 工具箱内置 AI 助手')
        t.setObjectName('CardTitle')
        d = QLabel(
            '你可以问我工具箱用法、双机型区别或异常排障；也可以直接说“帮我配一条安静打游戏的曲线”'
            '“把灯效改成淡蓝呼吸”或“生成一个深色玻璃主题”。我会先生成前后对比卡片，等你点击「确认应用」后才执行，并随时支持撤销。'
        )
        d.setObjectName('RowDesc')
        d.setWordWrap(True)
        lay.addWidget(t)
        lay.addWidget(d)
        self._insert_widget(box)

    def _append_message(self, role: str, text: str) -> None:
        card = QFrame()
        card.setProperty('card', True)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(4)
        who = QLabel('你' if role == 'user' else ('AI 助手' if role == 'assistant' else '提示'))
        who.setObjectName('CardHint')
        body = QLabel(self._redact(text))
        body.setTextFormat(Qt.PlainText)
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addWidget(who)
        lay.addWidget(body)
        self._insert_widget(card)

    def clear_conversation(self) -> None:
        self.shutdown()
        self._set_busy(False, '')
        self.history.clear()
        self.proposal_cards.clear()
        while self.timeline_lay.count() > 1:
            item = self.timeline_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._append_welcome()

    def _set_busy(self, busy: bool, text: str = '') -> None:
        self.btn_send.setEnabled(not busy)
        self.edt_input.setEnabled(not busy)
        self.btn_stop.setVisible(busy)
        self.lbl_status.setText(text)
        self.lbl_status.setVisible(bool(text))

    def _on_send_clicked(self) -> None:
        text = self.edt_input.text().strip()
        if not text:
            return
        self.edt_input.clear()
        self.send_user_message(text)

    def _current_target(self):
        worker = self.ctx.get('worker')
        return model_info(getattr(worker, 'device', None))['model'], device_identity(worker)

    def _on_stop_clicked(self) -> None:
        self._request_target = None
        self.client.abort()
        self._set_busy(False, '已停止本次请求')

    def _secrets(self):
        pages = getattr(self.ctx.get('main'), 'pages', {})
        ctrl = getattr(pages.get('control'), 'ai_ext_ctrl', None)
        draft = ctrl.edt_api_key.text().strip() if ctrl is not None else ''
        return (*self.store.all_secrets(), self.client._active_secret, draft)

    def _redact(self, text):
        return redact_secrets(text, self._secrets())

    def send_user_message(self, text: str) -> None:
        prompt = str(text or '').strip()
        if not prompt:
            return
        self.refresh_status()
        settings = self.store.load_settings()
        scope = (credential_scope(settings), settings.share_config, settings.share_logs)
        if scope != self._history_scope:
            self.history.clear()
            self._history_scope = scope
        api_key = self.store.load_api_key(settings)
        prompt = self._redact(prompt)
        self._append_message('user', prompt)
        self.history.append({'role': 'user', 'content': prompt})
        if len(self.history) > 16:
            self.history = self.history[-16:]

        main = self.ctx.get('main')
        self._request_target = self._current_target()
        snapshot = collect_readonly_snapshot(
            self.ctx.get('cfg'),
            self.ctx.get('worker'),
            share_config=settings.share_config,
            share_logs=settings.share_logs,
            theme_store=getattr(main, 'theme_store', None),
            extra_secrets=self._secrets(),
        )
        messages = [{'role': 'system', 'content': build_system_prompt(snapshot)}, *self.history]
        for message in messages:
            message['content'] = self._redact(message['content'])
        self._set_busy(True, '正在请求 AI 助手…')
        self.client.send_chat(settings, api_key, messages, tools=TOOL_DEFINITIONS)

    def _on_chat_finished(self, resp: AiResponse) -> None:
        self._set_busy(False, '')
        stale = self._request_target != self._current_target()
        self._request_target = None
        notice = '请求期间设备或连接会话已切换，旧提案已自动作废，请基于当前设备重新提问'
        reply_text = resp.content or ('我已为你生成修改提案，请核对下方前后对比卡片后再决定是否应用。' if resp.tool_calls else '（模型未返回内容）')
        reply_text = notice if stale and resp.tool_calls else self._redact(reply_text)
        self._append_message('assistant', reply_text)
        self.history.append({'role': 'assistant', 'content': reply_text})

        cfg = self.ctx.get('cfg')
        worker = self.ctx.get('worker')
        for call in resp.tool_calls:
            if stale:
                proposal = invalid_proposal('config', '提案已作废', '', notice)
            else:
                proposal = build_proposal(call, cfg, worker, main=self.ctx.get('main'),
                                          extra_secrets=self._secrets(),
                                          theme_store=getattr(self.ctx.get('main'), 'theme_store', None))
            card = ProposalCard(
                proposal,
                on_apply=self._apply_proposal,
                on_reject=self._reject_proposal,
                on_undo=self._undo_proposal,
                parent=self.timeline_host,
            )
            self.proposal_cards.append(card)
            self._insert_widget(card)

    def _on_chat_failed(self, err: str) -> None:
        self._request_target = None
        self._set_busy(False, '')
        self._append_message('system', f'请求未完成：{err}')

    def _cache_lighting(self, result):
        cache_panel_lighting(self.ctx.get('worker'), result)

    def _lighting_finished(self, proposal, msg):
        from shiboken6 import isValid
        for card in self.proposal_cards:
            if card.proposal is proposal and isValid(card):
                card.lbl_feedback.setText(msg)
                card.lbl_feedback.show()
                card.refresh_state()

    def _apply_proposal(self, proposal: ChangeProposal) -> tuple[bool, str]:
        main = self.ctx.get('main')
        ok, msg = apply_proposal(
            proposal,
            self.ctx.get('cfg'),
            self.ctx.get('worker'),
            main=main, extra_secrets=self._secrets(), on_finished=self._lighting_finished,
            theme_store=getattr(main, 'theme_store', None),
        )
        self.refresh_status()
        return ok, msg

    def _reject_proposal(self, proposal: ChangeProposal) -> None:
        if proposal.status == 'pending':
            proposal.status = 'rejected'

    def _undo_proposal(self, proposal: ChangeProposal) -> tuple[bool, str]:
        main = self.ctx.get('main')
        ok, msg = undo_proposal(
            proposal,
            self.ctx.get('cfg'),
            self.ctx.get('worker'),
            main=main, extra_secrets=self._secrets(), on_finished=self._lighting_finished,
            theme_store=getattr(main, 'theme_store', None),
        )
        self.refresh_status()
        return ok, msg

    def shutdown(self) -> None:
        self._request_target = None
        self.client.abort()
        sequence = getattr(self.ctx.get('worker'), '_ai_lighting', None)
        if sequence is not None:
            sequence.stop('已停止后续灯效操作，已发请求结果不明', uncertain=True)
