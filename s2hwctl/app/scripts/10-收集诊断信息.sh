#!/bin/bash
# 10-收集诊断信息.sh —— 打包一份给开发者看的现状快照（只读）
# 不写 /etc、不写 /boot、不动任何服务。
set -u
. "$(dirname "$0")/_common.sh"

echo "== wocyber_S2 诊断信息 =="
echo "时间: $(date '+%F %T %Z')"

sec "系统"
echo "  kernel: $(uname -a)"
echo "  model:  $(cat /proc/device-tree/model 2>/dev/null | tr -d '\0')"
echo "  compat: $([ -r /proc/device-tree/compatible ] && tr '\0' ' ' < /proc/device-tree/compatible)"
echo "  uptime: $(cat /proc/uptime 2>/dev/null)"
echo "  fdt:    $(sed -n 's/^fdtfile=//p' /boot/fnEnv.txt 2>/dev/null)"

sec "内核日志（近 300 行，含 led/hwmon/thermal/ata）"
dmesg 2>/dev/null | tail -300 | grep -Ei 'led|pwm|hwmon|thermal|ata|sata|fan|buzzer' | tail -80

sec "设备树节点（从 /proc/device-tree 读，不依赖 dtc）"
for d in /proc/device-tree/leds /proc/device-tree/gpio-leds; do
    [ -d "$d" ] && echo "  $d:" && ls "$d" 2>/dev/null | sed 's/^/    /'
done
[ -d /proc/device-tree/pwm-fan ] && echo "  pwm-fan: present" || echo "  pwm-fan: 未找到"

sec "LED"
led_state

sec "hwmon"
for h in /sys/class/hwmon/hwmon*; do
    [ -e "$h" ] || continue
    echo "  $(basename "$h") name=$(cat "$h/name" 2>/dev/null)"
    for f in "$h"/*_input "$h"/pwm1 "$h"/pwm1_enable; do
        [ -e "$f" ] && echo "    $(basename "$f")=$(cat "$f" 2>/dev/null)"
    done
done

sec "thermal"
zones

sec "守护日志（s2hw-daemon 近 80 行）"
journalctl -u s2hw-daemon --no-pager -n 80 2>/dev/null || tail -80 /var/log/s2hw-daemon.log 2>/dev/null

sec "应用 / 配置"
echo "  s2hw-daemon: $(systemctl is-active s2hw-daemon 2>/dev/null)"
echo "  fan.conf:"; grep -v '^#' "$CONF_DIR/fan.conf" 2>/dev/null | sed 's/^/    /'
FAN_STATUS_FILE=/run/s2hwctl/fan-status
[ -f "$FAN_STATUS_FILE" ] || FAN_STATUS_FILE=/var/lib/s2hwctl/fan-status
echo "  fan-status:"; grep -v '^#' "$FAN_STATUS_FILE" 2>/dev/null | sed 's/^/    /'

sec "兼容模块（patches.d）"
if [ -d /etc/s2hwctl/patches.d ]; then ls -1 /etc/s2hwctl/patches.d 2>/dev/null | sed 's/^/  /'; else echo "  （无）"; fi

sec "磁盘 / 文件系统"
lsblk -o NAME,SIZE,MODEL,TRAN,FSTYPE,MOUNTPOINT 2>/dev/null
df -h 2>/dev/null | head -20

echo
echo "提示：以上全部为只读采集，可直接复制粘贴给开发者。"
exit 0
