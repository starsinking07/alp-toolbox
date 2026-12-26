# -*- coding: utf-8 -*-
"""Thin host integration glue connecting AI Assistant into MainWindow and Extensions tab."""
from __future__ import annotations

from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QComboBox

from brb02.gui.theme import appearance_colors
from brb02.gui.widgets import Toggle, style_combo_popup

from . import AI_PAGE_KEY
from .extension_card import AiExtensionController
from .page import AiAssistantPage
from .storage import AiSettingsStore


def ensure_ai_store(window) -> AiSettingsStore:
    store = getattr(window, 'ai_store', None)
    if store is not None:
        return store
    if getattr(window, 'simulated', False):
        tmp = TemporaryDirectory(prefix='alp-sim-ai-')
        window._ai_temporary = tmp
        store = AiSettingsStore(tmp.name)
    else:
        window._ai_temporary = None
        store = AiSettingsStore()
    window.ai_store = store
    return store


def install_ai_assistant(window) -> None:
    """Attach the optional AI Assistant sidebar button and page to MainWindow."""
    store = ensure_ai_store(window)
    settings = store.load_settings()

    page = AiAssistantPage(window.ctx, store)
    window.pages[AI_PAGE_KEY] = page
    window.wrappers[AI_PAGE_KEY] = window._wrap_scroll(page)
    window.stack.addWidget(window.wrappers[AI_PAGE_KEY])

    sidebar = window.sidebar
    btn = sidebar._make_btn('AI 助手', AI_PAGE_KEY, 'ai')
    layout = sidebar.layout()
    insert_at = max(0, layout.count() - 3)  # Right after primary NAV items, before stretch + About.
    layout.insertWidget(insert_at, btn)
    sidebar.nav_btns.insert(-1, btn)
    sidebar._apply_collapsed_text()
    btn.setVisible(bool(settings.enabled))
    window._ai_nav_btn = btn


def set_ai_assistant_enabled(window, enabled: bool) -> None:
    btn = getattr(window, '_ai_nav_btn', None)
    if btn is not None:
        btn.setVisible(bool(enabled))
        window.sidebar._sync_art_position()
    if not enabled and getattr(window, '_cur_page_key', '') == AI_PAGE_KEY:
        window.switch_page('status')
    page = getattr(window, 'pages', {}).get(AI_PAGE_KEY)
    if page is not None and hasattr(page, 'refresh_status'):
        page.refresh_status()


def mount_ai_extension_card(control_page, accent: str, dark: bool) -> None:
    """Mount the AI Assistant card inside ControlPage's ExtensionsPanel."""
    prev = getattr(control_page, 'ai_ext_ctrl', None)
    if prev is not None:
        try:
            prev.cleanup()
        except Exception:
            pass
    main = control_page.ctx.get('main')
    cfg = control_page.ctx.get('cfg')
    simulated = bool(control_page.ctx.get('simulated'))
    if main is not None:
        store = ensure_ai_store(main)
    else:
        store = getattr(control_page, '_fallback_ai_store', None)
        if store is None:
            if simulated:
                control_page._fallback_ai_tmp = TemporaryDirectory(prefix='alp-sim-ai-ctrl-')
                store = AiSettingsStore(control_page._fallback_ai_tmp.name)
            else:
                store = AiSettingsStore()
            control_page._fallback_ai_store = store

    def _on_enabled(on: bool):
        if main is not None:
            set_ai_assistant_enabled(main, on)
        if hasattr(control_page, 'extensions_panel'):
            control_page.extensions_panel.apply_filters()

    def _on_open():
        if main is not None and hasattr(main, 'switch_page'):
            main.switch_page(AI_PAGE_KEY)

    def _on_settings_changed():
        page = getattr(main, 'pages', {}).get(AI_PAGE_KEY) if main is not None else None
        if page is not None and hasattr(page, 'refresh_status'):
            page.refresh_status()

    ctrl = AiExtensionController(
        store=store,
        accent=accent,
        dark=dark,
        simulated=simulated,
        on_enabled_changed=_on_enabled,
        on_open_page=_on_open,
        on_settings_changed=_on_settings_changed,
        parent=control_page.extensions_panel,
    )
    control_page.ai_ext_ctrl = ctrl
    control_page.extensions_panel.add_card(ctrl.card)
    for toggle in ctrl.card.findChildren(Toggle):
        try:
            toggle.set_dark(dark, accent)
        except Exception:
            pass
    if main is not None and hasattr(main, 'appearance_accent'):
        colors = appearance_colors(
            dark,
            main.appearance_accent(),
            liquid=getattr(cfg, 'appearance_card_style', 'solid') == 'liquid',
        )
        for combo in ctrl.card.findChildren(QComboBox):
            style_combo_popup(combo, colors)


def shutdown_ai_assistant(window) -> None:
    page = getattr(window, 'pages', {}).get(AI_PAGE_KEY)
    if page is not None and hasattr(page, 'shutdown'):
        try:
            page.shutdown()
        except Exception:
            pass
    ctrl_page = getattr(window, 'pages', {}).get('control')
    ext_ctrl = getattr(ctrl_page, 'ai_ext_ctrl', None) if ctrl_page is not None else None
    if ext_ctrl is not None and hasattr(ext_ctrl, 'cleanup'):
        try:
            ext_ctrl.cleanup()
        except Exception:
            pass
    tmp = getattr(window, '_ai_temporary', None)
    if tmp is not None:
        window._ai_temporary = None
        try:
            tmp.cleanup()
        except OSError:
            pass
