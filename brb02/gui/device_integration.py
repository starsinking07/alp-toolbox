"""Mount shared device pages and select their model-specific controls."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from brb02.brb03_profiles import resolve_brb03_fixed_rpm
from brb02.device_models import GEAR_NAMES, gear_state, model_info
from brb02.gui.widgets import make_card

LIGHTS_KEY = 'brb03_lights'
_HOME_GEAR_COLORS = ('#22c55e', '#3b82f6', '#a855f7', '#ff7a18')


def direct_widgets(layout):
    result = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.widget():
            result.append(item.widget())
        elif item.layout():
            result.extend(direct_widgets(item.layout()))
    return result


class _LightsPage(QWidget):
    """Unified sidebar lights host; triggers Pro lighting readback when opened directly."""

    def __init__(self, control, parent=None):
        super().__init__(parent)
        self._control = control

    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._control.pro_light_section.isHidden():
            self._control.request_pro_light_refresh()


def install(window):
    control = window.pages['control']
    controls = control.brb03_panel.controls
    curve = window.pages['curve']
    control._pro_curve_widgets = direct_widgets(curve.layout())
    controls.layout().removeWidget(controls.fan_section)
    curve.layout().addWidget(controls.fan_section, 0, Qt.AlignTop)
    controls.fan_section.hide()
    control._curve_standard = controls.fan_section

    lights = _LightsPage(control)
    layout = QVBoxLayout(lights)
    layout.setContentsMargins(6, 4, 6, 4)
    controls.layout().removeWidget(controls.light_section)
    layout.addWidget(control.pro_light_section)
    layout.addWidget(controls.light_section)
    layout.addStretch()
    standard = model_info(window.worker.device)['model'] == 'BRB03'
    control.pro_light_section.setVisible(not standard)
    controls.light_section.setVisible(standard)
    window.pages[LIGHTS_KEY] = lights
    window.wrappers[LIGHTS_KEY] = window._wrap_scroll(lights)
    window.stack.addWidget(window.wrappers[LIGHTS_KEY])

    home = window.pages['status']
    gear_card, _, gear_card_layout = make_card(None)
    head_row = QHBoxLayout()
    head_row.setSpacing(10)
    card_title = QLabel('机身档位与快捷切换')
    card_title.setObjectName('CardTitle')
    head_row.addWidget(card_title)
    head_row.addStretch(1)
    control._home_standard = QLabel('BLACKSHARK  ○ ○ ○')
    control._home_standard.setObjectName('StatCap')
    control._home_standard.setStyleSheet(
        'font-size:12px; font-weight:700; padding:4px 12px;'
        'border-radius:12px; background:rgba(47,109,246,0.10); color:#2f6df6;'
    )
    head_row.addWidget(control._home_standard, 0, Qt.AlignVCenter)
    gear_card_layout.addLayout(head_row)

    hint_lbl = QLabel('点击切换散热器档位，并与机身实体按键实时同步')
    hint_lbl.setObjectName('CardHint')
    hint_lbl.setWordWrap(True)
    gear_card_layout.addWidget(hint_lbl)

    gear_row = QHBoxLayout()
    gear_row.setSpacing(12)
    gear_btns = []
    for gear_idx, (name, color) in enumerate(zip(GEAR_NAMES, _HOME_GEAR_COLORS), 1):
        sub = '温控曲线' if gear_idx == 4 else f'{resolve_brb03_fixed_rpm(window.cfg, gear_idx)} RPM'
        btn = QPushButton(f'{name}\n{sub}')
        btn.setObjectName('GearBtn')
        btn.setCheckable(True)
        btn.setMinimumHeight(64)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet(f'QPushButton#GearBtn:checked {{ border-color:{color}; }}')
        btn.clicked.connect(lambda _checked=False, g=gear_idx: controls.quick_switch_gear(g))
        gear_row.addWidget(btn, 1)
        gear_btns.append(btn)
    gear_card_layout.addLayout(gear_row)
    control._home_gear_bar = gear_card
    control._home_gear_btns = gear_btns
    home.layout().insertWidget(1, gear_card)
    gear_card.hide()

    window.sidebar.LABEL = dict(window.sidebar.LABEL)


def update(window):
    standard = model_info(window.worker.device)['model'] == 'BRB03'
    control = window.pages['control']
    controls = control.brb03_panel.controls
    if not hasattr(control, '_curve_standard'):
        return

    if getattr(window, '_standard_navigation', None) != standard:
        window._standard_navigation = standard
        for widget in control._pro_curve_widgets:
            widget.setVisible(not standard)
        control._curve_standard.setVisible(standard)
        control.pro_light_section.setVisible(not standard)
        controls.light_section.setVisible(standard)
        control._home_standard.setVisible(standard)
        if hasattr(control, '_home_gear_bar'):
            control._home_gear_bar.setVisible(standard)
        window.sidebar.LABEL['curve'] = '风扇控制' if standard else '曲线'
        window.sidebar._apply_collapsed_text()
        for button in window.sidebar.nav_btns:
            if button._page_key in ('screen', 'buttons'):
                button.setVisible(not standard)
                button.setEnabled(not standard)
        window.sidebar.mark(window._cur_page_key)

    if standard:
        cooling = getattr(window.worker.device, 'last_cooling', None)
        state = gear_state((cooling or {}).get('level'))
        controls.update_device_state(cooling)
        leds = ' '.join('●' if i < state['led_count'] else '○' for i in range(3))
        description = ' · 三灯彩色循环' if state['rainbow'] else ' · 机身换档自动同步'
        control._home_standard.setText(f"BLACKSHARK  {leds}   {state['name']}{description}")
        if hasattr(control, '_home_gear_btns'):
            ready = bool(window.is_connected and not controls.busy)
            for idx, (btn, name) in enumerate(zip(control._home_gear_btns, GEAR_NAMES), 1):
                sub = '温控曲线' if idx == 4 else f'{resolve_brb03_fixed_rpm(window.cfg, idx, cooling)} RPM'
                btn.blockSignals(True)
                btn.setText(f'{name}\n{sub}')
                btn.setChecked(state['level'] == idx)
                btn.setEnabled(ready)
                btn.blockSignals(False)

    home = window.pages['status']
    home.smart_control.setVisible(True)
    window._tray_curve_action.setVisible(True)
    window.menu_curve.menuAction().setVisible(True)
    for action in (window._tray_tec_action, window._tray_follow_action):
        action.setVisible(not standard)
