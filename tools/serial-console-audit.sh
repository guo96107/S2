#!/bin/bash
# serial-console-audit.sh —— 串口登录终端（serial-getty）三问排查脚本
#
# 只读：不启停服务、不写 /dev、不碰 /boot、不改任何配置。
# 用法：sudo bash tools/serial-console-audit.sh [串口名]
#       串口名默认 ttyAMA0，也可传 ttyS0 / ttyS2 / ttyAML0 等。
#
# 输出三问的证据与判定：
#   1) 谁开启了串口登录终端，来源是 cmdline / enable 链接 / 单元文件 / inittab
#   2) 串口设备为什么没被识别（设备树、驱动、节点、权限、命名）
#   3) 当前到底有没有串口设备，列出所有已注册的物理串口
set -u

TTY="${1:-ttyAMA0}"
DEV="/dev/$TTY"
SYSDIR="/sys/class/tty/$TTY"

say() { printf '\n===== %s =====\n' "$1"; }
kv()  { printf '  %-26s %s\n' "$1" "${2:-}"; }
have() { command -v "$1" >/dev/null 2>&1; }

echo "serial-console-audit  $(date '+%F %T %Z' 2>/dev/null)"
echo "目标串口: $TTY"

say "0. 系统与平台"
kv "kernel" "$(uname -a 2>/dev/null)"
kv "arch" "$(uname -m 2>/dev/null)"
kv "model" "$([ -r /proc/device-tree/model ] && tr -d '\0' < /proc/device-tree/model 2>/dev/null)"
kv "compatible" "$([ -r /proc/device-tree/compatible ] && tr '\0' ' ' < /proc/device-tree/compatible 2>/dev/null)"
kv "cmdline" "$(cat /proc/cmdline 2>/dev/null)"

say "1. 谁开启了串口登录终端（来源链）"

echo "  -- 运行中的 getty 进程（父进程应为 systemd/PID 1）--"
ps -ef 2>/dev/null | grep -E '[a]getty|[m]getty|[g]etty' || echo "  （没有 getty 进程）"

if have systemctl; then
    echo "  -- systemd 单元状态 --"
    printf '  is-enabled: %s\n' "$(systemctl is-enabled "serial-getty@$TTY.service" 2>&1)"
    printf '  is-active:  %s\n' "$(systemctl is-active "serial-getty@$TTY.service" 2>&1)"
    systemctl show "serial-getty@$TTY.service" \
        -p LoadState -p ActiveState -p UnitFileState -p FragmentPath \
        -p DropInPaths -p TriggeredBy -p WantedBy -p RequiredBy 2>/dev/null \
        | sed 's/^/  /'

    echo "  -- getty.target 依赖（谁把串口 getty 拉起来）--"
    systemctl list-dependencies getty.target --no-pager 2>/dev/null | sed 's/^/  /'
fi

echo "  -- 来源文件检查 --"
GEN_LINK="/run/systemd/generator/getty.target.wants/serial-getty@$TTY.service"
ETC_LINK="/etc/systemd/system/getty.target.wants/serial-getty@$TTY.service"
UNIT_FILE="/etc/systemd/system/serial-getty@$TTY.service"
DROPIN_DIR="/etc/systemd/system/serial-getty@$TTY.service.d"
for f in "$GEN_LINK" "$ETC_LINK" "$UNIT_FILE"; do
    if [ -e "$f" ]; then
        printf '  存在: %s -> %s\n' "$f" "$(readlink -f "$f" 2>/dev/null)"
    else
        printf '  没有: %s\n' "$f"
    fi
done
[ -d "$DROPIN_DIR" ] && ls -l "$DROPIN_DIR" 2>/dev/null | sed 's/^/  drop-in: /'

echo "  -- 内核 cmdline 里的 console= --"
grep -o 'console=[^ ]*' /proc/cmdline 2>/dev/null | sed 's/^/  /' || echo "  （cmdline 里没有 console=）"
if grep -qE "(^| )console=$TTY( |,|$)" /proc/cmdline 2>/dev/null; then
    echo "  ! console=$TTY 会触发 systemd-getty-generator 自动生成该 getty（无需手动 enable）"
fi

echo "  -- 其它可能的配置位置 --"
for f in /etc/inittab /etc/default/grub /boot/fnEnv.txt /boot/uEnv.txt \
         /boot/cmdline.txt /boot/extlinux/extlinux.conf /etc/serial.conf; do
    if [ -f "$f" ] && grep -q "$TTY" "$f" 2>/dev/null; then
        grep -n "$TTY" "$f" 2>/dev/null | sed "s|^|  $f:|"
    fi
done

say "2. 设备节点与内核注册情况"
if [ -c "$DEV" ]; then
    kv "$DEV" "存在  $(stat -c '%A %U:%G major=%t minor=%T' "$DEV" 2>/dev/null)"
else
    kv "$DEV" "不存在"
fi

if [ -e "$SYSDIR" ]; then
    kv "/sys/class/tty/$TTY" "存在  dev=$(cat "$SYSDIR/dev" 2>/dev/null)"
    if [ -e "$SYSDIR/device" ]; then
        kv "硬件绑定" "有 device 链接 -> $(readlink -f "$SYSDIR/device" 2>/dev/null)"
        kv "绑定驱动" "$(basename "$(readlink -f "$SYSDIR/device/driver" 2>/dev/null)" 2>/dev/null)"
    else
        kv "硬件绑定" "无 device 链接（虚拟终端或未绑定到硬件）"
    fi
else
    kv "/sys/class/tty/$TTY" "不存在（内核没有注册这个 tty）"
fi

say "3. 当前实际存在的物理串口（有硬件 device 链接的 tty）"
PORTS=""
for t in /sys/class/tty/*; do
    [ -e "$t/device" ] || continue
    name=$(basename "$t")
    case "$name" in
        tty0|tty[1-9]|tty[1-9][0-9]|ttyprintk|console|ptmx) continue ;;
    esac
    devno=$(cat "$t/dev" 2>/dev/null)
    drv=$(basename "$(readlink -f "$t/device/driver" 2>/dev/null)" 2>/dev/null)
    node="-"
    [ -c "/dev/$name" ] && node="/dev/$name"
    printf '  %-12s dev=%-8s driver=%-16s node=%s\n' "$name" "${devno:-?}" "${drv:-?}" "$node"
    PORTS="${PORTS}${PORTS:+, }$name"
done
[ -z "$PORTS" ] && echo "  （没有发现任何已注册的物理串口）"

say "4. 内核日志（串口 / 驱动）"
if have dmesg; then
    dmesg 2>/dev/null | grep -Ei 'ttyAMA|pl011|amba|serial8250|ttyS[0-9]|uart' | tail -60 | sed 's/^/  /'
    echo "  -- 与目标串口直接相关的行 --"
    dmesg 2>/dev/null | grep -Ei "$TTY|dev-$TTY" | tail -20 | sed 's/^/  /' \
        || echo "  （dmesg 里没有 $TTY 的任何记录）"
else
    echo "  dmesg 不可用（需要 root 或内核未导出）"
fi

say "5. 设备树里的串口节点"
found_dt=0
for d in /proc/device-tree/amba* /proc/device-tree/serial@* /proc/device-tree/soc/serial@*; do
    [ -d "$d" ] || continue
    found_dt=1
    echo "  $d"
    [ -r "$d/status" ] && echo "    status=$(tr -d '\0' < "$d/status" 2>/dev/null)"
    [ -r "$d/compatible" ] && echo "    compatible=$(tr '\0' ' ' < "$d/compatible" 2>/dev/null)"
done
[ "$found_dt" -eq 0 ] && echo "  （设备树里没有 amba/serial 节点，或本机没有 /proc/device-tree）"
if [ -d /proc/device-tree/aliases ]; then
    for a in /proc/device-tree/aliases/*serial*; do
        [ -e "$a" ] || continue
        echo "  alias $(basename "$a") -> $(tr -d '\0' < "$a" 2>/dev/null)"
    done
fi

say "6. 驱动与 tty 注册表"
grep -Ei 'serial|ttyAMA|ttyS|pl011' /proc/tty/drivers 2>/dev/null | sed 's/^/  /' \
    || echo "  （/proc/tty/drivers 不可读）"
if have lsmod; then
    lsmod 2>/dev/null | grep -Ei 'pl011|8250|serial|amba' | sed 's/^/  /' \
        || echo "  （相关模块未加载，可能已内建进内核）"
fi
[ -d /sys/bus/amba/drivers ] && ls /sys/bus/amba/drivers 2>/dev/null | grep -i pl011 | sed 's/^/  amba driver: /'
[ -d /sys/bus/serial-base/devices ] && ls /sys/bus/serial-base/devices 2>/dev/null | sed 's/^/  serial-base: /'

say "7. 权限与 udev"
if [ -e "$DEV" ]; then
    stat -c '  %A %U:%G %n' "$DEV" 2>/dev/null
    have getfacl && getfacl -p "$DEV" 2>/dev/null | sed 's/^/  /'
else
    echo "  $DEV 不存在，无权限可查"
fi
if have udevadm; then
    printf '  udev path: %s\n' "$(udevadm info -q path -n "$DEV" 2>&1)"
    udevadm info -q property -n "$DEV" 2>/dev/null \
        | grep -E '^(DEVNAME|DEVPATH|SUBSYSTEM|ID_)' | sed 's/^/  /'
fi
ls /etc/udev/rules.d/*serial* /etc/udev/rules.d/*tty* 2>/dev/null | sed 's/^/  rule: /'

say "8. 服务启动记录与失败单元"
if have journalctl; then
    journalctl -b -u "serial-getty@$TTY.service" --no-pager -n 40 2>/dev/null | sed 's/^/  /'
    echo "  -- 本次启动里提到该串口的日志 --"
    journalctl -b --no-pager 2>/dev/null | grep -Ei "$TTY|dev-$TTY" | tail -30 | sed 's/^/  /'
fi
if have systemctl; then
    systemctl --failed --no-pager 2>/dev/null | sed 's/^/  /'
fi

say "9. 结论"
SRC="未找到明确的开启来源"
if [ -e "$GEN_LINK" ]; then
    SRC="systemd-getty-generator 自动生成（由 /proc/cmdline 的 console=$TTY 触发）"
elif [ -e "$ETC_LINK" ]; then
    SRC="已 enable（$ETC_LINK 符号链接，来自 systemctl enable 或镜像预置）"
elif [ -e "$UNIT_FILE" ]; then
    SRC="直接单元文件 $UNIT_FILE"
fi
[ -d "$DROPIN_DIR" ] && SRC="$SRC + drop-in 覆盖 $DROPIN_DIR"
grep -q "$TTY" /etc/inittab 2>/dev/null && SRC="$SRC（/etc/inittab 里也有 respawn 行）"
echo "  1) 开启来源: $SRC"

if [ -c "$DEV" ] && [ -e "$SYSDIR" ]; then
    if [ -e "$SYSDIR/device" ]; then
        echo "  2) 设备状态: $TTY 已注册并绑定硬件（$(cat "$SYSDIR/dev" 2>/dev/null)），节点与设备都在"
    else
        echo "  2) 设备状态: 内核注册了 $TTY，但没有硬件 device 链接（虚拟或未绑定）"
    fi
elif [ -e "$SYSDIR" ]; then
    echo "  2) 设备状态: 内核注册了 $TTY，但 /dev 节点缺失 → udev/devtmpfs 未创建节点"
else
    echo "  2) 设备状态: $TTY 在内核里完全不存在 → 设备树未启用 / 驱动未绑定 / 平台根本没有这个 UART"
fi

if [ -n "$PORTS" ]; then
    echo "  3) 实际串口: $PORTS"
else
    echo "  3) 实际串口: 无（系统没有任何已注册的物理串口）"
fi

cat <<EOF

  建议动作（脚本不会执行，请按需手动操作）:
  · 不需要串口登录：systemctl disable --now serial-getty@$TTY.service
    若来源是 cmdline，还要从 /boot/fnEnv.txt（飞牛 ARM）或 /etc/default/grub
    移除 console=$TTY，再 update-grub（x86）并重启。
  · 串口其实叫别的名字：systemctl enable --now serial-getty@ttyS0.service
  · 设备应该存在却缺失：查设备树 status/pinctrl、串口线序与电平（TTL/RS232）、
    固件是否禁用 UART；USB 转串口应出现为 ttyUSB0 / ttyACM0。
EOF
exit 0
