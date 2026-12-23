#!/bin/bash
# 00-硬件自检.sh —— 只读检查：DTB 标准节点是否被内核接管、应用守护是否在跑
# 不刷 DTB、不装驱动、不写 sysfs、不做自愈。
set -u
. "$(dirname "$0")/_common.sh"

echo "wocyber_S2 硬件自检（标准 sysfs 口径，只读）"
echo "时间: $(date '+%F %T')  内核: $(uname -r)  机型: $(cat /proc/device-tree/model 2>/dev/null | tr -d '\0')"

sec "LED (gpio-leds → /sys/class/leds)"
if [ -z "$(leds)" ]; then
    echo "  ! /sys/class/leds 为空：DTB 的 gpio-leds 节点没有注册"
else
    led_state
fi

sec "蜂鸣器"
b=$(leds | grep -Ei 'buzz|beep' | head -1)
[ -n "$b" ] && echo "  已注册：$b" || echo "  ! 未找到 buzzer / beeper 标签"

sec "pwm-fan (hwmon)"
h=$(fan_hwmon) || true
if [ -z "${h:-}" ]; then
    echo "  ! 没有暴露 pwm1 的 hwmon：DTB 的 pwm-fan 没有生效，风扇只能全速或被内核直控"
else
    echo "  后端: $h  name=$(cat "$h/name" 2>/dev/null)"
    echo "  pwm1=$(cat "$h/pwm1" 2>/dev/null)  (0-255)"
    echo "  pwm1_enable=$(cat "$h/pwm1_enable" 2>/dev/null)"
    echo "  fan1_input=$(cat "$h/fan1_input" 2>/dev/null) rpm"
fi

sec "thermal / cooling"
zones
for z in /sys/class/thermal/cooling_device*; do
    [ -e "$z" ] || continue
    printf '  %-22s type=%-10s cur_state=%s max=%s\n' "$(basename "$z")" \
        "$(cat "$z/type" 2>/dev/null)" "$(cat "$z/cur_state" 2>/dev/null)" \
        "$(cat "$z/max_state" 2>/dev/null)"
done

sec "硬盘温度策略"
echo "  温度由 s2hw-daemon 逐盘安全采集；休眠盘使用缓存，不直接读取 drivetemp 温度节点。"
FAN_STATUS_FILE=/run/s2hwctl/fan-status
[ -f "$FAN_STATUS_FILE" ] || FAN_STATUS_FILE=/var/lib/s2hwctl/fan-status
grep -E '^(hdd_max_temp|hdd_source|hdd_pwr|disks)=' "$FAN_STATUS_FILE" 2>/dev/null \
    || echo "  ! 尚无守护进程温度快照"

sec "RTC 定时唤醒"
w=$(ls /sys/class/rtc/rtc*/wakealarm 2>/dev/null | head -1)
if [ -n "$w" ]; then
    echo "  $w = $(cat "$w" 2>/dev/null)"
else
    echo "  ! 没有可写的 wakealarm"
fi

sec "网络链路"
for n in /sys/class/net/*; do
    [ "$(basename "$n")" = "lo" ] && continue
    printf '  %-10s carrier=%s operstate=%s\n' "$(basename "$n")" \
        "$(cat "$n/carrier" 2>/dev/null)" "$(cat "$n/operstate" 2>/dev/null)"
done

sec "应用守护 / 配置"
systemctl is-active s2hw-daemon >/dev/null 2>&1 \
    && echo "  s2hw-daemon: active" \
    || echo "  ! s2hw-daemon 未运行（灯/风扇由内核默认行为接管）"
echo "  fan.conf:      $(grep -v '^#' "$CONF_DIR/fan.conf" 2>/dev/null | tr '\n' ' ')"
echo "  led-override:  $(grep -v '^#' "$CONF_DIR/led-override.conf" 2>/dev/null | tr '\n' ' ')"
echo "  fan-status:    $(grep -v '^#' "$FAN_STATUS_FILE" 2>/dev/null | tr '\n' ' ')"

sec "兼容模块（patches.d）"
if [ -d /etc/s2hwctl/patches.d ]; then
    for d in /etc/s2hwctl/patches.d/*/; do
        [ -d "$d" ] || continue
        echo "  $(basename "$d")"
    done
else
    echo "  （无）"
fi

sec "结论提示"
[ -z "$(leds)" ] && echo "  - LED 未注册：先确认 /boot 用的是今天改造过的 DTB"
[ -z "${h:-}" ] && echo "  - 风扇 hwmon 缺失：确认 DTB pwm-fan 节点 status=okay"
echo "  - 本机不需要任何 wocyber 补丁；本脚本只报告现状，不改任何东西。"
exit 0
