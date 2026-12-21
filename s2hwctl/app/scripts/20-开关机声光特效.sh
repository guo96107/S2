#!/bin/sh
# 20-开关机声光特效.sh —— 内置的开关机指示安装脚本
#
# 位置：随应用包安装，落在本应用的脚本区（app/scripts → 脚本区），和 00-硬件自检.sh 同级。
# 性质：不是只读诊断。执行会写 /usr/local/sbin 与两个 systemd 单元，需要 root。
# 用法：sh 20-开关机声光特效.sh            安装 / 升级（重复执行即覆盖）
#       sh 20-开关机声光特效.sh status     看现状（注意 status 不带横线）
#       sh 20-开关机声光特效.sh beep boot  只响一声，验证蜂鸣器
#       sh 20-开关机声光特效.sh --revert   撤除（清 unit 与脚本，不动 beep.conf）
# 前置：/sys/class/leds/power:green、power:red、buzzer 三支灯存在；
#       蜂鸣器开关与时长读 /etc/s2hwctl/beep.conf（由控制台「蜂鸣器」卡片写入）。
# 灯语：开机 常亮 → 快闪0.5s(网络就绪/ssh可连) → 慢闪 → 常亮+一声(web就绪/可登录)
#       关机 一声+快闪0.5s 同刻起 → 橙(红常亮+绿45%PWM) → 断电
# =============================================================
# S2 开关机声光特效 —— 快闪 0.5s + 开机闪到 web 就绪 / 关机橙灯 + 开机一声 / 关机一声
# 版本 2.0.0
#
# 2.0.0：与「S2 电源灯美化包」统一为同一套实现（美化包 1.1.3 起作废，不再单独发布）。
#   落点不变：s2-led-glow.sh + s2-boot-glow / s2-shutdown-glow + /etc/s2hwctl/glow-installed，
#   所以 cmd/main、uninstall_callback、hwctl 的固定 / 撤除逻辑一行不用改。三处变化：
#   ① 开机提示音收敛为「一声」，且固定在 web 就绪、转常亮那一刻（进流程与网络就绪都不响），
#      与卡片文案「开机时一声、关机时一声」一致（旧版网络就绪、web 就绪各响一声）；
#   ② 新增 /lib/systemd/system-shutdown/s2-beep-off.sh：关机末段 /usr 已卸载、进程全杀
#      之后仍把蜂鸣器直接写 0，覆盖「关机那一声恰好被 SIGKILL 打断」的残留；
#   ③ beep.conf 同时认 JSON 与 KEY=value 两种写法（旧版只认 JSON，配置被写成 kv 会
#      读不到而按「开」处理，出现「明明关了还在响」）。
#   不并 led-claim、不并 sata-led-watchdog、不碰 fix-fnenv：前两者与开关机声光无关，
#   后者属自愈包职责，并进来等于把「动别人服务」引到本脚本上。
#
# 1.0.7：对齐美化包 1.0.2 的发声逻辑，专治"偶发开机长鸣"。四处改动：
#   ① 发声改前台同步，删掉 beep_bg 的后台子 shell。旧写法 `( beep_body ) &`
#      在 s2-boot-glow.service（Type=simple + KillMode=control-group）收 cgroup
#      时会被 SIGTERM 杀掉，那句 brightness=0 永远写不到，电平停在 1；
#      RK3568 暖复位不换电，GPIO 电平原样带到下次开机 = 从复位起长鸣。
#   ② 进入即静音 + 单写者串行（flock /run/s2-beep.lock）：上一次遗留的 1 先清掉。
#   ③ 全局兜底 trap：EXIT/INT/TERM/HUP 一律写 0，被 systemd 停服务也不留响。
#   ④ 两个 unit 加 ExecStartPre/ExecStopPost=-… beep-off，并新增 beep-off 动词。
#   发声走本脚本内置的 beep_enter/beep_body，不落额外的 s2-beep 文件（安装面不变：
#   仍只有 $TARGET + 两个 unit + 标记，hwctl 的固定/卸载名单无需改）。
#
# 只用内核标准入口，不自造节点：
#   电源灯  /sys/class/leds/power:green|power:red/{trigger,brightness}
#   蜂鸣器  /sys/class/leds/<label 含 buzzer/beeper>/{trigger,brightness}
# 明确不碰：/sys/devices/platform/gpio_ctrl/buzzer_gpio（新 DTB 无此节点）、
#           /sys/class/gpio/gpio18（已被 leds-gpio 占成 /sys/class/leds/buzzer）
#
# 灯效（时长可调，单位秒，环境变量覆盖）：
#   开机  S2_FLASH_SEC=2 / S2_FLASH_HZ=10：绿灯快闪 → 慢闪直到 web 端口 LISTEN
#         （上限 S2_BLINK_SEC=60s）→ 常亮绿 + 一声（2.0.0：开机只响这一声）
#   关机  绿灯快闪 2s → 一声 → 红灯常亮 + 绿灯 45% 软件调光 = 橙色常亮
#
# 提示音开关（控制台「蜂鸣器」卡片写入）：/etc/s2hwctl/beep.conf
#   开机：BEEP_BOOT  → BEEP_PROMPT → boot_beep → 缺省开
#   关机：BEEP_SHUTDOWN → BEEP_PROMPT → boot_beep → 缺省开
#   时长：beep_ms（30-600ms，压电片单次别超 1 秒）
# 这些键由 wocyber_S2 控制台一起写，所以开关一定生效；本脚本不依赖 python3 解析 JSON。
#
# 用法：
#   sh s2-led-glow.sh install     # 落位 + 建 unit + enable（需要 root）
#   sh s2-led-glow.sh --revert    # 撤掉（disable + 删文件）
#   sh s2-led-glow.sh boot        # 开机指示（unit 调用）
#   sh s2-led-glow.sh shutdown    # 关机指示（unit 调用）
#   sh s2-led-glow.sh beep boot|shutdown   # 只响一声，调灯用
#   sh s2-led-glow.sh status      # 看现状
# =============================================================
set -u

VERSION="2.0.0"
SELF="$(readlink -f "$0" 2>/dev/null || echo "$0")"
TARGET="${S2_TARGET:-/usr/local/sbin/s2-led-glow.sh}"      # S2_* 可覆盖：便于沙箱验证
UNIT_DIR="${S2_UNIT_DIR:-/etc/systemd/system}"
BOOT_UNIT="$UNIT_DIR/s2-boot-glow.service"
SHUT_UNIT="$UNIT_DIR/s2-shutdown-glow.service"

LEDS="${S2_LED_DIR:-/sys/class/leds}"
RUNDIR="${S2_RUN_DIR:-/run}"
CONF="${S2_BEEP_CONF:-/etc/s2hwctl/beep.conf}"
# 安装标记：应用侧（cmd/main、卸载钩子）靠它判断「这台机器装过特效」，
# 固化关闭时停用即撤、启用按应用脚本区那份装回，都靠这个标记。
MARK="${S2_MARK:-/etc/s2hwctl/glow-installed}"
# 发声串行锁：1.0.7 起蜂鸣器只有 beep_body 一条写入口，两个 on/off 序列不许交错
BUZZ_LOCK="${S2_BUZZ_LOCK:-$RUNDIR/s2-beep.lock}"
# 2.0.0：关机末段的最后兜底静音（systemd-shutdown 阶段执行，不依赖 /usr）
SHUTDOWN_HOOK_DIR="${S2_SHUTDOWN_HOOK_DIR:-/lib/systemd/system-shutdown}"
SHUTDOWN_HOOK="$SHUTDOWN_HOOK_DIR/s2-beep-off.sh"

BOOT_FLAG="$RUNDIR/led-boot"
SHUT_FLAG="$RUNDIR/led-shutdown"
STBY_FLAG="$RUNDIR/led-standby"
SSH_PORT="${S2_SSH_PORT:-22}"          # 网络就绪判据之一：ssh 端口 LISTEN
NET_WAIT_SEC="${S2_NET_WAIT_SEC:-45}"  # 等网络上限（秒）；超时也照样快闪并记日志

WEB_PORT="${S2_WEB_PORT:-80}"
BLINK_SEC="${S2_BLINK_SEC:-60}"       # 慢闪上限（秒）：web 就绪即收，到上限也收
MIN_CYCLES=4                           # 至少 4 个半周期（约 2s），别一闪就结束
FLASH_SEC="${S2_FLASH_SEC:-0.5}"       # 快闪时长（秒）：开机、关机各来一段，默认半秒
FLASH_HZ="${S2_FLASH_HZ:-10}"          # 快闪频率（Hz）：10 = 每 50ms 翻转一次，2s 共 40 次
ORANGE_DUTY="${S2_ORANGE_DUTY:-45}"    # 关机橙色的绿灯占空比（%）
ORANGE_HZ="${S2_ORANGE_HZ:-100}"

say() { printf '%s\n' "$*"; }
log() { command -v logger >/dev/null 2>&1 && logger -t s2-glow -- "$*" 2>/dev/null; return 0; }

# ---------------- 配置读取（不依赖 python3） ----------------
conf_raw() {   # $1 = 键名，输出该键的值（去掉引号/逗号/空白）
    [ -r "$CONF" ] || return 1
    # ① JSON：不能"取整行第一个冒号之后"——配置写成单行 JSON 时那样会截到上一个键的值。
    #    必须先定位到 "键名" 的位置，再从它后面找冒号。
    v=$(awk -v k="$1" '
        {
            p = index($0, "\"" k "\"")
            if (p > 0) {
                rest = substr($0, p + length(k) + 2)
                q = index(rest, ":")
                if (q > 0) {
                    v = substr(rest, q + 1)
                    sub(/,.*/, "", v)
                    sub(/}.*/, "", v)
                    gsub(/[" \t\r]/, "", v)
                    print v
                    exit
                }
            }
        }' "$CONF" 2>/dev/null)
    if [ -n "$v" ]; then printf '%s' "$v"; return 0; fi
    # ② KEY=value（2.0.0）：允许等号两侧空白与行尾 # 注释，值可带引号。
    #    纯 awk 实现，不依赖 grep -o / bash 扩展，busybox 下同样可用。
    v=$(awk -v k="$1" '
        {
            line = $0
            sub(/#.*/, "", line)
            if (line ~ ("^[ \t]*" k "[ \t]*=")) {
                sub("^[ \t]*" k "[ \t]*=", "", line)
                gsub(/[" \t\r]/, "", line)
                sub(/\047.*/, "", line)
                print line
                exit
            }
        }' "$CONF" 2>/dev/null)
    [ -n "$v" ] || return 1
    printf '%s' "$v"
}

on_of() {      # $1=主键，其余为备选键；输出 1 开 / 0 关
    v=""
    for k in "$@"; do
        v=$(conf_raw "$k") || v=""
        [ -n "$v" ] && break
    done
    [ -n "$v" ] || { echo 1; return 0; }
    case "$v" in
        0|false|False|FALSE|no|off|disable) echo 0 ;;
        *) echo 1 ;;
    esac
}

beep_ms() {
    v=$(conf_raw beep_ms) || v=""
    case "$v" in ""|*[!0-9]*) v=130 ;; esac
    [ "$v" -lt 30 ] && v=30
    [ "$v" -gt 600 ] && v=600
    echo "$v"
}

# ---------------- 灯与蜂鸣器（按 label 发现，不写死名字） ----------------
find_led() {   # $1 = 大小写无关的关键字，$2 = 起始前缀过滤（空=全部）
    for d in "$LEDS"/*; do
        [ -e "$d/brightness" ] || continue
        n=$(basename "$d" | tr 'A-Z' 'a-z')
        case "$n" in
            *"$1"*) printf '%s' "$d"; return 0 ;;
        esac
    done
    return 1
}

green_led() {   # power:green
    for d in "$LEDS"/power*; do
        [ -e "$d/brightness" ] || continue
        case "$(basename "$d")" in *green*) printf '%s' "$d"; return 0 ;; esac
    done
    return 1
}

red_led() {
    for d in "$LEDS"/power*; do
        [ -e "$d/brightness" ] || continue
        case "$(basename "$d")" in *red*) printf '%s' "$d"; return 0 ;; esac
    done
    return 1
}

buzzer_led() {
    for d in "$LEDS"/*; do
        [ -e "$d/brightness" ] || continue
        n=$(basename "$d" | tr 'A-Z' 'a-z')
        case "$n" in
            *buzzer*) printf '%s' "$d"; return 0 ;;
            *beeper*) printf '%s' "$d"; return 0 ;;
            beep)     printf '%s' "$d"; return 0 ;;
        esac
    done
    return 1
}

buzzer_off() {   # 无条件静音：不对开关、不对 trigger 做判断，能写就写 0
    b=$(buzzer_led) || return 0
    printf '0' > "$b/brightness" 2>/dev/null || true
    return 0
}

beep_enter() {   # ① 进入即静音（清上一次遗留的 1） ② 单写者串行
    buzzer_off
    # /run 不可写或无 flock 时照常往下走：下面的静音本身是幂等的
    if command -v flock >/dev/null 2>&1; then
        # 注意：不能写 `exec 9>"$BUZZ_LOCK" 2>/dev/null` —— exec 的重定向作用于整个
        # shell，那个 2>/dev/null 会把此后所有 stderr（错误信息、bash -x 轨迹）永久
        # 丢弃。用复合命令把重定向收窄到这一句，锁拿不到也照常往下走。
        { exec 9>"$BUZZ_LOCK"; } 2>/dev/null || true
        flock -w 2 9 2>/dev/null || true
    fi
}

set_trig() {   # $1=灯目录 $2=触发器名；候选里没有就不写（别硬塞，内核会 EINVAL）
    [ -e "$1/trigger" ] || return 0
    # 0.0.2.9: 原 grep -w 遇 default-on 这类含 '-' 的触发器词边界语义异常，
    # 候选里明明有却匹配不到 → 橙灯写不进。trigger 是单行 "none [default-on] heartbeat"，
    # 用 case 固定串匹配候选（当前值带方括号、候选值带前后空格），避开 -w 词边界。
    local _t
    _t="$(cat "$1/trigger" 2>/dev/null)"
    case " $_t " in
        *" $2 "*|*" [$2] "*) ;;
        *) return 0 ;;
    esac
    case "$_t" in
        *"[$2]"*) return 0 ;;   # 已是当前激活触发器
    esac
    printf '%s' "$2" > "$1/trigger" 2>/dev/null || true
}

beep_body() {  # $1 = boot|shutdown；$2 = 里程碑标签（net/web，只进日志）
    tag="${2:-}"
    # ① 先进静音再看开关：这一步是长鸣的根治点，不能挪到开关判断之后
    #    （否则"开关关了"的分支会直接 return，把上一次遗留的 1 留在电平上）
    beep_enter
    case "$1" in
        boot)     on=$(on_of BEEP_BOOT   BEEP_PROMPT boot_beep) ;;
        shutdown) on=$(on_of BEEP_SHUTDOWN BEEP_PROMPT boot_beep) ;;
        *)        on=1 ;;
    esac
    [ "$on" = "1" ] || { log "beep($1${tag:+/$tag}): 开关关闭，保持静音"; return 0; }
    b=$(buzzer_led) || { log "beep($1${tag:+/$tag}): /sys/class/leds 里没有 buzzer/beeper 灯，跳过"; return 0; }
    ms=$(beep_ms)
    secs=$(printf '%d.%03d' $((ms / 1000)) $((ms % 1000)))
    # trigger != none 时写 brightness 无效：先切 none（候选里没有 none 就放弃）
    if ! grep -q '\[none\]' "$b/trigger" 2>/dev/null; then
        set_trig "$b" none || return 0
    fi
    printf '1' > "$b/brightness" 2>/dev/null || { log "beep($1${tag:+/$tag}): brightness 写不进（需 root）"; return 0; }
    sleep "$secs" 2>/dev/null || sleep 1
    printf '0' > "$b/brightness" 2>/dev/null   # 无条件收尾静音（前台同步，必到达这一行）
    log "beep($1${tag:+/$tag}): ${ms}ms via $b"
}

# 1.0.7：beep_bg 已删除。后台 `( beep_body ) &` 是为"不挡闪灯"，
# 代价是子 shell 会被 systemd 收 cgroup 时 SIGTERM 打死，0 写不到 → 长鸣。
# 现在发声是前台同步（默认 130ms），闪灯顺延 0.28s，视觉上察觉不到。


# ---------------- 快闪（开机、关机各 FLASH_SEC 秒，默认 0.5） ----------------
flash_fast() {   # $1=灯目录；$2=秒（默认 FLASH_SEC）；$3=Hz（默认 FLASH_HZ）
    g="$1"
    secs="${2:-$FLASH_SEC}"
    hz="${3:-$FLASH_HZ}"
    [ -n "$g" ] && [ -e "$g/brightness" ] || return 0
    if command -v python3 >/dev/null 2>&1; then
        # 用 python3 保时：50ms 级翻转，shell 循环加进程调度会抖成"随机闪"
        python3 - "$g/brightness" "$secs" "$hz" <<'PY' >/dev/null 2>&1
import sys, time
p, secs, hz = sys.argv[1], float(sys.argv[2]), max(1.0, float(sys.argv[3]))
half = 1.0 / hz / 2
end = time.time() + secs
v = "1"
f = open(p, "w")
try:
    while time.time() < end:
        f.write(v); f.flush()
        v = "0" if v == "1" else "1"
        time.sleep(half)
finally:
    try:
        f.write("0"); f.flush(); f.close()
    except Exception:
        pass
PY
        rc=$?
        if [ "$rc" = "0" ]; then
            log "flash: ${secs}s @ ${hz}Hz on $g"
            return 0
        fi
        log "flash: python3 退出码 $rc，回落 shell 兜底"
    fi
    # 没有 python3：shell 兜底。先探测小数 sleep 能不能用——busybox 没编
    # FEATURE_FLOAT_SLEEP 时 sleep 0.050 直接失败，旧写法会让 secs*hz*2=40 次
    # 循环全部退化成 sleep 1，关机白等 40 秒（关机慢的主因候选）。
    if sleep 0.050 2>/dev/null; then
        n=$(awk -v s="$secs" -v h="$hz" 'BEGIN{printf "%d", s*h*2}')   # 0.5 这类小数不能进 $(( ))
        d=$(printf '0.%03d' $((1000 / hz / 2)))
    else
        n=1               # 小数 sleep 不可用：亮 1 秒即灭，不再拖 2 秒
        d=1
    fi
    i=0
    while [ "$i" -lt "$n" ]; do
        if [ $((i % 2)) -eq 0 ]; then printf '1' > "$g/brightness" 2>/dev/null
        else printf '0' > "$g/brightness" 2>/dev/null; fi
        i=$((i + 1))
        sleep "$d" 2>/dev/null || sleep 1
    done
    printf '0' > "$g/brightness" 2>/dev/null
    log "flash: ${secs}s @ ${hz}Hz on $g（shell 兜底，步长 ${d}s × ${n}）"
}

# ---------------- 网络就绪判据 ----------------
port_listen() {   # $1 = 十进制端口；/proc/net/tcp 第 4 列 0A = LISTEN
    h=$(printf '%04X' "$1" 2>/dev/null) || return 1
    awk -v p=":${h}" 'FNR>1 && $2 ~ (p "$") && $4 == "0A" {f=1} END{exit !f}' \
        /proc/net/tcp /proc/net/tcp6 2>/dev/null
}

net_up() {   # 默认路由存在 + ssh 端口已 LISTEN = 这台机器已经能被 ssh 连上
    port_listen "$SSH_PORT" || return 1
    awk 'NR>1 && $2 == "00000000" {f=1} END{exit !f}' /proc/net/route 2>/dev/null
}


# ---------------- 开机指示 ----------------
web_up() {   # 端口处于 LISTEN 即认为 web 起来了；不依赖 /dev/tcp（busybox 没有）
    awk -v p=":$(printf '%04X' "$WEB_PORT")" 'FNR>1 && $2 ~ (p "$") && $4 == "0A" {f=1} END{exit !f}' \
        /proc/net/tcp /proc/net/tcp6 2>/dev/null
}

boot_indicator() {
    buzzer_off 2>/dev/null || true   # 进入即静音：复位前遗留的 1 在这里被清掉
    : > "$BOOT_FLAG" 2>/dev/null     # 先占标记：告诉应用守护电源灯现在归我，别抢
    rm -f "$SHUT_FLAG" "$STBY_FLAG" 2>/dev/null
    g=$(green_led) || { rm -f "$BOOT_FLAG"; log "boot: 没有 power:green，跳过"; return 0; }
    r=$(red_led) || r=""

    set_trig "$g" none
    [ -n "$r" ] && { set_trig "$r" none; printf '0' > "$r/brightness" 2>/dev/null; }
    printf '1' > "$g/brightness" 2>/dev/null      # 启动中：绿常亮（此刻网络还没好）

    # ① 等网络：默认路由 + ssh 端口 LISTEN。到点才「一声 + 快闪」，
    #    快闪亮起 = ssh 已经能连。
    n=0
    netlimit=$((NET_WAIT_SEC * 2))
    while [ "$n" -lt "$netlimit" ]; do
        net_up && break
        n=$((n + 1))
        sleep 0.5
    done
    if [ "$n" -ge "$netlimit" ]; then
        log "boot: 等网络超时 ${NET_WAIT_SEC}s（ssh 可能还没就绪），仍进入快闪"
    else
        log "boot: 网络就绪（默认路由 + ssh ${SSH_PORT} LISTEN），进入快闪"
    fi
    # 网络就绪不响：快闪只作为「ssh 可连」的视觉提示。开机唯一那声固定在
    # web 就绪、转常亮那一刻（见本函数末尾）。
    flash_fast "$g"                  # 闪 0.5 秒 = ssh 可连

    # ② 慢闪等 web（端口 LISTEN），停下那一刻再响一声
    i=0
    web_ok=0
    limit=$((BLINK_SEC * 2))
    log "boot: 慢闪 $g（判据 127.0.0.1:${WEB_PORT}，上限 ${BLINK_SEC}s）"
    while [ "$i" -lt "$limit" ]; do
        if [ $((i % 2)) -eq 0 ]; then
            printf '1' > "$g/brightness" 2>/dev/null
        else
            printf '0' > "$g/brightness" 2>/dev/null
        fi
        i=$((i + 1))
        if [ "$i" -ge "$MIN_CYCLES" ] && web_up; then web_ok=1; break; fi
        sleep 0.5
    done
    printf '1' > "$g/brightness" 2>/dev/null      # 慢闪停止：转常亮
    [ -n "$r" ] && printf '0' > "$r/brightness" 2>/dev/null
    # 2.0.0：开机唯一一声落在「web 就绪、转常亮」这一刻（用户口径）。
    # 进流程与网络就绪都不响，避免"还没连上就先叫"。
    beep_body boot web
    rm -f "$BOOT_FLAG" 2>/dev/null
    if [ "$web_ok" = "1" ]; then
        log "boot: 网页就绪，转常亮（$i 个半周期后），响一声"
    else
        log "boot: 到 ${BLINK_SEC}s 上限 web 仍未就绪，仍转常亮并响一声"
    fi
}

# ---------------- 关机指示 ----------------
orange() {   # 红灯常亮 + 绿灯 ~45% 软件调光 = 视觉橙色
    r=$(red_led) || r=""
    g=$(green_led) || g=""
    [ -n "$r" ] && set_trig "$r" default-on
    [ -n "$r" ] && printf '1' > "$r/brightness" 2>/dev/null
    [ -n "$g" ] || return 0
    set_trig "$g" none
    pwm_stop
    if command -v python3 >/dev/null 2>&1; then
        pwm_start "$g/brightness"
    else
        printf '0' > "$g/brightness" 2>/dev/null   # 没 python3：退化成纯红
        log "shutdown: 无 python3，橙色退化为红灯常亮"
    fi
}

PWM_CODE='import sys, time
p, duty, hz = sys.argv[1], float(sys.argv[2]) / 100.0, max(1.0, float(sys.argv[3]))
period = 1.0 / hz
on = period * duty
off = period - on
f = open(p, "w")
try:
    while True:
        if on > 0:
            f.write("1"); f.flush(); time.sleep(on)
        if off > 0:
            f.write("0"); f.flush(); time.sleep(off)
except Exception:
    try:
        f.write("0"); f.flush()
    except Exception:
        pass'

pwm_start() {   # $1 = brightness 路径；绿灯只有 0/1 两档，只能高频开关混色
    # 别把发声锁的 fd 继承给常驻 python，否则这把锁会一直被它占着
    exec 9>&- 2>/dev/null || true
    if command -v setsid >/dev/null 2>&1; then
        setsid python3 -c "$PWM_CODE" "$1" "$ORANGE_DUTY" "$ORANGE_HZ" >/dev/null 2>&1 &
    else
        python3 -c "$PWM_CODE" "$1" "$ORANGE_DUTY" "$ORANGE_HZ" >/dev/null 2>&1 &
    fi
    echo $! > "$RUNDIR/s2-glow-pwm.pid" 2>/dev/null || true
}

pwm_stop() {
    if [ -f "$RUNDIR/s2-glow-pwm.pid" ]; then
        kill "$(cat "$RUNDIR/s2-glow-pwm.pid" 2>/dev/null)" 2>/dev/null || true
        rm -f "$RUNDIR/s2-glow-pwm.pid" 2>/dev/null || true
    fi
}

shutdown_indicator() {
    buzzer_off 2>/dev/null || true   # 进入即静音：先清，再决定响不响
    if [ ! -e "$SHUT_FLAG" ]; then
        : > "$SHUT_FLAG" 2>/dev/null     # 先占标记：应用守护看到就不碰电源灯
        g=$(green_led) || g=""
        beep_body shutdown               # 一声（前台同步，默认 130ms），之后立即快闪
        flash_fast "$g"                  # 快闪 0.5s，闪完转橙，视觉上有"交接感"
    fi
    orange
    log "shutdown: 电源灯已转橙（红常亮 + 绿 ${ORANGE_DUTY}%）"
}

standby_indicator() {
    : > "$STBY_FLAG" 2>/dev/null
    shutdown_indicator
}

# ---------------- 安装 / 撤除 ----------------
write_units() {
    cat > "$BOOT_UNIT" <<EOF
[Unit]
Description=S2 boot glow: power LED blinks until web is up + one prompt beep
# 挂 basic.target：早于 web 起来，才看得见闪灯；Wants 而不是 Requires fix-fnenv
After=local-fs.target
Before=multi-user.target

[Service]
Type=simple
# 进服务前先静音：复位/热重启遗留的 1 在这里被清掉，与脚本入口的 buzzer_off 双保险
ExecStartPre=-$TARGET beep-off
ExecStart=$TARGET boot
# 服务被停/主进程退出后再静一次：KillMode=control-group 收 cgroup 时的那一脚也留不下响
ExecStopPost=-$TARGET beep-off
Restart=no
Nice=10
TimeoutStopSec=5

[Install]
WantedBy=basic.target
EOF
    cat > "$SHUT_UNIT" <<EOF
[Unit]
Description=S2 shutdown glow: power LED turns orange + one prompt beep
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target poweroff.target

[Service]
Type=oneshot
Environment="S2_ORANGE_DUTY=$ORANGE_DUTY"
Environment="S2_ORANGE_HZ=$ORANGE_HZ"
# 关机第一脚先静音：/usr 此时还挂得住，能写 sysfs；这是 1.0.7 的关机侧兜底
ExecStartPre=-$TARGET beep-off
ExecStart=$TARGET shutdown
RemainAfterExit=yes
# 关机阶段不能卡住整个 poweroff；橙色靠绿灯高频开关，进程被杀会跳回草绿
TimeoutStartSec=15
TimeoutStopSec=10
KillMode=none

[Install]
WantedBy=shutdown.target reboot.target halt.target poweroff.target
EOF
}

# 2.0.0：关机末段兜底静音（来自美化包 1.1.3 的 /lib/systemd/system-shutdown/s2-beep-off.sh）
# 放在这里的原因是：KillMode=none 的调光进程和任何残留的 on 电平，都可能活过
# ExecStopPost；systemd-shutdown 阶段最后逐个跑这个目录，那时没人再抢 GPIO。
write_shutdown_hook() {
    mkdir -p "$SHUTDOWN_HOOK_DIR" 2>/dev/null || { log "shutdown-hook: 无法创建 $SHUTDOWN_HOOK_DIR"; return 0; }
    cat > "$SHUTDOWN_HOOK" <<'EOS'
#!/bin/sh
# s2-beep-off.sh —— systemd-shutdown 阶段的最后兜底静音
# 由 S2 开关机声光特效（20-开关机声光特效.sh）安装，别手改：
# 重装 / 升级会覆盖，撤除时会被删掉。
# 不调用 /usr/local/sbin 下任何东西：关机末段 /usr 可能已卸载，这里只依赖内核 sysfs。
for d in /sys/class/leds/buzzer* /sys/class/leds/beep* /sys/class/leds/beeper*; do
    [ -e "$d/brightness" ] || continue
    [ -w "$d/trigger" ] && echo none > "$d/trigger" 2>/dev/null
    echo 0 > "$d/brightness" 2>/dev/null
done
exit 0
EOS
    chmod 0755 "$SHUTDOWN_HOOK" 2>/dev/null || true
    [ -s "$SHUTDOWN_HOOK" ] || { log "shutdown-hook: 写入 $SHUTDOWN_HOOK 失败"; return 0; }
    log "shutdown-hook: 已写 $SHUTDOWN_HOOK"
}

do_install() {
    have_sc=0
    command -v systemctl >/dev/null 2>&1 && have_sc=1
    # S2_ALLOW_NONROOT=1 只给沙箱验证用，真机不要设
    { [ "$(id -u)" -eq 0 ] || [ "${S2_ALLOW_NONROOT:-0}" = "1" ]; } || { say "❌ 需要 root：sh $SELF install"; exit 1; }
    say "=== S2 开关机声光特效 $VERSION 安装 ==="
    mkdir -p "$(dirname "$TARGET")" 2>/dev/null || true
    cp "$SELF" "$TARGET" || exit 1
    chmod 0755 "$TARGET" 2>/dev/null || true
    say "  落位 $TARGET"
    mkdir -p "$UNIT_DIR" 2>/dev/null || true
    write_units
    say "  写入 $BOOT_UNIT"
    say "  写入 $SHUT_UNIT"
    write_shutdown_hook
    say "  写入 $SHUTDOWN_HOOK（关机末段兜底静音）"
    if [ "$have_sc" = "1" ]; then
        systemctl daemon-reload 2>/dev/null || true
        systemctl enable s2-boot-glow.service >/dev/null 2>&1 \
            && say "  启用 s2-boot-glow.service（下次开机生效）"
        systemctl enable s2-shutdown-glow.service >/dev/null 2>&1 \
            && say "  启用 s2-shutdown-glow.service（每次关机生效）"
    else
        say "  ⚠ 没有 systemctl：unit 已写入，需手动 enable"
    fi
    say ""
    say "自检："
    [ -f "$TARGET" ] && say "  ✔ 脚本已就位" || say "  ✘ 脚本缺失"
    [ -f "$BOOT_UNIT" ] && say "  ✔ 开机 unit 已就位" || say "  ✘ 开机 unit 缺失"
    [ -f "$SHUT_UNIT" ] && say "  ✔ 关机 unit 已就位" || say "  ✘ 关机 unit 缺失"
    [ -s "$SHUTDOWN_HOOK" ] && say "  ✔ 关机末段兜底静音已就位（$SHUTDOWN_HOOK）" || say "  ✘ 关机末段兜底静音缺失"
    b=$(buzzer_led) && say "  ✔ 蜂鸣器节点：$b" || say "  ⚠ 没找到 buzzer/beeper 灯（不会响）"
    g=$(green_led) && say "  ✔ 绿灯：$g" || say "  ⚠ 没找到 power:green（不闪）"
    r=$(red_led) && say "  ✔ 红灯：$r" || say "  ⚠ 没找到 power:red（关机不转橙）"
    say "  开关：开机 $(on_of BEEP_BOOT BEEP_PROMPT boot_beep) / 关机 $(on_of BEEP_SHUTDOWN BEEP_PROMPT boot_beep) / 时长 $(beep_ms)ms"
    say "  蜂鸣器当前电平：$(cat "${b:-/dev/null}/brightness" 2>/dev/null || echo -)（装完应为 0）"
    say ""
    mkdir -p "$(dirname "$MARK")" 2>/dev/null || true
    { echo "VERSION=$VERSION"; echo "INSTALLED=$(date '+%F %T')"; } > "$MARK" 2>/dev/null || true
    say "  已记安装标记 $MARK"
    say ""
    say "试听一声：sh $TARGET beep boot    看现状：sh $TARGET status"
}

do_revert() {
    { [ "$(id -u)" -eq 0 ] || [ "${S2_ALLOW_NONROOT:-0}" = "1" ]; } || { say "❌ 需要 root：sh $SELF --revert"; exit 1; }
    say "=== 撤除 S2 开关机声光特效 ==="
    systemctl disable --now s2-boot-glow.service 2>/dev/null || true
    systemctl disable --now s2-shutdown-glow.service 2>/dev/null || true
    rm -f "$BOOT_UNIT" "$SHUT_UNIT"
    systemctl daemon-reload 2>/dev/null || true
    if [ -f "$RUNDIR/s2-glow-pwm.pid" ]; then
        kill "$(cat "$RUNDIR/s2-glow-pwm.pid")" 2>/dev/null || true
        rm -f "$RUNDIR/s2-glow-pwm.pid"
    fi
    rm -f "$BOOT_FLAG" "$SHUT_FLAG" "$STBY_FLAG" 2>/dev/null || true
    rm -f "$TARGET"
    rm -f "$SHUTDOWN_HOOK" 2>/dev/null || true
    rm -f "$MARK" 2>/dev/null || true
    say "  已撤除 unit、$TARGET、$SHUTDOWN_HOOK 与安装标记 $MARK（/etc/s2hwctl/beep.conf 不动）"
}

do_status() {
    say "=== S2 开关机声光特效 $VERSION 现状 ==="
    say "脚本 $TARGET：$([ -f "$TARGET" ] && echo 在 || echo 缺)"
    say "开机 unit：$([ -f "$BOOT_UNIT" ] && echo 在 || echo 缺)  $(systemctl is-enabled s2-boot-glow.service 2>/dev/null || echo -)"
    say "关机 unit：$([ -f "$SHUT_UNIT" ] && echo 在 || echo 缺)  $(systemctl is-enabled s2-shutdown-glow.service 2>/dev/null || echo -)"
    say "关机兜底：$([ -s "$SHUTDOWN_HOOK" ] && echo 在 || echo 缺)  $SHUTDOWN_HOOK"
    g=$(green_led) || g=""; r=$(red_led) || r=""; b=$(buzzer_led) || b=""
    say "绿灯 ${g:-无}  trigger=$(cat "${g:-/dev/null}/trigger" 2>/dev/null || echo -)"
    say "红灯 ${r:-无}  trigger=$(cat "${r:-/dev/null}/trigger" 2>/dev/null || echo -)"
    say "蜂鸣 ${b:-无}  trigger=$(cat "${b:-/dev/null}/trigger" 2>/dev/null || echo -)"
    say "蜂鸣电平：$(cat "${b:-/dev/null}/brightness" 2>/dev/null || echo -)（1 = 正在响；异常复位后若为 1，跑一次 beep-off 即可静音）"
    say "发声锁：$BUZZ_LOCK $([ -e "$BUZZ_LOCK" ] && echo 存在 || echo 无)  后台发声：已取消（1.0.7 前台同步）"
    say "开关：开机 $(on_of BEEP_BOOT BEEP_PROMPT boot_beep) / 关机 $(on_of BEEP_SHUTDOWN BEEP_PROMPT boot_beep) / 时长 $(beep_ms)ms"
    [ -r "$CONF" ] && { say "配置 $CONF："; sed 's/^/  /' "$CONF"; } || say "配置 $CONF 不存在（按默认开）"
    say "标记：boot=$([ -e "$BOOT_FLAG" ] && echo 在 || echo 无) shutdown=$([ -e "$SHUT_FLAG" ] && echo 在 || echo 无)"
}

# 全局兜底（1.0.7）：任何退出路径都把蜂鸣器写 0
#   EXIT   —— 正常结束、脚本中途 return/exit
#   INT/TERM/HUP —— systemd 停服务（KillMode=control-group 的 SIGTERM）、Ctrl-C、断线
trap 'buzzer_off 2>/dev/null || true' EXIT
trap 'buzzer_off 2>/dev/null || true; exit 143' INT TERM HUP

case "${1:-install}" in
    boot)      boot_indicator ;;
    shutdown)  shutdown_indicator ;;
    standby)   standby_indicator ;;
    beep)      beep_body "${2:-boot}" ;;
    beep-off|off) buzzer_off ;;
    install)   do_install ;;      # 无参数 = 安装（脚本窗口直接执行 .run 时就是这个分支）
    --revert|-r) do_revert ;;
    status)    do_status ;;
    *) say "用法：$0 [install]|--revert|status|boot|shutdown|standby|beep boot|shutdown|beep-off"; exit 2 ;;
esac
exit 0
