# S2 硬件控制台 功能实现审查报告（0.0.7.61）

> 审查日期：2026-12-11。范围：README / manifest 声明的全部功能，逐项核对后端、守护、脚本网关、生命周期脚本、前端实现与前后端契约。
> 本次聚焦**功能正确性**（是否真正实现、契约是否一致、逻辑是否有 bug），安全性问题见 `CODE_AUDIT_0.0.7.57.md` 与 `CODE_REVIEW_RK3568.md`。

## 一、审查方法

1. 从 README「功能概览」+ manifest `desc` 提取功能清单。
2. 静态对照：
   - 后端 OPS 分发表（`hwctl.OPS`）↔ 前端 `hw()` 调用；
   - 后端注册 API 路径 ↔ 前端 `fetch` 调用；
   - 后端返回字段（`collect_sensor`/`collect_status`/守护快照）↔ 前端 `d.*` 引用；
   - server 写配置路径 ↔ daemon / shell 脚本读配置路径。
3. 逐模块读关键实现：风扇温控插值与接管、LED 状态机、温度采集、定时开关机、脚本网关、pty 执行、生命周期脚本。

## 二、功能核对结果

| 功能（声明） | 实现位置 | 结论 |
|---|---|---|
| 电源灯随链路 up/down、手动覆盖 | daemon `Leds.power()` + `op_set_led_override` | ✅ 实现，auto/off/restore 三态完整 |
| 硬盘灯：ata 读写闪 / 休眠橙 / 全灭 | daemon `Leds.sata()` + `op_set_led_override` | ✅ 实现，休眠橙用红灯常亮+绿灯 45% PWM |
| 风扇三预置（静音/性能/自定义）+ 双路取高 | `op_set_fan` + daemon `curve_duty`/`Fan.tick` | ✅ 实现，4 锚点插值、`max(cpu,hdd)`、高温 trip 兜 100% |
| 高温由内核 thermal 接管 | `Fan._to_kernel` / `handback_all` | ✅ 实现，写 thermal_zone/mode=enabled |
| CPU/硬盘温度、占空比实时曲线 | `collect_sensor` + 前端 `drawChart` | ✅ 实现，字段 `fan_level` 来源守护 `duty_pct` 对齐 |
| 蜂鸣器毫秒可调、试听、开关机提示音 | `op_set_beep`/`op_beep_test` + `20-开关机声光特效.sh` | ✅ 实现，30–600ms 钳制；开关读 `BEEP_PROMPT` 两端一致 |
| 每日定时关机 + RTC 唤醒开机，默认关 | `op_set_power_schedule` + `s2-power-schedule.sh`（systemd timer + wakealarm） | ✅ 实现，默认 `ENABLED=0`；apply 失败会如实报错 |
| 脚本修复：拖入 .sh/.run、实时日志、交互输入 | `s2gate` + pty `start_job` + `setTimeout` 轮询 | ✅ 实现，风险扫描→确认卡→降权/root→轮询链路完整 |
| 自定义模块（patches.d 框架） | `hwctl` 补丁模块段 + `*.run` 声明头 | ✅ 实现，协议头/版本比对/路径越界校验齐全 |
| 访问端口可配置 | `op_set_port` + `main` `read_setting` | ✅ 实现，三处数字校验，重启生效 |
| 系统信息展示 | `collect_status` + 前端 `infoRows` | ✅ 实现，字段齐全 |
| 明暗主题 / 手机分页 / 3D 登录页 | `linear-design.css` / `app.js` 分页 IIFE / `server.py` 内联 three.js | ✅ 实现（3D 内联代码未逐行审，属第三方打包） |
| 一键推荐 / 全部恢复系统 | `op_recommend` / `op_restore_all` | ✅ 实现，边界清晰（推荐=可用组合，恢复=原生） |

## 三、契约一致性核对

- **API 端点**：前端调用的 25 个 `/api/*` 端点在后端均有对应处理和鉴权分组，无悬空调用。
- **OPS 操作**：前端 `hw(op,…)` 的 12 种 op 全部在 `hwctl.OPS` 注册。
- **配置路径**：`fan.conf` / `led-override.conf` / `s2-power-schedule.conf` 在 server、daemon、shell 脚本三侧路径一致；`fan_level`←`duty_pct`、`BEEP_PROMPT` 读写口径一致。
- **字段兼容**：前端 `d.fan_duty` 有 `?? d.fan_level` 兜底，旧字段不会导致空白。

## 四、发现的问题

### F1（低）升级 fallback 默认值与"原生默认"口径不一致
- 位置：`s2hwctl/pkg/cmd/upgrade_callback:103-106`
- 现象：升级时若 `fan.conf` 缺失，写入 `POLICY=curve/MODE=auto/TEMP_PROFILE=quiet`；`led-override.conf` 缺失写 `POWER_LED=auto/SATA_LED=auto`。而 server `ensure_native_defaults()` 与 daemon `ensure_native_conf()` 的"新装默认"是 `MODE=native` / `POWER_LED=restore`。
- 影响：仅在配置文件缺失的升级边缘场景触发，会导致风扇从曲线全速接管、灯变网络自动，与"默认交回内核原生"的产品承诺不一致。正常升级（文件都在）不受影响。
- 建议：把这两行 fallback 改为与 `NATIVE_FAN`/`NATIVE_LED` 一致（native/restore）。属一致性收敛，非主流用户故障。

### F2（提示）README「开发」章节命令过时
- 位置：`README.md:98`
- 现象：`python -m unittest discover tests` 缺少 `-t tests`，在 `tests/` 无 `__init__.py` 的布局下会漏发现或报错；项目约定实际为 `python -m unittest discover -s tests -t tests`。
- 建议：同步为正确命令。（本次审查未改动 README 除版本外的任何内容，留待用户确认。）

## 五、未覆盖 / 无法在开发机确认

1. **真机 sysfs 行为**：`smartctl`/`hdparm`/LED trigger/pwm-fan 节点在 S2 实机的返回与异常分支（Windows 开发机无法执行）。
2. **内置 shell 脚本逐行业务逻辑**：`20-开关机声光特效.sh`（含 Rosetta/steady 灯效）、`s2-power-schedule.sh`、`*.run` 内层负载仅做声明头/关键分支抽查，未逐行审。
3. **server.py 内联 three.js（约 4600 行压缩代码）**：第三方库打包，仅核对与源文件一致性，未审计。
4. **并发/长连接压力**：未做多客户端并发实测（安全/容量问题见 R5/R6 修复记录）。
5. **fnOS 框架对 wizard 字段的服务端校验强度**：无法从仓库确认。

## 六、总体结论

README / manifest 声明的**全部功能均已实现**，前后端 API 契约、OPS 分发、配置路径、返回字段四方面均对齐，未发现导致功能失效的 bug。发现 1 处低优先级的默认值口径不一致（F1，仅边缘升级场景）和 1 处文档命令过时（F2）。累计 249 项单元测试通过（2 项 Linux-only 跳过）。
