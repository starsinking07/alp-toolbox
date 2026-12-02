"""Expose BRB03 controls in the shared window with model-specific navigation."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from brb02.device_models import GEAR_NAMES, gear_state, model_info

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


def install(window):
    control = window.pages['control']
    controls = control.brb03_panel.controls
    curve = window.pages['curve']
    control._pro_curve_widgets = direct_widgets(curve.layout())
    controls.layout().removeWidget(controls.fan_section)
    curve.layout().addWidget(controls.fan_section, 0, Qt.AlignTop)
    controls.fan_section.hide()
    control._curve_standard = controls.fan_section

    lights = QWidget()
    layout = QVBoxLayout(lights)
    layout.setContentsMargins(6, 4, 6, 4)
    controls.layout().removeWidget(controls.light_section)
    layout.addWidget(controls.light_section)
    layout.addStretch()
    window.pages[LIGHTS_KEY] = lights
    window.wrappers[LIGHTS_KEY] = window._wrap_scroll(lights)
    window.stack.addWidget(window.wrappers[LIGHTS_KEY])

    home = window.pages['status']
    control._home_standard = QLabel('BLACKSHARK  ○ ○ ○')
    control._home_standard.setObjectName('StatVal')
    control._home_standard.setWordWrap(True)
    home.layout().insertWidget(1, control._home_standard)
    control._home_standard.hide()

    gear_bar = QWidget()
    gear_row = QHBoxLayout(gear_bar)
    gear_row.setContentsMargins(0, 0, 0, 0)
    gear_row.setSpacing(8)
    gear_lbl = QLabel('快捷切档')
    gear_lbl.setObjectName('StatCap')
    gear_row.addWidget(gear_lbl)
    gear_btns = []
    for gear_idx, (name, color) in enumerate(zip(GEAR_NAMES, _HOME_GEAR_COLORS), 1):
        btn = QPushButton(name)
        btn.setObjectName('GearBtn')
        btn.setCheckable(True)
        btn.setMinimumHeight(32)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setStyleSheet(f'QPushButton#GearBtn:checked {{ border-color:{color}; }}')
        btn.clicked.connect(lambda _checked=False, g=gear_idx: controls.quick_switch_gear(g))
        gear_row.addWidget(btn, 1)
        gear_btns.append(btn)
    control._home_gear_bar = gear_bar
    control._home_gear_btns = gear_btns
    home.layout().insertWidget(2, gear_bar)
    gear_bar.hide()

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
        control._home_standard.setVisible(standard)
        if hasattr(control, '_home_gear_bar'):
            control._home_gear_bar.setVisible(standard)
        window.sidebar.LABEL['curve'] = '风扇控制' if standard else '曲线'
        window.sidebar._apply_collapsed_text()
        for button in window.sidebar.nav_btns:
            if button._page_key == LIGHTS_KEY:
                button.setVisible(standard)
                button.setEnabled(standard)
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
            for idx, btn in enumerate(control._home_gear_btns, 1):
                btn.blockSignals(True)
                btn.setChecked(state['level'] == idx)
                btn.setEnabled(ready)
                btn.blockSignals(False)

    home = window.pages['status']
    home.smart_control.setVisible(True)
    window._tray_curve_action.setVisible(True)
    window.menu_curve.menuAction().setVisible(True)
    for action in (window._tray_tec_action, window._tray_follow_action):
        action.setVisible(not standard)
