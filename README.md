# Alp 工具箱

Alp 是黑鲨风神 Pro（BRB02）和黑鲨风神（BRB03）的第三方 Windows 散热器工具箱。可通过 USB 或蓝牙 BLE 连接，查看温度和转速，并按机型控制风扇和灯效。

**作者** 苏晓沉（StarSinking）

## 下载与机型支持

| 机型 | 当前版本 | 主要功能 |
| --- | --- | --- |
| **黑鲨风神 Pro（BRB02）** | **v0.2.1 正式版**，2026-11-06 发布。[下载安装包](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.1/Alp-toolbox-setup-v0.2.1-release.exe) | 固定转速、智能变频、物理按键跟随、RGB 灯效、USB 屏幕图传 |
| **黑鲨风神（BRB03）** | **0.2.2 Beta 系列测试中**，安装包由测试渠道分发 | 低噪、平衡、强效固定档，智享四点曲线，机身灯带、标志灯和档位灯。设备无屏幕 |

正式版适用于 Windows 10 / 11。下载安装包后双击运行，可在「关于」页检查更新。公开发布和安装包校验值见 [GitHub Releases](https://github.com/starsinking07/alp-toolbox/releases) · [v0.2.1 发布说明](docs/releases/RELEASE-NOTES-v0.2.1.md) · [v0.2.1 SHA256](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.1/SHA256SUMS-v0.2.1.txt)。

## 界面预览

以下为 **0.2.2 Beta v5 Design Preview** 的模拟界面。

| BRB02 状态页 · 浅色实色 | BRB03 智享曲线 · 深色柔透 |
| --- | --- |
| ![BRB02 模拟状态页，显示 CPU、GPU 温度及风扇转速](docs/readme/preview-brb02.png) | ![BRB03 模拟智享曲线，显示四个温控点、CPU 温源和实际转速](docs/readme/preview-brb03.png) |

## BRB02 正式版功能

- USB 和蓝牙 BLE 双通道连接，有线连接优先。状态页显示 CPU / GPU 温度、功耗和实际风扇转速。
- 支持 5 档手动预设、15 点滑条、智能变频与温度墙。开启「跟随物理按键」后，可为机身每档设置固定转速或独立曲线。
- 支持 RGB 灯效、档位灯和场景设置。使用 USB 可上传图片到 428 × 142 屏幕，也可手动恢复信息卡或开启自动上屏。
- 支持性能浮窗、浅色／深色主题、托盘驻留和开机自启。

## 0.2.2 开发进展

当前公开开发源码基于 Beta v8，并包含托盘右键菜单的高 DPI 修复。稳定下载见上方 v0.2.1 正式版。0.2.2 正在集中验收升级、开机托盘及实际设备控制，Beta 安装包由测试渠道分发。

- **BRB02** 支持 USB／BLE、手动转速、曲线、物理按键跟随和 USB 屏幕图传。
- **BRB03** 支持 USB／BLE、固定档、智享四点曲线及 CPU／GPU 温源配置。可调范围以设备回读为准。
- **后台与界面** 分为散热器控制、传感器与按需打开的控制面板。开机托盘注册失败时会自动重试。BRB03 连接后再打开面板时会补齐读回，遭拒的调速请求会解除界面忙碌。
- **开发者模拟** 可在无设备环境查看两种机型。本地源码运行示例见下文。

[Beta v8 说明](docs/releases/RELEASE-NOTES-v0.2.2-beta-v8.md) · [BRB03 已整理的协议证据](docs/protocol/brb03-20261109/README.md)

## 连接与故障排查

- **USB 识别不到设备**：换用支持数据传输的 USB 线，完全退出黑鲨装备箱后再连接。
- **蓝牙扫描不到设备**：先确认设备在广播。BRB03 测试版可在散热器刚通电或重启时启动扫描。旧配对导致连接失败时，可在 Windows 蓝牙设置中移除设备后重试。
- **CPU 温度显示 `-- °C`**：查看工具箱的提示。读取 CPU 温度通常需要以管理员权限运行，并正确安装随正式版安装包提供的 PawnIO 驱动。
- **反馈问题**：提供机型、工具箱版本或构建号、连接方式和复现步骤。可从「关于 → 导出诊断包」获取日志。[提交 Issue](https://github.com/starsinking07/alp-toolbox/issues)

## 源码运行

Windows 上使用 Python 3.14 可以启动当前开发源码。首次试用可用模拟模式查看 BRB03，替换为 BRB02 可查看风神 Pro。

```powershell
git clone https://github.com/starsinking07/alp-toolbox.git
cd alp-toolbox
py -3.14 -m pip install PySide6 pywin32 pyusb libusb-package pythonnet bleak
py -3.14 -B alp_main_entry.py --simulate --model BRB03 --channel usb
```

有散热器时，运行 `py -3.14 -B alp_main_entry.py` 进入真实设备模式。传感器读取使用 LibreHardwareMonitor 和相应驱动。检出 `v0.2.1` 可查看稳定版的对应源码。

## 仓库导航

- [程序源码](brb02/) · [安装器](installer/) · [构建工具](tools/) · [测试](tests/)
- [发布档案与校验值](docs/releases/) · [BRB02 通信协议](docs/protocol/PROTOCOL.md) · [灯效协议](docs/protocol/LIGHTING.md) · [开发历程](docs/DEVLOG.md)

## 关于项目

作者负责需求、设备实验和产品决策，AI 参与代码与文档。感谢 [FanControlPortable](https://github.com/Doongjohn/FanControlPortable) 提供界面参考，[LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) 提供传感器读取，以及测试者提供设备与协议反馈。

本项目为非官方工具，与黑鲨及小米无关。请在确认协议字段含义后发送手动调试命令。作者不对因使用本软件造成的任何损失负责。

[MIT 许可证](LICENSE) © 2026 苏晓沉（StarSinking）
