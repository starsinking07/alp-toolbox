# -*- coding: utf-8 -*-
"""主题系统: 对齐 FanControl 真机截图的视觉体系 (悬浮圆角侧栏/大圆角卡片/柔和阴影)。"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPalette, QPen, QPixmap


def _pen(color: str, width: float) -> QPen:
    pen = QPen(QColor(color), width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    return pen


LIGHT = {
    # 《UI复刻细节手册》§3.1 精确对表 (FanControl 亮色令牌原值)
    'bg': '#f6f8fc',
    'fg': '#111827',
    'card': '#ffffff',
    'muted': '#edf2f9', 'muted_fg': '#66758a',
    'border': '#e1e7f0',
    'input': '#d3ddea',
    'primary': '#2f6df6', 'primary_fg': '#ffffff',
    'danger': '#dc2626',
    'sidebar': '#ffffff', 'sidebar_border': '#e5ebf4', 'sidebar_accent': '#eef4ff',
    'hot': '#ef4444', 'warm': '#f97316', 'ok': '#10b981',
    'chip_bg': '#e8eefc', 'chip_border': '#d5e0fa',
    'shadow': '0 10px 30px -12px rgba(23,31,54,0.10), 0 2px 6px -2px rgba(23,31,54,0.05)',
    'shadow_soft': '0 4px 14px -6px rgba(23,31,54,0.08)',
    'tile': '#f5f7fb',
    'hover_line': '#c9d8fb',
    'nav_indicator': '#cddcfd',   # primary@24% 混 sidebar (§2 滑块)
}

DARK = {
    # §3.1 暗色令牌原值 (此前已基本一致, 补齐 input/sidebar 族)
    'bg': '#07090d', 'fg': '#eef2f7',
    'card': '#11161d', 'muted': '#1a2029', 'muted_fg': '#98a2b3',
    'border': '#232a35',
    'input': '#2b3442',
    'primary': '#ff4b26', 'primary_fg': '#fff7f3',
    'danger': '#ef4444',
    'sidebar': '#0a0d12', 'sidebar_border': '#202631', 'sidebar_accent': '#171c24',
    'hot': '#ef4444', 'warm': '#fb923c', 'ok': '#34d399',
    'chip_bg': 'rgba(255,75,38,0.12)', 'chip_border': 'rgba(255,75,38,0.30)',
    'shadow': '0 12px 34px -14px rgba(0,0,0,0.65)',
    'shadow_soft': '0 4px 14px -6px rgba(0,0,0,0.5)',
    'tile': '#161c24',
    'hover_line': 'rgba(255,75,38,0.4)',
    'nav_indicator': '#451c17',   # primary@24% 混 sidebar (§2 滑块)
}

CHART = {
    'cpu': ('#2f6df6', '#6aa6ff'),
    'gpu': ('#f97316', '#ff9a62'),
    'fan': ('#10b981', '#34d399'),
    'grid': ('#e8edf5', '#252b35'),
    'tick': ('#6b7280', '#98a2b3'),
}


def chart_color(key: str, dark: bool) -> str:
    return CHART[key][1] if dark else CHART[key][0]


def temp_color(temp, dark=False) -> str:
    if not temp:
        return '#98a2b3'
    if temp > 85:
        return '#ef4444'
    if temp > 75:
        return '#fb923c' if dark else '#f97316'
    return DARK['primary'] if dark else LIGHT['primary']


def _chevron_path(dark: bool) -> str:
    """生成下拉箭头小图 (QSS image 引用; QSS 三角形边框技巧不生效)"""
    import os
    base = os.environ.get('APPDATA', '.')
    d = os.path.join(base, 'Brb02Toolbox')
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f'chevron_{"dark" if dark else "light"}.png').replace('\\', '/')
    pm = QPixmap(24, 24)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(_pen('#98a2b3', 2.4))
    p.drawLine(QPointF(7, 9), QPointF(12, 14))
    p.drawLine(QPointF(12, 14), QPointF(17, 9))
    p.end()
    pm.save(path)
    return path


_ACCENT_COLORS = {
    'blue': ('#1c5ed7', '#78a9ff'),
    'teal': ('#00776c', '#4ed4be'),
    'violet': ('#6d43d2', '#ae95ff'),
    'orange': ('#bd461d', '#ff875e'),
}


def theme_colors(dark: bool, accent: str = 'default') -> dict:
    base = DARK if dark else LIGHT
    colors = _ACCENT_COLORS.get(accent)
    if not colors:
        return base
    result = dict(base)
    primary = QColor(colors[1] if dark else colors[0])

    def blend(color, ratio):
        background = QColor(color)
        return QColor(*(round(a + (b - a) * ratio)
                        for a, b in zip(background.getRgb()[:3], primary.getRgb()[:3]))).name()

    result.update(primary=primary.name(), primary_fg='#0b1020' if dark else '#ffffff',
                  chip_bg=blend(base['card'], .14), chip_border=blend(base['card'], .28),
                  sidebar_accent=blend(base['sidebar'], .12),
                  nav_indicator=blend(base['sidebar'], .26), hover_line=blend(base['card'], .4))
    return result


def appearance_colors(dark: bool, accent: str, *, liquid: bool = False) -> dict:
    colors = theme_colors(dark, accent)
    if not liquid:
        return colors
    # Keep opaque palettes for popup windows and translucent surfaces for in-window controls.
    if dark:
        return dict(colors, card='#233348', tile='rgba(29,45,64,155)',
                    muted='rgba(46,65,84,198)', muted_fg='#bac9d9',
                    border='#61798e', control='rgba(38,58,79,187)',
                    focus='rgba(42,61,83,227)', caption='#d5e3ed')
    return dict(colors, card='#e7eff3', tile='rgba(222,237,241,151)',
                muted='rgba(216,232,238,211)', muted_fg='#435873',
                border='#a8bac9', control='rgba(228,241,243,184)',
                focus='rgba(232,243,245,222)', caption='#435873')


def build_qss(dark: bool, accent: str = 'default', soft_cards: bool = False, *, liquid: bool = False, soft_opacity: int = 80) -> str:
    t = appearance_colors(dark, accent, liquid=liquid)
    control = t.get('control', t['card'])
    focus = t.get('focus', t['card'])
    close_button = f'QPushButton#WinBtnClose {{ background: {control}; color: {t["caption"]}; }}' if liquid else ''
    surface = t['card']
    outline = 'transparent'
    sidebar = t['sidebar']
    sidebar_border = t['sidebar_border']
    if liquid:
        surface = sidebar = sidebar_border = 'transparent'
    elif soft_cards:
        base = QColor(surface).getRgb()[:3]
        accent_rgb = QColor(t['primary']).getRgb()[:3]

        def stop(weight, opacity):
            red, green, blue = (round(a + (b - a) * weight)
                                for a, b in zip(base, accent_rgb))
            return f'rgba({red},{green},{blue},{opacity})'

        opacity = round(255 * soft_opacity / 100)
        surface = (f'qlineargradient(x1:0, y1:0, x2:0.84, y2:1, '
                   f'stop:0 {stop(0.16, opacity)}, stop:1 {stop(0.055, opacity)})')
        sidebar = surface
        outline = sidebar_border = t['chip_border']
    chevron = _chevron_path(dark).replace('\\', '/')
    primary_c = QColor(t['primary'])
    ok_c = QColor(t['ok'])
    ok_bg = f'rgba({ok_c.red()},{ok_c.green()},{ok_c.blue()},0.16)'
    ok_bd = f'rgba({ok_c.red()},{ok_c.green()},{ok_c.blue()},0.38)'
    primary_hover = primary_c.darker(106).name()
    primary_pressed = primary_c.darker(116).name()
    qss = f"""
* {{
    font-family: "Manrope", "Microsoft YaHei UI", "Segoe UI", sans-serif;
    outline: none;
}}
QMainWindow, QWidget#AppShell {{
    background: {t['bg']}; color: {t['fg']};
    border-radius: 14px;
}}
QWidget#AppShellSquare {{ border-radius: 0; }}
QWidget#ContentArea {{ background: transparent; }}
QToolTip {{
    background: {t['card']}; color: {t['fg']}; border: 1px solid {t['border']};
    border-radius: 8px; padding: 6px 10px; font-size: 12px;
}}

/* ---- 数字读数: Manrope + 等宽数字特性 (代码里 setFeature tnum) ---- */
QLabel#StatVal, QWidget#TitleBadge, QWidget#TitleBadgeActive, QLabel#HeroRpm {{
    letter-spacing: 0.01em;
}}

/* ---- SpinBox: 隐藏原生上下箭头, 干净输入框 (对齐原版 NumberInput) ---- */


/* ---- 卡片: 大圆角 + 柔和阴影 ----
   border 常态 1px 透明 + :hover 换色 —— 两侧同宽, hover 时不跳版 (QSS 无 transition,
   "升起感"由 motion.attach_card_hover 的阴影动画补上, 边框色瞬切即可)。 */
QFrame[card="true"] {{
    background: {surface}; border: 1px solid {outline};
    border-radius: 22px;
}}
QFrame[card="true"]:hover {{ border-color: {t['hover_line']}; }}
QLabel#CardTitle {{ font-size: 15px; font-weight: 700; color: {t['fg']}; background: transparent; }}
QLabel#CardHint  {{ font-size: 12px; color: {t['muted_fg']}; background: transparent; }}
QLabel#PageTitle {{ font-size: 24px; font-weight: 800; color: {t['fg']}; background: transparent; }}

/* ---- 标题栏徽章: 白底胶囊 ---- */
QWidget#TitleBar {{ background: transparent; }}
QWidget#TitleBadge {{
    background: {t['card']}; border: 1px solid {t['border']};
    border-radius: 18px; padding: 6px 16px; font-size: 13px; font-weight: 600;
    color: {t['muted_fg']};
}}
QWidget#TitleBadgeActive {{
    background: {t['card']}; border: 1px solid {t['chip_border']};
    border-radius: 18px; padding: 6px 16px; font-size: 13px; font-weight: 700;
    color: {t['primary']};
}}
QPushButton#WinBtn {{
    border: none; background: transparent; border-radius: 8px;
    color: {t['muted_fg']}; font-size: 13px;
}}
QPushButton#WinBtn:hover {{ background: {t['muted']}; color: {t['fg']}; }}
QPushButton#WinBtn:pressed {{ background: {t['border']}; color: {t['fg']}; }}
{close_button}
QPushButton#WinBtnClose:hover {{ background: #ef4444; color: white; }}
QPushButton#WinBtnClose:pressed {{ background: #dc2626; color: white; }}

/* ---- 悬浮侧栏舱 (§2: 圆角悬浮 dock; Qt 无 backdrop-filter, 用实底近似) ---- */
QWidget#Sidebar {{
    background: {sidebar}; border: 1px solid {sidebar_border}; border-radius: 20px;
}}
/* 选中滑块指示器 (§2: 独立绝对定位 pill, primary@24% 混 sidebar 底) */
QWidget#NavIndicator {{
    background: {t['nav_indicator']}; border-radius: 14px;
    border-top: 1px solid rgba(255,255,255,0.10);
}}
QLabel#Brand {{
    color: {t['primary']}; font-size: 21px; font-weight: 800;
    background: transparent;
}}
QPushButton#DockBtn {{
    border: none; background: transparent; border-radius: 14px;
    color: {t['muted_fg']}; font-size: 13px; font-weight: 600; text-align: left;
    padding: 0 14px; min-height: 48px;
}}
QPushButton#DockBtn:hover {{ background: {t['muted']}; color: {t['fg']}; }}
QPushButton#DockBtn:pressed {{ background: {t['chip_bg']}; color: {t['primary']}; }}
/* 收起态: 按钮只有 44px 宽, 而 padding 0 14px + 图标 21px = 49px 已超宽, 加上
   text-align:left 会把图标挤偏 (用户反馈"图标左右空白不对称")。收起态改成居中 + 零内边距。 */
QPushButton#DockBtn[collapsed="true"] {{ text-align: center; padding: 0; }}
QPushButton#DockBtn:checked, QPushButton#DockBtn:checked:hover {{
    background: transparent; color: {t['primary']}; font-weight: 700;
}}

/* ---- 按钮 ---- */
QPushButton {{
    background: {control}; color: {t['fg']}; border: 1px solid {t['border']};
    border-radius: 12px; padding: 9px 18px; font-size: 13px; font-weight: 600;
}}
QPushButton:hover {{ border-color: {t['hover_line']}; }}
QPushButton:pressed {{ background: {t['muted']}; border-color: {t['primary']}; }}
QPushButton:disabled {{ color: {t['muted_fg']}; background: {t['muted']}; }}
QPushButton#Primary {{
    background: {t['primary']}; color: {t['primary_fg']}; border: none; font-weight: 700;
    padding: 10px 22px;
}}
QPushButton#Primary:hover {{ background: {primary_hover}; }}
QPushButton#Primary:pressed {{ background: {primary_pressed}; }}
QPushButton#Primary:disabled {{ background: {t['muted']}; color: {t['muted_fg']}; }}
QPushButton#GearBtn {{
    background: {t['tile']}; border: 1px solid {t['border']};
    border-radius: 16px; padding: 10px 14px; text-align: left; font-size: 13px;
}}
QPushButton#GearBtn:hover {{ border-color: {t['hover_line']}; }}
QPushButton#GearBtn:pressed {{ background: {t['muted']}; border-color: {t['primary']}; }}
QPushButton#GearBtn:checked {{ border: 2px solid {t['primary']}; }}

/* ---- 瓦片 / 设置行 ---- */
QFrame#StatTile {{ background: {t['tile']}; border: none; border-radius: 16px; }}
QFrame#StatTile QLabel {{ background: transparent; border: none; }}
QLabel#StatCap {{ font-size: 12px; color: {t['muted_fg']}; }}
QLabel#StatVal {{ font-size: 16px; font-weight: 700; color: {t['fg']}; }}
QFrame#SettingRow {{
    background: {t['tile']}; border: none; border-radius: 16px;
}}
QFrame#SettingRow:hover {{ background: {t['muted']}; border-left: 2px solid {t['primary']}; }}
QFrame#SettingRow QLabel {{ background: transparent; }}
QLabel#RowTitle {{ font-size: 14px; font-weight: 600; color: {t['fg']}; background: transparent; }}
QLabel#RowDesc {{ font-size: 12px; color: {t['muted_fg']}; background: transparent; }}
QFrame#IconBox {{
    background: {t['muted']}; border: none; border-radius: 12px;
}}
QLabel#IconChar {{ font-size: 15px; color: {t['muted_fg']}; background: transparent; }}

/* ---- 分段页签 ---- */
QWidget#SegmentBar {{ background: {t['tile']}; border-radius: 16px; }}
QPushButton#Segment {{
    background: transparent; border: none; border-radius: 13px;
    color: {t['muted_fg']}; font-size: 14px; font-weight: 600; min-height: 44px;
}}
QPushButton#Segment:hover {{ color: {t['fg']}; }}
QPushButton#Segment:pressed {{ background: {t['muted']}; }}
QPushButton#Segment:checked {{
    background: {t['chip_bg']}; color: {t['primary']}; font-weight: 700;
}}

QSlider::groove:horizontal {{ height: 8px; border-radius: 4px; background: {t['muted']}; }}
QSlider::sub-page:horizontal {{ background: {t['primary']}; border-radius: 4px; }}
QSlider::handle:horizontal {{
    width: 18px; height: 18px; margin: -6px 0; border-radius: 9px;
    background: {t['primary']}; border: 2px solid {t['card']};
}}
/* 禁用态 (2026-10-08): 此前无此规则 ⇒ 被禁用的滑条仍是主色蓝, 看起来像可用 ——
   屏幕图片页"缩放与位置"在「拉伸铺满」下禁用时尤其误导 (用户以为滑条坏了)。 */
QSlider::sub-page:horizontal:disabled {{ background: {t['muted']}; border-radius: 4px; }}
QSlider::handle:horizontal:disabled {{
    width: 18px; height: 18px; margin: -6px 0; border-radius: 9px;
    background: {t['muted_fg']}; border: 2px solid {t['card']};
}}

/* ---- 输入控件: 无边框灰底 (分数 DPI 下无边框=无伪影), 聚焦主色描边 ---- */
QComboBox, QSpinBox, QLineEdit {{
    background: {t['tile']}; color: {t['fg']};
    border: 2px solid transparent; border-radius: 12px;
    padding: 6px 12px; font-size: 13px; font-weight: 600;
}}
QComboBox:hover, QSpinBox:hover, QLineEdit:hover {{ background: {t['muted']}; }}
QComboBox:focus, QSpinBox:focus, QLineEdit:focus {{
    background: {focus}; border-color: {t['primary']};
}}
/* 禁用态 (2026-10-11): 此前输入控件没有 :disabled 规则 ⇒ 被禁用的下拉/数字框仍是正常配色,
   完全看不出不可编辑 (物理按键页在"智能变频"档, "固定转速/常用转速"该变灰却没变灰)。
   与滑条同一类问题 —— 禁用就要看得出来。 */
QComboBox:disabled, QSpinBox:disabled, QLineEdit:disabled {{
    background: {t['muted']}; color: {t['muted_fg']}; border-color: transparent;
}}
QComboBox::drop-down:disabled {{ border: none; }}
QComboBox:disabled QAbstractItemView {{ background: {t['muted']}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QSpinBox::up-button, QSpinBox::down-button {{
    width: 0; height: 0; border: none; background: transparent;
}}
QSpinBox::up-arrow, QSpinBox::down-arrow {{ image: none; width: 0; height: 0; }}
QComboBox::down-arrow {{
    image: url({chevron}); width: 14px; height: 14px;
}}
QComboBox QAbstractItemView {{
    background: {t['card']}; color: {t['fg']};
    border: 1px solid {t['border']}; border-radius: 14px;
    padding: 6px; outline: none;
    selection-background-color: {t['chip_bg']}; selection-color: {t['primary']};
}}
QComboBoxPrivateContainer {{
    background: {t['card']}; border-radius: 14px;
}}
QComboBox QAbstractItemView::item {{
    min-height: 34px; border-radius: 9px; padding: 4px 10px; margin: 1px 2px;
    color: {t['fg']}; background: transparent;
}}
QComboBox QAbstractItemView::item:selected, QComboBox QAbstractItemView::item:hover {{
    background: {t['chip_bg']}; color: {t['primary']};
}}

QCheckBox {{ font-size: 13px; color: {t['fg']}; spacing: 8px; background: transparent; }}
QCheckBox::indicator {{
    width: 18px; height: 18px; border-radius: 5px;
    border: 1px solid {t['border']}; background: {t['card']};
}}
QCheckBox::indicator:checked {{ background: {t['primary']}; border-color: {t['primary']}; }}

QProgressBar {{ background: {t['muted']}; border: none; border-radius: 4px; }}
QProgressBar::chunk {{ background: {t['primary']}; border-radius: 4px; }}

QLabel#HeroRpm {{ font-size: 30px; font-weight: 800; }}
QLabel#Muted {{ color: {t['muted_fg']}; font-size: 12px; background: transparent; }}
QLabel#WarnBanner {{
    background: {t['chip_bg']}; color: {t['primary']};
    border: 1px solid {t['chip_border']}; border-radius: 14px; padding: 10px 16px;
    font-size: 13px; font-weight: 600;
}}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar#PageScrollBar:vertical {{ background: rgba(115,135,156,42); border-radius: 5px; }}
QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 5px; min-height: 30px; }}
QScrollBar::handle:horizontal {{ background: {t['border']}; border-radius: 5px; min-width: 30px; }}
QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover {{ background: {t['muted_fg']}; }}
QScrollBar#PageScrollBar::handle:disabled {{ background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page, QAbstractScrollArea::corner {{ background: transparent; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget {{ background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}

/* ---- 扩展中心 (对齐 FanControl 卡片与工具栏视觉, 复用主主题令牌) ---- */
QLineEdit#ExtSearch {{
    background: {t['card']}; color: {t['fg']};
    border: 1px solid {t['border']}; border-radius: 18px;
    padding: 0 16px; font-size: 13px; font-weight: 500;
}}
QLineEdit#ExtSearch:hover {{ border-color: {t['hover_line']}; background: {t['card']}; }}
QLineEdit#ExtSearch:focus {{ border-color: {t['primary']}; background: {focus}; }}
QPushButton#ExtFilterPill {{
    background: {t['tile']}; color: {t['muted_fg']};
    border: 1px solid {t['border']}; border-radius: 14px;
    padding: 0 15px; font-size: 12px; font-weight: 600;
}}
QPushButton#ExtFilterPill:hover {{ color: {t['fg']}; border-color: {t['hover_line']}; }}
QPushButton#ExtFilterPill:checked {{
    background: {t['primary']}; color: {t['primary_fg']};
    border-color: {t['primary']}; font-weight: 700;
}}
QFrame#ExtIconBox {{
    background: {t['chip_bg']}; border: 1px solid {t['chip_border']};
    border-radius: 12px;
}}
QLabel#ExtVerPill {{
    background: {t['tile']}; color: {t['muted_fg']};
    border: 1px solid {t['border']}; border-radius: 10px;
    padding: 3px 10px; min-height: 18px; font-size: 11px; font-weight: 600;
}}
QLabel#ExtModePill {{
    background: {t['chip_bg']}; color: {t['primary']};
    border: 1px solid {t['chip_border']}; border-radius: 10px;
    padding: 3px 10px; min-height: 18px; font-size: 11px; font-weight: 600;
}}
QLabel#ExtStatusPill {{
    background: {t['muted']}; color: {t['muted_fg']};
    border: 1px solid {t['border']}; border-radius: 10px;
    padding: 3px 10px; min-height: 18px; font-size: 11px; font-weight: 700;
}}
QLabel#ExtStatusPill[status="running"] {{
    background: {ok_bg}; color: {t['ok']}; border-color: {ok_bd};
}}
QLabel#ExtStatusPill[status="ready"] {{
    background: {t['chip_bg']}; color: {t['primary']}; border-color: {t['chip_border']};
}}
QLabel#ExtStatusPill[status="absent"] {{
    background: {t['muted']}; color: {t['muted_fg']}; border-color: {t['border']};
}}
QPushButton#ExtActionBtn {{
    background: {t['tile']}; color: {t['fg']};
    border: 1px solid {t['border']}; border-radius: 10px;
    padding: 5px 12px; font-size: 12px; font-weight: 600;
}}
QPushButton#ExtActionBtn:hover {{ background: {t['muted']}; border-color: {t['hover_line']}; }}
QPushButton#ExtActionBtn:pressed {{ background: {t['chip_bg']}; border-color: {t['primary']}; }}
QPushButton#ExtActionBtn:disabled {{ color: {t['muted_fg']}; background: {t['muted']}; }}
QFrame#ExtDivider {{
    background: {t['border']}; border: none; max-height: 1px; min-height: 1px;
}}
QFrame#ExtSubCard {{
    background: transparent; border: 1px solid {t['border']};
    border-radius: 16px;
}}
QFrame#ExtSubCard:hover {{ border-color: {t['hover_line']}; }}
QFrame#ExtNoticeBox {{
    background: {t['tile']}; border: 1px solid {t['border']};
    border-radius: 14px;
}}
"""
    return qss


def build_palette(dark: bool, accent: str = 'default', *, liquid: bool = False) -> QPalette:
    """应用级调色板 —— 深色模式的最后一块拼图。

    QSS 只能罩住挂了规则/objectName 的控件; 裸 QLabel (无显式颜色、无 objectName)
    的文字走 Qt 调色板 = 浅色系统的黑字, 深色下全部不可见 (hero 标题/FAQ 问题行/
    日志文本/开源仓库行等)。Fusion + 深色调色板是标准兜底, 顺带把原生弹窗
    (QMessageBox/QMenu/提示框) 一并染深。"""
    t = appearance_colors(dark, accent, liquid=liquid)
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor(t['card']))
    pal.setColor(QPalette.WindowText, QColor(t['fg']))
    pal.setColor(QPalette.Base, QColor(t['card']))
    pal.setColor(QPalette.AlternateBase, QColor(t['card'] if liquid else t['muted']))
    pal.setColor(QPalette.Text, QColor(t['fg']))
    pal.setColor(QPalette.Button, QColor(t['card'] if liquid else t['muted']))
    pal.setColor(QPalette.ButtonText, QColor(t['fg']))
    pal.setColor(QPalette.ToolTipBase, QColor(t['card']))
    pal.setColor(QPalette.ToolTipText, QColor(t['fg']))
    pal.setColor(QPalette.Highlight, QColor(t['primary']))
    pal.setColor(QPalette.HighlightedText, QColor(t['primary_fg'] if accent != 'default' else '#ffffff'))
    try:
        pal.setColor(QPalette.PlaceholderText, QColor(t['muted_fg']))
    except Exception:
        pass
    pal.setColor(QPalette.Disabled, QPalette.WindowText, QColor(t['muted_fg']))
    pal.setColor(QPalette.Disabled, QPalette.Text, QColor(t['muted_fg']))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(t['muted_fg']))
    return pal
