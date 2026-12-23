# 性能复核：0.0.7.82 开发树

本轮按「先测量、再改动、语义等价、不虚构收益」的口径做了一次性能复核，结论是：**这个项目的主要热路径在前几个版本里已经优化过了，剩下的问题不在 CPU，而在守护进程每拍无条件 fork 一次的 `systemctl`。这块已经改掉并加了守卫用例。其他候选我都量过，收益小到不值得动。**

## 1. 测量边界（先看这段，再看数字）

| 部分 | 在哪测的 | 不能推出什么 |
|---|---|---|
| 前端渲染 / 首屏 | Windows x86 + Edge headless + CDP，真实 `public/` 资源，合成 API 载荷 | 不能代表 RK3568/A55 的绝对耗时 |
| 后端采集 / spawn 成本 | Linux x86_64 云主机，`/proc` `/sys` 真实 | 同上；且用的是 GitHub **0.0.7.81** 副本，本地树是 0.0.7.82（多了 60 秒静态缓存） |
| 真机 | [IP已脱敏]（fnOS-S2，RK3568/A55，aarch64，内核 6.18.18），0.0.7.82 装机前后各测一轮 | 只覆盖这一台、这一块盘（sda）、这一份配置；数字见第 6 节 |

一个方法论坑：CDP 的 `Emulation.setCPUThrottlingRate` 会把**异步等待**一起放大，`api('/api/sensor')` 在 1x 是 2.4ms、6x 变 37.7ms（21 倍而不是 6 倍），所以 6x 下的数字只能用于比较**同步**工作，不能当每拍成本。

## 2. 量到的现状

**前端（1600×1000，1014 个 DOM 节点）**

| 指标 | 1x | 6x 节流（仅同步可比） |
|---|---|---|
| `nav` TTFB / domReady / load | 50 / 95 / 217 ms | — |
| FCP | 388 ms | — |
| 每拍 `drawChart(true)` | 1.2 ms | 11.8 ms |
| 每拍 `renderLive` | — | 2.7 ms |
| `chart-svg` 满 120 点 | markup 10.8KB / 49 节点 | — |

首屏资源未压缩体积：`app.js` 230.9KB、`linear-design.css` 142KB、`style.css` 62.7KB、`wocyber-compat.css` 48.7KB。服务端已有 gzip level 6 + 静态预压缩 + 登录页抽出（1MB → 独立 `login_desktop.html`），所以首屏已经没有「白送」的收益可捡。

**后端**

| 路径 | p50 | 系统调用量 |
|---|---|---|
| `collect_sensor` | 2.11 ms | 28 次 open / 1 次 listdir / 1 次 glob |
| `collect_status` | 2.28 ms | 35 次 open / 8 次 listdir / 6 次 glob / 0 次 spawn |
| `systemctl is-system-running` | **9.87 ms**（p90 10.5，min 8.68） | 1 次 fork+exec |
| `/bin/true` / `/bin/sh -c true` | 3.69 / 3.88 ms | fork+exec 地板 |

即：**一次 `systemctl` 查询比采集一整轮传感器贵 4 倍多**，而且贵在 fork/exec 和 D-Bus 往返，不在读文件。

## 3. 改掉的那一处

`s2hwctl/app/agent/s2hw-daemon.py`：守护进程 `TICK = 4`，主循环 `leds.power(p_mode, up, system_stopping())` 在稳态（没有 `/run/led-boot`、没有 `/run/led-shutdown`）下每拍都调 `system_stopping()`，而它每次无条件 `subprocess.run(["systemctl","is-system-running"])` —— 一天 21600 次，是这条常驻链路里唯一没有缓存的 fork。对比：`hdparm` 早已按 12 秒缓存（43200 → 7200 次），`smartctl` 按 30 秒缓存，所以这里是漏掉的一处，不是一个新思路。

改法（单变量）：只给「问 systemd」这一步加 15 秒 TTL，关机钩子写的 `SHUTDOWN_FLAG` 仍然**每拍直查**，所以真正的关机信号没有任何延迟；缓存只影响 systemd state 的感知，上限 15 秒（关机本身在十几秒量级，应用的 unit 随后会收到 SIGTERM 走正常收尾）。哨兵用 `None` 而不是 `0.0` —— `monotonic()` 是开机以来的秒数，用 0.0 会让设备刚启动那 15 秒「命中」一个从没查过的缓存。

**A/B 实测**（Linux x86，两侧同一个 `systemctl` 壳脚本，只有被测函数不同）

| | 基线 | 改后 |
|---|---|---|
| 16 拍（64 秒）内 spawn 次数 | 16 | 3 |
| 单次调用 p50 | 16.24 ms | 0.18 ms（命中缓存） |
| 守护进程 CPU | 8.7 ms/分钟 | 2.9 ms/分钟 |

**折算**（用上面实测的 9.87ms/次，稳态每 16 秒查一次）：

| | 基线 | 改后 |
|---|---|---|
| `systemctl` spawn | 21600 次/天 | 5400 次/天（−75%） |
| 主循环被 spawn 阻塞的时间 | ≈213 秒/天 | ≈54 秒/天 |

诚实地讲：这是**几十秒 CPU/天、两百来秒阻塞/天**量级的收益（x86 上约占单核 0.02%），不是能让界面变快的优化。它的价值在于把常驻控制循环里每 4 秒一次的 10ms 级停顿和每天两万多次进程创建去掉，在 1~2GB 内存的 A55 设备上换来更稳的灯/风扇节拍。**没有 RK3568 的实测，所以不给 A55 上的收益数字。**

## 4. 语义守卫

新增 `tests/test_daemon_shutdown_probe.py`（9 项，全部通过），锁住的行为矩阵：

1. `SHUTDOWN_FLAG` 命中 → 直接 True，**一次都不 fork**；
2. `stopping` / `running` / `degraded` / `initializing` 四种输出的判定；
3. `systemctl` 不存在（`OSError`）不抛、按「未关机」处理；
4. TTL 内连续 3 拍复用结论、不再 fork；
5. 60 拍 = 240 秒只 fork **15** 次（旧实现 60 次）；
6. 窗口过期后重新查、并采用新结论（缓存不会把状态永久粘住）;
7. 开机 1 秒时首次调用**必须真查**（哨兵回归守卫）；
8. `TICK ≤ STOPPING_TTL ≤ 30`（窗口不能短于一拍，也不能长到漏掉关机）；
9. TTL 内写入关机标记仍能立刻看到。

全量回归：`python -m unittest discover tests` → 457 项，432 通过、24 跳过、1 错误（连跑 3 次结果一致）。那 1 个错误是 `tests/test_update_check.py::test_update_dir_uses_real_path_across_symlink` 在 Windows 上 `os.symlink` 报 `WinError 6`（需要管理员/开发者模式），失败点在系统调用本身、不涉及本次改动的文件。

## 5. 量过但**没**动的地方

| 候选 | 实测 | 为什么不动 |
|---|---|---|
| `drawChart` 字符串拼接 / 3 次 `TREND.filter` 单遍化 | 1x 下 1.2ms/拍（120 点三条线），自耗时占 65% | 绝对值太小，改它只增加回归面 |
| `collect_status` 里 3 次重复 `read_kv(APP_SCHED_CONF)` + 约 7 次 LED/hwmon 目录扫描 | 省下来是 ~1ms/次 | 走 `/api/state`，已被 8 秒 SWR 缓存挡住，不在每拍路径 |
| `service_active` 探测 | 已有 stale-while-revalidate 缓存，只在过期那一拍同步 spawn | 把两个 unit 合成一次 `systemctl is-active A B` 能减半 spawn，但影响只是偶发 +10ms，属于可选 |
| 首屏 CSS/JS 体积 | `app.js` 231KB、`linear-design.css` 142KB，已 gzip 6 级 | 再压要拆包/延迟加载 CSS，是产品取舍不是纯性能 |
| 登录页 3D | 已从 `server.py` 抽出成 `login_desktop.html` 独立文件 | 已改过 |

## 6. 真机实测（[IP已脱敏]，0.0.7.82 装前 / 装后同口径）

设备：fnOS-S2，aarch64，内核 6.18.18.c1276-trim，应用 `wocyber_S2`，端口 18899，单块盘 `sda`。用 `/proc/<pid>/task/*/children` 轮询抓 daemon 派生的子进程（`strace` 在 A55 上代价太大，且会改变被测量对象），CPU 用 `/proc/<pid>/stat` 的 utime+stime+cutime+cstime（`CLK_TCK=100`）。

| 指标 | 0.0.7.81（装前） | 0.0.7.82（装后） |
|---|---|---|
| `systemctl is-system-running` 出现频率 | 每 4 秒 1 次（一天 21600 次） | **60 秒 4 次 / 40 秒 2 次**，出现时刻 10.1 / 26.1 / 42.1 / 58.2 秒，**相邻间隔 16.0 / 16.0 / 16.0 秒** |
| 单次成本（真机隔离实测） | wall p50 **25.68ms**（min 19.57 / max 27.94，n=20），child CPU **16.05ms** | 同（未变，本来就贵） |
| 120 秒窗口 child CPU | 750ms | **500ms**；其中 systemctl 部分按次数折算 30×16.05≈481ms → 7.5×16.05≈120ms |
| 120 秒窗口 self CPU | 5470ms | 1520ms（**不能全算本次收益**，见下） |
| `hdparm -C /dev/sda` | 每拍 1 次（21600 次/天，与装后同一段代码路径） | 40 秒 1ms 采样 12 条记录（4.67/4.69、28.67/28.75 各是一对重复记录），按 4 秒节拍去重 **10 次/40 秒 = 21600 次/天**；单次 wall p50 **4.24ms**、child CPU **3.33ms** |

**self CPU 从 5470ms 掉到 1520ms 有一部分不是本次改动。** 装前 sda 处于 standby，`SATA_LED=orange` 走 `_pwm_loop()` 的 100Hz 软件 PWM（`sata1:green` 在 0/1 之间高速翻转、`sata1:red=1`，tid 899806 单线程 206 jiffies/60s = **3.43% 单核**）；装机过程把盘转起来后 sda 变 `active/idle`，绿灯交给内核 `ata1` 触发器随 IO 闪，PWM 线程只剩 0.12%。折算约 4.1s/120s 属于「PWM 不再运行」，与本次改动无关。`led-override.conf`（`POWER_LED=auto`、`SATA_LED=orange`）与 `fan.conf` 的 mtime 装机前后都没变，说明差异来自磁盘电源状态而不是配置被重置。

本次改动对应的硬证据是：**fork 次数从每拍 1 次降到每 15.9 秒 1 次，间隔在真机上精确落在 16.0 秒**，以及 child CPU 里 systemctl 份额从约 481ms/120s 降到约 120ms/120s。折算到一天：systemctl 从 21600 次降到约 5434 次，按 25.68ms/次算是**每天少阻塞约 415 秒、少烧约 349 秒 CPU**（同一台设备、同一块盘、同一份配置之外不做外推）。

**装机路径上的一个坑（已处理，值得记录）**：`appcenter-cli install-local -d <dir> -a yes` 缺 `-e .env` 时会先把旧版本 stop→uninstall 再报 `[Error]Something wrong with environment variables.`，应用当场变成 Not Installed、daemon 消失，`/vol1/@appconf/wocyber_S2/settings.conf` 与 `/etc/s2hwctl/*.conf` 仍然存活。正确姿势是先在包目录写 `.env`（`wizard_port` 取 `settings.conf` 的 `PORT`，`wizard_token` 取 `ACCESS_TOKEN`，需匹配 `^[A-Za-z0-9_-]{6,64}$`，权限 600、装完即删），再加 `-e` 安装。恢复后 `ACCESS_TOKEN` 与端口保持原值，用户原有访问口令不用重设。

## 7. 真机上又量到一处（0.0.7.83 已修并上机，见 `docs/PERF_REVIEW_0.0.7.83.md`）

`hdparm -C /dev/sda` 在真机上**每拍都在跑**，21600 次/天，按单次 4.24ms wall / 3.33ms child CPU 折算约 **92 秒 wall、72 秒 CPU 每天**。根因不是缓存没写，而是被绕过了：`s2hw-daemon.py` 的 `disk_power()` 把 `run=subprocess.run` 传给 `hw_temp.disk_power()`，而后者用「`run` 是否为 `None`」区分真跑与测试注入，传了就按注入路径走、**直接跳过 12 秒缓存**。`hdd_temps()` 自己那条路径是不传 `run` 的，所以缓存对它是生效的，只有灯态判断这条每拍硬查。

改法是把守护那层改成 `hw_temp.disk_power(dev)`（不传 `run`），语义代价是「盘转 standby 后灯变橙最多晚 12 秒」。已在 0.0.7.83 落地：守卫用例 `tests/test_daemon_disk_power_cache.py`（4 项）、真机间隔 12.0 秒、120 秒窗口 child CPU 500ms → 170~190ms，详见 0.0.7.83 那份复核。

## 8. 回滚

把 `s2hw-daemon.py` 中 `system_stopping()` 恢复为原来的 try/except 直查版本，删掉 `STOPPING_TTL` 与 `_STOPPING_PROBE` 及 `tests/test_daemon_shutdown_probe.py` 即可，无数据迁移、无对外接口变更。版本号由 `auto_pack.py` 打包时递增（本轮已出 0.0.7.82）。真机回滚包是 `/tmp/S2-hwctl-0.0.7.81-arm.fpk`，同样需要 `.env` 才能 `install-local`。

## 9. 发布包在 Linux 上的验收（0.0.7.82）

包是用平台文件通道送到 x86_64 Linux 云主机（Python 3.12.11）上验的，落地文件与本地逐字节一致：

| | |
|---|---|
| `S2-hwctl-0.0.7.82-arm.fpk` 大小 / sha256 | 969456 B / `9330296f3d9ea3e2edbbd53ba9f034ed81ca4ef11c82e51450176d16d4afb272`（与本地相同） |
| 包内 `agent/s2hw-daemon.py` sha256 | `83e2147d859e84da…`，与源码树逐字节相同，含 `STOPPING_TTL = 15.0` |

**用设备自己的校验函数验包**（直接调用包内 `server/hwctl._verify_update_fpk()`，就是真机升级时那段 fail-closed 逻辑）：

| 用例 | 结果 |
|---|---|
| 正版包 + 版本 0.0.7.82 | `(True, "")` 通过 |
| 版本号对不上（按 0.0.7.81 验） | 拒绝：安装包版本（0.0.7.82）与发布版本（0.0.7.81）不一致 |
| 改 `app.tgz` 一个字节 | 拒绝：安装包校验和不一致 |
| 改 manifest 版本、签名不动 | 拒绝：清单签名校验失败 |

**包内代码可用性**：`compileall` 全过（Python 3.12）；`s2hw-daemon.py`、`s2hw-agent.py`、`hw_temp.py`、`hwctl.py`、`server.py`、`s2gate.py`、`s2post.py`、`s2update_sig.py`、`s2update_runner.py`、`ed25519.py` 逐个 import 成功。

**包内 daemon 的真实行为**（真 Linux、真 fork、真时钟）：

| 测法 | 结果 |
|---|---|
| 记录型 `systemctl` 壳 + 16 拍 × 4 秒 | spawn 3 次（基线同法 16 次），单次 p50 0.21ms，CPU 2.9ms/分钟 |
| 真实 `systemctl`（本机返回 `offline`，rc=1）+ 8 拍 × 4 秒 | 8 次调用里只有 2 次慢（10.1ms / 15.41ms，正好是 TTL 节奏），其余 6 次 0.17~0.21ms；结论恒为 `False`、无异常，CPU 合计 1.96ms |

**云主机上测不了、必须留给真机的**：

1. 装不上：没有 fnOS 应用中心与 `appcenter-cli`，`install-local` 的停→卸→装→启链路无法执行；
2. 灯与风扇：`/sys/class/leds`、hwmon、ATA、RTC 在 x86 虚拟机上不存在，守护主循环的灯状态机跑不起来；
3. 本机 systemd 状态是 `offline` 而不是 `running`/`degraded`，只覆盖了「不认 stopping → False」这一条分支；
4. A55 上的真实 spawn 成本（x86 实测 9.87ms/次，A55 预计更贵但未测）。