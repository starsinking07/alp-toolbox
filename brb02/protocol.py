# -*- coding: utf-8 -*-
"""BRB02 风神Pro 散热器协议层 (v3.0.3 固件, 全部经实机验证)。

=== 帧格式 (2026-10 实测确认) ===
  下行/上行: [A5][LEN][CMD][params...][CK] + 0x00 填充至 65 字节
  - LEN = 帧总长 (含 A5、LEN、CMD、CK 所有字节!)
  - CK  = 前面所有字节累加和 & 0xFF
  - USB 传输: libusb 中断传输, EP OUT=0x01 / IN=0x81, 65 字节
  - 设备: VID 0xE2B7 PID 0x7001 (杰理芯片), HID 接口

=== 关键行为 ===
  - 设备每 ~500ms 主动上报状态 (cmd 0x06): 转速/标志
  - 大多数写/查询命令有 5 字节 ACK: [A5][05][CMD][status][tail]
  - ⚠️ 禁止发送 LEN 与实际长度不符、或含非法曲线锚点的帧 —— 会被设备
    存入 flash 并导致开机循环崩溃 (本次联调踩过的坑, 靠恢复出厂救回)

=== 命令总表 (✓=已实测, △=静态分析待验) ===
"""
from __future__ import annotations

import struct
from typing import Callable, Optional

PKT_SIZE = 65
HEADER = 0xA5

# ---- 危险命令 (单一事实来源, 2026-10-21 审计) ----
# 判据: 会复位/重枚举/进 bootloader/写 flash 且不可回滚, 且主机侧没有退出或重建代码。
# 任何探针/盲扫/新功能都必须先查这两个集合, 不要在各工具里各写一份 (以前就漏过 0x04)。
DANGEROUS_CMDS = frozenset({
    0x04,   # 复位/重枚举: USB 停 → 延时 244ms → 重启 (官方仅产测/异常恢复用)
    0x05,   # 进入升级引导: 设备立即以 bootloader VID/PID 2B7E:B651 重枚举, 需拔插恢复
    0x6B,   # 真实语义未解; 实测发 0x6B=00 会导致设备掉线
    0xF0,   # 恢复出厂: flash 损坏时的唯一抢救手段, 但本身会清配置
    0xF1,   # 产测 SetLight
    0xF2,   # 产测 SetFan (百分比 → PWM, 绕过正常调速)
    0xF3,   # 产测族
    0xF4,   # 产测/升级态进出
    0xF5,   # 产测按键推送 (2026-10-21 复核: 与 F0/F1/F2/F4/FC 同级, 之前误标为"不是升级引导"但仍应拦)
    0xFC,   # 产测 SetScreen
})

# 会写 flash 但属于**正常功能**的命令: 不要拉黑, 但调用前必须校验参数 (非法锚点会导致开机循环)。
FLASH_WRITE_CMDS = frozenset({
    0x02,   # 开关机向量 (智能启停/通电自启), 落盘
    0x08,   # 场景模式, 落盘
    0x24,   # 制冷配置: LEN=19 曲线形态的 4 个锚点直写 flash ← 最容易写坏
    0xC0,   # 屏开关, 落盘 (关屏后需 0xC0=1 才恢复)
    0xC2,   # LCD 布局, 落盘
    0xC4,   # 图传握手: 会擦图区
    0xC6,   # 图传块: 写 flash 图区
})

# ---- 已验证命令号 ----
class Cmd:
    ISSUE_SYSTEM_INFO      = 0x07   # ✓ 主机参数推送 (屏幕参数页数据源, 见 build_host_info)
    SYSTEM_INFO_REPORT     = 0x06   # ✓ 设备主动上报: [06][rpm_lo][rpm_hi][flag][ck]
    GET_LCD_SWITCH_STATUS  = 0xC1   # ✓ 读屏开关状态 (0xC0 的读回对, bRam06703); 旧名 GET_FIRMWARE_VERSION 系误标
    SET_LCD_SWITCH         = 0xC0   # ✓ 设置屏开关 (0=关/1=开); 写 bRam06703 + 影子 18868 + 落盘
    GET_RGB_SWITCH         = 0x11   # ✓ [A5][04][11][BA] -> [05][11][on][x]
    SET_COOLING_CONFIG     = 0x24   # ✓ 固定9字节 / 曲线19字节
    GET_CUR_COOLING_CONFIG = 0x25   # ✓ -> [A5][09][25][00][00][01][rpm16][pct]
    GET_ANY_COOLING_CONFIG = 0x26   # ✓ +[form][level] -> 曲线 16B / 固定转速 6B
    GET_CUR_RGB_EFFECTS    = 0x13   # ✓ -> 9字节数据: [配置头5B][R][G][B][动态1B]
    GET_ANY_RGB_EFFECTS    = 0x14   # ✓ +idx -> 12字节
    SET_RGB_EFFECTS        = 0x12   # ✓ (2026-10-02 USBPcap 实测) 参数=GET前5字节原样+RGB
    GET_LCD_SCREEN_SWITCH  = 0x6A   # ⚠️ 弃用: 固件实证 0x6A **不存在** (2026-10-08); 屏开关读用 0xC1
    RESTORE_FACTORY        = 0xF0   # ✓ [A5][04][F0][99] (rescue 用过)
    ENTER_BOOT_MODE        = 0x05   # ✓ [A5][03][05][CK] 短形态即触发 (盲扫实锤, 见 enter_boot_mode)
    GET_FIRMWARE_STRING    = 0x01   # ✓ [A5][03][01][A9] -> 完整版本串
    GET_LCD_SHOW_POS       = 0xC3   # ✓ 参数页布局读回 (0xC2 的读回对, 应答 15B; 固件 FUN_1b496)
    SET_RGB_SWITCH         = 0x10   # ✓ 灯环总开关 (1字节 on/off; 2026-10-24 实证: 写 0/1 后
                                    #    0x11 回读同步变化)。service.set_rgb 早就在手写这条, 此处归位
    GET_COOLING_SOURCE     = 0x23   # ✓ 读制冷控制源 (0=设备自控 / 1=主机托管; 0x22 的读回对)。
                                    #    2026-10-24 判决实验: 0x22=01→0x23=1, =00→0x23=0, 改回→1


def checksum(body: bytes) -> int:
    """累加和校验 (不含 CK 自身)"""
    return sum(body) & 0xFF


def crc16_ccitt(data: bytes) -> int:
    """CRC16-CCITT (poly 0x1021, init 0, 不反转) —— 设备→主机**命令应答**的尾字节算法。

    固件实证 (2026-10-08, 命令分发器反编译): 命令应答尾字节 = 本 CRC 的低字节;
    而主机→设备帧 与 0x06 主动上报 仍用累加和 (checksum)。两者不可混。"""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def build_frame(cmd: int, params: bytes = b'') -> bytes:
    """构建完整帧: [A5][LEN][CMD][params][CK], LEN=总长。调用方负责 pad 到 65。"""
    ln = 3 + len(params) + 1
    if ln > 255:
        # LEN 是单字节, 超限帧会按错误帧界被设备解析 (协议红线, 审计 G17)
        raise ValueError(f'帧长超限: LEN={ln} > 255 (cmd=0x{cmd:02X})')
    body = bytes([HEADER, ln, cmd]) + params
    return body + bytes([checksum(body)])


def parse_frame(rx: bytes) -> Optional[tuple[int, bytes]]:
    """解析 65 字节包 -> (cmd, data)。

    帧界按 LEN 字段切分 (审计 G18): 旧实现先 rstrip(b'\\x00') 再取 LEN —— 当帧的
    CK 恰为 0x00 时, 校验字节连同尾部填充一起被吃掉, LEN 超过剩余长度, 合法帧
    被整帧丢弃。现在直接在原始包上按 LEN 切帧, 不用 rstrip 决定载荷。
    尾字节歧义处理: 先按累加和自检 —— 对得上则尾字节是校验 (裁掉),
    对不上则尾字节是数据 (保留)。设备→主机命令应答使用 CRC16-CCITT 的低字节。
    CRC 低字节恰好等于累加和时也会被裁掉, 命令解析器应按实际载荷长度读取。"""
    if not rx or len(rx) < 4 or rx[0] != HEADER:
        return None
    ln = rx[1]
    if ln < 4 or ln > len(rx):
        return None
    frame = rx[:ln]
    cmd = frame[2]
    rest = frame[3:]
    if rest and checksum(frame[:-1]) == frame[-1]:
        rest = rest[:-1]
    return cmd, rest


# ---- 高层构建器 (全部实测) ----
# 注意: 部分查询帧用 LEN=3 短形态 (实测本固件接受并返回完整数据),
# 与 DLL 静态模板 (LEN=4) 略有出入, 以实机验证结果为准。

def get_firmware_version() -> bytes:
    """实测: -> [A5][09][01]['3.0.3'][tail]"""
    return bytes([HEADER, 0x03, 0x01, checksum(bytes([HEADER, 0x03, 0x01]))])


def get_rgb_switch() -> bytes:
    """DLL 模板帧 [A5][04][11][BA]"""
    return bytes([HEADER, 0x04, 0x11, 0xBA])


def get_cur_cooling() -> bytes:
    """读当前制冷状态。⚠️ 2026-10-06 定案: 请求形态决定应答形态 ——
    LEN=3 短形态 → 15B 全量应答 ([mode][x][on]+4 锚点曲线+[pct], **无 rpm 字段**);
    LEN=4 (`A5 04 25 CE`) → 6B 简版应答 [mode][x][on][rpm16][pct] (本工具箱使用)。
    用短形态会把曲线锚点字节误读成 rpm (45076 案例根因)。"""
    body = bytes([HEADER, 0x04, Cmd.GET_CUR_COOLING_CONFIG])
    return body + bytes([checksum(body)])


def get_any_cooling(level: int = 1, form: int = 1) -> bytes:
    """0x26 读**指定档位**的制冷配置。固件 `dec_1b87c.c case 0x26` 实证:
    参数恰好 2 字节 `[form][level]` (内部长度必须 8 = 线长 6 + 2 seq), 且
    `form ∈ {0,1}`、`level ∈ 1..4`, 越界固件直接 return (无应答)。
    应答 = `[src][form][level]` + 载荷 + CRC:
      form=1 (智能变频曲线) → 12B 锚点, 共 16B;  form=0 (固定转速) → rpm16, 共 6B。
    ⚠️ 旧实现写成 `[A5][06][26][01][01][slot][CK]` —— 多塞了一个 slot 字节 (线长 7 但 LEN=6),
       固件只读前 2 参 ⇒ **slot 被静默忽略**, 永远返回 form=1/level=1 的曲线。
       真机实测 (2026-10-08): slot=1/2/3/4 四帧应答**逐字节相同**, 已定案为 bug。"""
    level = max(1, min(4, int(level)))
    form = 1 if int(form) else 0
    return build_frame(Cmd.GET_ANY_COOLING_CONFIG, bytes([form, level]))


def get_cur_rgb() -> bytes:
    """实测: -> 9 字节数据 (parse_rgb_effect)"""
    return bytes([HEADER, 0x03, 0x13, checksum(bytes([HEADER, 0x03, 0x13]))])


def get_any_rgb(idx: int) -> bytes:
    body = bytes([HEADER, 0x04, Cmd.GET_ANY_RGB_EFFECTS, idx])
    return body + bytes([checksum(body)])


def get_lcd_switch() -> bytes:
    """⚠️ 弃用 (2026-10-08): 固件反编译实证 **0x6A 不存在** (命令分发无此 case)。
    屏开关状态读请用 0xC1 (`Cmd.GET_LCD_SWITCH_STATUS`)。保留仅为历史/兼容。"""
    return bytes([HEADER, 0x03, 0x6A, checksum(bytes([HEADER, 0x03, 0x6A]))])


def get_lcd_switch_status() -> bytes:
    """0xC1 读屏开关状态 (0xC0 的读回对)。固件 `case 0xC1` 返回 `bRam00006703`。
    官方实帧: `A5 04 C1 6A` (LEN=4, 无参数)。"""
    body = bytes([HEADER, 0x04, Cmd.GET_LCD_SWITCH_STATUS])
    return body + bytes([checksum(body)])


def set_lcd_switch(on: bool) -> bytes:
    """0xC0 设置屏开关 (固件 `case 0xC0` 完整解码, 2026-10-08)。
    守卫: 内部长度 == 7 (= 线长 5 + 2 seq) 且 **值 < 2** (只收 0/1), 否则整帧忽略。
    动作: 值变则写 `bRam00006703` (0xC1 读回的那个字节) + 影子 `uRam00018868`
    (**1=屏开 / 2=屏关** —— 传图路径 `dec_1b87c:660` 用 `18868==1` 判断"屏可见才绘制")
    + `bRam00005bc3`, 然后 `FUN_15f34` 落盘 NVM。
    官方用法: 软件启动时连做两次 off→on "眨眼", 强制屏重绘 (cap6: `c0 00`→`c0 01` ×2);
    **与图传无关** (cap6 的两次图传 80s/120s 前后都没有 0xC0)。
    官方实帧: `A5 05 C0 00 6A`(关) / `A5 05 C0 01 6B`(开)。"""
    return build_frame(Cmd.SET_LCD_SWITCH, bytes([1 if on else 0]))


def set_cooling_fixed(rpm: int, level: int = 1, src: int | None = None) -> bytes:
    """固定转速 + 档位 (实测可用)。
    帧: [A5][09][24][src][00][level][rpm16][ck] (src=参照源, 原样保留, PIut02 实践)
    ⚠️ 第三参数是档位 01-04, 不是开关 —— 设备端风扇性能预设 (官方档名
    低噪/平衡/强效/超频, 每档有独立曲线槽; 设备为纯风冷压风式, 无制冷片)。
    固定转速下档位不限制转速 (L1-L4 @3200RPM 实测均不受限)。"""
    rpm = max(0, min(4800, int(rpm)))
    level = max(1, min(4, int(level)))
    return build_frame(Cmd.SET_COOLING_CONFIG,
                       bytes([0x00 if src is None else (int(src) & 0xFF), 0x00, level,
                              rpm & 0xFF, (rpm >> 8) & 0xFF]))


def set_cooling_curve(anchors: list[tuple[int, int]], level: int = 1, src: int | None = None) -> bytes:
    """智能变频曲线: 4 个 (温度°C, 转速RPM) 锚点, 写入指定档位 (01-04) 的曲线槽。
    帧: [A5][13][24][00][01][level][t1][rpm1_16]...[t4][rpm4_16][ck]  —— 19 字节, **无尾字节**。
    ⚠️ 固件 (0x1b87c case 0x24) 要求内部长度恒为 0x15 (= 线长 19), 载荷 [src][01][level]+12B 锚点,
    恰好 15 字节; 旧实现多写一个 0xC8 → 线长 20 (LEN=0x14) → 固件判长不符直接回错误, 曲线写不进去
    (2026-10-08 固件逆向 + 官方 cap5 抓包 `a5 13 24 00 01 01 14 b0 04 ... 0a 73` 实证, 已修)。
    ⚠️ 锚点必须单调合法, 否则会写坏设备配置导致开机循环!"""
    assert len(anchors) == 4, '需要 4 个锚点'
    params = bytes([0x00 if src is None else (int(src) & 0xFF), 0x01, max(1, min(4, int(level)))])
    for t, rpm in anchors:
        params += bytes([t & 0xFF, rpm & 0xFF, (rpm >> 8) & 0xFF])
    return build_frame(Cmd.SET_COOLING_CONFIG, params)


# ---- 屏幕参数页 (0xC2 SetLcdShowPos, 2026-10-06 定案: FanControlPortable/PIut02
# 交叉验证 + capme3/cap6 帧样本吻合; 旧"参数选项"误判已修正) ----
# 0xC2 载荷 = [0x00][pos][条数] + 3×[id][x u16le][y u8]。
# 参数 id 表 (独立于 0x07 的数值 ID): 0=CPU温 1=GPU温 2=CPU负载 3=GPU负载
# 4=风扇转速(设备本地值) 5=磁盘占用 6=内存占用 7=时间。
# 官方默认三项 = [0, 1, 7] (CPU温度/GPU温度/时间)。
# 几何 (pos=0): 三格 x = 10/143/276, y = 100。pos 只标定 0 (>0 无样本, 勿发)。
# 条目必须 4 字节 (3 字节整帧拒绝); 无值读回, ACK 是唯一确认手段。
LCD_PARAM_DEFS = [
    (0, 'CPU 温度'), (1, 'GPU 温度'), (2, 'CPU 负载'), (3, 'GPU 负载'),
    (4, '风扇转速'), (5, '磁盘占用率'), (6, '内存占用'), (7, '时间'),
]
LCD_SHOW_POS_X = (10, 143, 276)
LCD_SHOW_POS_Y = 100


def set_lcd_show_pos(ids, pos: int = 0) -> bytes:
    """构造 0xC2 SetLcdShowPos 帧: 指定参数页三格显示的参数类型与左右顺序。

    ids: 最多 3 个参数 id (LCD_PARAM_DEFS); pos: 布局组号 (仅标定 0, >0 勿发)。
    设备不校验 id (原样透传), 越界 id 会显示空位 —— 调用方须自行过滤。
    发送后等 ACK (cmd=0xC2) 即为唯一确认, 无值读回。"""
    ids = list(ids)[:3]
    if not 0 <= pos <= 0:
        raise ValueError('pos 仅标定 0 (>0 无官方样本, 拒发)')
    params = bytes([0x00, pos & 0xFF, len(ids)])
    for i, pid in enumerate(ids):
        x = LCD_SHOW_POS_X[i % 3]
        params += bytes([pid & 0xFF, x & 0xFF, (x >> 8) & 0xFF, LCD_SHOW_POS_Y])
    return build_frame(0xC2, params)


def get_lcd_show_pos() -> bytes:
    """构造 0xC3 参数页布局读回帧 (0xC2 的读回对)。

    **短形态** `A5 03 C3 6B` (LEN=3, 与 get_cur_rgb 同款; 盲扫正是用
    这一形态拿到 15B 数据帧, 故照抄 —— 0x25 前例证明 LEN 形态会影响应答分支, 不臆改)。
    应答 15B, 与 0xC2 写载荷同模板:
    `[0x00][pos][条数] + 条数×([id][x u16le][y u8])`。
    固件实证 (2026-10-08): FUN_0001b496 从 0x18860+1 拷 15B —— 与 0xC2 同源。
    实测应答 (三次逐字节恒定) `00 00 03 00 6E 00 68 01 D7 00 68 07 26 01 68`
    → id = [0, 1, 7] (官方默认 CPU温/GPU温/时间)。"""
    body = bytes([HEADER, 0x03, Cmd.GET_LCD_SHOW_POS])
    return body + bytes([checksum(body)])


def parse_lcd_show_pos(data: bytes) -> Optional[dict]:
    """解析 0xC3 应答 → {'pos': int, 'count': int, 'items': [(id, x, y), ...]}。

    ⚠️ 实测读回的几何 (x=110/215/294, y=104) 与 0xC2 写的默认几何
    (x=10/143/276, y=100) **不同** —— 回读校验时应只比 id/pos, **勿逐字节比几何**
    (设备侧是否重算几何 / 是否静态表, 见 PROTOCOL §11.4 D3 待真机厘清)。
    应答尾字节为 CRC16 (非累加和) 时 parse_frame 会把它留在 data 末尾, 本解析器
    按 count 只取前 3+count×4 字节, 自动忽略尾字节。"""
    if len(data) < 3:
        return None
    count = data[2]
    items = []
    for i in range(min(count, 3)):
        off = 3 + i * 4
        if off + 4 > len(data):
            break
        items.append((data[off], data[off + 1] | (data[off + 2] << 8), data[off + 3]))
    return {'pos': data[1], 'count': count, 'items': items}


# ---- 设备开关向量 (0x02/0x03, 2026-10-06 定案: FanControlPortable/PIut02 交叉验证
# + capme3 官方会话开场样本 a5 06 02 00 01 与官方 UI 开关状态逐位吻合) ----
# 0x02 写 2 字节向量 [智能启停][通电自启] (0x01=开/0x00=关), 应答 a5 05 02 00;
# 0x03 读同一向量 (空载荷), 应答 cmd=0x03 payload 2 字节同布局。
# 语义: 智能启停 = 散热器风扇随电脑开关机; 通电自启 = 散热器接入电源自动开机。
# 官方每次会话开场都推 0x02 (按 PC 端配置) —— 设备端持久化未知, 跟随官方每连接重推。


def set_on_off_vector(smart_startstop: bool, power_on: bool) -> bytes:
    """构造 0x02 开关向量帧 (智能启停 + 通电自启)。"""
    return build_frame(0x02, bytes([0x01 if smart_startstop else 0x00,
                                    0x01 if power_on else 0x00]))


def get_on_off_vector() -> bytes:
    """构造 0x03 读开关向量帧 (空载荷)。"""
    return build_frame(0x03)


def parse_on_off_vector(data: bytes):
    """0x03 应答 payload (2 字节) → {'smart_startstop': bool, 'power_on': bool}。"""
    if len(data) < 2:
        return None
    return {'smart_startstop': data[0] != 0, 'power_on': data[1] != 0}


def restore_factory() -> bytes:
    """恢复出厂设置 (抢救用)"""
    return build_frame(Cmd.RESTORE_FACTORY)


def enter_boot_mode() -> bytes:
    """进入升级引导 (固件重刷前置)。⚠️ 实锤 (2026-10-06 盲扫误触发):
    cmd=0x05 (DLL coolerEnterBootMode 内部帧构造), 短形态 A5 03 05 CK 即触发,
    设备立即以 bootloader VID/PID 2B7E:B651 重新枚举 (拔插 USB 恢复)。
    旧标注 0xF5 有误 —— 0xF5 实为产测按键推送 (DLL coolerFactoryTestKeyPress)。"""
    return build_frame(Cmd.ENTER_BOOT_MODE)


# ---- 解析器 ----

def parse_status_report(data: bytes) -> Optional[dict]:
    """cmd 0x06 自动上报: data = [rpm_lo][rpm_hi][flag]"""
    if len(data) < 3:
        return None
    return {'rpm': data[0] | (data[1] << 8), 'flag': data[2]}


def parse_cur_cooling(data: bytes) -> Optional[dict]:
    """cmd 0x25 应答解析 (形态感知)。固件 `dec_1b87c.c case 0x25` 实证字段:
    头 3B = `[src][form][level]`, 之后按 form 分流:
      form=0 (固定转速) → 追加 rpm16, 5B;  form=1 (智能变频) → 追加 12B 曲线锚点, 15B。
    CRC 字节可能由 parse_frame 保留, 此时长度分别为 6B / 16B。
    与 0x26 应答**完全同构** (0x26 = 读"指定档位", 0x25 = 读"当前档位")。
    ⚠️ 三个历史键名是误称, 保留仅为兼容: `mode`=参照源(0=CPU/1=GPU, 同 0x22/0x23)、
      `on`=**档位 1..4 (不是开关!)**、`percent`=CRC16-CCITT 尾字节(不是百分比)。
      新代码请用 `src` / `level` / `crc`。
    form=1 时**无独立 rpm 字段** → rpm 返回 None (绝不能把锚点字节当 rpm, 45076 案)。
    rpm 超出物理范围 (>4800) 一律视为解析失败置 None。"""
    if len(data) < 5:
        return None
    src, form, level = data[:3]
    if form == 0 and len(data) in (5, 6):
        rpm = data[3] | (data[4] << 8)
        crc = data[5] if len(data) == 6 else None
    elif form == 1 and len(data) in (15, 16):
        rpm = None
        crc = data[15] if len(data) == 16 else None
    else:
        return None
    if rpm is not None and rpm > 4800:
        rpm = None
    return {'src': src, 'form': form, 'level': level,
            'mode': src, 'on': level,        # 兼容旧键名 (mode=参照源; on 实为档位 1..4)
            'rpm': rpm, 'percent': crc, 'crc': crc}


def parse_firmware_version(data: bytes) -> str:
    """cmd 0x01 应答: ASCII 版本串 (如 3.0.3), 可能带尾部杂字节"""
    import re
    m = re.search(rb'\d+\.\d+\.\d+', data)
    return m.group().decode() if m else ''


def parse_curve(data: bytes) -> Optional[list[tuple[int, int]]]:
    """cmd 0x26 应答 data[3..14]: 4×(温度, 转速16)"""
    if len(data) < 15:
        return None
    pts = []
    for i in range(4):
        t = data[3 + i * 3]
        rpm = data[4 + i * 3] | (data[5 + i * 3] << 8)
        pts.append((t, rpm))
    return pts


def parse_rgb_effect(data: bytes) -> Optional[dict]:
    """cmd 0x13 应答: [模式][速度16LE][亮度][单彩][R][G][B][可选尾字节]。
    字段语义 2026-10-02 USBPcap 抓官方软件实测。"""
    if len(data) < 8:
        return None
    return {'mode': data[0],
            'speed': data[1] | (data[2] << 8),
            'brightness': data[3],
            'color_mode': data[4],
            'rgb': (data[5], data[6], data[7]),
            'extra': data[8] if len(data) > 8 else 0,
            'cfg': bytes(data[:5])}     # 配置头 5B (device.set_rgb_color 挡位灯回写依赖此键)


# 灯效模式 ID (全部实测: 用户切换各模式时 USBPcap 抓取 0x12 帧)
# ⚠️ 2026-10-08 定案修正: **响应 = 0x06 / 刷新 = 0x08** (旧值 08/06 弄反了)。
#   三条独立证据:
#   ① 固件 dec_1b87c.c case 0x16: `entry[当前槽位][0] == 0x06` 才复位动画计数器
#      (= IssueMouseKeyPress 的响应门控);
#   ② 真机探针 (两种顺序各测一遍): 写 byte0=0x06 → `0x16` 应答 `00 16`(是响应);
#      写 byte0=0x08 → `01 37`(非响应);
#   ③ 官方 pcap (capme2_user.pcap, 19076 包) 全程只有 2 个 `0x16` 帧, 且都落在
#      活动模式 = 0x06 的窗口内 (101.184s 写 06 → 107.173/107.835 两个 0x16 → 107.902 写 08)。
#   注: LIGHTING.md §4 旧表把 06 标"刷新"、08 标"响应", 系抓包时按 UI 位置误标, 已一并修正。
RGB_MODE_FLOW = 0x11        # 彩色流动
RGB_MODE_CYCLE = 0x02       # 彩色循环
RGB_MODE_BREATH = 0x03      # 呼吸
RGB_MODE_STEADY = 0x04      # 常亮
RGB_MODE_BLINK = 0x05       # 闪烁
RGB_MODE_REACTIVE = 0x06    # 响应 (键鼠按下联动; 设备侧只有此值会让 0x16 生效)
RGB_MODE_REFRESH = 0x08     # 刷新
RGB_MODE_AUDIO = 0x07       # 音频同步 (需另以 ~5Hz 推 0x15 电平流, 见 service._start_audio)
RGB_COLOR_SINGLE = 0x01     # 单色
RGB_COLOR_MULTI = 0x0A      # 彩色


def set_rgb_effect(mode: int, speed: int, brightness: int,
                   color_mode: int, rgb: tuple[int, int, int],
                   color_option: int | None = None) -> bytes:
    """完整灯效写入: [A5][0C][12][模式][速度16LE][亮度][单彩][R][G][B][CK]。
    speed = 周期 ms (官方滑条范围 1000~5000, 左慢右快); brightness 0~100;
    color_mode 01=单色 0a=彩色; rgb = 色调 (单色模式下的颜色)。
    ⚠️ 音频同步(0x07)需要配套 0x15 电平流, GUI 暂不提供该模式。"""
    r, g, b = rgb
    mode_b = (mode & 0xFF) if color_option is None else (
        ((int(color_option) & 0x0F) << 4) | (mode & 0x0F))
    # payload[0] 高 4 位 = 配色选项序号 (0 彩虹/1 蓝紫追逐/2 黄绿/3 红蓝/4 橙紫,
    # 仅彩色流动槽位 1 生效); 低 4 位 = 模式槽位 (PIut02 DLL 静态分析)
    params = bytes([mode_b & 0xFF, speed & 0xFF, (speed >> 8) & 0xFF,
                    max(10, min(100, int(brightness))) & 0xFF,
                    color_mode & 0xFF, r & 0xFF, g & 0xFF, b & 0xFF])
    return build_frame(Cmd.SET_RGB_EFFECTS, params)


def set_rgb_color(cfg_head: bytes, rgb: tuple[int, int, int]) -> bytes:
    """挡位灯: 写当前灯效颜色。

    真格式 (2026-10-02 USBPcap 抓官方软件实测确认):
      [A5][0C][12][cfg_head 5B 原样][R][G][B][CK]
    cfg_head = 最近一次 GET 0x13 应答的前 5 字节。
    颜色是当前灯效 (流动/呼吸等) 的色调, 换挡联动即改这 3 字节。
    ⚠️ DLL 里的 nibble 打包版本 (0x1000E4A0) 是旧固件遗留, 3.0.3 会无视, 勿用。"""
    r, g, b = rgb
    params = bytes(cfg_head[:5]) + bytes([r & 0xFF, g & 0xFF, b & 0xFF])
    return build_frame(Cmd.SET_RGB_EFFECTS, params)


def build_host_info(entries: list[tuple[int, int]]) -> bytes:
    """0x07 主机参数推送 —— 散热器屏幕参数页的唯一数据源, 官方 1-9Hz 持续推;
    第三方从不推则参数页纯白 (本工具箱白屏问题的根因)。

    帧: [A5][1A][07][项数] + 项数×[ID][值lo][值hi] + [CK], 官方 7 项 = 26 字节。
    ID 语义 (cap6 152s/153 帧 USBPcap 实测, tools/analyze_07_ids.py):
      00=CPU温(73-78) 01=CPU功(42-43, 疑, 备选负载%) 02=GPU功(17-25, 疑, 备选负载%)
      03=未明(0-13 跳动, 疑磁盘) 04=官方跳过不发 05=未明(恒74, 疑内存%)
      06=GPU温(52-54) 07=时钟=当日分钟数 (1108 = 18:28 与抓包时刻吻合; 屏幕按
      值/60:值%60 渲染, 误发 HHMM 会显示 PM 33:58, 用户实测定案)。
    ⚠️ 早期抓包曾误判为 5×f32 全零保活信封 —— 值全零时两种视图字节相同,
    cap6 真值帧定案为 [ID][值16LE] 结构。"""
    params = bytes([len(entries) & 0xFF])
    for k, v in entries:
        v = max(0, min(0xFFFF, int(v)))
        params += bytes([k & 0xFF, v & 0xFF, (v >> 8) & 0xFF])
    return build_frame(Cmd.ISSUE_SYSTEM_INFO, params)


def set_control_source(src: int = 0x01) -> bytes:
    """0x22 控制源 set (实测; 01=PC 主机)。官方会话开场发一次, replay_07 同款前置。"""
    return build_frame(0x22, bytes([src & 0xFF]))
