#!/bin/bash
# s2-power-schedule.sh —— 定时开关机（标准 RTC 唤醒 + systemd timer，与板型无关）
# 用法: s2-power-schedule.sh apply|status|clear
#
#   /etc/s2-power-schedule.conf:
#     ENABLED=0|1
#     SHUTDOWN_TIME=HH:MM     每天关机
#     BOOT_TIME=HH:MM         每天 RTC 唤醒开机（写 /sys/class/rtc/rtc*/wakealarm）
#
# 不写任何厂商 hook、不碰 DTB、不 chattr；卸载时 clear 即可完整还原。
set -u

CONF=${S2_POWER_SCHED_CONF:-/etc/s2-power-schedule.conf}
UNIT_DIR=/etc/systemd/system
HELPER=/usr/local/sbin/s2-power-wake.sh
# 0.0.7.5：systemd-shutdown 钩子，断电前最后一刻重新武装 RTC 闹钟（兜底 app stop 误清）
SHUTDOWN_HOOK_DIR=/usr/lib/systemd/system-shutdown
SHUTDOWN_HOOK=$SHUTDOWN_HOOK_DIR/s2-power-wake.shutdown
DISARM_MARK=/etc/s2hwctl/power-disarm
RTC_WAKE=""
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin${PATH:+:$PATH}"

kv() { sed -n "s/^$1=//p" "$CONF" 2>/dev/null | tail -1; }

# 0.0.7.7：内容没变就不写盘；systemd unit 真变了才记 UNITS_CHANGED，apply 只在这时
# daemon-reload（fnOS 上一次 daemon-reload 约 1.2 秒，旧版每次保存都做，一次保存 3.8 秒）。
UNITS_CHANGED=0
put() {
    local f="$1" mode="${2:-0644}" tmp
    tmp="$(mktemp "${f}.XXXXXX" 2>/dev/null)" || { cat > "$f"; chmod "$mode" "$f"; return 0; }
    cat > "$tmp"
    if [ -f "$f" ] && cmp -s "$tmp" "$f"; then
        rm -f "$tmp"
        chmod "$mode" "$f" 2>/dev/null
        return 0
    fi
    chmod "$mode" "$tmp"
    mv -f "$tmp" "$f"
    case "$f" in "$UNIT_DIR"/*) UNITS_CHANGED=1 ;; esac
    return 0
}
drop_unit() { [ -e "$1" ] && { rm -f "$1"; UNITS_CHANGED=1; }; return 0; }

rtc_path() {
    for p in /sys/class/rtc/rtc*/wakealarm; do
        [ -w "$p" ] && { echo "$p"; return 0; }
    done
    return 1
}

write_units() {
    local shut boot
    shut=$(kv SHUTDOWN_TIME); boot=$(kv BOOT_TIME)
    mkdir -p "$UNIT_DIR"

    put "$UNIT_DIR/s2-power-shutdown.service" <<'EOF'
[Unit]
Description=wocyber_S2 scheduled shutdown
[Service]
Type=oneshot
# 0.0.7.5：关机前先校准 RTC 并刷新闹钟（"-" 前缀：失败也照常关机）
ExecStartPre=-/usr/local/sbin/s2-power-wake.sh --sync
ExecStart=/bin/systemctl poweroff
EOF

    # 0.0.7.3：没填关机时间就不要写无效 timer（旧版会生成 OnCalendar=*-*-* :00）
    if [ -n "$shut" ]; then
        put "$UNIT_DIR/s2-power-shutdown.timer" <<EOF
[Unit]
Description=wocyber_S2 daily shutdown at ${shut}
[Timer]
OnCalendar=*-*-* ${shut}:00
Persistent=false
[Install]
WantedBy=timers.target
EOF
    else
        drop_unit "$UNIT_DIR/s2-power-shutdown.timer"
    fi

    # 0.0.3.1：helper 用外层同一个 $CONF（支持 S2_POWER_SCHED_CONF 自定义路径）。
    # 第一段的 $CONF 需要展开，故用非引用 heredoc；其余含大量 $ 的正文保持引用 heredoc。
    {
    cat <<EOF
#!/bin/bash
# 开机后把「下一次 BOOT_TIME」写成 RTC 闹钟；不写就别指望定时开机。
CONF="$CONF"
EOF
    cat <<'EOF'
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin${PATH:+:$PATH}"
[ "$(sed -n 's/^ENABLED=//p' "$CONF" 2>/dev/null | tail -1)" = "1" ] || exit 0
BOOT=$(sed -n 's/^BOOT_TIME=//p' "$CONF" 2>/dev/null | tail -1)
[ -n "$BOOT" ] || exit 0
case "$BOOT" in
    [0-2][0-9]:[0-5][0-9]) ;;
    *) echo "warn: BOOT_TIME 格式非法: $BOOT" >&2; exit 2 ;;
esac
# 0.0.7.5：--sync 时若 NTP 已同步，先把系统时间写回 RTC（UTC，不改 /etc/adjtime），
# 消除 RTC 漂移导致的「晚 1 分钟才开机」。闹钟按 RTC 计时，所以必须先校准再写闹钟。
# 0.0.7.63：真机 fnOS 没有 util-linux hwclock，只有 busybox hwclock（`hwclock` 直接
# command not found）。优先 util-linux 的 hwclock（--noadjfile 不写 adjtime），找不到时
# 回退 busybox hwclock（-w=systohc、-u=utc；busybox 实现本就不写 /etc/adjtime）。
if [ "${1:-}" = "--sync" ]; then
    RTC_SYNC=""
    if command -v hwclock >/dev/null 2>&1; then
        RTC_SYNC="hwclock --systohc --utc --noadjfile"
    elif command -v busybox >/dev/null 2>&1 && busybox hwclock --help >/dev/null 2>&1; then
        RTC_SYNC="busybox hwclock -w -u"
    fi
    if [ -n "$RTC_SYNC" ] && [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = "yes" ]; then
        # shellcheck disable=SC2086
        if $RTC_SYNC 2>/dev/null; then
            echo "ok: RTC 已按 NTP 时间校准"
        else
            echo "warn: RTC 校准失败，继续写闹钟" >&2
        fi
    fi
fi
TODAY=$(date -d "today $BOOT" +%s 2>/dev/null || echo 0)
case "$TODAY" in
    ''|*[!0-9]*) echo "warn: 无法解析 BOOT_TIME: $BOOT" >&2; exit 2 ;;
esac
NOW=$(date +%s)
if [ "$NOW" -ge "$TODAY" ]; then
    NEXT=$(date -d "tomorrow $BOOT" +%s 2>/dev/null || echo 0)
else
    NEXT="$TODAY"
fi
case "$NEXT" in
    ''|*[!0-9]*) echo "warn: 无法计算下一次开机时间: $BOOT" >&2; exit 2 ;;
esac
[ "$NEXT" -gt "$NOW" ] || { echo "warn: 下一次开机时间不在未来: $NEXT" >&2; exit 2; }
for p in /sys/class/rtc/rtc*/wakealarm; do
    [ -w "$p" ] || continue
    echo 0 > "$p" 2>/dev/null
    echo "$NEXT" > "$p" 2>/dev/null || continue
    GOT=$(cat "$p" 2>/dev/null || echo 0)
    if [ "$GOT" = "$NEXT" ]; then
        echo "ok: RTC wakealarm=$GOT ($p)"
        exit 0
    fi
    echo "warn: RTC wakealarm 写入未生效，期望 $NEXT，实际 $GOT" >&2
done
exit 1
EOF
    } | put "$HELPER" 0755

    put "$UNIT_DIR/s2-power-wake.service" <<EOF
[Unit]
Description=wocyber_S2 arm RTC wakealarm for next scheduled boot
After=rtc-time-set.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$HELPER
[Install]
WantedBy=multi-user.target
EOF

    # 0.0.7.5：systemd-shutdown 在卸载完文件系统、真正断电前会执行本目录下的程序，
    # 参数为 poweroff / halt / reboot / kexec。只在 poweroff/halt 时重新写一次闹钟。
    # 若存在「停用标记」，只有它是本次开机、且在 300 秒内写下的（=关机流程里的 stop
    # 被识别漏判）才武装；更早的标记说明用户主动停用了应用，尊重用户、不武装。
    mkdir -p "$SHUTDOWN_HOOK_DIR"
    {
    cat <<EOF
#!/bin/sh
# wocyber_S2：断电前重新武装 RTC 定时开机闹钟（由 s2-power-schedule.sh 生成）
HELPER="$HELPER"
MARK="$DISARM_MARK"
EOF
    cat <<'EOF'
case "$1" in poweroff|halt) ;; *) exit 0 ;; esac
[ -x "$HELPER" ] || exit 0
if [ -f "$MARK" ]; then
    mb=$(sed -n 's/^BOOT_ID=//p' "$MARK" 2>/dev/null | tail -1)
    mu=$(sed -n 's/^UPTIME=//p' "$MARK" 2>/dev/null | tail -1)
    cb=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
    cu=$(cut -d. -f1 /proc/uptime 2>/dev/null)
    case "$mu$cu" in ''|*[!0-9]*) exit 0 ;; esac
    [ "$mb" = "$cb" ] && [ $((cu - mu)) -le 300 ] || exit 0
fi
out=$("$HELPER" 2>&1)
echo "s2-power-wake.shutdown: $out" > /dev/kmsg 2>/dev/null
exit 0
EOF
    } | put "$SHUTDOWN_HOOK" 0755
}

apply() {
    local en boot shut wake_ok svc_ok alarm now
    en=$(kv ENABLED); boot=$(kv BOOT_TIME); shut=$(kv SHUTDOWN_TIME)
    wake_ok=0; svc_ok=0
    # 0.0.7.5：删除旧版本遗留、从未生效的键（WEEKDAYS / SKIP_DATES / MAINTENANCE_UNTIL）
    [ -f "$CONF" ] && sed -i -E '/^[[:space:]]*(WEEKDAYS|SKIP_DATES|MAINTENANCE_UNTIL)[[:space:]]*=/d' "$CONF" 2>/dev/null
    write_units
    # 0.0.7.7：fnOS 上 systemd 每重载一次约 1.2 秒，而 enable/disable 默认都会隐式重载；
    # 旧版一次保存叠 3~4 次（3.8 秒）。真机实测：
    #   daemon-reload 1213ms · enable 1188ms · disable 1233ms
    #   --no-reload enable 36ms · --no-reload disable 76ms · start/stop/restart ≈30ms
    # 所以：enable/disable 一律 --no-reload（只建/删链接），只有 unit 文件内容真变了才重载一次；
    # 已是目标状态的不再调；timer 启停用 start/stop/restart。
    # 拨开关（时间没变）≈0.15 秒；改了关机时间的那次需要一次重载 ≈1.3 秒。
    local want_t=0 want_w=0 t_en t_act w_en
    [ "$en" = "1" ] && [ -n "$shut" ] && want_t=1
    [ "$en" = "1" ] && [ -n "$boot" ] && want_w=1
    t_en=$(systemctl is-enabled s2-power-shutdown.timer 2>/dev/null)
    t_act=$(systemctl is-active s2-power-shutdown.timer 2>/dev/null)
    w_en=$(systemctl is-enabled s2-power-wake.service 2>/dev/null)
    local to_en="" to_dis=""
    [ "$want_t" = "1" ] && [ "$t_en" != "enabled" ] && to_en="$to_en s2-power-shutdown.timer"
    [ "$want_t" = "0" ] && [ "$t_en" = "enabled" ] && to_dis="$to_dis s2-power-shutdown.timer"
    [ "$want_w" = "1" ] && [ "$w_en" != "enabled" ] && to_en="$to_en s2-power-wake.service"
    [ "$want_w" = "0" ] && [ "$w_en" = "enabled" ] && to_dis="$to_dis s2-power-wake.service"
    [ "$UNITS_CHANGED" = "1" ] && systemctl daemon-reload
    # shellcheck disable=SC2086
    if [ -n "$to_en" ]; then systemctl --no-reload enable $to_en >/dev/null 2>&1 || echo "warn: 启用失败:$to_en" >&2; fi
    # shellcheck disable=SC2086
    if [ -n "$to_dis" ]; then systemctl --no-reload disable $to_dis >/dev/null 2>&1; fi

    if [ "$want_t" = "1" ]; then
        if [ "$t_act" != "active" ]; then
            systemctl start s2-power-shutdown.timer >/dev/null 2>&1
        elif [ "$UNITS_CHANGED" = "1" ]; then
            systemctl restart s2-power-shutdown.timer >/dev/null 2>&1   # 关机时间改了：按新时间重新排
        fi
    elif [ "$t_act" = "active" ]; then
        systemctl stop s2-power-shutdown.timer >/dev/null 2>&1
    fi

    if [ "$want_w" = "1" ]; then
        # 开机后由 s2-power-wake.service 重新武装闹钟；当下这次由下面直接调 helper 写，不再 start 它
        # （旧版 start 一次 + 直接调一次 = 同一件事做两遍，并发时还会互相清掉闹钟）
        if [ "$(systemctl is-enabled s2-power-wake.service 2>/dev/null)" = "enabled" ]; then
            svc_ok=1
        else
            echo "warn: s2-power-wake.service 启用失败" >&2
        fi
        RTC_WAKE=$(rtc_path)
        if [ -n "$RTC_WAKE" ]; then
            # 0.0.7.7：保存时不再同步等 hwclock 校准（要等整秒边界，约 0.7 秒）。闹钟写的是
            # 绝对时间，与校准先后无关；校准放在定时关机执行前那一刻（s2-power-shutdown.service
            # 的 ExecStartPre=… --sync），那才是决定"准点开机"的时刻。
            if "$HELPER" >/dev/null 2>&1; then
                alarm=$(cat "$RTC_WAKE" 2>/dev/null || echo 0)
                case "$alarm" in ''|*[!0-9]*) alarm=0 ;; esac
                now=$(date +%s)
                if [ "$alarm" -gt 0 ] 2>/dev/null && [ "$alarm" -gt "$now" ] 2>/dev/null; then
                    wake_ok=1
                else
                    echo "warn: RTC wakealarm 未设置为未来时间（实际 $alarm）" >&2
                fi
            else
                echo "warn: RTC wakealarm 写入失败" >&2
            fi
        else
            echo "warn: 本机没有可写的 RTC wakealarm，定时开机不可用" >&2
        fi
    else
        RTC_WAKE=$(rtc_path) && echo 0 > "$RTC_WAKE" 2>/dev/null
    fi
    echo "ok: ENABLED=$en SHUTDOWN_TIME=$shut BOOT_TIME=$boot svc_ok=$svc_ok wake_ok=$wake_ok"
    if [ "$en" = "1" ] && [ -n "$boot" ] && [ "$wake_ok" != "1" ]; then
        echo "fail: 定时开机未生效，请检查 RTC wakealarm 是否可写" >&2
        return 1
    fi
    return 0
}

status() {
    local rp alarm now
    echo "enabled=$(kv ENABLED) shutdown=$(kv SHUTDOWN_TIME) boot=$(kv BOOT_TIME)"
    echo "timer=$(systemctl is-active s2-power-shutdown.timer 2>/dev/null)"
    echo "wake_service=$(systemctl is-enabled s2-power-wake.service 2>/dev/null)"
    if [ -x "$SHUTDOWN_HOOK" ]; then echo "shutdown_hook=yes"; else echo "shutdown_hook=no"; fi
    rp=$(rtc_path)
    if [ -n "$rp" ]; then
        echo "rtc_wake=yes"
        alarm=$(cat "$rp" 2>/dev/null || echo 0)
        case "$alarm" in ''|*[!0-9]*) alarm=0 ;; esac
        echo "wakealarm=$alarm"
        now=$(date +%s)
        if [ "$alarm" -gt "$now" ] 2>/dev/null; then
            echo "wake_ok=yes"
        else
            echo "wake_ok=no"
        fi
    else
        echo "rtc_wake=no"
        echo "wakealarm=0"
        echo "wake_ok=no"
    fi
    return 0
}

clear() {
    systemctl disable --now s2-power-shutdown.timer >/dev/null 2>&1
    systemctl disable s2-power-wake.service >/dev/null 2>&1
    rm -f "$UNIT_DIR/s2-power-shutdown.timer" "$UNIT_DIR/s2-power-shutdown.service" \
          "$UNIT_DIR/s2-power-wake.service" "$HELPER" "$SHUTDOWN_HOOK" "$DISARM_MARK"
    systemctl daemon-reload
    p=$(rtc_path) && echo 0 > "$p" 2>/dev/null
    echo "ok: 定时开关机已清除"
}

# 0.0.7.7：apply / clear 串行执行。两个 apply 同时跑时会交替"清零闹钟 / 写闹钟"，
# 闹钟已设时再写会被内核拒绝（EBUSY），表现为"RTC wakealarm 写入失败"。
_lock() {
    exec 9>/run/s2-power-schedule.lock 2>/dev/null || return 0
    command -v flock >/dev/null 2>&1 && flock -w 20 9
    return 0
}
case "${1:-status}" in
    apply)  _lock; apply ;;
    status) status ;;
    clear)  _lock; clear ;;
    *) echo "用法: $0 apply|status|clear" >&2; exit 2 ;;
esac
