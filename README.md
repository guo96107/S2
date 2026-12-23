# S2

飞牛 fnOS 硬件控制台（`wocyber_S2`），适配 arm 平台、fnOS ≥ 0.9.0，默认端口 18899。

当前源码版本以 `s2hwctl/pkg/manifest` 为准（0.0.7.85）。

完整更新日志见 [CHANGELOG.md](CHANGELOG.md)。

![S2 3D 登录页](docs/screenshot-login-3d.png)

## 登录页

桌面端是一台可以直接拖拽转动的 3D 主机：点机箱电源键弹出访问口令，风扇图标切换「关 / 转 / 转 + 灯」三态，底部工具栏可缩放、开关地面网格、重置视角。整个页面零外链、单文件内联，不走 CDN。

<p>
<img src="docs/screenshot-login.png" width="600" alt="桌面登录卡片">
<img src="docs/screenshot-login-mobile.png" width="150" alt="手机登录页">
</p>

手机端按 UA 分流成纯密码页，不加载 3D 模型；密码显隐用「显示 / 隐藏」文字按钮，输入口令后点「进入控制台」或按回车提交（不再自动登录），登录成功后卡片淡出再跳转。未登录手机访问 `/` 直接返回密码页，首屏资源等密码框渲染后的空闲时段再预取。

## 功能概览

![控制台首页](docs/screenshot-overview.png)

- **电源灯 / 硬盘灯**：随磁盘链路与读写状态自动切换，支持手动覆盖
- **风扇温控**：静音 / 性能 / 自定义三预置，CPU 与硬盘双路取高，高温由内核 thermal 接管
- **温度趋势**：CPU 与硬盘温度、占空比实时曲线
- **蜂鸣器**：毫秒级时长可调，开机 / 关机提示音独立开关
- **定时开关机**：每日定时关机 + RTC 唤醒，默认关闭
- **脚本修复**：拖入 .sh / .run 一键执行，实时日志
- **在线升级**：系统信息卡里手动检查 GitHub Releases，一键下载并通过应用中心安装

全部走内核标准接口（`/sys/class/leds`、hwmon、thermal、RTC），不刷 DTB、不装私有驱动。

> 截图取自本地预览环境，系统信息里的机型与硬件为宿主机数据，真机上是 S2 的实际值。

## 脚本修复窗口

拖入 `.sh` / `.run` 即可执行，实时输出日志；内置只读的硬件自检与诊断收集脚本，兼容模块按需自行装载。

每条脚本右侧带状态徽标：`内置`（随包只读）、`已安装` / `未安装`（外置脚本与 `.run` 模块；运行成功后转已安装）。随包脚本固化在软件内，不会因误删而丢失，删除/丢弃入口均被禁用；已安装的脚本和安装包留在清单里，不再自动移入回收站。

![脚本修复窗口](docs/screenshot-script.png)

## 安装

在 fnOS 应用中心上传 [Releases](https://github.com/guo96107/S2/releases) 里的 `.fpk` 安装包，或在设备上执行：

```bash
sudo appcenter-cli install-local -d <解包目录> -e <env文件> -v <卷号> -a yes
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

打包产物命名固定为 `releases/S2-hwctl-<版本>-arm.fpk`（纯 ASCII，例：`S2-hwctl-0.0.7.85-arm.fpk`）。
0.0.7.82 起不再生成 `S2控制台-<版本>-<摘要>.fpk` 那份中文名副本：更新器与 GitHub Release 资产都按 `S2-hwctl-<版本>-arm.fpk` 这个名字找，留两份只会分不清哪份是发布版；`--message` 的摘要仍然写进 `pkg/manifest` 的 `changelog`。

## 开发

```bash
python s2hwctl/auto_pack.py --message "本次改动摘要"   # 改完自动打包，产出 releases/S2-hwctl-<版本>-arm.fpk
python -m unittest discover tests                      # 离线回归
python tools/preview_server.py                         # 本地预览（18899）
```

## License

见 `s2hwctl/pkg/LICENSE`。
