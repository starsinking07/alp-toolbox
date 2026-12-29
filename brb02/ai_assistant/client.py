# -*- coding: utf-8 -*-
"""Async OpenAI-compatible HTTP client built on existing PySide6.QtNetwork."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Callable

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from brb02.logbuf import LOGBUF
from brb02.update_check import _retire_reply

from .storage import (
    AiSettings, AiSettingsStore,
    chat_completions_url,
    is_local_base_url,
    redact_secrets,
    validate_base_url,
)

USER_AGENT = 'Alp-Toolbox-AI-Assistant'
_ACTION_FENCE_RE = re.compile(r'```alp-action\s*\n(.*?)\n```', re.DOTALL | re.IGNORECASE)


@dataclass
class AiToolCall:
    call_id: str
    name: str
    arguments: dict
    parse_error: str = ''


@dataclass
class AiResponse:
    content: str = ''
    tool_calls: list[AiToolCall] = field(default_factory=list)
    model: str = ''
    usage: dict = field(default_factory=dict)


def _extract_fallback_actions(text: str) -> tuple[str, list[AiToolCall]]:
    """Parse optional ```alp-action ... ``` fenced JSON blocks for models without native tool_calls."""
    calls: list[AiToolCall] = []

    def _replace(match: re.Match) -> str:
        body = match.group(1).strip()
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            calls.append(AiToolCall(
                call_id=f'fallback_{len(calls) + 1}',
                name='invalid',
                arguments={},
                parse_error=f'提案 JSON 解析失败: {exc}',
            ))
            return ''
        items = parsed if isinstance(parsed, list) else [parsed]
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get('tool') or item.get('name') or '').strip()
            args = item.get('arguments')
            if args is None:
                args = item.get('params')
            if name and isinstance(args, dict):
                calls.append(AiToolCall(
                    call_id=f'fallback_{len(calls) + 1}',
                    name=name,
                    arguments=args,
                ))
        return ''

    cleaned = _ACTION_FENCE_RE.sub(_replace, text or '').strip()
    return cleaned, calls


def parse_chat_response(data: dict) -> AiResponse:
    """Normalize an OpenAI-compatible chat completion response."""
    if not isinstance(data, dict):
        raise ValueError('接口返回内容不是有效的 JSON 对象')
    if isinstance(data.get('error'), dict):
        msg = str(data['error'].get('message') or data['error'])
        raise ValueError(msg)
    choices = data.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError('接口返回缺少 choices 内容')
    message = choices[0].get('message')
    if not isinstance(message, dict):
        raise ValueError('接口返回缺少 message 对象')

    raw_content = message.get('content')
    if isinstance(raw_content, list):
        parts = []
        for item in raw_content:
            if isinstance(item, dict) and item.get('type') == 'text':
                parts.append(str(item.get('text') or ''))
            elif isinstance(item, str):
                parts.append(item)
        content = '\n'.join(p for p in parts if p).strip()
    else:
        content = str(raw_content or '').strip()

    tool_calls: list[AiToolCall] = []
    raw_calls = message.get('tool_calls')
    if isinstance(raw_calls, list):
        for idx, entry in enumerate(raw_calls):
            if not isinstance(entry, dict):
                continue
            fn = entry.get('function') if isinstance(entry.get('function'), dict) else {}
            name = str(fn.get('name') or '').strip()
            raw_args = fn.get('arguments')
            call_id = str(entry.get('id') or f'call_{idx + 1}')
            if isinstance(raw_args, dict):
                args, err = raw_args, ''
            elif isinstance(raw_args, str):
                try:
                    parsed = json.loads(raw_args) if raw_args.strip() else {}
                    if isinstance(parsed, dict):
                        args, err = parsed, ''
                    else:
                        args, err = {}, '工具参数不是 JSON 对象'
                except ValueError as exc:
                    args, err = {}, f'工具参数 JSON 解析失败: {exc}'
            else:
                args, err = {}, ''
            if name:
                tool_calls.append(AiToolCall(call_id=call_id, name=name, arguments=args, parse_error=err))

    if not tool_calls and content:
        content, fallback_calls = _extract_fallback_actions(content)
        tool_calls.extend(fallback_calls)

    usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
    return AiResponse(
        content=content,
        tool_calls=tool_calls,
        model=str(data.get('model') or ''),
        usage=usage,
    )


def _extract_error_detail(body: bytes, fallback: str) -> str:
    text = body.decode('utf-8', errors='replace').strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                err = parsed.get('error')
                if isinstance(err, dict) and err.get('message'):
                    return str(err['message'])
                if isinstance(err, str) and err:
                    return err
                if parsed.get('message'):
                    return str(parsed['message'])
        except ValueError:
            pass
        return text[:260]
    return fallback


class AiClient(QObject):
    """Non-blocking OpenAI-compatible client with strict offline-simulation network guard."""

    chatFinished = Signal(object)       # AiResponse
    chatFailed = Signal(str)
    testFinished = Signal(bool, str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        simulated: bool = False,
        store: AiSettingsStore | None = None,
        mock_transport: Callable[[str, dict, dict], tuple[bool, int, object]] | None = None,
    ):
        super().__init__(parent)
        self.store = store or AiSettingsStore()
        self._simulated = bool(simulated)
        self._mock_transport = mock_transport
        self._nam = QNetworkAccessManager(self)
        self._reply: QNetworkReply | None = None
        self._mock_busy = False
        self._seq = 0
        self._active_secret = ''

    def set_mock_transport(
        self,
        transport: Callable[[str, dict, dict], tuple[bool, int, object]] | None,
    ) -> None:
        self._mock_transport = transport

    def is_busy(self) -> bool:
        return self._reply is not None or self._mock_busy

    def abort(self) -> None:
        self._seq += 1
        self._active_secret = ''
        self._mock_busy = False
        reply, self._reply = self._reply, None
        if reply is not None:
            try:
                reply.abort()
            except Exception:
                pass
            _retire_reply(reply)

    def _validate_request(self, settings: AiSettings, api_key: str) -> str:
        ok, err = validate_base_url(settings.base_url)
        if not ok:
            return err
        if not str(settings.model or '').strip():
            return '请先填写模型名称（例如 deepseek-chat / gpt-4o-mini）'
        raw_key = str(api_key or '').strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_key):
            return 'API Key 包含换行或非法控制字符，请检查后重新粘贴'
        if not raw_key and not is_local_base_url(settings.base_url):
            return '请先填写并保存 API Key（本地回环模型除外）'
        return ''

    def test_connection(self, settings: AiSettings, api_key: str) -> None:
        err = self._validate_request(settings, api_key)
        if err:
            self.testFinished.emit(False, err)
            return
        payload = {
            'model': settings.model,
            'messages': [{'role': 'user', 'content': 'Reply OK'}],
            'max_tokens': 16,
            'temperature': 0,
        }
        self._dispatch(settings, api_key, payload, is_test=True)

    def send_chat(
        self,
        settings: AiSettings,
        api_key: str,
        messages: list[dict],
        tools: list[dict] | None = None,
    ) -> None:
        err = self._validate_request(settings, api_key)
        if err:
            self.chatFailed.emit(err)
            return
        payload: dict = {
            'model': settings.model,
            'messages': messages,
            'temperature': settings.temperature,
        }
        if tools:
            payload['tools'] = tools
            payload['tool_choice'] = 'auto'
        self._dispatch(settings, api_key, payload, is_test=False)

    def _dispatch(self, settings: AiSettings, api_key: str, payload: dict, *, is_test: bool) -> None:
        self.abort()
        seq = self._seq
        secret = str(api_key or '').strip()
        self._active_secret = secret
        secrets = (secret, *self.store.all_secrets())
        payload['messages'] = [dict(m, content=redact_secrets(m['content'], secrets)) for m in payload['messages']]
        url = chat_completions_url(settings.base_url)
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if secret:
            headers['Authorization'] = f'Bearer {secret}'

        if self._mock_transport is not None:
            transport = self._mock_transport
            self._mock_busy = True

            def _run_mock():
                if seq != self._seq:
                    return
                self._mock_busy = False
                try:
                    ok, status, body = transport(url, dict(headers), dict(payload))
                except Exception as exc:
                    self._emit_error(is_test, redact_secrets(str(exc), (secret, *self.store.all_secrets())))
                    return
                self._handle_mock_result(seq, is_test, ok, status, body, secret)

            QTimer.singleShot(0, _run_mock)
            return

        if self._simulated:
            self._emit_error(is_test, '离线模拟模式已禁止访问外网 API')
            return

        clear_fn = getattr(self._nam, 'clearConnectionCache', None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass
        self._nam.setTransferTimeout(int(settings.timeout_s) * 1000)

        req = QNetworkRequest(QUrl(url))
        req.setRawHeader(b'Content-Type', b'application/json')
        req.setRawHeader(b'Accept', b'application/json')
        req.setRawHeader(b'User-Agent', USER_AGENT.encode('ascii'))
        req.setRawHeader(b'Connection', b'close')
        if secret:
            req.setRawHeader(b'Authorization', f'Bearer {secret}'.encode('utf-8'))
        req.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy)
        if hasattr(QNetworkRequest, 'Http2AllowedAttribute'):
            req.setAttribute(QNetworkRequest.Http2AllowedAttribute, False)

        raw_body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        reply = self._nam.post(req, raw_body)
        self._reply = reply
        reply.finished.connect(
            lambda s=seq, r=reply, t=is_test, sec=secret: self._on_reply(s, r, t, sec),
            Qt.QueuedConnection,
        )

    def _emit_error(self, is_test: bool, message: str) -> None:
        if is_test:
            self.testFinished.emit(False, message)
        else:
            self.chatFailed.emit(message)

    def _handle_mock_result(
        self,
        seq: int,
        is_test: bool,
        ok: bool,
        status: int,
        body: object,
        secret: str,
    ) -> None:
        if seq != self._seq:
            return
        if not ok or status >= 300:
            detail = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
            self._emit_error(is_test, redact_secrets(f'请求失败 (HTTP {status}): {detail}', (secret, *self.store.all_secrets())))
            return
        raw_bytes = body.encode('utf-8') if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode('utf-8')
        self._parse_and_emit(is_test, raw_bytes, secret)

    def _on_reply(self, seq: int, reply: QNetworkReply, is_test: bool, secret: str) -> None:
        if seq != self._seq:
            _retire_reply(reply)
            return
        self._reply = None
        err = reply.error()
        status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
        err_text = reply.errorString()
        body = bytes(reply.readAll())
        _retire_reply(reply)

        if err != QNetworkReply.NoError or (isinstance(status, int) and status >= 300):
            detail = _extract_error_detail(body, err_text or '网络请求失败')
            code_hint = f'HTTP {status} ' if isinstance(status, int) and status else ''
            msg = redact_secrets(f'{code_hint}{detail}'.strip(), (secret, *self.store.all_secrets()))
            LOGBUF.write(f'[AI助手] 请求失败: {msg[:180]}')
            self._emit_error(is_test, msg)
            return

        self._parse_and_emit(is_test, body, secret)

    def _parse_and_emit(self, is_test: bool, body: bytes, secret: str) -> None:
        try:
            parsed = json.loads(body.decode('utf-8'))
            response = parse_chat_response(parsed)
        except (ValueError, UnicodeDecodeError) as exc:
            msg = redact_secrets(f'解析模型回复失败: {exc}', (secret, *self.store.all_secrets()))
            LOGBUF.write(f'[AI助手] {msg[:180]}')
            self._emit_error(is_test, msg)
            return

        if is_test:
            model_name = redact_secrets(response.model or '已响应', (secret, *self.store.all_secrets()))
            self.testFinished.emit(True, f'连接成功（模型：{model_name}）')
        else:
            self.chatFinished.emit(response)
