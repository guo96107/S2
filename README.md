# S2

飞牛 fnOS 硬件控制台（`wocyber_S2`），适配 arm 平台、fnOS ≥ 0.9.0，默认端口 18899。

当前源码版本以 `s2hwctl/pkg/manifest` 为准（0.0.7.57）。

![S2 3D 登录页](docs/screenshot-login-3d.png)

## 登录页

桌面端是一台可以直接拖拽转动的 3D 主机：点机箱电源键弹出访问口令，风扇图标切换「关 / 转 / 转 + 灯」三态，底部工具栏可缩放、开关地面网格、重置视角。整个页面零外链、单文件内联，不走 CDN。

<p>
<img src="docs/screenshot-login.png" width="600" alt="桌面登录卡片">
<img src="docs/screenshot-login-mobile.png" width="150" alt="手机登录页">
</p>

手机端按 UA 分流成纯密码页，不加载 3D 模型；输入 4 位以上口令后停手约 0.7 秒自动登录，失败两次即退回手动点击，避免把服务端失败配额耗光。

## 本次更新（0.0.7.57）

- 登录页改为 3D 主机视图，手机端分流为 3.4 KB 纯密码页
- 两端登录卡片统一浅色主题，输入正确口令自动登录
- 登录页 gzip 压缩 + 登录阶段数据预热，手机首屏从 3.4 KB 降到 1.6 KB
- 风扇叶片、硬盘图标跨端一致，修复旧 WebView 下图标变黑 / 透明

## 功能概览

![控制台首页](docs/screenshot-overview.png)

- **电源灯 / 硬盘灯**：随磁盘链路与读写状态自动切换，支持手动覆盖
- **风扇温控**：静音 / 性能 / 自定义三预置，CPU 与硬盘双路取高，高温由内核 thermal 接管
- **温度趋势**：CPU 与硬盘温度、占空比实时曲线
- **蜂鸣器**：毫秒级时长可调，开机 / 关机提示音独立开关
- **定时开关机**：每日定时关机 + RTC 唤醒，默认关闭
- **脚本修复**：拖入 .sh / .run 一键执行，实时日志

全部走内核标准接口（`/sys/class/leds`、hwmon、thermal、RTC），不刷 DTB、不装私有驱动。

> 截图取自本地预览环境，系统信息里的机型与硬件为宿主机数据，真机上是 S2 的实际值。

## 脚本修复窗口

拖入 `.sh` / `.run` 即可执行，实时输出日志；内置只读的硬件自检与诊断收集脚本，兼容模块按需自行装载。

![脚本修复窗口](docs/screenshot-script.png)

## 安装

在 fnOS 应用中心上传 [Releases](https://github.com/guo96107/S2/releases) 里的 `.fpk` 安装包，或在设备上执行：

```bash
sudo appcenter-cli install-fpk -e <env文件> -v <卷号> wocyber_S2-0.0.7.57.fpk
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
tools/            本地预览服务
docs/             README 配图
```

`app/` 是要装的东西，`pkg/cmd/` 决定怎么装怎么卸，`pkg/wizard/` 决定问用户什么。
发布链路：改 `app/` → 跑 `tests/` → `auto_pack.py` 打包 → 上传 GitHub Release。

## 开发

```bash
python s2hwctl/auto_pack.py --message "本次改动摘要"   # 改完自动打包
python -m unittest discover tests                      # 离线回归
python tools/preview_server.py                         # 本地预览（18899）
```

## License

见 `s2hwctl/pkg/LICENSE`。
