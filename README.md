# S2

飞牛 fnOS 硬件控制台（`wocyber_S2`），适配 arm 平台、fnOS ≥ 0.9.0，默认端口 18899。

当前源码版本以 `s2hwctl/pkg/manifest` 为准（0.0.7.57）。

![S2 硬件控制台首页](docs/screenshot-overview.png)

## 本次更新

- 系统信息卡三项标识恢复纯文字，去掉可复制描边与提示

## 功能概览

- **电源灯 / 硬盘灯**：随磁盘链路与读写状态自动切换，支持手动覆盖
- **风扇温控**：静音 / 性能 / 自定义三预置，CPU 与硬盘双路取高，高温由内核 thermal 接管
- **温度趋势**：CPU 与硬盘温度、占空比实时曲线
- **蜂鸣器**：毫秒级时长可调，开机 / 关机提示音独立开关
- **定时开关机**：每日定时关机 + RTC 唤醒，默认关闭
- **脚本修复**：拖入 .sh / .run 一键执行，实时日志

全部走内核标准接口（`/sys/class/leds`、hwmon、thermal、RTC），不刷 DTB、不装私有驱动。

## 脚本修复窗口

拖入 `.sh` / `.run` 即可执行，实时输出日志；内置只读的硬件自检与诊断收集脚本，兼容模块按需自行装载。

![脚本修复窗口](docs/screenshot-script.png)

## 安装

在 fnOS 应用中心上传 [Releases](https://github.com/guo96107/S2/releases) 里的 `.fpk` 安装包，或在设备上执行：

```bash
sudo appcenter-cli install-fpk -e <env文件> -v <卷号> wocyber_S2-0.0.7.27.fpk
sudo appcenter-cli start wocyber_S2
```

安装向导可设置访问端口（默认 18899）与网页访问口令。

## 仓库结构

```
s2hwctl/
├── app/          源码：程序本体（server 前端后端、守护进程、脚本、模块）
├── pkg/          打包模板
│   ├── manifest  应用元信息：名字、版本、端口、图标、changelog
│   ├── cmd/      安装生命周期脚本（install/upgrade/uninstall/config/main）
│   ├── wizard/   安装向导界面定义（JSON）
│   └── config/   应用「设置」页字段定义
├── auto_pack.py       改完源码自动递增版本并打包
├── repack.py          按 fnOS 规范组装 .fpk
└── watch_and_pack.py  常驻监听，源码变化稳定后自动打包
tests/            离线单元测试（改完先跑这里）
s2-uitest/        真机 UI / 性能测试（需连设备）
docs/             README 配图
```

`app/` 是要装的东西，`pkg/cmd/` 决定怎么装怎么卸，`pkg/wizard/` 决定问用户什么。
发布链路：改 `app/` → 跑 `tests/` → `auto_pack.py` 打包 → 上传 GitHub Release。

## 开发

```bash
python s2hwctl/auto_pack.py --message "本次改动摘要"   # 改完自动打包
python -m unittest discover tests                      # 离线回归
```

## License

见 `s2hwctl/pkg/LICENSE`。
