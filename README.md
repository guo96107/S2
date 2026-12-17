# S2

飞牛 fnOS 硬件控制台（`wocyber_S2`），适配 arm 平台、fnOS ≥ 0.9.0，默认端口 18899。

当前源码版本以 `s2hwctl/pkg/manifest` 为准（0.0.7.63）。

![S2 3D 登录页](docs/screenshot-login-3d.png)

## 登录页

桌面端是一台可以直接拖拽转动的 3D 主机：点机箱电源键弹出访问口令，风扇图标切换「关 / 转 / 转 + 灯」三态，底部工具栏可缩放、开关地面网格、重置视角。整个页面零外链、单文件内联，不走 CDN。

<p>
<img src="docs/screenshot-login.png" width="600" alt="桌面登录卡片">
<img src="docs/screenshot-login-mobile.png" width="150" alt="手机登录页">
</p>

手机端按 UA 分流成纯密码页，不加载 3D 模型；密码显隐用「显示 / 隐藏」文字按钮，输入 4 位以上口令后停手约 0.7 秒自动登录，失败两次即退回手动点击，避免把服务端失败配额耗光。登录成功后卡片淡出再跳转，过渡更顺滑。

## 本次更新（0.0.7.63）

- 定时开关机 RTC 校准兼容 busybox hwclock：真机 fnOS 没有 util-linux 的 `hwclock` 命令，改为优先 `hwclock --systohc --utc --noadjfile`、回退 `busybox hwclock -w -u`，避免 `--sync` 校准被静默跳过

## 上一版（0.0.7.62）

- 手机登录页密码显隐恢复「显示 / 隐藏」文字按钮（取消内联 SVG 眼睛图标方案）

## 更早版本（0.0.7.61 及以前）

- 登录成功后卡片淡出过渡（160ms，`prefers-reduced-motion` 下取消）再跳转，并用 `navigated` 守卫防止按钮文字闪回
- 自动登录与手动提交共用跳转守卫，避免重复提交
- job id 加随机后缀，避免同毫秒启动两个脚本时输出混进同一缓冲区
- 补丁模块路径越界检查改用 `commonpath`，堵住前缀绕过
- 审计日志达到 2 MB 时改为保留 `.1~.5` 五份轮转，不再一次性清空
- 脚本输出轮询改 `setTimeout` 链并防重叠，日志按整节点裁剪，长脚本不再卡顿/乱序
- 删除重复的 `escHtml` 定义；登录页 gzip 阈值改按 UTF-8 字节数判断
- `/login` 预热起线程加节流：免鉴权刷登录页不再产生大量短命线程
- HTTP 服务加 64 并发上限，backlog 从 5 提到 64，突发连接不再直接丢弃
- systemd 单元加 `LimitNOFILE` / `MemoryMax` / `TasksMax`；服务端另在启动脚本里 `ulimit -n 8192`

- `/login` 预热起线程加节流：免鉴权刷登录页不再产生大量短命线程
- HTTP 服务加 64 并发上限，backlog 从 5 提到 64，突发连接不再直接丢弃
- systemd 单元加 `LimitNOFILE` / `MemoryMax` / `TasksMax`；服务端另在启动脚本里 `ulimit -n 8192`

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
sudo appcenter-cli install-fpk -e <env文件> -v <卷号> wocyber_S2-0.0.7.63.fpk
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
