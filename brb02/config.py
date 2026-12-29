# -*- coding: utf-8 -*-
"""配置持久化: %APPDATA%\\Brb02Toolbox\\config.json"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field, asdict

from .config_normalize import (
    ALL_OVERLAY_ITEMS,
    DEFAULT_CURVE,
    DEFAULT_OVERLAY_ITEMS,
    DEFAULT_PRESETS,
    ONBOARD_DEFAULT,
    button_onboard_default,
    estimate_onboard,
    normalize_config,
    onboard_points,
    valid_theme_id,
)


@dataclass
class Config:
    # ---- 连接 ----
    close_official_on_start: bool = True
    device_model: str = 'auto'         # auto | BRB02 | BRB03
    last_device_model: str = ''         # verified by USB identity / exact BLE name
    brb03_ble_address: str = ''
    brb03_fan_percent: bool = False
    brb03_curve_plan: list[int] = field(default_factory=list)
    brb03_curve_profiles: dict = field(default_factory=dict)
    brb03_curve_active: str = '默认'
    brb03_default_curve: list = field(default_factory=lambda: [[20, 1400], [45, 2000], [65, 2800], [80, 3600]])
    brb03_default_curve_source: int = 0
    brb03_fixed_presets: dict = field(default_factory=lambda: {'1': 1600, '2': 2400, '3': 3400})
    brb03_last_fixed_gear: int = 2
    appearance_accent: str = 'default'
    appearance_card_style: str = 'solid'
    appearance_background: str = ''
    appearance_background_blur: int = 0
    appearance_soft_opacity: int = 80
    appearance_liquid_opacity: int = 28
    tray_close_notice: bool = False
    smooth_temperature_display: bool = True
    gpu_read_mode: str = 'auto'          # auto | always | never (dGPU Sleep Guard)
    brb03_curve_temperature: bool = True  # Supply actual host temperatures to an active device curve
    conn_type: str = 'usb'              # 'usb' | 'ble'
    auto_switch: bool = True            # 拔线自动切蓝牙, 插线自动切回 USB
    ble_address: str = ''               # 最近一次成功连接的散热器蓝牙地址 (直连免广播)
    # ---- 外观 ----
    dark: bool = False
    titlebar_btn: str = 'thin'          # 标题栏窗口按钮档位: 'thin' 纤细 | 'normal' 正常
    # ---- 风扇 ----
    fixed_rpm: int = 1200
    pre_curve_rpm: int = 0              # 档位记忆: 开启智能变频前的手动转速 (关闭后恢复)
    restore_on_start: bool = False
    brb02_smart_engine: str = 'onboard'
    brb02_onboard_curve_profiles: dict = field(default_factory=dict)
    brb02_onboard_curve_active: str = '默认'
    brb02_onboard_curve_enabled: bool = False
    brb02_onboard_curve: list = field(default_factory=lambda: onboard_points(ONBOARD_DEFAULT))
    brb02_onboard_curve_source: str = 'cpu'
    brb02_onboard_curve_level: int = 4
    curve_enabled: bool = False
    curve: list = field(default_factory=lambda: [list(x) for x in DEFAULT_CURVE])
    curve_source: str = 'auto'          # auto/cpu/gpu
    curve_hysteresis: int = 80
    # ---- 转速补偿 (2026-10-21 真机标定) ----
    # 设备实测转速比下发目标高约 +200 rpm (1400~2600 区间实测 +140~+250),
    # 与保活周期无关 (0.4s/1.0s/4.0s 三组实测值逐项相同), 属设备端系统性偏移。
    # off=不补偿 | fixed=固定偏移 | loop=用 0x06 实测值闭环微调
    rpm_trim_mode: str = 'off'
    rpm_trim_offset: int = -200         # fixed 模式的下发偏移 (负值 = 压低)
    rpm_trim_limit: int = 400           # 补偿量绝对值上限 (fixed/loop 都受它约束)
    # 音频同步灵敏度: high=小声也亮 / medium=默认 / low=接近官方陡峭度 (见 audio_sync.SENSITIVITY)
    audio_sens: str = 'medium'
    # 曲线方案: {方案名: [[temp,rpm],...]}
    curve_profiles: dict = field(default_factory=dict)
    curve_active: str = '默认'
    # 温度平滑: 采样数(EMA); 尖峰过滤
    temp_smoothing: int = 3             # 1=即时 2/3/5/10=EMA 强度
    spike_filter: bool = True
    # 档位自动切换 (0x24/0x25 的档位字段; 官方档名 低噪/平衡/强效/超频, 设备无制冷片)
    tec_auto_enabled: bool = False      # 风扇档位随温度自动升/降档
    tec_thresholds: list = field(default_factory=lambda: [55, 65, 75])   # L2/L3/L4 进入温度°C
    tec_hysteresis: float = 2.0         # 降档回落滞回 °C
    # ---- 物理按键控制模式 (0.1.10) ----
    # 档位由**设备物理按键**决定, 工具箱「跟随」而非覆盖。每档 (LV1-4) 独立配置:
    # fixed 固定转速，onboard_curve 设备四点，curve 主机 19 点。切换跟随不批量写槽。
    button_follow_enabled: bool = False
    button_profiles: list = field(default_factory=lambda: [
        {'mode': 'fixed', 'rpm': 1200, 'curve': [list(x) for x in DEFAULT_CURVE],
         'onboard_curve': button_onboard_default(i), 'onboard_source': 'cpu'}
        for i in range(4)])
    # 智能启停
    start_stop_enabled: bool = False
    start_stop_off_below: float = 45.0  # 低于此温度关风扇
    start_stop_on_above: float = 50.0   # 高于此温度恢复
    # 自适应学习
    learning_enabled: bool = False
    learning_target: float = 65.0       # 目标稳态温度
    learning_bias: str = 'balanced'     # balanced/cooling/quiet
    learning_offsets: list = field(default_factory=list)   # 每锚点偏移(%), 与19锚点对齐
    # 温升预判
    prediction_enabled: bool = False
    # 温度墙 (0.1.9): 过热保护, 优先级高于一切控制 (含智能启停); 默认关
    temp_wall_enabled: bool = False
    temp_wall_temp: float = 92.0        # 触发温度°C, 降 3°C 滞回解除
    # RGB
    rgb_on: bool = True
    gear_light: bool = False            # 挡位灯联动 (依赖 RGB 写入逆向)
    # 情景
    scene_enabled: bool = False
    # (2026-10-11 清理: 旧字段 `scene_rules` 已删除 —— 它是 0.1.8 前的情景实现, 被
    #  `scene_profiles` 取代后**全库无人读取**, 只留定义和一段归一化代码。旧配置里若
    #  还有该键, load() 会直接忽略 (只 setattr 已知字段), 无兼容问题。)
    # 场景配置 (0.1.9, 官方"情景"同款+增强): 4 槽 × [固定转速/曲线方案/灯效模式 + 进程子串]
    # 每项: {'name': str, 'enabled': bool, 'rpm': int(0=不改), 'scheme': str(''=不改),
    #        'light_mode': int(-1=不改, RGB_MODE_*), 'processes': [前台进程子串,...]}
    scene_profiles: list = field(default_factory=list)
    # 快捷键
    hotkeys_enabled: bool = True
    # 屏幕图片页
    last_image_path: str = ''           # 记住上次选择的图片
    image_fit: str = 'stretch'          # 'stretch'=拉伸铺满 | 'cover'=等比放大后居中裁边
    # 屏幕写入磨损计数 (0.1.9): 累计成功上屏次数
    screen_upload_count: int = 0
    # 设备端开关 (0.1.8, 官方"设备信息"卡同款): 智能启停 (散热器风扇随电脑开关机)
    # 与通电自启 (散热器接入电源自动开机) —— 每次连接成功后经 0x02 下发 (同官方会话开场)。
    device_smart_startstop: bool = False
    device_power_on: bool = True          # 官方默认 = 通电自启开
    # 上传稳定模式 (0.1.8): 开启后图片上传走 0xC6 流控 (每包等设备流控帧, ~34s/张,
    # 永不 0x0C); 关闭 = 节拍式 (~16.8s, 失败自动重传且重传自动回落流控)。
    # ⚠️ 已废弃 (v0.1.18): 「上传稳定模式」(0xC6 流控) 在本设备必卡死 —— 设备会在传到
    # 任意位置后停止回 C6, 而流控必须等 C6。字段保留只为兼容旧 config.json, 代码不再读取。
    upload_stable: bool = False
    # 屏幕参数页显示配置 (0.1.8): 0xC2 SetLcdShowPos 三格的参数 id (最多 3,
    # 顺序=屏幕左右)。默认 [0, 1, 7] = CPU温度/GPU温度/时间 (官方默认)。
    # 可选 id 见 protocol.LCD_PARAM_DEFS。设备槽位/几何随此命令配置。
    param_page_ids: list = field(default_factory=lambda: [0, 1, 7])
    # 屏幕参数页第三槽数据源 (留档, 未启用): 设备三槽标签固画 (GPU℃/CPU℃//%) 且
    # 槽绑定固件固定, 第三槽 (ID03) 数据源选择经真机验证未生效, 暂时搁置。
    # 可选: cpu_load gpu_load ram disk; temps.load_snapshot() 负载体已就绪。
    param_slot3: str = 'cpu_load'
    # 散热器屏幕内容 (v3.21: 信息卡默认, 自定义图片是用户的选择)
    screen_mode: str = 'card'           # 'card'=信息卡(默认) | 'custom'=自定义图片
    screen_param_push_ver: int = 4
    screen_param_push: bool = True      # 1Hz 推送 0x07 实时温度参数页; 板载调速独立喂温
    screen_cards: bool = False          # 情境卡片 (v3.32): 默认关, 有需要的人在设置里开
    screen_card_auto: bool = False      # 自动上屏 (连接恢复 + 日期轮转); 默认关, 用户显式开启
    # 挡位预设
    presets: dict = field(default_factory=lambda: dict(DEFAULT_PRESETS))
    autostart_minimized: bool = False
    page_motion_preview: bool = False    # 可选切页预览；默认保留轻量切换
    motion_fast_mode: bool = False       # 用户选择的流畅优先；系统动效偏好独立生效
    # 灯效模式编码语义版本: 1 = 旧 (0x06=刷新 / 0x08=响应 —— 实为标反);
    # 2 = 定案 (0x06=响应 / 0x08=刷新, 见 PROTOCOL.md §11.4 D2)。
    # 载入旧配置时把场景方案里存的 light_mode 6/8 互换一次, 然后打版本号防重复迁移。
    light_mode_enc: int = 1
    # ---- 性能浮窗 (0.2.1, 类 NVIDIA 统计浮层) ----
    overlay_enabled: bool = False
    overlay_preset: str = 'top_right'       # top_left / top_right / bottom_left / bottom_right / custom
    overlay_x_pct: int = 100                # 横向位置 0..100
    overlay_y_pct: int = 0                  # 纵向位置 0..100
    overlay_layout: str = 'linear'          # linear (线性单列) / dual (双列) / compact (横向紧凑条)
    overlay_bg_opacity: int = 50            # 背景不透明度 0..100 (0 = 全透明仅文字+描边)
    overlay_font_size: str = 'normal'       # small / normal / large
    overlay_font_color: str = 'white'       # white / lightgray / green / blue / orange / custom
    overlay_custom_color: str = '#00ffcc'   # 自定义字体颜色 hex
    overlay_items: list = field(default_factory=lambda: list(DEFAULT_OVERLAY_ITEMS))
    overlay_game_only: bool = False         # 仅在目标进程运行并有呈现帧时显示整个浮窗
    overlay_game_processes: list = field(default_factory=list)  # 浮窗显隐目标进程
    fps_game_only: bool = False             # 仅在目标进程运行并有呈现帧时显示 FPS 数值
    fps_game_processes: list = field(default_factory=list)      # FPS 数值目标进程
    # ---- 系统电源与社区便捷能力 (0.2.2) ----
    sleep_quiet_enabled: bool = True        # Windows 睡眠/休眠前自动静音/释放连接，唤醒恢复
    sleep_rgb_off: bool = True              # 睡眠前自动关闭灯效（仅 Pro 生效）
    github_mirror: str = 'direct'           # GitHub 更新/下载/扩展源: direct / jsdelivr / ghfast / custom
    github_mirror_custom: str = ''          # 自定义 HTTPS 镜像前缀
    resonance_avoid_min: int = 0            # 共振避让区下限 RPM (0=未设置)
    resonance_avoid_max: int = 0            # 共振避让区上限 RPM (0=未设置)
    appearance_theme_id: str = ''
    appearance_theme_overrides: dict = field(default_factory=dict)

    # ---- IO ----
    @classmethod
    def path(cls) -> str:
        base = os.environ.get('APPDATA', os.path.expanduser('~'))
        d = os.path.join(base, 'Brb02Toolbox')
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, 'config.json')

    @classmethod
    def load(cls) -> 'Config':
        try:
            with open(cls.path(), encoding='utf-8') as f:
                data = json.load(f)
            # Earlier beta builds stored the same appearance preferences under BRB03 keys.
            for option in ('accent', 'card_style', 'background', 'background_blur'):
                previous = f'brb03_{option}'
                current = f'appearance_{option}'
                if current not in data and previous in data:
                    data[current] = data[previous]
            cfg = cls()
            for k, v in data.items():
                if hasattr(cfg, k):
                    setattr(cfg, k, v)
            if 'brb02_smart_engine' not in data and cfg.curve_enabled:
                cfg.brb02_smart_engine = 'host'
            version = data.get('screen_param_push_ver')
            migrate = not isinstance(version, int) or version < 4
            if migrate:
                cfg.screen_param_push = True
                cfg.screen_param_push_ver = 4
            cfg._normalize()
            if migrate:
                cfg.save()
            return cfg
        except FileNotFoundError:
            cfg = cls()
            cfg._normalize()
            return cfg
        except Exception:
            # 坏文件改名保留 (可人工找回), 下次 save 不再覆盖它; 静默重置 = 配置无痕全丢
            try:
                os.replace(cls.path(), cls.path() + '.corrupt.bak')
            except OSError:
                pass
            try:
                from brb02.logbuf import LOGBUF
                LOGBUF.write('[config] 配置加载失败, 已改用默认值 (原文件保留为 *.corrupt.bak)')
            except Exception:
                pass
            # ⚠️ 2026-10-08 修复: 旧版直接 `return cls()` —— **跳过了 _normalize()**,
            # 于是"首次运行 (还没有配置文件)"与"配置文件损坏"两种情况都会拿到未归一化的配置
            # (最直观: scene_profiles 为空, 情景编辑器显示 0 槽而不是 4 槽)。
            cfg = cls()
            cfg._normalize()
            return cfg

    def use_onboard_profiles(self):
        return self.brb02_onboard_curve_enabled or (
            not self.curve_enabled and self.brb02_smart_engine == 'onboard')

    def onboard_profile(self, name=None):
        # 无名称时恢复上次成功应用的快照，不能从可编辑的方案库推断。
        if name is None:
            return dict(points=onboard_points(self.brb02_onboard_curve),
                        source=self.brb02_onboard_curve_source, level=self.brb02_onboard_curve_level)
        profile = self.brb02_onboard_curve_profiles.get(name)
        if profile is None and name == '默认':
            if not self.brb02_onboard_curve_profiles:
                return self.onboard_profile()
            return dict(points=onboard_points(ONBOARD_DEFAULT), source='cpu', level=4)
        return profile

    def _normalize(self) -> None:
        """旧配置/手改 JSON 的容错归一: 非法值回默认, 结构修正 (防延迟爆炸)。"""
        normalize_config(self)

    _save_lock = threading.Lock()

    def save(self):
        """原子写 (tmp + os.replace) + 线程锁: GUI 与 worker 并发保存不再交错损坏。"""
        try:
            with self._save_lock:
                # Capture under the same lock as the write. An older caller must
                # not serialize early, pause, then overwrite a newer saved value.
                data = json.dumps(asdict(self), ensure_ascii=False, indent=1)
                tmp = self.path() + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(data)
                os.replace(tmp, self.path())
        except Exception as e:
            try:
                from brb02.logbuf import LOGBUF
                LOGBUF.write(f'[config] 保存失败: {e!r}')
            except Exception:
                pass
