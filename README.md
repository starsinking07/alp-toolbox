# Alp 工具箱

Alp 是黑鲨风神 Pro（BRB02）和黑鲨风神（BRB03）的第三方 Windows 散热器工具箱，支持 USB 与蓝牙 BLE 连接。

## 下载与版本通道（Release vs Beta）

适用于 Windows 10 / 11（64 位），两种机型共用同一个安装包。从 `v0.2.3-beta-1226` 起，**Beta 预发布测试版同步发布至 GitHub Releases（标记为 Pre-release）**。

> **通道定位说明**：
> - **Release（正式版）不一定是最稳定的**：正式版仅代表阶段性打包快照，发布频率较低，未必包含最新问题修复；
> - **Beta（预发布测试版）更新最频繁，包含更多新功能与最新修复**：推荐愿意尝鲜或需要最新修复的用户下载使用。软件内「关于 → 更新通道」切换为 **预发布** 即可自动检查 Beta 更新。

### Beta 预发布版 · `v0.2.3-beta-1229`（更新最频繁 · 更多新功能）

- [下载安装包（推荐）](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.3-beta-1229/Alp-toolbox-setup-v0.2.3-beta-1229.exe)
- [下载便携版](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.3-beta-1229/Alp-toolbox-portable-v0.2.3-beta-1229.zip)
- [发行说明与 SHA-256](https://github.com/starsinking07/alp-toolbox/releases/tag/v0.2.3-beta-1229) · [本地归档说明](docs/releases/RELEASE-NOTES-v0.2.3-beta-1229.md)

### Release 正式版 · `v0.2.2`（阶段性快照 · 不一定最新/最稳）

- [下载安装包](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.2/Alp-toolbox-setup-v0.2.2-release.exe)
- [下载便携版](https://github.com/starsinking07/alp-toolbox/releases/download/v0.2.2/Alp-toolbox-portable-v0.2.2.zip)
- [发行说明](https://github.com/starsinking07/alp-toolbox/releases/tag/v0.2.2) · [全部版本列表](https://github.com/starsinking07/alp-toolbox/releases) · [隐私与权限说明](PRIVACY.md)

## 功能

- **风神 Pro（BRB02）**：支持 USB／BLE、手动档位、主机 19 点智能曲线（自动 / CPU / GPU 温控源）、板载四点曲线、物理按键 4 档跟随、灯效与 USB 屏幕图传。
- **风神（BRB03）**：支持 USB／BLE、固定档、智享四点温控曲线、CPU／GPU 温源、机身灯带、标志灯和档位灯。可调范围以设备回读为准。
- **后台和电源保护**：由散热器控制、传感器和按需启动的控制面板分工；支持托盘驻留、Windows 睡眠联动、独显休眠保护、温度墙与智能启停。
- **扩展插件与外观**：支持实色 / 柔透 / 液态玻璃主题热加载；可在「设置 → 扩展」按需启用内置可选「AI 助手」（默认关闭、自带 API Key 经 DPAPI 加密隔离、修改均需前后对比确认并支持一键撤销）或按需安装「性能浮窗」。[Alp 扩展中心](https://github.com/starsinking07/alp-toolbox-plugins)
- **整洁安装目录**：新版安装包采用 `app/`、`docs/`、`tools/`、根快捷方式与 `Uninstall.exe` 5 项结构，覆盖升级旧版自动清理残留并迁移旧自启路径。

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
