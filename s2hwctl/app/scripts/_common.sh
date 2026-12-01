#!/bin/bash
# _common.sh —— 内置诊断脚本共用的小工具（只读，不写任何 sysfs / 配置）
set -u

CONF_DIR=/etc/s2hwctl

kv() {  # kv <file> <key>
    sed -n "s/^$2=//p" "$1" 2>/dev/null | tail -1
}

sec() { printf '\n== %s ==\n' "$1"; }

leds() { ls /sys/class/leds 2>/dev/null; }

led_state() {  # 名称 亮度/触发 一行
    local n b t
    for n in $(leds); do
        b=$(cat "/sys/class/leds/$n/brightness" 2>/dev/null || echo -)
        t=$(sed -n 's/^\[\([^]]*\)\].*/\1/p' "/sys/class/leds/$n/trigger" 2>/dev/null)
        [ -n "$t" ] || t=$(cat "/sys/class/leds/$n/trigger" 2>/dev/null | tr -d '\n')
        printf '  %-14s brightness=%-4s trigger=%s\n' "$n" "$b" "${t:-none}"
    done
}

fan_hwmon() {
    local h
    for h in /sys/class/hwmon/hwmon*; do
        [ -e "$h/pwm1" ] || continue
        # 0.0.2.9: 新 RK3568 DTB 的 hwmon name 是 pwmfan（无连字符），
        # 与 daemon / fan-curve 口径一致，两种都认，避免自检误报「风扇缺失」。
        case "$(cat "$h/name" 2>/dev/null)" in
            pwm-fan|pwmfan) echo "$h"; return 0 ;;
        esac
    done
    for h in /sys/class/hwmon/hwmon*; do [ -e "$h/pwm1" ] && { echo "$h"; return 0; }; done
    return 1
}

hdd_hwmons() {
    local h n
    for h in /sys/class/hwmon/hwmon*; do
        n=$(cat "$h/name" 2>/dev/null)
        case "$n" in drivetemp|nvme|sata) echo "$h" ;; esac
    done
}

zones() {
    local z
    for z in /sys/class/thermal/thermal_zone*; do
        [ -e "$z" ] || continue
        printf '  %-18s type=%-12s temp=%s\n' "$(basename "$z")" \
            "$(cat "$z/type" 2>/dev/null)" "$(cat "$z/temp" 2>/dev/null)"
    done
}

has() { command -v "$1" >/dev/null 2>&1; }
