# Alp 工具箱

Alp 是黑鲨风神 Pro（BRB02）和黑鲨风神（BRB03）的第三方 Windows 散热器工具箱，支持 USB 与蓝牙 BLE 连接。

## 下载 v0.2.2

适用于 Windows 10 / 11（64 位）。两种机型均可使用同一个安装包。

- [下载安装包](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.2/Alp-toolbox-setup-v0.2.2-release.exe)
- [下载便携版](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.2/Alp-toolbox-portable-v0.2.2.zip)
- [发行说明与 SHA-256](https://github.com/starsinking07/alp-toolbox/releases/tag/v0.2.2) · [隐私与权限说明](PRIVACY.md)

## 功能

- **风神 Pro（BRB02）**支持手动档位、智能变频、物理按键跟随、灯效与 USB 屏幕图传。
- **风神（BRB03）**支持固定档、智享四点温控曲线、CPU／GPU 温源、机身灯带、标志灯和档位灯。可调范围以设备回读为准。
- **后台和电源保护**由散热器控制、传感器和按需启动的控制面板分工。支持托盘驻留、Windows 睡眠联动和独显休眠保护。
- **性能浮窗**可从「设置 → 扩展」按需安装，显示帧率、温度及转速。[Alp 扩展中心](https://github.com/starsinking07/alp-toolbox-plugins)

## 界面预览

下图使用模拟设备数据。

| BRB02 状态页 | BRB03 智享曲线 |
| --- | --- |
| ![BRB02 状态页](docs/readme/preview-brb02.png) | ![BRB03 智享曲线](docs/readme/preview-brb03.png) |

## 源码运行

Windows 上可用 Python 3.14 运行模拟设备。将 `BRB03` 改成 `BRB02` 可查看风神 Pro。

```powershell
git clone https://github.com/starsinking07/alp-toolbox.git
cd alp-toolbox
py -3.14 -m pip install PySide6 pywin32 pyusb libusb-package pythonnet bleak
py -3.14 -B alp_main_entry.py --simulate --model BRB03 --channel usb
```

实际设备模式使用 `py -3.14 -B alp_main_entry.py`。读取 CPU 温度通常需要管理员权限及 PawnIO 驱动。遇到连接问题时，可完全退出同时控制设备的黑鲨装备箱，并确认 USB 线具备数据传输功能。提交反馈时，请附上机型、版本、连接方式与复现步骤。[问题反馈](https://github.com/starsinking07/alp-toolbox/issues)

## 仓库导航

- [程序源码](brb02/) · [安装器](installer/) · [构建工具](tools/)
- [发布档案](docs/releases/) · [BRB02 通信协议](docs/protocol/PROTOCOL.md) · [灯效协议](docs/protocol/LIGHTING.md) · [BRB03 协议资料](docs/protocol/brb03-20261109/README.md)

作者 StarSinking。感谢设备测试者、界面参考项目与传感器库开发者。[FanControlPortable](https://github.com/Eureka-o/FanControlPortable) · [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)

[MIT 许可证](LICENSE)
