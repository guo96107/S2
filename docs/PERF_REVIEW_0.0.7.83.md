# 性能复核：0.0.7.83（守护侧 hdparm 电源查询走 12 秒缓存）

本轮只有一个单变量改动：`s2hw-daemon.py` 的 `disk_power()` 不再把 `run=subprocess.run` 传给共享模块 `hw_temp.disk_power()`。改完打成 0.0.7.83、装到真机（[IP已脱敏]，fnOS-S2 / RK3568 / aarch64）与 0.0.7.82 同机同盘同配置对比：**`hdparm -C /dev/sda` 从每拍一次（4 秒）变成相邻间隔 12.0 秒，一天 21600 → 7200 次；`systemctl is-system-running` 的 16 秒节拍不受影响；120 秒窗口 child CPU 500ms → 170~190ms。**

## 1. 版本身份与单 delta

| | 基线 | 候选 |
|---|---|---|
| 版本 | 0.0.7.82（`releases/S2-hwctl-0.0.7.82-arm.fpk`，969456 B，sha256 `9330296f…`） | 0.0.7.83（`releases/S2-hwctl-0.0.7.83-arm.fpk`，969615 B，sha256 `69a5ec387d702a38a4bbe0966538c49390fd831475b5dcc3cefd00ebba5259a5`，与设备上 `sha256sum` 一致） |
| 包内 `manifest` | version 0.0.7.82 / checksum `6e7c36d5…` | version 0.0.7.83 / checksum `4984c9aead3beaa69f3a8b502a0b4508`（= `app.tgz` md5）/ `sig_alg=ed25519` |
| 包内 `agent/s2hw-daemon.py` | sha256 `83e2147d…` | sha256 `0337c5e9bf61a8a05891a2846d354dd26e5fcc40bb091bb7745dfd720c5cb91b`（61807 B，与源码树一致） |
| 包内 `agent/hw_temp.py` | — | 未改，sha256 `a74aa19d…` |

唯一源码差异（`s2hw-daemon.py` `disk_power()`）：

```python
# 0.0.7.82：run 不为 None，共享模块按「测试注入」处理，跳过缓存
return hw_temp.disk_power(dev, run=subprocess.run)
# 0.0.7.83：不传 run，走真实缓存路径
return hw_temp.disk_power(dev)
```

## 2. 根因（静态代码 + 真机证据闭合）

`hw_temp.disk_power(dev, run=None, now=None, cache=None, ttl=POWER_CACHE_TTL)` 里 `POWER_CACHE_TTL = 12.0`，而 `real_run = run is None`：只有 `run` 为空时才查缓存、写缓存。守护进程把 `subprocess.run` 显式传了进去 → `real_run=False` → 每次都 fork `hdparm -C /dev/sda`。`hdd_temps()` 那条路径调的是 `hw_temp.disk_power(dev)`（不传 `run`），所以缓存对温度路径一直生效，只有灯态判断这条（`Leds.sata()` 里的 `pwr = disk_power(dev)`）在 0.0.7.82 上每拍硬查。

0.0.7.82 真机证据：40 秒 1ms 采样到 12 条 `hdparm` 记录，去重后是 10 个节拍（0.69 / 4.67 / 8.69 / 12.71 / 16.69 / 20.69 / 24.69 / 28.67 / 32.69 / 36.69 秒，间隔 4.0 秒），即每拍一次；单次成本 wall p50 4.24ms（min 3.87 / max 6.35，n=20）、child CPU 3.33ms。折算 21600 次/天、每天约 92 秒 wall、72 秒 child CPU 花在这一条上。

## 3. 语义差异与守卫

- **唯一可观察差异**：`SATA_LED=orange` 时，盘转 standby 后灯变橙最多晚 12 秒（缓存窗口 `now - hit[0] < 12.0`），此前是下一拍（≤4 秒）即变。盘状态本身不变：`hdparm -C` 只发 CHECK POWER MODE，不唤醒盘、不重置 spindown 倒计时。
- 灯态与 `hdd_temps()` 现在共用 `hw_temp._POWER_CACHE`（key 为设备名如 `sda`），缓存被温度路径刷新时灯态判断也受益，反之亦然。温度路径在「缓存说是 active、实际刚休眠」的 12 秒窗口内会多读一次 hwmon/smartctl：hwmon（drivetemp）是纯 sysfs 读，smartctl 带 `-n standby` 竞态保护，都不唤醒盘。
- `system_stopping()` 的 15 秒缓存、`SHUTDOWN_FLAG` 每拍直查：不动。
- `_smartctl_hdd_temp()` 也传了 `run=subprocess.run`，但 `smartctl_hdd_temp` 内部没有缓存分支，传不传 `run` 只决定用哪个 runner，未改。
- 新增 `tests/test_daemon_disk_power_cache.py`（4 项）：同一 TTL 窗口内两次调用只 fork 一次；`standby/sleeping/unknown` 解析；空设备不 fork；源码不得再出现 `hw_temp.disk_power(dev, run=subprocess.run)`。
- 全量 `python -m unittest discover tests`：465 项，仅 1 个 Windows 软链环境错误（`test_update_check.py::test_update_dir_uses_real_path_across_symlink`，`os.symlink` 报 `WinError 6`），与改动无关；24 项跳过。

## 4. 真机 A/B（同机、同盘、同配置）

设备与配置：[IP已脱敏]，fnOS-S2，内核 6.18.18.c1276-trim，`wocyber_S2` 0.0.7.83 `running`、`s2hw-daemon` active（pid 1051233），端口 18899，`ACCESS_TOKEN` 保持原值未回显。测时 `/dev/sda` 为 `active/idle`（与 0.0.7.82 装后那一轮相同），`/etc/s2hwctl/led-override.conf` 仍为 `POWER_LED=auto` / `SATA_LED=orange`，`sata1:red=0`、`sata1:green=0`。方法同上一轮：轮询 `/proc/<pid>/task/*/children` 记子进程，CPU 取 `/proc/<pid>/stat` 的 utime+stime+cutime+cstime（`CLK_TCK=100`）。

| 指标 | 0.0.7.82（基线） | 0.0.7.83（候选） |
|---|---|---|
| `hdparm -C /dev/sda` 节拍 | 每拍 1 次（4.0 秒间隔，21600 次/天，40 秒 1ms 采样） | 1ms 采样 60 秒 3 次，时刻 22.35 / 34.35 / 46.35 秒，**相邻间隔 12.0 / 12.0 秒**（设计值 86400/12 = 7200 次/天） |
| `hdparm` 120 秒窗口计数 | ~30 次（按 4 秒节拍） | 120 秒两轮：9 次 / 6 次（4ms 采样会漏掉部分 4.2ms 的短进程，1ms 采样的间隔数据更可信） |
| `systemctl is-system-running` 节拍 | 16.0 秒（60 秒 4 次：10.1 / 26.1 / 42.1 / 58.2 秒） | 60 秒 4 次：2.83 / 18.36 / 34.37 / 50.36 秒，间隔 15.5 / 16.0 / 16.0 秒（未变） |
| 60 秒内子进程（明细） | 19 个（5ms 采样：hdparm 11、systemctl 4、空 cmdline 4） | 11 个（1ms 采样：systemctl 4、hdparm 3、空 cmdline 2、smartctl 1、python3 1） |
| 120 秒 child CPU | 500ms（n=1 窗口） | **190ms / 170ms**（两轮：cutime 10+cstime 9 / 8+9） |
| 120 秒 self CPU | 1520ms（n=1 窗口） | 1330ms / 1280ms（utime 83+stime 50 / 77+51） |
| 60 秒 self / child CPU | — | 570ms / 320ms（该 60 秒窗口内含 1 次 `smartctl`，child CPU 偏高属噪声） |

**折算与归因边界**：

- hdparm 次数：21600 → 7200 次/天（−14400，−67%）。按单次 4.24ms wall、3.33ms child CPU 折算，**每天少阻塞约 61 秒、少烧约 48 秒 child CPU**。
- `systemctl` 那条 16 秒节拍、`smartctl` 30 秒缓存：都没变，不贡献差异。
- 120 秒 child CPU 从 500ms 降到 170~190ms，方向与量级一致，但**只有 hdparm 减少这部分能确定归因**：按 120 秒少 20~24 次 × 3.33ms 约 67~80ms。剩余约 220~250ms 的差值不能确认——0.0.7.82 那一轮只有 1 个 120 秒窗口，且没有记录该窗口的子进程明细（`smartctl`、偶发 `python3` 等未拆开）。所以不把这 310ms 全记在本次改动上。
- self CPU 1520 → 1280~1330ms：单窗口基线，差异在窗口间波动范围内，**不宣称 self CPU 收益**。
- `self CPU` 都包含 0.0.7.82 起就有的 15 秒 `system_stopping()` 缓存收益（上一轮报告已单独结算）。

## 5. 没验证到的

1. 「盘转 standby 后灯变橙最多晚 12 秒」这条真实路径没在真机上跑：需要 `hdparm -y /dev/sda` 把盘休眠，会影响机器上正在跑的服务，未做；语义由代码（`now - hit[0] < ttl`）与单测保证。
2. 双盘（sda+sdb）机器上两盘共用缓存后的调用次数没在真机测：代码上 key 为设备名，两盘各自 12 秒一次，最坏 7200×2 = 14400 次/天，仍低于 0.0.7.82 的单盘 21600。
3. 0.0.7.82 基线的 120 秒窗口只有 1 个样本，0.0.7.83 有 2 个；若要更严的统计，可在同一台机上回滚 0.0.7.82 再补 2 轮。

## 6. 回滚

把 `s2hw-daemon.py` 的 `return hw_temp.disk_power(dev)` 改回 `return hw_temp.disk_power(dev, run=subprocess.run)`，删掉 `tests/test_daemon_disk_power_cache.py` 即可；无数据迁移、无对外接口变更。设备上回滚包是 `/tmp/S2-hwctl-0.0.7.82-arm.fpk`，`appcenter-cli install-local` 需要 `-e .env`（`wizard_port` 取 `/vol1/@appconf/wocyber_S2/settings.conf` 的 `PORT`，`wizard_token` 取 `ACCESS_TOKEN`，权限 600、装完即删，口令不入文档）。