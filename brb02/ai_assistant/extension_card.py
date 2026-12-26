# -*- coding: utf-8 -*-
"""Settings -> Extensions card for the built-in optional AI Assistant module."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from brb02.gui.extensions_ui import ExtensionCard, make_extension_subcard
from brb02.gui.widgets import Toggle

from . import AI_EXT_ID, AI_EXT_NAME, AI_EXT_VERSION
from .client import AiClient
from .storage import (
    PROVIDER_PRESETS,
    AiSettings,
    AiSettingsStore,
    get_preset,
    validate_base_url,
)


class AiExtensionController(QWidget):
    """Owns the AI Assistant ExtensionCard widgets, DPAPI key editor, and connectivity check."""

    def __init__(
        self,
        *,
        store: AiSettingsStore,
        accent: str,
        dark: bool,
        simulated: bool = False,
        on_enabled_changed=None,
        on_open_page=None,
        on_settings_changed=None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.store = store
        self.simulated = bool(simulated)
        self._on_enabled_changed = on_enabled_changed
        self._on_open_page = on_open_page
        self._on_settings_changed = on_settings_changed
        self.settings = self.store.load_settings()

        self.client = AiClient(self, simulated=self.simulated, store=self.store)
        self.client.testFinished.connect(self._on_test_finished)

        self.toggle = Toggle(self.settings.enabled)
        self.toggle.toggled = self._handle_enable_toggled

        self.card = ExtensionCard(
            ext_id=AI_EXT_ID,
            name=AI_EXT_NAME,
            version=AI_EXT_VERSION,
            mode_label='内置可选模块',
            description=(
                '填写自己的 API 地址与密钥，在工具箱内问答诊断、预览并确认修改配置/曲线/灯效/情景，'
                '或由 AI 生成并热加载外观主题。默认关闭，零额外安装包体积。'
            ),
            status='running' if self.settings.enabled else 'ready',
            toggle_widget=self.toggle,
            installed=True,
            icon_kind='ai',
            accent_color=accent,
            primary_label='打开 AI 助手',
            on_primary=self._handle_open_clicked,
            primary_enabled=self.settings.enabled,
            secondary_label='测试连接',
            on_secondary=self._handle_test_clicked,
            secondary_enabled=True,
            expanded=self.settings.enabled,
            keywords='ai assistant agent llm api key deepseek openai ollama 助手 诊断 主题',
            parent=parent,
        )
        self._build_drawer()
        self.edt_base_url.textChanged.connect(self._refresh_key_status)
        self.toggle.set_dark(dark, accent)
        self.tgl_share_config.set_dark(dark, accent)
        self.tgl_share_logs.set_dark(dark, accent)

    def _build_drawer(self) -> None:
        api_box, _, api_lay = make_extension_subcard(
            'API 与密钥配置（Windows DPAPI 本地加密）',
            '支持所有 OpenAI 兼容接口（DeepSeek / OpenAI / 硅基流动 / OpenRouter / Gemini 兼容 / 本地 Ollama）。'
            'API Key 单独加密存储，不会写入 config.json，也不会随诊断导出包泄露。',
        )

        row_provider = QHBoxLayout()
        row_provider.setSpacing(10)
        lbl_p = QLabel('服务商预设')
        lbl_p.setObjectName('RowTitle')
        lbl_p.setFixedWidth(96)
        self.cmb_provider = QComboBox()
        for preset in PROVIDER_PRESETS:
            self.cmb_provider.addItem(str(preset['name']), str(preset['id']))
        idx = self.cmb_provider.findData(self.settings.provider)
        if idx >= 0:
            self.cmb_provider.setCurrentIndex(idx)
        self.cmb_provider.currentIndexChanged.connect(self._on_provider_changed)
        row_provider.addWidget(lbl_p)
        row_provider.addWidget(self.cmb_provider, 1)
        api_lay.addLayout(row_provider)

        row_url = QHBoxLayout()
        row_url.setSpacing(10)
        lbl_u = QLabel('API Base URL')
        lbl_u.setObjectName('RowTitle')
        lbl_u.setFixedWidth(96)
        self.edt_base_url = QLineEdit(self.settings.base_url)
        self.edt_base_url.setPlaceholderText('例如 https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1')
        row_url.addWidget(lbl_u)
        row_url.addWidget(self.edt_base_url, 1)
        api_lay.addLayout(row_url)

        row_model = QHBoxLayout()
        row_model.setSpacing(10)
        lbl_m = QLabel('模型名称')
        lbl_m.setObjectName('RowTitle')
        lbl_m.setFixedWidth(96)
        self.edt_model = QLineEdit(self.settings.model)
        self.edt_model.setPlaceholderText('例如 deepseek-chat / gpt-4o-mini / qwen2.5:7b')
        row_model.addWidget(lbl_m)
        row_model.addWidget(self.edt_model, 1)
        api_lay.addLayout(row_model)

        row_key = QHBoxLayout()
        row_key.setSpacing(8)
        lbl_k = QLabel('API Key')
        lbl_k.setObjectName('RowTitle')
        lbl_k.setFixedWidth(96)
        self.edt_api_key = QLineEdit()
        self.edt_base_url.textChanged.connect(self.edt_api_key.clear)
        self.edt_api_key.setEchoMode(QLineEdit.Password)
        self.edt_api_key.setPlaceholderText('输入新密钥后点击“保存配置”；留空则保持已存密钥不变')
        self.btn_show_key = QPushButton('显示')
        self.btn_show_key.setObjectName('ExtActionBtn')
        self.btn_show_key.setFixedWidth(56)
        self.btn_show_key.setCursor(Qt.PointingHandCursor)
        self.btn_show_key.clicked.connect(self._toggle_key_visibility)
        self.btn_save = QPushButton('保存配置')
        self.btn_save.setObjectName('ExtPrimaryBtn')
        self.btn_save.setCursor(Qt.PointingHandCursor)
        self.btn_save.clicked.connect(self._handle_save_clicked)
        self.btn_clear_key = QPushButton('清除全部密钥')
        self.btn_clear_key.setObjectName('ExtActionBtn')
        self.btn_clear_key.setCursor(Qt.PointingHandCursor)
        self.btn_clear_key.clicked.connect(self._handle_clear_key)
        row_key.addWidget(lbl_k)
        row_key.addWidget(self.edt_api_key, 1)
        row_key.addWidget(self.btn_show_key)
        row_key.addWidget(self.btn_save)
        row_key.addWidget(self.btn_clear_key)
        api_lay.addLayout(row_key)

        self.lbl_key_status = QLabel()
        self.lbl_key_status.setObjectName('RowDesc')
        self.lbl_key_status.setWordWrap(True)
        api_lay.addWidget(self.lbl_key_status)
        self._refresh_key_status()
        self.card.drawer_layout.addWidget(api_box)

        priv_box, _, priv_lay = make_extension_subcard(
            '上下文隐私与安全边界',
            '发往所填 API 的上下文会自动脱敏本机用户名路径、蓝牙 MAC 与密钥片段；所有工具箱修改必须经你点击「确认应用」才生效。',
        )

        self.tgl_share_config = Toggle(self.settings.share_config)
        self.tgl_share_config.toggled = self._handle_privacy_changed
        priv_lay.addWidget(self._make_toggle_row(
            '附带当前配置与只读状态快照',
            '让 AI 了解当前机型、缓存温度/转速、曲线与灯效设置（只读缓存，不扫硬件）',
            self.tgl_share_config,
        ))

        self.tgl_share_logs = Toggle(self.settings.share_logs)
        self.tgl_share_logs.toggled = self._handle_privacy_changed
        priv_lay.addWidget(self._make_toggle_row(
            '附带近期脱敏运行日志',
            '排障时可开启，附带最近 35 条脱敏日志协助定位温度/连接问题',
            self.tgl_share_logs,
        ))
        self.card.drawer_layout.addWidget(priv_box)

    @staticmethod
    def _make_toggle_row(title: str, desc: str, toggle: Toggle) -> QWidget:
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 2, 0, 2)
        h.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        t = QLabel(title)
        t.setObjectName('RowTitle')
        d = QLabel(desc)
        d.setObjectName('RowDesc')
        d.setWordWrap(True)
        col.addWidget(t)
        col.addWidget(d)
        h.addLayout(col, 1)
        h.addWidget(toggle, 0, Qt.AlignVCenter)
        return row

    def _refresh_key_status(self) -> None:
        masked = self.store.masked_api_key(AiSettings(
            provider=str(self.cmb_provider.currentData() or 'custom'),
            base_url=self.edt_base_url.text()))
        if masked:
            self.lbl_key_status.setText(f'密钥状态：已使用 Windows DPAPI 加密保存（{masked}），不会写入 config.json 或诊断包。')
        else:
            self.lbl_key_status.setText('密钥状态：尚未保存 API Key（如使用本机 Ollama 可留空）。')

    def _toggle_key_visibility(self) -> None:
        hidden = self.edt_api_key.echoMode() == QLineEdit.Password
        self.edt_api_key.setEchoMode(QLineEdit.Normal if hidden else QLineEdit.Password)
        self.btn_show_key.setText('隐藏' if hidden else '显示')

    def _on_provider_changed(self, _index: int) -> None:
        self.edt_api_key.clear()
        pid = str(self.cmb_provider.currentData() or 'custom')
        preset = get_preset(pid)
        if pid != 'custom':
            self.edt_base_url.setText(str(preset.get('base_url') or ''))
            self.edt_model.setText(str(preset.get('default_model') or ''))

        self._refresh_key_status()

    def _collect_settings(self) -> AiSettings:
        return AiSettings(
            enabled=bool(self.toggle.checked),
            provider=str(self.cmb_provider.currentData() or 'custom'),
            base_url=self.edt_base_url.text().strip(),
            model=self.edt_model.text().strip(),
            share_config=bool(self.tgl_share_config.checked),
            share_logs=bool(self.tgl_share_logs.checked),
            temperature=self.settings.temperature,
            timeout_s=self.settings.timeout_s,
        ).normalize()

    def _handle_enable_toggled(self, on: bool) -> None:
        self.settings = self._collect_settings()
        self.settings.enabled = bool(on)
        self.store.save_settings(self.settings)
        self.card.set_status('running' if on else 'ready')
        if self.card.btn_primary is not None:
            self.card.btn_primary.setEnabled(bool(on))
        if on:
            self.card.set_expanded(True)
        if callable(self._on_enabled_changed):
            self._on_enabled_changed(bool(on))
        if callable(self._on_settings_changed):
            self._on_settings_changed()

    def _handle_privacy_changed(self, _on: bool) -> None:
        self.settings = self._collect_settings()
        self.store.save_settings(self.settings)
        if callable(self._on_settings_changed):
            self._on_settings_changed()

    def _handle_save_clicked(self) -> None:
        candidate = self._collect_settings()
        ok, err = validate_base_url(candidate.base_url)
        if not ok:
            self.card.set_progress(err, None)
            return
        if not candidate.model:
            self.card.set_progress('请填写模型名称后再保存', None)
            return
        self.settings = self.store.save_settings(candidate)
        new_key = self.edt_api_key.text().strip()
        if new_key:
            try:
                self.store.save_api_key(new_key, candidate)
                self.edt_api_key.clear()
            except OSError as exc:
                self.card.set_progress(f'保存加密密钥失败：{exc}', None)
                return
        self._refresh_key_status()
        self.card.set_progress('AI 助手配置已保存（密钥已加密保护）', None)
        if callable(self._on_settings_changed):
            self._on_settings_changed()

    def _handle_clear_key(self) -> None:
        ok, err = self.store.clear_api_key()
        if not ok:
            self._refresh_key_status()
            self.card.set_progress(f'清除失败，本次运行已停用自动读取，请重试：{err}', None)
            return
        self.edt_api_key.clear()
        self._refresh_key_status()
        self.card.set_progress('已清除本地加密保存的 API Key', None)
        if callable(self._on_settings_changed):
            self._on_settings_changed()

    def _handle_open_clicked(self) -> None:
        if callable(self._on_open_page):
            self._on_open_page()

    def _handle_test_clicked(self) -> None:
        candidate = self._collect_settings()
        key = self.edt_api_key.text().strip() or self.store.load_api_key(candidate)
        self.card.set_progress('正在测试 API 连通性…', -1)
        self.client.test_connection(candidate, key)

    def _on_test_finished(self, ok: bool, msg: str) -> None:
        prefix = '✓ ' if ok else '✕ '
        self.card.set_progress(prefix + msg, None)

    def cleanup(self) -> None:
        self.client.abort()
