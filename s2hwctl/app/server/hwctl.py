#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hwctl —— S2 硬件控制台的硬件控制层

设计要点
--------
1) 所有操作统一抽象为 {op, params}，由 OPS 表分发。
   这样「root 直接执行」与「本地 agent 代理执行」两条路径完全同构：
   非 root 时把同样的 op 转发给以 root 常驻的 s2hw-agent 即可。
2) 配置写入采用「保留注释的 KEY=VALUE 就地替换」，不破坏原 conf 文件的说明文字。
3) 任何写操作都不会直接改动系统自带脚本，只改 conf + 重启对应服务，
   保证卸载/回滚后系统仍可自洽。
"""

import base64
import fcntl
import glob
import hashlib
import http.client
import json
import math
import os
import platform
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager

_HERE = os.path.dirname(os.path.abspath(__file__))
# 共享硬盘温度策略放在随包 agent/ 目录；服务端与守护进程 import 同一份代码。
# 真机上服务端的随包目录是权威，优先于 /usr/local/lib/s2hwctl（守护单文件落点）。
_AGENT_DIR = os.path.normpath(os.path.join(_HERE, "..", "agent"))
for _p in (_AGENT_DIR, "/usr/local/lib/s2hwctl", _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import s2update_sig  # noqa: E402  更新清单 ed25519 验签（fail-closed）
try:
    import hw_temp  # noqa: E402  与 s2hw-daemon 共用的温度读取策略
except ImportError:  # pragma: no cover - 打包遗漏时明确退化，不静默走旧逻辑
    hw_temp = None

# ---------------- 路径 ----------------
# 所有硬件配置都收在本应用自己的目录里，不再读写厂商补丁的 conf。
APP_CONF_DIR = "/etc/s2hwctl"
APP_BEEP_CONF = os.path.join(APP_CONF_DIR, "beep.conf")
LED_OVERRIDE_CONF = os.path.join(APP_CONF_DIR, "led-override.conf")
FAN_CONF = os.path.join(APP_CONF_DIR, "fan.conf")          # 曲线锚点：卡片与 CLI 的唯一写面
FAN_STATUS = "/run/s2hwctl/fan-status"                      # 守护进程每拍写的实时快照（tmpfs，避免磨损 eMMC）
FAN_STATUS_LEGACY = "/var/lib/s2hwctl/fan-status"          # 旧版本落盘路径，兼容读取与降级
APP_SCHED_CONF = "/etc/s2-power-schedule.conf"
# 0.0.7.5：旧版本写进配置、但从未被任何代码读取的废弃键，保存时删除
SCHED_LEGACY_KEYS = ("WEEKDAYS", "SKIP_DATES", "MAINTENANCE_UNTIL")
# 0.0.7.0：S2 自愈包安装记录（只读展示，type=patch，与 module 体系互不相干）。
# 安装包本体在 SCRIPTS_DIR 下；是否已装的判据用包自己写的 install.state
# （--status 的口径：文件存在即装过，VER 行是安装那一刻记下的版本）。
HEAL_PKG_NAME = "S2自愈包-1.1.17-r10.run"
HEAL_STATE = "/var/lib/s2-dtb-guard/install.state"
# 内置脚本 20-开关机声光特效.sh 的安装标记（脚本 install 时写入、--revert 时删除）。
# 脚本窗口据此显示该脚本「已安装 / 未安装」。
GLOW_INSTALLED_MARK = os.path.join(APP_CONF_DIR, "glow-installed")

VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/wocyber_S2/var")
# 升级/备份必须用真实路径：install-local 会先卸载应用并删掉 /var/apps/<app>
# 下的 etc/var/target 软链。若升级目录（unpacked / wizard.env / install-result）
# 与升级备份放在软链路径下，卸载后 install-local 读不到 wizard.env（真机报
# wizard_port not found 且把应用卸掉不装回），执行器也写不回结果、读不到备份。
REAL_VAR_DIR = os.path.realpath(VAR_DIR)
REAL_ETC_DIR = os.path.realpath(
    os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc"))
SCRIPTS_DIR = os.path.join(VAR_DIR, "scripts")
def share_scripts_dir():
    """外置脚本目录（唯一真源）。

    server.py 和本模块都用它，避免两处各写一份解析逻辑后取值不一致 ——
    那正是"文件搬走了、列表里却看不到"的原因。

    优先 TRIM_DATA_SHARE_PATHS（fnOS 安装/升级回调注入）；常驻的 cmd/main
    目前不注入它，所以按设备上真实存在的外置目录挑一个。**绝不回退内置区**：
    回退会把外来脚本落进 VAR_DIR/scripts，进而被误标成内置、删不掉。
    """
    env = os.environ.get("TRIM_DATA_SHARE_PATHS", "").split(":")[0]
    if env:
        return env
    for c in ("/vol1/@appshare/wocyber_S2-scripts",
              "/vol1/@appshare/wocyber_S2/scripts",
              "/home/wocyber_S2/scripts"):
        if os.path.isdir(os.path.dirname(c)):
            return c
    return ""


SHARE_SCRIPTS = share_scripts_dir()


# 随包模块目录：fpk 里的 app/modules 落到 <app>/target/modules（target 指向 @appcenter）。
# 只为清单里那句「随包 vX / 本地 vY · 有新版」服务；目录不在就当作没有随包版本。
def pkg_modules_dir():
    env = os.environ.get("S2_MODULES_DIR", "")
    if env:
        return env
    base = os.path.dirname(VAR_DIR)
    for c in (os.path.join(base, "target", "modules"), os.path.join(base, "modules")):
        if os.path.isdir(c):
            return c
    return os.path.join(base, "target", "modules")


PKG_MODULES = pkg_modules_dir()


def pkg_scripts_dir():
    """随包 app/scripts 目录（00/10/20 与 S2自愈包.run 的源）。

    与 pkg_modules_dir 同口径；S2_SCRIPTS_SRC 可覆盖（测试用）。
    """
    env = os.environ.get("S2_SCRIPTS_SRC", "")
    if env:
        return env
    base = os.path.dirname(VAR_DIR)
    for c in (os.path.join(base, "target", "scripts"), os.path.join(base, "scripts")):
        if os.path.isdir(c):
            return c
    return os.path.join(base, "target", "scripts")


PKG_SCRIPTS = pkg_scripts_dir()

_S2PKG_VER_RE = re.compile(r"#S2PKG:.*ver=([0-9][0-9A-Za-z.]*)")


def s2pkg_ver(path):
    """读模块包声明头里的版本（前 5 行那行 #S2PKG:... ver=x.y.z）；取不到返回空。

    与 cmd/install_callback 的 s2mod_ver()、server.py 的同名函数同口径。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = "".join(f.readline() for _ in range(5))
    except OSError:
        return ""
    m = _S2PKG_VER_RE.search(head)
    return m.group(1) if m else ""


def s2ver_cmp(a, b):
    """按点分段逐段比数字，返回 -1/0/1；读不到版本号的一概当最旧。"""
    pa = [x for x in (a or "").split(".") if x]
    pb = [x for x in (b or "").split(".") if x]
    for i in range(max(len(pa), len(pb))):
        xa = pa[i] if i < len(pa) and pa[i].isdigit() else "0"
        xb = pb[i] if i < len(pb) and pb[i].isdigit() else "0"
        ia, ib = int(xa), int(xb)
        if ia > ib:
            return 1
        if ia < ib:
            return -1
    return 0

# 卡片待安装区：界面里「移除这张卡」把卡片目录整体搬到这里，卡片位真的空出来，
# 本体不丢。它跟着卡片状态文件走（同一目录），所以换 S2_CARDS_STATE 做夹具时
# 待安装区也跟着换，不会写到真实系统路径上。
CARDS_PENDING = os.path.join(
    os.path.dirname(os.environ.get("S2_CARDS_STATE", "/var/lib/s2-cards/active.json")),
    "pending")

# 卡片位本身（装上来的卡住这）。只为判断待安装区里的条目是不是已经装回去了：
# 用 .run 重装会把文件直接铺回卡片位，待安装区里那份同名旧副本就成了指向已装卡的
# 死条目，清单里不该再出现。
CARDS_LIVE = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")

# ---------------- 脚本/模块三态 ----------------
# 同一个模块只允许出现在下面三者之一，否则清单里会冒出「安装包」「待安装」两个同名条目：
#   未装：外置脚本区里的 .run 安装包（清单里 🧩，左键装）
#   已装：模块本体在位（卡片位 / 自定义模块区），安装包**留在清单里**标「已安装」
#         （0.0.7.64 起装完不再自动搬进 MOD_INSTALLED；MOD_INSTALLED 只放历史归档
#          与待安装区去重存档，界面归到回收站）
#   待装：清单里删 .run → 搬到 MOD_PENDING（不真删）；自定义模块区「删除」→
#         模块目录整体搬到同一处。清单里 📦，左键装回、右键丢弃
MOD_HOME = os.environ.get("S2_MOD_STATE", "/var/lib/s2-modules")
MOD_INSTALLED = os.path.join(MOD_HOME, "installed")
MOD_PENDING = os.path.join(MOD_HOME, "pending")
# 0.0.7.42：用户主动删掉的 .sh / .run 进这里，不直接 os.remove。
# 与 installed（历史归档/去重存档）语义不同：这里是「删了但能还回来」，可还原、可彻底删除。
SCRIPT_TRASH = os.path.join(MOD_HOME, "trash")
# 0.0.7.64：用户自己拖入的外置 .sh / .run 默认「未安装」，运行成功（rc==0）后
# 记下 文件名 → 大小:mtime 指纹，清单里转「已安装」；文件被替换/改动后指纹失配，
# 自动回到「未安装」，需要重新运行。
RUN_STATE_FILE = os.path.join(MOD_HOME, "run-state.json")

# 内置一键脚本判定只认名字，不看目录（见文件末尾 BUILTIN_SCRIPT_NAMES）

LED_DIR = "/sys/class/leds"
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
THERMAL_GLOB = "/sys/class/thermal/thermal_zone*"
COOLING_GLOB = "/sys/class/thermal/cooling_device*"

# 本应用自己的常驻服务。没有厂商补丁服务：灯 / 风扇 / 蜂鸣器全部由 s2hw-daemon
# 通过标准 sysfs（leds class、hwmon、thermal）驱动。
HW_SERVICES = ["s2hw-daemon", "s2-power-schedule"]
# systemctl 动作必须白名单：action 来自 /api/hw 的 JSON body，绝不能拼进 shell。
SERVICE_ACTIONS = ("start", "stop", "restart", "reload", "status", "enable", "disable")


# ---------------- 基础工具 ----------------
def sh(cmd, timeout=20, shell=True):
    """执行命令，返回 (rc, output)"""
    try:
        p = subprocess.run(cmd, shell=shell, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except Exception as e:  # noqa
        return 1, str(e)


# ---------------- 只读状态探测缓存（0.0.6.9 引入 / 0.0.7.1 重写）----------------
# 0.0.6.9 用 2s TTL，但前端 /api/sensor 恰好每 2s 轮询 —— 实测命中率 0%，
# 等于没优化；首次 /api/state 还要同步跑每个模块的 status/status-static 脚本，
# 单模块上限 15s×2，页面照样卡。0.0.7.1 改为「stale-while-revalidate」：
#   · 新鲜期 8s：直接返回缓存；
#   · 过期宽限期 10min：先返回旧值让界面秒开，同时后台线程刷新，永不阻塞请求；
#   · 写操作 invalidate 后下一次探测走同步（拿到真实新态），保证操作即时可见。
# TTL 8s > 2s 轮询间隔，命中率 >75%；脚本探测再慢也不卡页面。
_STATE_TTL = 8.0
_STATE_STALE_MAX = 600.0
_STATE_CACHE = {}
_STATE_REFRESHING = set()
_STATE_LOCK = threading.Lock()
_STATE_GEN = 0          # 代次：写操作 invalidate 后，在途的后台刷新结果作废
_STATE_MAX_KEYS = 256   # 缓存键上限：服务模块/脚本长期增减时不让缓存无界增长


def _prune_state_cache_locked():
    """在 _STATE_LOCK 内调用：按时间淘汰最旧的键，保留热键。"""
    extra = len(_STATE_CACHE) - _STATE_MAX_KEYS
    if extra <= 0:
        return
    for key in sorted(_STATE_CACHE, key=lambda k: _STATE_CACHE[k][0])[:extra]:
        _STATE_CACHE.pop(key, None)


def _state_cached(key, fn):
    """TTL + 后台刷新缓存只读探测结果；fn 无参，返回可缓存值。"""
    now = time.monotonic()
    hit = _STATE_CACHE.get(key)
    if hit:
        age = now - hit[0]
        if age < _STATE_TTL:
            return hit[1]
        if age < _STATE_STALE_MAX:
            # 过期但可用：先返回旧值，后台刷新，避免阻塞前端轮询/首屏
            with _STATE_LOCK:
                if key not in _STATE_REFRESHING:
                    _STATE_REFRESHING.add(key)
                    gen = _STATE_GEN
                    threading.Thread(target=_refresh_state, args=(key, fn, gen),
                                     daemon=True).start()
            return hit[1]
    val = fn()
    with _STATE_LOCK:
        _STATE_CACHE[key] = (now, val)
        _prune_state_cache_locked()
    return val


def _refresh_state(key, fn, gen):
    """后台刷新单个 key；异常时保留旧值，不把界面打回空白。

    代次校验：若刷新期间用户做了写操作（invalidate 把 _STATE_GEN 加 1），这次
    拿到的多半是旧态，直接丢弃，避免它覆盖掉 invalidate 后的真实结果。
    """
    try:
        val = fn()
        with _STATE_LOCK:
            if gen == _STATE_GEN:
                _STATE_CACHE[key] = (time.monotonic(), val)
                _prune_state_cache_locked()
    except Exception:  # noqa
        pass
    finally:
        with _STATE_LOCK:
            _STATE_REFRESHING.discard(key)


def invalidate_state_cache():
    """写操作后清缓存并推进代次，让下一次状态采集同步读到真实结果。

    静态采集缓存里含用户可改的 led_override（灯光覆盖）；写操作后必须一并清掉，
    否则改完灯光界面最多 60 秒仍显示旧值、甚至被旧值回写覆盖。_STATIC_COLLECT
    定义在后面，这里运行时按名字取，不影响定义顺序。
    """
    global _STATE_GEN
    with _STATE_LOCK:
        _STATE_GEN += 1
        _STATE_CACHE.clear()
    static = globals().get("_STATIC_COLLECT")
    if static is not None:
        lock = globals().get("_STATIC_COLLECT_LOCK")
        if lock is not None:
            with lock:
                static["t"] = 0.0
                static["val"] = {}
    led_list = globals().get("_LED_LIST")
    if led_list is not None:
        led_list["t"] = 0.0
        led_list["val"] = None


def is_root():
    return os.geteuid() == 0


def read_kv(path):
    """解析 KEY=VALUE（忽略 # 注释）"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if "=" not in s:
                    continue
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


def read_fan_conf():
    """风扇策略快照：唯一来源 /etc/s2hwctl/fan.conf（s2hw-daemon 每拍读它）。"""
    return read_kv(FAN_CONF)


@contextmanager
def _file_lock(path):
    """同一配置文件的读-改-写串行化，避免并发线程/进程互相覆盖。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _atomic_write(path, text):
    """独立临时文件 + fsync + replace：并发写同一路径也不会截半截文件。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), uuid.uuid4().hex)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def write_kv(path, updates, header=None, drop=()):
    """就地替换 KEY=VALUE，保留注释与未涉及的键；文件不存在则新建。
    0.0.7.5：drop 中的键整行删除（清理旧版本遗留的废弃键）。"""
    with _file_lock(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lines = []
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        seen = set()
        new_lines = []
        for line in lines:
            s = line.strip()
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", s)
            if m and m.group(1) in drop:
                continue
            if m and m.group(1) in updates:
                k = m.group(1)
                new_lines.append("%s=%s" % (k, updates[k]))
                seen.add(k)
            else:
                new_lines.append(line)
        for k, v in updates.items():
            if k not in seen:
                new_lines.append("%s=%s" % (k, v))
        if header and not lines:
            new_lines.insert(0, header)
        _atomic_write(path, "\n".join(new_lines) + "\n")
    return True


def sysfs_write(path, value):
    try:
        with open(path, "w") as f:
            f.write(str(value))
        return True
    except Exception:
        return False


def sysfs_read(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return default


def uptime_secs():
    """0.0.2.9 读取 /proc/uptime 的秒数。文件存在但瞬时读空/竞态时兜底为 ''，
    避免 split()[0] 抛 IndexError 让整个状态接口 500。"""
    try:
        parts = sysfs_read("/proc/uptime", "").split()
        return parts[0] if parts else ""
    except Exception:
        return ""


def sys_boot_time():
    """系统启动时刻（设备本地时间），格式 'YYYY-MM-DD HH:MM'。

    优先读 /proc/stat 的 btime（内核记录的开机 epoch 秒）；某些容器/裁剪系统
    没有这一行时，退回「当前时间 − /proc/uptime」。取不到返回空串，交给前端
    显示「—」，不猜一个时间出来。
    """
    btime = 0
    try:
        with open("/proc/stat", "r") as f:
            for ln in f:
                if ln.startswith("btime "):
                    btime = float(ln.split()[1])
                    break
    except Exception:
        pass
    if not btime:
        try:
            btime = time.time() - float(uptime_secs())
        except Exception:
            btime = 0
    if btime <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(btime))


def safe_int(v, default=0):
    """0.0.2.9 数字参数容错：非数字字符串（''/nan/文本）统一回落默认值，
    避免 int() 抛 ValueError 被 dispatch 吞成模糊的“执行异常”。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def power_schedule_state():
    """
    0.0.7.3：定时开关机是“按需配置”的功能，状态必须同时覆盖两条链路：
      1) 定时关机：s2-power-shutdown.timer active；
      2) 定时开机：s2-power-wake.service 已启用，且 RTC wakealarm 是未来时间。
    旧版只看 s2-power-shutdown.timer，所以只填“计划开机”时，即使闹钟已写入，
    服务卡也会误判为未启用，这是“定时开机没有打开”的直接显示层原因。
    """
    if not os.path.exists(APP_SCHED_CONF):
        return "idle"
    # 0.0.6.9 引入缓存 / 0.0.7.1 重写 / 0.0.7.3 扩状态口径：
    # stale-while-revalidate 让 2s 轮询命中旧值、后台刷新；写 op 主动失效。
    def _probe():
        conf = read_kv(APP_SCHED_CONF)
        en = _s(conf.get("ENABLED"))
        shut = str(conf.get("SHUTDOWN_TIME") or "").strip()
        boot = str(conf.get("BOOT_TIME") or "").strip()
        if en != "1" or (not shut and not boot):
            return "idle"
        rc, out = sh("/usr/local/sbin/s2-power-schedule.sh status 2>/dev/null", timeout=8)
        kv = {}
        for line in (out or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        ok = False
        if shut and kv.get("timer") == "active":
            ok = True
        if boot:
            svc = kv.get("wake_service", "")
            if svc in ("enabled", "enabled-runtime", "active") and kv.get("wake_ok") == "yes":
                ok = True
        if not kv:
            # 老脚本兜底：没有 status 字段时仍按 shutdown timer 口径，不把只配开机当故障。
            rc2, out2 = sh("systemctl is-active s2-power-shutdown.timer 2>/dev/null", timeout=8)
            ok = (out2.strip().splitlines() or [""])[0].strip() == "active"
        return "active" if ok else "idle"
    return _state_cached("power_schedule", _probe)


def service_active(name):
    """
    返回服务状态串，供前端着色：
      active  -> 常驻服务正在运行（绿）
      done    -> 一次性(oneshot)服务已成功执行并退出（绿/中性，非故障）
      idle    -> 按需功能未配置 / 已关闭（灰，不算异常）
      unknown -> 服务单元不存在（前端隐藏）
      其它    -> 真正的异常（红）
    关键点：s2-power-schedule 不是真实 unit 名，真实的是 s2-power-shutdown.timer，
    没配定时开关机时它本来就不存在；oneshot 服务开机跑一次就退出，inactive 是正常终态。
    """
    if name == "s2-power-schedule":
        return power_schedule_state()
    # 0.0.6.9 引入缓存 / 0.0.7.1 重写：整段探测（is-active + 必要时 show）
    # 按服务名走 stale-while-revalidate，2s 轮询不再每项都同步跑 systemctl。
    def _probe():
        rc, out = sh("systemctl is-active %s 2>/dev/null" % name, timeout=8)
        st = (out.strip().splitlines() or ["unknown"])[0].strip()
        if st in ("active", "unknown"):
            return st
        # inactive / failed / dead：先分清“单元不存在”与“真的挂了”
        rc2, info = sh("systemctl show -p LoadState,Type,Result %s 2>/dev/null" % name, timeout=8)
        load = ""
        typ = ""
        result = ""
        for line in info.splitlines():
            if line.startswith("LoadState="):
                load = line.split("=", 1)[1].strip()
            elif line.startswith("Type="):
                typ = line.split("=", 1)[1].strip()
            elif line.startswith("Result="):
                result = line.split("=", 1)[1].strip()
        if load in ("not-found", ""):
            return "unknown"
        if typ == "oneshot" and result in ("success", ""):
            return "done"
        # 0.0.3.0 双保险：真机 systemctl show 的 Type/Result 有时读不到（不同 fnOS 版本），
        # 已知 oneshot 灯效服务跑完就是 inactive/dead，属正常终态，按服务名兜底转 done，
        # 避免前端把它误报成「未运行 / 1 项待处理」。
        _lc = name.lower()
        if any(h in _lc for h in ("led-boot", "led-shutdown", "led-indicator",
                                  "led-standby", "led-blink", "s2-glow")) and st in ("inactive", "dead"):
            return "done"
        return st
    return _state_cached("svc:" + name, _probe)


# ---------------- LED ----------------
# LED sysfs 每 2 秒被 collect_sensor/collect_status 各读一次：每个灯要 listdir
# 加读 trigger/brightness/max_brightness 三个文件。前端当前并不消费 leds 字段，
# 但为兼容旧调用保留该字段，用 5 秒短 TTL 缓存挡住高频 sysfs IO。5 秒略长于
# daemon 的 4 秒写拍，既能跟上灯光变化，又避免每拍遍历。写操作经
# invalidate_state_cache() 一并清掉，操作后立即读到新态。
LED_LIST_TTL = 5.0
_LED_LIST = {"t": 0.0, "val": None}


def _list_leds_uncached():
    leds = []
    if not os.path.isdir(LED_DIR):
        return leds
    for name in sorted(os.listdir(LED_DIR)):
        base = os.path.join(LED_DIR, name)
        triggers = sysfs_read(os.path.join(base, "trigger"), "")
        leds.append({
            "name": name,
            "brightness": sysfs_read(os.path.join(base, "brightness"), "0"),
            "max_brightness": sysfs_read(os.path.join(base, "max_brightness"), "255"),
            "trigger": (re.findall(r"\[(.*?)\]", triggers) or ["none"])[0],
        })
    return leds


def list_leds():
    now = time.monotonic()
    hit = _LED_LIST["val"]
    if hit is not None and now - _LED_LIST["t"] < LED_LIST_TTL:
        return [dict(x) for x in hit]
    val = _list_leds_uncached()
    _LED_LIST["t"] = now
    _LED_LIST["val"] = val
    return [dict(x) for x in val]


# ---------------- 标准 sysfs 发现（不写死 GPIO / pwmchip / 网卡名） ----------------
# S2 只有槽1/槽2：空号 "" 视为槽1，sata3/sata4 等不再纳入盘位发现。
LED_LABEL_RE = re.compile(r"^(?:sata|hdd|disk)([12]?):(green|red|blue)$")


def _read_int(path, default=None):
    v = sysfs_read(path, "")
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _led_by(pred):
    if not os.path.isdir(LED_DIR):
        return ""
    for name in sorted(os.listdir(LED_DIR)):
        if pred(name):
            return name
    return ""


def power_leds():
    """按 label 找电源灯：power:green / power:red；单色板只回一支。"""
    return {
        "green": _led_by(lambda n: n.startswith("power") and ("green" in n or ":" not in n)),
        "red": _led_by(lambda n: n.startswith("power") and "red" in n),
    }


def sata_led_map():
    """按 label 找盘位灯：只认 sata1/sata2（空号按槽1），槽位号取自 label 本身。"""
    out = {}
    if not os.path.isdir(LED_DIR):
        return out
    for name in sorted(os.listdir(LED_DIR)):
        hit = LED_LABEL_RE.match(name)
        if not hit:
            continue
        slot = hit.group(1) or "1"
        out.setdefault(slot, {})[hit.group(2)] = name
    return out


def buzzer_led():
    return _led_by(lambda n: "buzzer" in n or "beeper" in n or n == "beep")


def fan_hwmon():
    """找 pwm1 所在 hwmon；name=pwm-fan / pwmfan 都优先，其次任何暴露 pwm1 的 hwmon。

    0.0.3.4：与 agent/s2hw-daemon.py 的同名函数对齐。真机 RK3568 内核把风扇
    驱动注册成 name=pwmfan（不是 pwm-fan），原实现只认 pwm-fan，只能靠 best
    兜底；多 hwmon 机器上兜底可能选错。两种名字都认，避免选错 pwm1。 """
    best = ""
    for hw in glob.glob(HWMON_GLOB):
        if not os.path.exists(os.path.join(hw, "pwm1")):
            continue
        if sysfs_read(os.path.join(hw, "name"), "") in ("pwm-fan", "pwmfan"):
            return hw
        if not best:
            best = hw
    return best


def mem_info():
    """从 /proc/meminfo 读内存占用，返回 (百分比, 已用 GiB, 总量 GiB)。
    只读 /proc，不起进程；读不到就返回 (None, None, None)，前端显示「—」。
    """
    try:
        vals = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                k, _, rest = line.partition(":")
                if k in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"):
                    parts = rest.split()
                    if parts:
                        vals[k] = int(parts[0])  # kB
        total = vals.get("MemTotal")
        if not total:
            return (None, None, None)
        avail = vals.get("MemAvailable")
        if avail is None:
            avail = vals.get("MemFree", 0) + vals.get("Buffers", 0) + vals.get("Cached", 0)
        used = max(0, total - avail)
        pct = round(used * 100.0 / total)
        return (pct, round(used / 1048576.0, 1), round(total / 1048576.0, 1))
    except Exception:
        return (None, None, None)


def cpu_temp():
    """优先 cpu / soc 类 thermal zone；否则取所有 zone 的最大值（℃）。"""
    other = []
    for z in glob.glob(THERMAL_GLOB):
        raw = _read_int(os.path.join(z, "temp"), None)
        if raw is None:
            continue
        typ = (sysfs_read(os.path.join(z, "type"), "") or "").lower()
        if "cpu" in typ or "soc" in typ:
            return round(raw / 1000.0, 1)
        other.append(raw)
    return round(max(other) / 1000.0, 1) if other else None


# 0.0.7.77：服务端与守护共用 agent/hw_temp.py，缓存/来源标记统一由共享模块持有。
# 这里保留别名和镜像，供旧调用方与 fan-status 快照继续按原名字读取。
HDD_DEVS = hw_temp.HDD_DEVS if hw_temp is not None else ("sda", "sdb")
_HDD_TEMP_CACHE = hw_temp.HDD_TEMP_CACHE if hw_temp is not None else {}
_HDD_TEMP_LAST_SRC = "none"   # smartctl / hwmon / cached / asleep / none


def hdd_temps():
    """统一读取硬盘温度；返回 [(设备名, ℃)]，并同步来源镜像。"""
    global _HDD_TEMP_LAST_SRC
    if hw_temp is None:  # pragma: no cover - 打包遗漏兜底
        _HDD_TEMP_LAST_SRC = "none"
        return []
    temps = hw_temp.hdd_temps(devs=HDD_DEVS)
    _HDD_TEMP_LAST_SRC = hw_temp.HDD_TEMP_LAST_SRC
    return temps


def fan_cooling_cdev():
    """DTB 把 pwm-fan 注册成了哪个 thermal cooling_device（返回 type，没有就空串）。

    不能拿 cur_state>0 判断「内核接管」：这台 RK3568 的 pwm-fan 驱动会让 cur_state
    跟着 pwm1 一起走（写 76→1、128→2…），用户态自己写出来的档位也会让 cur_state>0。
    """
    for cd in glob.glob(COOLING_GLOB):
        typ = (sysfs_read(os.path.join(cd, "type"), "") or "").strip()
        if "pwm" in typ.lower() or "fan" in typ.lower():
            return typ
    return ""


def _default_iface():
    """取默认路由网卡；没有默认路由时取第一块 carrier=1 的非 lo 网卡。"""
    try:
        with open("/proc/net/route", "r") as f:
            for line in f.read().splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    try:
        for n in sorted(os.listdir("/sys/class/net")):
            if n == "lo":
                continue
            if sysfs_read("/sys/class/net/%s/carrier" % n, "0") == "1":
                return n
    except OSError:
        pass
    return ""


def net_link_info():
    """电源灯的网络状态输入：链路 up/down + 网卡名。全部读标准 /sys/class/net。"""
    iface = _default_iface()
    if not iface:
        return {"up": None, "iface": "", "deployed": False}
    carrier = sysfs_read("/sys/class/net/%s/carrier" % iface, "")
    oper = sysfs_read("/sys/class/net/%s/operstate" % iface, "")
    up = True if carrier == "1" else (False if carrier == "0" else oper == "up")
    return {"up": up, "iface": iface, "deployed": True}


def _temp_int(v):
    """温度展示统一成整数 ℃（四舍五入）。

    系统原始值是毫摄氏度整数（如 52375），应用层除以 1000.0 才产生 .375 这种小数。
    旧版 fan-api.py 用 int() 收敛，1.3.x 迁移到 daemon+hwctl 时丢掉了这步，
    导致界面从整数变小数。这里只收敛「展示出口」，cpu_temp()/hdd_temps() 的
    计算精度保持不变（风扇曲线插值仍用原浮点值）。
    空值 / 非数字原样返回，前端照旧显示 —。
    """
    if v is None or v == "":
        return v
    try:
        return int(math.floor(float(v) + 0.5))
    except (TypeError, ValueError):
        return v


def read_fan_status():
    """守护写下的实时快照；守护没起来时用 sysfs 直读兜底，界面不至于一片 —。"""
    d = read_kv(FAN_STATUS)
    if not d:
        d = read_kv(FAN_STATUS_LEGACY)
    ct = cpu_temp()
    d_cpu = d.get("cpu_temp", "")
    d_hdd = d.get("hdd_max_temp", "")
    # 守护快照已有硬盘温度时完全信任该结果，避免服务端再并行探测硬盘。
    ht = [] if str(d_hdd).strip() else hdd_temps()
    disk_txt = " ".join("%s=%d" % (dev or "-", int(math.floor(t + 0.5))) for dev, t in ht)
    # 快照文件可能是首次启动时的空值，或由较旧守护版本留下的空字段。
    # dict.get(key, default) 只在 key 缺失时才用 default，会把空字符串直接送到 UI，
    # 遮蔽当前 sysfs 传感器值。空/坏字段统一回退到实时采集结果。
    d_cpu = d_cpu if str(d_cpu).strip() else ("" if ct is None else ct)
    d_hdd = d_hdd if str(d_hdd).strip() else ("" if not ht else max(t for _, t in ht))
    d_hdd_source = d.get("hdd_source", "")
    if not d_hdd_source:
        # 服务端现采时直接取共享模块的来源标记，与守护快照同口径：
        # hwmon / smartctl / cached / asleep / none。老快照没有来源字段时，
        # 有温度读数就退回 smartctl（历史口径），无读数记 none。
        src = _HDD_TEMP_LAST_SRC
        if src not in ("hwmon", "smartctl", "cached", "asleep", "none"):
            src = "none"
        if src == "none" and (ht or str(d_hdd).strip()):
            src = "smartctl"
        d_hdd_source = src
    d_disks = d.get("disks", "")
    if not d_disks:
        d_disks = disk_txt
    # S2 只有槽1/槽2：旧快照/手工写入可能残留 sdc=、sdd=，出口按两槽白名单过滤。
    raw_disks = str(d_disks).strip()
    if re.match(r"^\d+$", raw_disks):
        d_disks = str(min(2, int(raw_disks)))
    else:
        seen_slots = set()
        kept = []
        for part in raw_disks.split():
            name, sep, val = part.partition("=")
            if name not in ("sda", "sdb") or not sep or not re.match(r"^-?\d+$", val):
                continue
            if name in seen_slots:
                continue
            seen_slots.add(name)
            kept.append(part)
        d_disks = " ".join(kept[:2])
    # 槽位状态同样只保留前两槽，避免前端渲染出「槽3 / 槽4」。
    d_sata_state = " ".join(str(d.get("sata_state", "")).split()[:2])
    return {
        "cpu_temp": _temp_int(d_cpu),
        "hdd_max_temp": _temp_int(d_hdd),
        "fan_level": d.get("duty_pct", ""),
        "fan_mode": d.get("mode", ""),
        "fan_source": d_hdd_source,
        "duty_source": d.get("source", "default"),
        "hdd_pwr": d.get("hdd_pwr", "unknown"),
        "disks": d_disks,
        "sata_state": d_sata_state,
        "power_led": d.get("power_led", ""),
    }


def load_app_conf(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_app_conf(path, data):
    with _file_lock(path):
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
    return True


# ---------------- 定时开关机 ----------------
def rtc_wake_supported():
    """检测 RTC 是否支持定时唤醒（wakealarm 可写即认为支持）"""
    for p in glob.glob("/sys/class/rtc/rtc*/wakealarm"):
        if os.access(p, os.W_OK):
            return True
    return False


def op_set_power_schedule(params):
    # 0.0.2.9：不能裸用真值判断——字符串 "0"/"false" 非空为真，会被误判成开启。
    # 与同文件其它 op 的白名门口径统一。
    enabled = 1 if str(params.get("enabled", "0")).strip().lower() in ("1", "true", "on", "yes") else 0
    shutdown_time = (params.get("shutdown_time") or "").strip()
    boot_time = (params.get("boot_time") or "").strip()

    import re
    hhmm = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
    if shutdown_time and not hhmm.match(shutdown_time):
        return False, "关机时间格式应为 HH:MM（24 小时制）"
    if boot_time and not hhmm.match(boot_time):
        return False, "开机时间格式应为 HH:MM（24 小时制）"

    # 0.0.7.5：区分「拨开关」与「改时间」。
    #   save_only=1（前端改时间）：只把时间存进配置，不改 ENABLED、不 apply——
    #     开关关着时改时间绝不能让定时开关机生效；开关开着时由前端另行静默 apply。
    #   否则（拨开关 / 静默重应用）：写 ENABLED + 时间并 apply。
    save_only = str(params.get("save_only", "0")).strip().lower() in ("1", "true", "on", "yes")
    updates = {
        "SHUTDOWN_TIME": shutdown_time,
        "BOOT_TIME": boot_time,
    }
    if not save_only:
        if enabled and not shutdown_time and not boot_time:
            return False, "请先设置计划关机或计划开机时间"
        updates["ENABLED"] = str(enabled)
    # 0.0.7.5：WEEKDAYS / SKIP_DATES / MAINTENANCE_UNTIL 是旧版本遗留键，从未生效，顺手删掉。
    write_kv(APP_SCHED_CONF, updates, drop=SCHED_LEGACY_KEYS)
    if save_only:
        return True, "已保存时间"
    # 0.0.7.3：apply 必须真成功才算“已应用”。旧版吞掉 rc/out，RTC 写失败也提示成功，
    # 用户以为定时开机开了，实际 wakealarm 根本没写进去。
    rc, out = sh("/usr/local/sbin/s2-power-schedule.sh apply 2>&1", timeout=30)
    detail = " ".join((out or "").split())[:160]
    if rc != 0:
        return False, "定时配置已保存，但应用失败：%s" % (detail or "未知错误")
    if not enabled:
        return True, "定时开关机已关闭"
    if enabled and boot_time:
        if not rtc_wake_supported():
            return True, "已保存；本机未检测到可写 RTC wakealarm，定时开机未生效。"
        # apply 已校验 wakealarm 是未来时间；再读一次 status 给界面一个可核对的口径。
        rc2, out2 = sh("/usr/local/sbin/s2-power-schedule.sh status 2>/dev/null", timeout=8)
        st = {}
        for line in (out2 or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                st[k.strip()] = v.strip()
        if st.get("wake_ok") == "no":
            return True, "已保存，但定时开机未生效：RTC wakealarm 未设置为未来时间。"
    parts = []
    if shutdown_time:
        parts.append("每天 %s 关机" % shutdown_time)
    if boot_time:
        parts.append("%s 开机" % boot_time)
    return True, "定时开关机已开启：" + "，".join(parts)


# ---------------- 蜂鸣器 ----------------
# 30~600ms：再长就只是「难听」，不是提醒了（用户原话：3 秒太长，1 秒都觉得长）
BEEP_MS_MIN, BEEP_MS_MAX = 30, 600
DEFAULT_BEEP_MS = 130  # 默认鸣叫时长；前端 app.js / 开机脚本 / CLI 同值


def beep(ms=DEFAULT_BEEP_MS):
    """蜂鸣器：标准 LED class（DTB 里 label=buzzer），不碰平台私有 gpio_ctrl。

    用 try/finally 收尾：这一声若正好撞上「停用 / 卸载 / 进程被杀」，没有 finally
    就会把 brightness 停在 1，蜂鸣器一直响到断电。
    """
    ms = max(BEEP_MS_MIN, min(BEEP_MS_MAX, safe_int(ms, DEFAULT_BEEP_MS)))  # 非数字 ms 容错，口径与 op_beep_test 一致
    led = buzzer_led()
    if not led:
        return False, "未找到蜂鸣器（/sys/class/leds 下没有 buzzer / beeper 标签）"
    base = os.path.join(LED_DIR, led)
    maxb = _read_int(os.path.join(base, "max_brightness"), 1) or 1
    sysfs_write(os.path.join(base, "trigger"), "none")
    try:
        sysfs_write(os.path.join(base, "brightness"), str(maxb))
        time.sleep(ms / 1000.0)
    finally:
        sysfs_write(os.path.join(base, "brightness"), "0")
    return True, "蜂鸣 %dms（%s）" % (ms, led)


# ---------------- 状态汇总 ----------------
def sys_arch():
    """CPU 架构（真机 x86_64 / aarch64）。platform.machine 跨平台可靠，
    /proc 与 uname 兜底，保证系统信息卡在真机取到真实值而非浏览器平台。"""
    try:
        m = platform.machine()
        if m:
            return m
    except Exception:
        pass
    v = sysfs_read("/proc/sys/kernel/arch", "")
    if v:
        return v
    try:
        return os.uname().machine
    except Exception:
        return ""


FNOS_VERSION_FILE = "/usr/trim/etc/version"


def _read_version_number(path):
    """从版本文件里抠出版本号，兼容飞牛可能出现的几种写法：

    - 纯文本：`0.9.2` / `V0.9.2`
    - key=value：`VERSION="0.9.2"` / `version=0.9.2`
    - JSON：`{"version": "0.9.2", ...}`

    只取第一个像版本号的片段，不做任何猜测性补全；读不到返回空串。
    """
    try:
        with open(path, "r", errors="replace") as f:
            raw = f.read(4096)
    except Exception:
        return ""
    txt = (raw or "").strip()
    if not txt:
        return ""
    # 优先按 version 键取（key=value 与 JSON 都覆盖）
    m = re.search(r'["\']?version["\']?\s*[=:]\s*["\']?([0-9][0-9A-Za-z._\-]*)',
                  txt, re.I)
    if m:
        return m.group(1).rstrip(".")
    # 退回：第一个 x.y[.z] 形式的版本号
    m = re.search(r'[Vv]?([0-9]+(?:\.[0-9]+){1,3}[0-9A-Za-z._\-]*)', txt)
    return m.group(1).rstrip(".") if m else ""


def sys_version():
    """系统版本，飞牛显示「fnOS 0.9.2」。

    版本号唯一来源是 /usr/trim/etc/version —— 飞牛自己的版本文件，
    等价于用户在 SSH 里执行 `cat /usr/trim/etc/version` 看到的那个号。
    前缀用系统自己的品牌名 fnOS（用户指定），不再用中文「飞牛」。
    不再优先读 /etc/os-release：那是底层 Debian 的发行版信息
    （NAME="Debian GNU/Linux"），对飞牛用户没有意义，还会显示成
    "Debian GNU/Linux 12" 这种跟设备无关的东西。
    飞牛版本文件读不到时，退回 os-release 的 NAME + VERSION_ID（非飞牛
    发行版仍能显示发行版名），再取不到返回空串。
    """
    ver = _read_version_number(FNOS_VERSION_FILE)
    if ver:
        return "fnOS %s" % ver
    kv = {}
    try:
        with open("/etc/os-release", "r", errors="replace") as f:
            for ln in f:
                k, _, v = ln.strip().partition("=")
                if k and v:
                    kv[k] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    name = kv.get("NAME", "")
    ver = kv.get("VERSION_ID", "")
    if name and ver:
        return name if ver in name else "%s %s" % (name, ver)
    return name or ver or kv.get("PRETTY_NAME", "")


def sys_kernel():
    """内核版本（真机形如 6.1.0-fnos）。platform.release 等价 uname -r，
    /proc/sys/kernel/osrelease 兜底。"""
    try:
        r = platform.release()
        if r:
            return r
    except Exception:
        pass
    return sysfs_read("/proc/sys/kernel/osrelease", "")


# ---------------- CPU / GPU 概况（系统信息卡） ----------------
# 口径约定：取不到的项一律返回 None，前端显示「—」。不猜、不用默认值填充，
# 否则界面上分不清「这台机器没有」和「这台机器有但坏了」。
#
# CPU 占用率必须两次采样求差，所以要留一份上次的 /proc/stat 快照。
# 刻意不走 _state_cached：那个缓存会把旧值返回给差分，算出来永远是 0。
_CPU_SAMPLE = {"t": 0.0, "total": 0, "idle": 0}
_CPU_LAST = {"usage": None}
_CPU_STATIC = {}           # 型号/核数：进程运行期间不变，避免每 2 秒重读 /proc/cpuinfo
_CPU_LOCK = threading.Lock()
# 间隔小于此值就不重算，避免多标签页并发轮询把分母压到 0 而出现假 100%。
_CPU_MIN_GAP = 0.5


# 0.0.7.28 后续调整：ARM 设备树 model 是「SoC + 整机型号」拼在一起的长串，
# 例如 "Rockchip RK3568 WITXIAOHUI S2 Board NAS"。CPU 行只该显示 SoC，
# 设备型号行只该显示整机名，两边不能再共用同一个字符串。
_SOC_VENDOR = r"Rockchip|Allwinner|Amlogic|Actions|Nuvoton|Mediatek|Qualcomm|Hisilicon"
_SOC_RE = re.compile(r"\b((?:%s)\s+[A-Za-z0-9]+)\b" % _SOC_VENDOR, re.I)


def _soc_from_model(model):
    """从设备树整机型号里取 SoC 代号：'Rockchip RK3568 WITXIAOHUI S2 Board NAS'
    → 'Rockchip RK3568'。取不到返回空串（调用方原样退回整串）。"""
    m = _SOC_RE.search(model or "")
    return m.group(1) if m else ""


def _product_from_model(model):
    """从设备树整机型号里取整机名：'Rockchip RK3568 WITXIAOHUI S2 Board NAS'
    → 'WITXIAOHUI S2 NAS'。只去掉开头的 SoC 代号与多余的 'Board' 字样，
    其余按出厂原样保留，不猜型号。"""
    s = re.sub(r"^(?:%s)\s+[A-Za-z0-9]+\s+" % _SOC_VENDOR, "", model or "", flags=re.I)
    return re.sub(r"\bBoard\s+", "", s, flags=re.I).strip()


def _cpu_model_uncached():
    """CPU 型号。x86 在 /proc/cpuinfo 有 model name；ARM 常常只有 Hardware
    或 Processor 这类泛化字段。最后才退回设备树 model —— 但那是整机型号，
    只能取其中的 SoC 代号，否则 CPU 行会出现一长串板卡名。"""
    try:
        with open("/proc/cpuinfo", "r", errors="replace") as f:
            txt = f.read()
    except Exception:
        txt = ""
    for key in ("model name", "Hardware", "Processor", "cpu model"):
        m = re.search(r"(?m)^\s*%s\s*:\s*(.+?)\s*$" % re.escape(key), txt)
        if m:
            v = m.group(1).strip()
            if v:
                return v
    # 设备树 model 是带结尾 \0 的裸字符串，不能用 sysfs_read 的 strip
    try:
        with open("/proc/device-tree/model", "rb") as f:
            model = f.read().replace(b"\x00", b"").decode("utf-8", "replace").strip()
    except Exception:
        return ""
    return _soc_from_model(model) or model


def _cpu_model():
    if "model" not in _CPU_STATIC:
        _CPU_STATIC["model"] = _cpu_model_uncached()
    return _CPU_STATIC["model"]


def _cpu_cores_uncached():
    """核心数。数 /proc/cpuinfo 的 processor 行；失败退回 os.cpu_count。"""
    try:
        with open("/proc/cpuinfo", "r", errors="replace") as f:
            n = sum(1 for ln in f if ln.startswith("processor"))
        if n:
            return n
    except Exception:
        pass
    try:
        return os.cpu_count() or 0
    except Exception:
        return 0


def _cpu_cores():
    if "cores" not in _CPU_STATIC:
        _CPU_STATIC["cores"] = _cpu_cores_uncached()
    return _CPU_STATIC["cores"]


def _cpu_freq_mhz(kind="scaling_cur_freq"):
    """读 cpu0 的 cpufreq 节点（单位 kHz）换算成 MHz。
    没有 cpufreq 驱动的机器（部分 ARM 内核裁剪掉了）返回 None。"""
    v = _read_int("/sys/devices/system/cpu/cpu0/cpufreq/%s" % kind, None)
    if not v:
        return None
    return int(round(v / 1000.0))


def _cpu_usage():
    """CPU 占用率（整数百分比）。按 /proc/stat 首行的两次差值计算：
    idle 计入 idle+iowait，total 是全部时间片之和。
    首次调用只建立基线返回 None；间隔不足 _CPU_MIN_GAP 也返回 None。"""
    try:
        with open("/proc/stat", "r") as f:
            parts = f.readline().split()
        if not parts or parts[0] != "cpu":
            return None
        vals = [int(x) for x in parts[1:11]]
    except Exception:
        return None
    if len(vals) < 4:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    now = time.monotonic()
    with _CPU_LOCK:
        prev_t, prev_total, prev_idle = _CPU_SAMPLE["t"], _CPU_SAMPLE["total"], _CPU_SAMPLE["idle"]
        if not prev_total:
            _CPU_SAMPLE.update(t=now, total=total, idle=idle)
            return None
        if (now - prev_t) < _CPU_MIN_GAP:
            # /api/state 与 /api/sensor 会交替调用本函数。间隔太近时不重算，
            # 但要返回上一次的结果而不是 None —— 返回 None 会让卡片一秒有数、
            # 一秒变「—」，看上去像采集坏了。
            return _CPU_LAST["usage"]
        d_total = total - prev_total
        d_idle = idle - prev_idle
        _CPU_SAMPLE.update(t=now, total=total, idle=idle)
        if d_total <= 0:
            return _CPU_LAST["usage"]
        val = max(0, min(100, int(round(100.0 * (d_total - d_idle) / d_total))))
        _CPU_LAST["usage"] = val
        return val


def _load_avg():
    """1 分钟平均负载，保留两位小数。"""
    try:
        with open("/proc/loadavg", "r") as f:
            return round(float(f.read().split()[0]), 2)
    except Exception:
        return None


def cpu_info():
    """CPU 概况，供系统信息卡使用。任一项取不到就是 None。"""
    return {
        "model": _cpu_model(),
        "cores": _cpu_cores(),
        "cur_mhz": _cpu_freq_mhz("scaling_cur_freq"),
        "max_mhz": _cpu_freq_mhz("cpuinfo_max_freq"),
        "usage": _cpu_usage(),
        "load": _load_avg(),
    }


# ---------------- 网络吞吐 / 磁盘读写（2026-12-06） ----------------
# 顶部仪表条新增「网络吞吐」「磁盘读写」两块方形读数。内核只给累计计数器，
# 速率必须靠两次采样做差：
#   /proc/net/dev    每行 "iface: rx_bytes ... tx_bytes ..."，接收在第 1 个字段、
#                    发送在第 9 个字段（冒号前是网卡名）
#   /proc/diskstats  第 6 个字段 = 已读扇区、第 10 个 = 已写扇区、第 13 个 = io_ticks
# 采样状态模块级共享：/api/state 与 /api/sensor 交替调用，各自维护基线会互相打断。
_PROC_NET_DEV = "/proc/net/dev"
_PROC_DISKSTATS = "/proc/diskstats"
_IO_LOCK = threading.Lock()
_IO_SAMPLE = {"t": 0.0, "net": None, "disk": None}
_IO_LAST = {"net": None, "disk": None}
_IO_MIN_GAP = 0.5          # 秒；短于这个间隔的差值会被噪声放大成跳变数字
# 登录页阶段预热的首帧快照：/login 被请求时在后台采一份 sensor/status，
# 登录后第一个 /api/sensor 与 /api/state 直接命中，省掉一轮 sysfs/配置扫描。
# 快照只在服务端内存里，仍走原有鉴权接口下发，登录前拿不到任何数据。
_BOOT_LOCK = threading.Lock()
_BOOT_SNAPSHOT = {"t": 0.0, "sensor": None, "state": None}
_BOOT_BUSY = False          # 采集占位：并发 /login 只有一个线程真去采
_BOOT_TTL = 20.0            # 秒；超过这个时长说明用户很久没输口令，快照作废
_BOOT_REFRESH_GAP = 2.0     # 秒；登录页反复刷新时不重复采集
_SECTOR_BYTES = 512        # diskstats 的扇区固定 512 字节，与物理扇区大小无关
# 回环 / 容器 / 隧道不计入吞吐：docker0、veth* 会把同一份流量重复统计
_NET_SKIP_RE = re.compile(r"^(?:lo|docker|veth|br-|virbr|tun|tap|wg|zt|ifb)")
# 分区不算独立磁盘：sda1 的扇区已经含在 sda 里，重复累加会翻倍
_PART_RE = re.compile(r"^(?:sd[a-z]+|vd[a-z]+|hd[a-z]+|xvd[a-z]+)\d+$"
                      r"|^(?:nvme\d+n\d+|mmcblk\d+)p\d+$")
# loop / ram / dm / md / sr 是虚拟设备或光驱，不代表真实磁盘吞吐
_DISK_SKIP_RE = re.compile(r"^(?:loop|ram|zram|dm-|md|sr|fd|nbd)")
# 「N 块磁盘」只数真盘（0.0.7.40）：mmcblk 是板载 eMMC 系统盘，
# 算进去会让 1 块 SATA 盘的机器显示「2 块磁盘」，与「硬盘温度」那一栏
# （diskCount 只认 sda/sdb）互相矛盾。吞吐仍按全部块设备统计。
_PHYS_DISK_RE = re.compile(r"^(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+)$")


def _net_counters():
    """累计 (接收字节, 发送字节)；一个真实网卡都没有时返回 None。"""
    rx = tx = 0
    seen = 0
    try:
        with open(_PROC_NET_DEV, "r", errors="replace") as f:
            for ln in f:
                name, sep, rest = ln.partition(":")
                if not sep:
                    continue
                name = name.strip()
                if not name or _NET_SKIP_RE.match(name):
                    continue
                cols = rest.split()
                if len(cols) < 9:
                    continue
                try:
                    rx += int(cols[0])
                    tx += int(cols[8])
                except ValueError:
                    continue
                seen += 1
    except OSError:
        return None
    return (rx, tx) if seen else None


def _disk_counters():
    """{设备名: (读字节, 写字节, io_ticks)}；只含真实块设备。"""
    out = {}
    try:
        with open(_PROC_DISKSTATS, "r", errors="replace") as f:
            for ln in f:
                p = ln.split()
                if len(p) < 13:
                    continue
                name = p[2]
                if _DISK_SKIP_RE.match(name) or _PART_RE.match(name):
                    continue
                try:
                    out[name] = (int(p[5]) * _SECTOR_BYTES,
                                 int(p[9]) * _SECTOR_BYTES,
                                 int(p[12]))
                except (ValueError, IndexError):
                    continue
    except OSError:
        return None
    return out or None


def _iface_speed(iface):
    """网卡协商速率（Mbps）。读不到（虚拟网卡会返回 -1 或报错）就是 None。"""
    if not iface:
        return None
    try:
        n = int(str(sysfs_read("/sys/class/net/%s/speed" % iface, "")).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def io_rates():
    """网络吞吐与磁盘读写速率（字节/秒），供顶部两块方形读数使用。

    返回 {"net": {...}|None, "disk": {...}|None}：
      net  = {rx, tx, total, speed, iface}
      disk = {read, write, total, busy, disks}
    首次调用只建立基线，两块都是 None（前端显示「—」），下一拍才有数。
    """
    net = _net_counters()
    disk = _disk_counters()
    now = time.monotonic()
    with _IO_LOCK:
        prev_t, prev_net, prev_disk = _IO_SAMPLE["t"], _IO_SAMPLE["net"], _IO_SAMPLE["disk"]
        if prev_t and (now - prev_t) < _IO_MIN_GAP:
            # 两条轮询链路挨着调用时不重算，但要给上一拍的结果而不是 None，
            # 否则界面会「一拍有数、一拍变 —」，看着像采集坏了。
            return {"net": _IO_LAST["net"], "disk": _IO_LAST["disk"]}
        _IO_SAMPLE.update(t=now, net=net, disk=disk)
        if not prev_t or net is None or disk is None or prev_net is None or prev_disk is None:
            return {"net": _IO_LAST["net"], "disk": _IO_LAST["disk"]}
        dt = max(now - prev_t, 0.001)
        iface = _default_iface()
        net_out = {
            "rx": int(round(max(0, net[0] - prev_net[0]) / dt)),
            "tx": int(round(max(0, net[1] - prev_net[1]) / dt)),
            "iface": iface,
            "speed": _iface_speed(iface),
        }
        net_out["total"] = net_out["rx"] + net_out["tx"]
        busy = 0
        d_read = d_write = 0
        for name, cur in disk.items():
            prev = prev_disk.get(name)
            if prev is None:
                continue
            d_read += max(0, cur[0] - prev[0])
            d_write += max(0, cur[1] - prev[1])
            # io_ticks 是「该盘有 IO 在跑」的毫秒数，差值占比即这一拍的忙碌度
            d_ticks = cur[2] - prev[2]
            if d_ticks > 0:
                busy = max(busy, int(round(100.0 * d_ticks / (dt * 1000.0))))
        disk_out = {
            "read": int(round(d_read / dt)),
            "write": int(round(d_write / dt)),
            "busy": max(0, min(100, busy)),
            # 块磁盘数按真盘口径（不含 eMMC）；一块真盘都没有时退回块设备数，
            # 免得只有 eMMC 的机器一边显示读写速率、一边写「无磁盘」。
            "disks": sum(1 for name in disk if _PHYS_DISK_RE.match(name)) or len(disk),
        }
        disk_out["total"] = disk_out["read"] + disk_out["write"]
        _IO_LAST["net"] = net_out
        _IO_LAST["disk"] = disk_out
        return {"net": net_out, "disk": disk_out}


def warm_boot_snapshot():
    """登录页渲染时在后台采一份 sensor + status 快照，供登录后首帧复用。

    由 server 的 /login 命中时起一个守护线程调用，不能阻塞登录页响应。
    采集失败时只留 None，前端首帧会照常走真实接口，功能不受影响。

    /login 是免鉴权入口，节流必须在采集之前占位：旧实现只在锁内「读」时间戳、
    采完才回填，并发到达的请求能同时通过检查，各自拉起一轮 hdparm / smartctl。
    """
    global _BOOT_BUSY
    now = time.monotonic()
    with _BOOT_LOCK:
        if _BOOT_BUSY or now - _BOOT_SNAPSHOT["t"] < _BOOT_REFRESH_GAP:
            return
        _BOOT_BUSY = True
    try:
        try:
            sensor = collect_sensor()
        except Exception:  # noqa
            sensor = None
        try:
            status = collect_status()
        except Exception:  # noqa
            status = None
        with _BOOT_LOCK:
            _BOOT_SNAPSHOT.update(t=time.monotonic(), sensor=sensor, state=status)
    finally:
        with _BOOT_LOCK:
            _BOOT_BUSY = False


def take_boot_snapshot(op):
    """取走并清空首帧快照（一次性，避免陈旧数据被后续轮询反复使用）。

    op = "sensor" 或 "status"；快照超过 _BOOT_TTL 或未采到时返回 None，
    调用方应回落到真实采集。
    """
    key = "sensor" if op == "sensor" else "state"
    with _BOOT_LOCK:
        if time.monotonic() - _BOOT_SNAPSHOT["t"] > _BOOT_TTL:
            _BOOT_SNAPSHOT[key] = None
            return None
        data = _BOOT_SNAPSHOT.get(key)
        _BOOT_SNAPSHOT[key] = None
    return data


def warmup_io_rates():
    """服务启动时预热 IO 速率基线，让首屏两块读数直接显示真实速率。

    io_rates() 的契约是「首次调用只建基线、返回 None」（避免开机第一秒
    显示 0 B/s 像网卡坏掉）。但前端首帧 refresh()/refreshFull() 几乎同时
    打 /api/sensor 与 /api/state，两次都落在基线窗口内，于是「网络吞吐」
    「磁盘读写」两块读数要先空 2 秒才有数。这里在监听之前连采两次
    （间隔略大于 _IO_MIN_GAP），把 _IO_LAST 填成真实速率，之后首帧任一
    请求都能直接拿到数。/proc 不可用时静默跳过，维持原有的 None 降级。
    """
    try:
        io_rates()
        time.sleep(_IO_MIN_GAP + 0.08)
        io_rates()
    except Exception:
        pass


def host_model():
    """设备型号（硬件出厂标识），不是主机名 —— 主机名是用户自己设的，
    换个名字型号也不会变。ARM 读设备树 model（如 "Wocyber S2"），
    x86 读 DMI 的 product_name / board_name / sys_vendor。
    都取不到返回空串，前端退回主机名，不让这一格空着。"""
    try:
        with open("/proc/device-tree/model", "rb") as f:
            m = f.read().replace(b"\x00", b"").decode("utf-8", "replace").strip()
        if m:
            # 去掉 SoC 前缀和 Board 字样；若清洗后为空则保留原始串
            return _product_from_model(m) or m
    except Exception:
        pass
    # x86 DMI：OEM 没填时会留下这些占位串，当空处理
    _placeholder = ("to be filled by o.e.m.", "system product name",
                    "default string", "not specified", "unknown")
    for p in ("/sys/class/dmi/id/product_name",
              "/sys/class/dmi/id/board_name",
              "/sys/class/dmi/id/sys_vendor"):
        v = sysfs_read(p, "").strip()
        if v and v.lower() not in _placeholder:
            return v
    return ""


# 静态/慢变字段：两个轮询端点每 2 秒都要发一次，但 /proc/cpuinfo、DMI、fnOS
# 版本文件、设备树 model 与 LED_OVERRIDE_CONF 在进程运行期间基本不变。
# 60 秒 TTL 只包住「静态基座」，温度/占用/IO/服务状态仍逐拍实采。
_STATIC_COLLECT_TTL = 60.0
_STATIC_COLLECT = {"t": 0.0, "val": {}}
_STATIC_COLLECT_LOCK = threading.Lock()


def _static_collect_fields():
    # 采集期间可能发生写操作触发 invalidate_state_cache()（清静态缓存 + 推进
    # _STATE_GEN）。若用采集前的 now 把在途结果写回，会把旧 led_override 重新
    # 塞进缓存并锁 60 秒。用代次校验：采集前后代次变化就丢弃本次结果，不写回。
    gen_before = _STATE_GEN
    now = time.monotonic()
    with _STATIC_COLLECT_LOCK:
        hit = _STATIC_COLLECT["val"]
        if hit and now - _STATIC_COLLECT["t"] < _STATIC_COLLECT_TTL:
            return dict(hit)
    override = read_kv(LED_OVERRIDE_CONF)
    val = {
        "root": is_root(),
        "uid": os.geteuid(),
        "app_version": app_version(),
        "hostname": sysfs_read("/proc/sys/kernel/hostname", ""),
        "arch": sys_arch(),
        "kernel": sys_kernel(),
        "sys_version": sys_version(),
        "boot_time": sys_boot_time(),
        "host_model": host_model(),
        "port": os.environ.get("PORT", ""),
        "agent": os.environ.get("S2_AGENT_URL", ""),
        "led_override": {
            "power": override.get("POWER_LED", "restore"),
            "sata": override.get("SATA_LED", "restore"),
        },
    }
    with _STATIC_COLLECT_LOCK:
        # 在锁内读代次：invalidate 先推进 _STATE_GEN 再拿本锁清缓存，
        # 只要在它推进之后写回，这里就能发现并放弃，避免旧值回写。
        if _STATE_GEN != gen_before:
            return dict(val)
        _STATIC_COLLECT["t"] = time.monotonic()
        _STATIC_COLLECT["val"] = val
    return dict(val)


def collect_sensor():
    """仅返回实时传感器数据——温度、转速、服务、网络链路、灯光覆盖。
   不读配置文件、不扫脚本/补丁目录。供前端 2 秒轮询使用。

    0.0.7.29：这里也要带 cpu/gpu。前端 refresh() 每 2 秒拿本接口的数据去刷
    系统信息卡，只给 status 带 cpu/gpu 的话，首帧正确、第二帧就因字段缺失
    把整块隐藏了。采样状态是模块级共享的，两个接口交替调用不会算错。"""
    base = _static_collect_fields()
    fs = read_fan_status()
    mp, mu, mt = mem_info()
    io = io_rates()
    base.update({
        "cpu": cpu_info(),
        "mem_pct": mp,
        "mem_used": mu,
        "mem_total": mt,
        # 顶部「网络吞吐」「磁盘读写」两块方形读数；首次采样为 None，前端显示 —
        "net_io": io["net"],
        "disk_io": io["disk"],
        "cpu_temp": fs["cpu_temp"],
        "hdd_max_temp": fs["hdd_max_temp"],
        "fan_level": fs["fan_level"],
        "fan_mode": fs["fan_mode"],
        # hdd_source = 硬盘温度来源，与守护快照同口径（smartctl / hwmon / cached / asleep / none）
        #   smartctl=活动盘 SMART 实读；hwmon=活动盘 drivetemp 回退；cached=休眠盘用休眠前缓存；
        #   asleep=休眠盘无缓存；none=无可用温度。休眠盘一律不读温度节点、不会唤醒。
        # duty_source = 占空比由谁给（curve / manual / thermal / default）
        # hdd_pwr = 硬盘电源状态（active / idle / standby / sleeping / unknown）
        "fan_source": fs["fan_source"],
        "duty_source": fs["duty_source"],
        "hdd_pwr": fs["hdd_pwr"],
        "disks": fs["disks"],
        "sata_state": fs["sata_state"],
        "power_led": fs["power_led"],
        "services": {s: service_active(s) for s in HW_SERVICES},
        "net_link": net_link_info(),
        "uptime": uptime_secs(),
        "leds": list_leds(),
        "conf": {"led_override": dict(base["led_override"])},
    })
    return base


# ---------------- 应用自动升级（GitHub Releases） ----------------
# 0.0.7.65：手动检查 + 手动升级。GitHub 仓库公开后匿名拉 latest Release，
# 选其中的 arm .fpk 附件下载到 VAR_DIR/updates，校验 manifest 版本与 checksum，
# 再用 appcenter-cli install-fpk 后台安装（脱离服务会话，升级重启不会打断安装）。
UPDATE_REPO = os.environ.get("S2_UPDATE_REPO", "guo96107/S2")
UPDATE_API = "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO
UPDATE_DIR = os.path.join(REAL_VAR_DIR, "updates")
UPDATE_LOG = os.path.join(UPDATE_DIR, "install.log")
UPDATE_RESULT_NAME = "install-result.json"
UPDATE_JOB_NAME = "update-job.json"
UPDATE_POST_PENDING_NAME = "post-pending.json"
UPDATE_BACKUP_NAME = "upgrade-backup"
UPDATE_TIMEOUT = 15
UPDATE_INSTALL_TIMEOUT = int(os.environ.get("S2_UPDATE_INSTALL_TIMEOUT", "300") or 300)
# 真机反馈：下载 Release 附件时 socket read 30s 超时（The read operation timed out）。
# 逐次放宽读超时并重试，避免家宽慢速/中间节点抖动导致一次失败就放弃。
UPDATE_DL_TIMEOUTS = (30, 90, 120)
UPDATE_MAX_BYTES = 200 * 1024 * 1024      # 升级包上限，防异常响应写满盘
# 安装子进程写进 install.log 的阶段标记：前端轮询 /api/update/log 据此判断成功/失败。
UPDATE_MARK_INSTALL = "__S2_INSTALL_RC__="
UPDATE_MARK_START = "__S2_START_RC__="
UPDATE_MARK_DONE = "__S2_DONE__=1"
# 升级前把「开关机声光特效」的安装标记备份到数据卷 etc，升级安装后由
# install_callback / upgrade_callback 恢复。install-local 的「停止」阶段会
# disarm_glow --revert 删掉标记，所以备份必须在启动安装前做。放 ETC_DIR
# 是因为真卸载（wizard_data_action=delete）只清 VAR_DIR、不清 ETC_DIR，
# 备份由卸载回调主动删除，避免真卸载后重装被误恢复。
GLOW_UPGRADE_BAK_NAME = "glow-installed.upgrade-bak"
_UPDATE_HOSTS = ("github.com", "api.github.com",
                 "objects.githubusercontent.com",
                 "github-releases.githubusercontent.com")


def app_version():
    """应用自身版本：随包注入的 server/VERSION 优先；开发树回退读 pkg/manifest。"""
    env = os.environ.get("S2_APP_VERSION", "").strip()
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "VERSION"),
              os.path.join(here, "..", "..", "pkg", "manifest")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        if p.endswith("VERSION"):
            v = (text.strip().splitlines() or [""])[0].strip()
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", v):
                return v
        else:
            m = re.search(r"(?m)^version\s*=\s*(\d+\.\d+\.\d+\.\d+)\s*$", text)
            if m:
                return m.group(1)
    return "0.0.0.0"


def _update_is_timeout(e):
    """识别超时：直接抛 TimeoutError，或包在 URLError.reason 里。

    真机两种原文都出现过：
    * ``The read operation timed out``：socket.timeout 对象；
    * ``连不上 GitHub：timed out``：URLError.reason 被 urllib 转成了字符串。
    只判断类型会漏掉后者，因此同时识别常见超时文案。
    """
    if isinstance(e, (socket.timeout, TimeoutError)):
        return True
    reason = getattr(e, "reason", None)
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return True
    for text in (reason, e):
        s = str(text or "").lower()
        if "timed out" in s or "timeout" in s:
            return True
    return False


def _update_is_transient(e):
    """可重试的网络抖动：超时、连接被重置/断开、SSL EOF、读不完整。

    真机家宽到 GitHub 附件 CDN（release-assets.githubusercontent.com）除了超时，
    还常见 Connection reset / Remote end closed / IncompleteRead；这些和超时一样
    重试一次往往就能成功，不能一次失败就放弃。
    """
    if _update_is_timeout(e):
        return True
    kinds = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
             http.client.IncompleteRead, http.client.RemoteDisconnected, ssl.SSLError)
    if isinstance(e, kinds):
        return True
    reason = getattr(e, "reason", None)
    if isinstance(reason, kinds):
        return True
    for text in (reason, e):
        s = str(text or "").lower()
        if any(k in s for k in ("connection reset", "connection aborted",
                                "remote end closed", "incomplete read",
                                "unexpected eof", "eof occurred")):
            return True
    return False


def _update_err_text(e):
    """网络错误转人话：GitHub 私有/限流/超时/连接中断分别提示。"""
    if _update_is_timeout(e):
        return "下载超时：网络长时间无响应，请重试；或到 GitHub Release 手动下载 .fpk 后在应用中心安装"
    if isinstance(e, urllib.error.HTTPError):
        if e.code == 404:
            return "GitHub 上找不到该仓库的 Release（仓库需设为公开）"
        if e.code in (403, 429):
            return "GitHub API 限流或拒绝访问（HTTP %d）" % e.code
        return "GitHub 返回 HTTP %d" % e.code
    if _update_is_transient(e):
        return "下载中断：%s（连接被重置或中途断开，请重试；或到 GitHub Release 手动下载 .fpk 后在应用中心安装）" % (getattr(e, "reason", None) or e,)
    if isinstance(e, urllib.error.URLError):
        return "连不上 GitHub：%s" % (e.reason,)
    if isinstance(e, ValueError):
        return "GitHub 返回内容无法解析"
    return str(e) or "未知错误"


def _update_fetch_latest(timeout=UPDATE_TIMEOUT):
    req = urllib.request.Request(UPDATE_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "S2-Console/" + app_version(),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def update_check():
    """检查 GitHub 最新 Release 是否有新版（只读，不下载）。

    内置更新公钥缺失/格式错误时直接拒绝全部更新（fail-closed），
    不降级成「只看版本号」。
    """
    cur = app_version()
    ok_pk, why_pk = s2update_sig.check_builtin_pubkey()
    if not ok_pk:
        return {"ok": False, "current": cur, "msg": "检查更新失败：%s" % why_pk}
    try:
        data = _update_fetch_latest()
    except Exception as e:  # noqa
        return {"ok": False, "current": cur, "msg": "检查更新失败：%s" % _update_err_text(e)}
    tag = str(data.get("tag_name") or "").strip()
    latest = tag.lstrip("vV")
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", latest):
        return {"ok": False, "current": cur,
                "msg": "远端版本号无法识别：%s" % (tag or "空")}
    asset = None
    for a in data.get("assets") or []:
        nm = str(a.get("name") or "")
        if not nm.lower().endswith(".fpk"):
            continue
        cand = {"name": nm, "size": int(a.get("size") or 0),
                "url": str(a.get("browser_download_url") or "")}
        if asset is None or ("arm" in nm.lower() and "arm" not in asset["name"].lower()):
            asset = cand
    return {"ok": True, "current": cur, "latest": latest,
            "newer": s2ver_cmp(latest, cur) > 0, "tag": tag,
            "notes": str(data.get("body") or "")[:2000],
            "published_at": str(data.get("published_at") or ""),
            "html_url": str(data.get("html_url") or ""),
            "asset": asset}


def _update_download(asset, dest_dir):
    """下载 Release 附件到 dest_dir（先 .part 再改名，避免半截文件被当成品）。

    真机曾报 The read operation timed out：urlopen 成功但中途读不到数据。
    这里按 UPDATE_DL_TIMEOUTS 逐级放宽 socket 读超时并重试；每次重试都
    清掉半截 .part 从头下，附件不到 1MB，代价远小于升级失败。
    """
    nm = os.path.basename(str(asset.get("name") or ""))
    url = str(asset.get("url") or "")
    if not nm.lower().endswith(".fpk") or ".." in nm:
        raise ValueError("附件名不合法")
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.hostname not in _UPDATE_HOSTS:
        raise ValueError("附件下载地址不合法")
    os.makedirs(dest_dir, exist_ok=True)
    dst = os.path.join(dest_dir, nm)
    tmp = dst + ".part"
    for attempt, timeout in enumerate(UPDATE_DL_TIMEOUTS, 1):
        total = 0
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
            req = urllib.request.Request(url, headers={
                "User-Agent": "S2-Console/" + app_version(),
                "Accept": "application/octet-stream",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > UPDATE_MAX_BYTES:
                        raise ValueError("升级包超过大小上限")
                    f.write(chunk)
            if total < 1024:
                raise ValueError("下载内容过小，不是有效安装包")
            os.replace(tmp, dst)
            return dst
        except Exception as e:  # noqa
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if _update_is_transient(e) and attempt < len(UPDATE_DL_TIMEOUTS):
                time.sleep(min(attempt, 2))
                continue
            raise
    raise RuntimeError("下载失败")  # 不可达：循环内要么 return 要么 raise


def _fpk_members_digest(t):
    """除 manifest 外全部 FPK 成员的完整性摘要（与 s2hwctl/pkg_integrity.py 同算法）。"""
    entries = []
    for m in t.getmembers():
        if m.name == "manifest":
            continue
        if m.isfile():
            data = t.extractfile(m).read()
            kind = "f"
        elif m.isdir():
            data = b""
            kind = "d"
        else:
            data = b""
            kind = "o"
        entries.append((m.name, kind, data))
    entries.sort(key=lambda x: x[0])
    h = hashlib.sha256()
    for name, kind, data in entries:
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(kind.encode("ascii"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def _verify_update_fpk(path, version):
    """校验升级包：结构完整、清单签名有效、载荷类型在白名单、版本与 checksum 一致。

    验签 fail-closed：内置公钥缺失/格式错、签名缺失/算法不对/验签失败、
    payload_type 不在白名单，任一条都直接拒绝升级。
    manifest 带 pkg_checksum 时同时校验顶层文件完整性；旧版已签名包没有
    该字段时保持兼容（字段受签名保护，无法被中途剥离）。
    """
    try:
        with tarfile.open(path, "r:gz") as t:
            names = set(t.getnames())
            for req in ("manifest", "app.tgz", "cmd/main"):
                if req not in names:
                    return False, "安装包缺少 %s" % req
            man = t.extractfile("manifest").read().decode("utf-8", errors="replace")
            app = t.extractfile("app.tgz").read()
            pkg_digest = _fpk_members_digest(t)
    except Exception as e:  # noqa
        return False, "不是有效的 fpk 安装包（%s）" % e
    ok_sig, why_sig, fields = s2update_sig.verify_manifest_text(man)
    if not ok_sig:
        return False, "升级包校验失败：%s" % why_sig
    ver = fields.get("version", "")
    if not ver:
        return False, "安装包 manifest 缺版本号"
    if version and ver != version:
        return False, "安装包版本（%s）与发布版本（%s）不一致" % (ver, version)
    c = fields.get("checksum", "")
    if not c:
        return False, "安装包 manifest 缺校验和"
    if c != hashlib.md5(app).hexdigest():
        return False, "安装包校验和不一致"
    pcs = fields.get("pkg_checksum", "")
    if pcs and pcs != pkg_digest:
        return False, "升级包顶层文件校验不一致"
    return True, ""


def _update_unpack(fpk, version):
    """把校验通过的 fpk 解包到固定目录，供 appcenter-cli install-local 使用。

    真机验证（0.0.7.69→0.0.7.70）：install-fpk 对已安装应用只打印
    "Application [wocyber_S2] is installed." 并退出 0，不会替换应用；
    install-local 才会走停止→卸载→安装→启动的完整升级流程。
    install-local 的 -d 接收 fpk 解包后的目录（内含 manifest / app.tgz / cmd / wizard）。
    fpk 内容与 checksum 已在 _verify_update_fpk 校验过，这里只做路径穿越防护。
    """
    dest = os.path.join(UPDATE_DIR, "unpacked")
    base = os.path.realpath(dest)
    try:
        if os.path.exists(dest):
            shutil.rmtree(dest)
        os.makedirs(dest, exist_ok=True)
        with tarfile.open(fpk, "r:gz") as t:
            for m in t.getmembers():
                target = os.path.realpath(os.path.join(base, m.name))
                if target != base and not target.startswith(base + os.sep):
                    raise ValueError("升级包含非法路径：%s" % m.name)
                # 自己写文件内容：不用 tarfile.extract，避开跨平台 chown 行为，
                # 同时只接受普通文件/目录（fpk 里本来也只有这两类）。
                path = os.path.join(dest, m.name)
                if m.isdir():
                    os.makedirs(path, exist_ok=True)
                elif m.isfile():
                    src = t.extractfile(m)
                    if src is None:
                        raise ValueError("升级包成员无法读取：%s" % m.name)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with src, open(path, "wb") as out:
                        shutil.copyfileobj(src, out)
                else:
                    raise ValueError("升级包含不支持的文件类型：%s" % m.name)
        for req in ("manifest", "app.tgz", "cmd/main"):
            if not os.path.isfile(os.path.join(dest, req)):
                raise ValueError("升级包解包后缺少 %s" % req)
    except Exception:
        try:
            shutil.rmtree(dest)
        except OSError:
            pass
        raise
    return dest


def _update_volume():
    """推断应用所在数据卷号（/volN/...），用于 appcenter-cli -v 参数；猜不到返回空。

    必须用 realpath 解析软链接：fnOS 旧布局下 /var/apps/<app> 是指向
    /volN/@appcenter/<app> 的软链接，abspath 不解析软链接会拿不到卷号，
    导致 install-fpk 缺 -v（真机表现：只解包不替换已装应用）。
    """
    cands = (VAR_DIR, os.path.abspath(__file__),
             os.environ.get("S2_APP_DEST", ""),
             os.environ.get("S2_ETC_DIR", ""),
             os.environ.get("S2_APP_CMD", ""))
    for p in cands:
        if not p:
            continue
        real = os.path.realpath(p).replace("\\", "/")
        m = re.search(r"/vol(\d+)/", real)
        if m:
            return m.group(1)
    return ""


def _backup_glow_for_upgrade():
    """升级前备份「开关机声光特效」安装标记，供安装后恢复。

    20 号脚本的「已安装」状态只看 /etc/s2hwctl/glow-installed 是否存在。
    install-local 的「停止」阶段会 disarm_glow → --revert 删掉这个标记，
    所以必须在启动安装前先备份到数据卷 etc（真卸载才清 VAR_DIR，etc 保留）。
    备份成功返回备份文件路径，标记不存在或写失败返回空串（不影响升级主流程）。
    """
    try:
        if not os.path.isfile(GLOW_INSTALLED_MARK):
            return ""
        etc = os.path.realpath(
            os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc"))
        os.makedirs(etc, exist_ok=True)
        bak = os.path.join(etc, GLOW_UPGRADE_BAK_NAME)
        with open(GLOW_INSTALLED_MARK, "rb") as src, open(bak, "wb") as dst:
            shutil.copyfileobj(src, dst)
        # 升级会话标记：install-local 的卸载阶段会调 uninstall_callback，
        # 它据此判断这是升级（保留备份）还是真卸载（删备份、不误恢复）。
        # 由 arm_glow 恢复成功后清除；升级中断残留时也宁愿恢复（用户本就装过特效）。
        with open(bak + ".upgrading", "wb"):
            pass
        return bak
    except OSError:
        return ""


def _update_wizard_env():
    """生成 install-fpk 的向导环境变量文件（-e），返回路径；生成不了返回空串。

    真机验证：本应用带必填安装向导，直接 ``install-fpk <fpk>`` 只会校验解包、
    不替换已安装应用（0.0.7.25 仍在）；带上向导变量（端口/访问口令/开机自启）
    再执行才会真正升级。文件含访问口令，权限 0600，安装命令结束后由包装脚本删除。
    """
    etc = os.path.realpath(
        os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc"))
    kv = read_kv(os.path.join(etc, "settings.conf"))
    port = str(kv.get("PORT", "")).strip()
    token = str(kv.get("ACCESS_TOKEN", "")).strip()
    boot = str(kv.get("INSTALL_BOOT_SERVICE", "true")).strip().lower()
    lines = []
    if re.fullmatch(r"\d{1,5}", port) and 1 <= int(port) <= 65535:
        lines.append("wizard_port=%s" % port)
    if re.fullmatch(r"[A-Za-z0-9_-]{6,64}", token):
        lines.append("wizard_enable_token=true")
        lines.append("wizard_token=%s" % token)
        lines.append("wizard_install_boot_service=%s" % ("true" if boot == "true" else "false"))
    if not lines:
        return ""
    try:
        os.makedirs(UPDATE_DIR, exist_ok=True)
        path = os.path.join(UPDATE_DIR, "wizard.env")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        return ""
    return path


# 升级前备份时一并快照的应用目录之外的关键文件（daemon / CLI / unit / 标记 / 配置 / 声光特效）。
SYSTEM_BACKUP_FILES = (
    "/usr/local/bin/s2hw-daemon",
    # 0.0.7.77：守护是单文件安装，共享温度模块是它运行依赖；回滚必须一起恢复。
    "/usr/local/lib/s2hwctl/hw_temp.py",
    "/usr/local/bin/s2hwctl-cli",
    "/usr/local/sbin/s2-power-schedule.sh",
    "/usr/local/sbin/s2-led-glow.sh",
    "/etc/systemd/system/s2hw-daemon.service",
    "/etc/systemd/system/s2-boot-glow.service",
    "/etc/systemd/system/s2-shutdown-glow.service",
    "/lib/systemd/system-shutdown/s2-beep-off.sh",
    "/etc/s2hwctl/fan.conf",
    "/etc/s2hwctl/beep.conf",
    "/etc/s2hwctl/led-override.conf",
    "/etc/s2-power-schedule.conf",
)


def _update_result_path():
    return os.path.join(UPDATE_DIR, UPDATE_RESULT_NAME)


def _update_job_path():
    return os.path.join(UPDATE_DIR, UPDATE_JOB_NAME)


def _app_content_root():
    """已安装应用内容根目录（含 server/server.py 的那层）。

    真机布局（fnOS 1.2）：S2_APP_DEST=/vol1/@appcenter/wocyber_S2，内容在根；
    旧版 fnOS：TRIM_APPDEST=/var/apps/<app>，内容在 <DEST>/target。
    """
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    cands = []
    dest = os.environ.get("S2_APP_DEST", "")
    if dest:
        cands += [dest, os.path.join(dest, "target")]
    cmd = os.environ.get("S2_APP_CMD", "")
    if cmd:
        pkg = os.path.dirname(os.path.dirname(cmd))
        cands += [pkg, os.path.join(pkg, "target")]
    cands += ["/var/apps/" + name, "/var/apps/%s/target" % name]
    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if os.path.isfile(os.path.join(c, "server", "server.py")):
            return os.path.realpath(c)
    for c in cands:
        if c and os.path.isdir(c):
            return os.path.realpath(c)
    return ""


def _pkg_root():
    """FPK 安装根目录（含 manifest / cmd / wizard 的那层，真机为 /var/apps/<app>）。"""
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    cands = []
    cmd = os.environ.get("S2_APP_CMD", "")
    if cmd:
        cands.append(os.path.dirname(os.path.dirname(cmd)))
    cands.append("/var/apps/" + name)
    dest = os.environ.get("S2_APP_DEST", "")
    if dest:
        cands += [dest, os.path.join(dest, "target")]
    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if (os.path.isfile(os.path.join(c, "manifest"))
                or os.path.isfile(os.path.join(c, "cmd", "main"))):
            return os.path.realpath(c)
    for c in cands:
        if c and os.path.isdir(c):
            return os.path.realpath(c)
    return ""


def _update_app_root():
    """应用内容根目录（保留旧名给作业文件与既有测试用）。"""
    return _app_content_root()


def _copy_update_runner(backup_dir):
    """把升级执行器复制到备份目录（应用目录升级期间可能被卸载清空）。"""
    src = os.path.join(_HERE, "s2update_runner.py")
    if not os.path.isfile(src):
        return ""
    try:
        os.makedirs(backup_dir, exist_ok=True)
        dst = os.path.join(backup_dir, "update_runner.py")
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755)
        return dst
    except OSError:
        return ""


def _backup_for_upgrade(to_version=""):
    """升级前备份应用关键目录与标记，供 install-local 失败/超时自动回滚。

    备份放在 ETC_DIR/upgrade-backup（真卸载只清 VAR_DIR、不清 ETC_DIR），内容：
      app/     应用内容根目录（不含 var / etc / 缓存）
      etc/     应用 etc 配置目录（不含 upgrade-backup 本身）
      manifest、cmd/、wizard/、config/   回滚重建旧版安装包所需的顶层文件
      system/  应用目录之外的 daemon / CLI / unit / glow 标记与脚本 / 配置
      meta.json（含 app_root 内容根目录与 pkg_root 包根目录）
    任一步失败都清理半成品并返回空串 —— 调用方据此取消升级（fail-closed）。
    """
    etc = os.path.realpath(
        os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc"))
    app_root = _update_app_root()
    if not app_root or not os.path.isdir(app_root):
        return ""
    pkg_root = _pkg_root() or app_root
    backup = os.path.join(etc, UPDATE_BACKUP_NAME)

    def _copy(src, dst):
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)

    try:
        if os.path.exists(backup):
            shutil.rmtree(backup)
        os.makedirs(os.path.join(backup, "app"))
        os.makedirs(os.path.join(backup, "system"))
        for name in os.listdir(app_root):
            if name in ("var", "etc", UPDATE_BACKUP_NAME, "__pycache__"):
                continue
            _copy(os.path.join(app_root, name), os.path.join(backup, "app", name))
        if os.path.isdir(etc):
            for name in os.listdir(etc):
                if name == UPDATE_BACKUP_NAME:
                    continue
                _copy(os.path.join(etc, name), os.path.join(backup, "etc", name))
        for name in ("manifest", "cmd", "wizard", "config"):
            src = os.path.join(pkg_root, name)
            if os.path.exists(src):
                _copy(src, os.path.join(backup, name))
        system_items = []
        seen = set()
        for orig in [GLOW_INSTALLED_MARK] + list(SYSTEM_BACKUP_FILES):
            if not orig or orig in seen or not os.path.isfile(orig):
                continue
            seen.add(orig)
            rel = os.path.join("system", str(len(system_items)))
            _copy(orig, os.path.join(backup, rel))
            system_items.append({"orig": orig, "rel": rel})
        # 记录包根下的软链（真机 etc/var/target/home/meta/tmp → /volN/...）：
        # install-local 卸载会删掉这些软链，回滚时按原样恢复。
        pkg_links = {}
        if pkg_root and os.path.isdir(pkg_root):
            try:
                for name in os.listdir(pkg_root):
                    p = os.path.join(pkg_root, name)
                    if os.path.islink(p):
                        pkg_links[name] = os.readlink(p)
            except OSError:
                pkg_links = {}
        meta = {
            "from_version": app_version(),
            "to_version": to_version,
            "app_root": app_root,
            "pkg_root": pkg_root,
            "etc_dir": os.path.realpath(etc),
            "var_dir": REAL_VAR_DIR,
            "pkg_links": pkg_links,
            "system_files": system_items,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        meta_path = os.path.join(backup, "meta.json")
        with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(meta_path, 0o600)
        except OSError:
            pass
        if not _copy_update_runner(backup):
            raise OSError("升级执行器缺失")
        return backup
    except Exception:  # noqa: BLE001
        try:
            shutil.rmtree(backup)
        except OSError:
            pass
        return ""


def _update_launch(job_path, log_path, runner_path):
    """用独立 systemd 单元启动升级执行器；不可用时回退脱离会话的子进程。"""
    py = shutil.which("python3") or sys.executable or "/usr/bin/python3"
    args = [py, runner_path, "--job", job_path]
    if os.path.isdir("/run/systemd/system"):
        sdr = shutil.which("systemd-run")
        if sdr:
            unit = "s2-update-%d-%d" % (os.getpid(), int(time.time()))
            cmd = [sdr, "--unit=" + unit, "--collect", "--no-block",
                   "--description=S2 update",
                   "--property=Type=oneshot",
                   "--property=StandardOutput=null",
                   "--property=StandardError=null"] + args
            try:
                r = subprocess.run(cmd, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=15)
                if r.returncode == 0:
                    return {"mode": "systemd-run", "unit": unit}
            except Exception:  # noqa: BLE001
                pass
    try:
        os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
        with open(log_path, "ab") as lf:
            subprocess.Popen(args, stdout=lf, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True,
                             close_fds=True, cwd=os.path.dirname(job_path) or None)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("启动升级执行器失败：%s" % e)
    return {"mode": "popen"}


def update_log_tail(limit=4000):
    """安装日志尾部（诊断用）。"""
    try:
        with open(UPDATE_LOG, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
        return data[-limit:]
    except OSError:
        return ""


def _read_update_result():
    try:
        with open(_update_result_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def update_log_info(limit=4000):
    """解析安装日志与 install-result.json：尾部文本、退出码、回滚状态。"""
    info = {"log": "", "done": False, "install_rc": None, "start_rc": None,
            "rolled_back": False, "rollback_running": False,
            "rollback_msg": "", "error": "", "result": {}}
    try:
        with open(UPDATE_LOG, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except OSError:
        data = ""
    info["log"] = data[-limit:]
    m = re.findall(r"(?m)^%s(-?\d+)\s*$" % re.escape(UPDATE_MARK_INSTALL), data)
    if m:
        info["install_rc"] = int(m[-1])
    m = re.findall(r"(?m)^%s(-?\d+)\s*$" % re.escape(UPDATE_MARK_START), data)
    if m:
        info["start_rc"] = int(m[-1])
    info["done"] = UPDATE_MARK_DONE in data
    res = _read_update_result()
    if res:
        info["result"] = res
        if res.get("done"):
            info["done"] = True
        if info["install_rc"] is None and res.get("install_rc") is not None:
            info["install_rc"] = res.get("install_rc")
        if info["start_rc"] is None and res.get("start_rc") is not None:
            info["start_rc"] = res.get("start_rc")
        info["rolled_back"] = bool(res.get("rolled_back"))
        info["rollback_running"] = bool(res.get("rollback_running"))
        info["rollback_msg"] = str(res.get("rollback_msg") or "")
        info["error"] = str(res.get("error") or "")
        if info["rolled_back"]:
            info["done"] = True
    return info


def update_install():
    """下载最新 Release 的 .fpk，校验签名后交给独立执行器安装（支持失败回滚）。"""
    chk = update_check()
    if not chk.get("ok"):
        return chk
    if not chk.get("newer"):
        return {"ok": False, "msg": "当前已是最新版本（v%s）" % chk.get("current", "")}
    asset = chk.get("asset")
    if not asset or not asset.get("url"):
        return {"ok": False, "msg": "最新 Release 里没有找到 .fpk 附件"}
    latest = chk["latest"]
    try:
        fpk = _update_download(asset, UPDATE_DIR)
    except Exception as e:  # noqa
        return {"ok": False, "msg": "下载失败：%s" % _update_err_text(e)}
    ok, why = _verify_update_fpk(fpk, latest)
    if not ok:
        try:
            os.remove(fpk)
        except OSError:
            pass
        return {"ok": False, "msg": "升级包校验失败：%s" % why}
    cli = shutil.which("appcenter-cli")
    if not cli:
        return {"ok": False, "path": fpk,
                "msg": "设备上没有 appcenter-cli，无法自动安装；升级包已下载到 %s，请到 fnOS 应用中心手动安装" % fpk}
    try:
        unpacked = _update_unpack(fpk, latest)
    except Exception as e:  # noqa
        return {"ok": False, "msg": "升级包解包失败：%s" % (e,)}
    # 升级前先备份「开关机声光特效」安装标记与整个应用关键目录：
    #   · 标记备份供 cmd/main arm_glow 在升级后恢复特效状态；
    #   · 应用备份供 install-local 失败/超时自动回滚到旧版并重启。
    _backup_glow_for_upgrade()
    backup_dir = _backup_for_upgrade(latest)
    if not backup_dir:
        return {"ok": False, "msg": "升级前备份失败，已取消升级（未改动当前版本）", "path": fpk}
    env_path = _update_wizard_env()
    vol = _update_volume()
    # 真机验证：install-fpk 对已安装应用只提示 is installed 并退出 0，不升级。
    # install-local 才走「停止→卸载→安装→启动」，是设备上可用的升级入口。
    cmd = [cli, "install-local", "-d", unpacked]
    if env_path:
        cmd += ["-e", env_path]
    if vol:
        cmd += ["-v", vol]
    cmd += ["-a", "yes"]
    app_name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    start_cmd = [cli, "start", app_name]
    result_path = _update_result_path()
    job_path = _update_job_path()
    post_pending = os.path.join(UPDATE_DIR, UPDATE_POST_PENDING_NAME)
    runner = os.path.join(backup_dir, "update_runner.py")
    if not os.path.isfile(runner):
        runner = _copy_update_runner(backup_dir)
    if not runner:
        return {"ok": False, "msg": "升级执行器缺失，已取消升级", "path": fpk}
    job = {
        "cmd": cmd,
        "start_cmd": start_cmd,
        "env_path": env_path,
        "timeout": UPDATE_INSTALL_TIMEOUT,
        "result_path": result_path,
        "log_path": UPDATE_LOG,
        "backup_dir": backup_dir,
        "post_pending": post_pending,
        "from_version": chk.get("current", ""),
        "to_version": latest,
        "app_root": _update_app_root(),
        "pkg_root": _pkg_root(),
        "etc_dir": os.path.realpath(
            os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc")),
        "volume": vol,
        "cli": cli,
        "app_name": app_name,
    }
    try:
        os.makedirs(UPDATE_DIR, exist_ok=True)
        try:
            os.remove(result_path)
        except OSError:
            pass
        with open(job_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(job, f, ensure_ascii=False, indent=2)
        with open(post_pending, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"version": latest, "from_version": chk.get("current", ""),
                       "stage": unpacked, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                      f, ensure_ascii=False, indent=2)
        for p in (job_path, post_pending):
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        with open(UPDATE_LOG, "w", encoding="utf-8") as lf:
            lf.write("$ %s\n" % " ".join(shlex.quote(str(x)) for x in cmd))
        launch = _update_launch(job_path, UPDATE_LOG, runner)
    except Exception as e:  # noqa
        # 执行器没起来就根本没升级：清掉待收尾标记/作业/凭据，
        # 否则下次启动会误跑 s2post，且 wizard.env 会残留。
        for stale in (post_pending, job_path, result_path, env_path):
            try:
                os.remove(stale)
            except OSError:
                pass
        return {"ok": False, "msg": "启动安装失败：%s" % e, "path": fpk}
    return {"ok": True, "version": latest, "path": fpk, "log": UPDATE_LOG,
            "launch": launch,
            "msg": "已下载 v%s，正在安装升级（停止旧版→安装→启动需 1–2 分钟），完成后会自动刷新" % latest}


def collect_status():
    base = _static_collect_fields()
    fs = read_fan_status()
    mp, mu, mt = mem_info()
    io = io_rates()
    st = dict(base)
    st.update({
        # CPU / 内存在 status 与 sensor 里都返回：前端两条轮询链路都会刷系统信息卡，
        # 只在其中一条带字段的话，另一条一到就会因缺字段把整块隐藏。
        # 占用率的采样状态是模块级共享的，交替调用不影响差分。
        "cpu": cpu_info(),
        "mem_pct": mp,
        "mem_used": mu,
        "mem_total": mt,
        "net_io": io["net"],
        "disk_io": io["disk"],
        "uptime": uptime_secs(),
        "services": {s: service_active(s) for s in HW_SERVICES},
        "leds": list_leds(),
        "cpu_temp": fs["cpu_temp"],
        "hdd_max_temp": fs["hdd_max_temp"],
        "fan_level": fs["fan_level"],
        "fan_mode": fs["fan_mode"],
        "fan_source": fs["fan_source"],
        "duty_source": fs["duty_source"],
        "hdd_pwr": fs["hdd_pwr"],
        "disks": fs["disks"],
        "sata_state": fs["sata_state"],
        "power_led": fs["power_led"],
        "conf": {
            "beep": load_app_conf(APP_BEEP_CONF),
            "fan": read_fan_conf(),
            "led_override": dict(base["led_override"]),
            "power_schedule": {
                "enabled": read_kv(APP_SCHED_CONF).get("ENABLED", "0"),
                "shutdown_time": read_kv(APP_SCHED_CONF).get("SHUTDOWN_TIME", ""),
                "boot_time": read_kv(APP_SCHED_CONF).get("BOOT_TIME", ""),
                "rtc_wake": rtc_wake_supported(),
            },
        },
        # 发现结果：页面据此决定灯 / 风扇 / 蜂鸣器这些块要不要显示，
        # 不再假设某块板一定有某几个 GPIO。
        "hardware": {
            "power_led": power_leds(),
            "sata_leds": sata_led_map(),
            "buzzer": buzzer_led(),
            "fan_hwmon": os.path.basename(fan_hwmon()),
            "thermal_cooling": fan_cooling_cdev(),
        },
        "scripts": _state_cached("list_scripts", list_scripts),
        "patches": [patch_view(m) for m in
                    _state_cached("patch_modules", scan_patch_modules)],
        "patch_warnings": PATCH_SCAN_WARNINGS,
        "heal_record": heal_record(),
        "net_link": net_link_info(),
        # 每项此刻是否等于系统原生默认：界面据此把「改过的项」标橙
        "native": native_flags(),
    })
    return st


# 内置脚本白名单：判定"内置"只看名字，不看目录。
# 按目录判会把误落在内置区的外来脚本一起标成内置，界面上就分不出、也删不掉。
# 这些脚本只读诊断、只用标准 sysfs/网络接口，不刷 DTB、不部署厂商驱动、不做自愈。
BUILTIN_SCRIPT_NAMES = (
    "00-硬件自检.sh",
    "10-收集诊断信息.sh",
    # 20 是安装型（会写 /usr/local/sbin 与 systemd 单元），不是只读诊断；
    # 但它和 00/10 一样是随 fpk 发、由应用自己校验的内置脚本，
    # 用户口径是「00/10/20 一律无条件放行」，所以照样进白名单、不弹风险确认。
    "20-开关机声光特效.sh",
    "_common.sh",
)

# 随包固化名单：这些随包脚本 / 安装包在脚本窗口不可删除，缺失时自动从随包目录补回。
# 00/10/20/_common 已由 BUILTIN_SCRIPT_NAMES 保护；这里补齐随包的 .run
# （自愈包 + SATA/USB 模块安装包）。自愈包按前缀匹配，版本升级后同样生效。
PINNED_SCRIPT_NAMES = (
    "00-硬件自检.sh",
    "10-收集诊断信息.sh",
    "20-开关机声光特效.sh",
    "_common.sh",
    HEAL_PKG_NAME,
    "SATA兼容.run",
    "USB兼容.run",
)


def _is_pinned_name(nm):
    """随包固化脚本判定：静态名单 + 自愈包前缀 + 随包目录实际文件。"""
    nm = os.path.basename(str(nm or ""))
    if not nm:
        return False
    if nm in PINNED_SCRIPT_NAMES or _is_heal_pkg_name(nm):
        return True
    for d in (PKG_SCRIPTS, PKG_MODULES):
        if d and os.path.isfile(os.path.join(d, nm)):
            return True
    return False


def _module_installed_info(nm):
    """模块 .run 对应的模块本体是否在位，及已装版本。

    0.0.7.64 起装完不再把安装包搬进 MOD_INSTALLED（安装包留在清单里标「已安装」），
    所以「已装」首先看模块本体：patches.d 里的补丁模块（按标题/ID 归一化匹配）或
    卡片位目录；MOD_INSTALLED 里的同名历史存档只作兜底。
    返回 (found, version)。
    """
    key = _norm_mod_name(nm)
    if key:
        try:
            idx = _module_title_index(include_pending=False)
        except Exception:
            idx = {}
        if key in idx:
            return True, idx.get(key) or ""
        try:
            for d in os.listdir(CARDS_LIVE):
                if os.path.isdir(os.path.join(CARDS_LIVE, d)) and \
                        _norm_mod_name(d) == key:
                    return True, ""
        except OSError:
            pass
    if os.path.isfile(os.path.join(MOD_INSTALLED, _mod_basename(nm))):
        return True, installed_module_ver(nm)
    return False, ""


def _script_file_sig(path):
    """脚本文件指纹：大小 + mtime_ns。文件被替换/改动后指纹变化。"""
    try:
        st = os.stat(path)
        return "%d:%d" % (st.st_size, int(st.st_mtime_ns))
    except OSError:
        return ""


def _run_state_index():
    """已运行脚本记录：文件名 → 运行成功那一刻的文件指纹。坏了当作空。"""
    try:
        with open(RUN_STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


_RUN_STATE_LOCK = threading.Lock()


def mark_script_installed(path):
    """脚本运行成功（rc==0）后记下「已安装」状态。

    只记 .sh / .run；按文件名 → 指纹存，写入失败不影响主流程。
    """
    nm = os.path.basename(str(path or ""))
    if not nm.lower().endswith((".sh", ".run")):
        return False
    sig = _script_file_sig(path)
    if not sig:
        return False
    try:
        with _RUN_STATE_LOCK:
            idx = _run_state_index()
            idx[nm] = sig
            _atomic_write(RUN_STATE_FILE,
                          json.dumps(idx, ensure_ascii=False, indent=2))
        return True
    except OSError:
        return False


def _script_ran_ok(nm, path):
    """这个文件（当前指纹）是否成功运行过 —— 外置 .sh / .run 的安装态判据。"""
    sig = _script_file_sig(path) if path else ""
    if not nm or not sig:
        return False
    return _run_state_index().get(nm) == sig


def _script_install_state(nm, path=""):
    """脚本窗口条目的安装状态：installed / not_installed / builtin / none。

    - 20-开关机声光特效.sh：看 /etc/s2hwctl/glow-installed 安装标记
    - 自愈包（S2自愈包-*.run）：看 /var/lib/s2-dtb-guard/install.state
    - 其他 .run 安装包（模块）：运行成功记录 或 模块本体在位（版本不低于包）；
      清单里这份比已装的更新且没跑过时算「未安装」（升级包还没跑）
    - 用户拖入的外置 .sh：默认「未安装」，运行成功后转「已安装」
    - 00/10 等只读诊断内置脚本：builtin（无需安装）
    """
    nm = os.path.basename(str(nm or ""))
    if nm == "20-开关机声光特效.sh":
        return "installed" if os.path.isfile(GLOW_INSTALLED_MARK) else "not_installed"
    if _is_heal_pkg_name(nm):
        return "installed" if os.path.isfile(HEAL_STATE) else "not_installed"
    if nm.lower().endswith(".run"):
        if _script_ran_ok(nm, path):
            return "installed"
        found, iv = _module_installed_info(nm)
        if not found:
            return "not_installed"
        lv = ""
        try:
            if path and os.path.isfile(path):
                lv = s2pkg_ver(path)
        except Exception:
            lv = ""
        if iv and lv and s2ver_cmp(lv, iv) > 0:
            return "not_installed"
        return "installed"
    if nm in BUILTIN_SCRIPT_NAMES:
        return "builtin"
    # 用户自己拖入的外置 .sh：默认未安装，跑成功过才算已安装
    if nm.lower().endswith(".sh"):
        return "installed" if _script_ran_ok(nm, path) else "not_installed"
    return "none"


def _restore_pinned_scripts():
    """随包固化脚本缺失时从随包目录补回（不可删除的兜底）。

    只补「清单里该出现且确实缺失」的文件：
      - 内置区 00/10/20/_common：缺失即补；
      - 自愈包：四处（内置区/外置区/已装区/待安装区）都不在时才补到内置区；
      - 模块 .run：外置区缺失、且未装（已装区无）、不在待安装区时才补回外置区。
    返回本次补回的文件名列表。
    """
    restored = []
    # 1) 内置区随包 .sh
    if PKG_SCRIPTS and os.path.isdir(PKG_SCRIPTS) and \
            os.path.abspath(PKG_SCRIPTS) != os.path.abspath(SCRIPTS_DIR):
        for nm in ("00-硬件自检.sh", "10-收集诊断信息.sh",
                   "20-开关机声光特效.sh", "_common.sh"):
            src = os.path.join(PKG_SCRIPTS, nm)
            dst = os.path.join(SCRIPTS_DIR, nm)
            if os.path.isfile(src) and not os.path.exists(dst):
                try:
                    os.makedirs(SCRIPTS_DIR, exist_ok=True)
                    shutil.copy2(src, dst)
                    os.chmod(dst, 0o755)
                    restored.append(nm)
                except OSError:
                    pass
        # 2) 自愈包：四处都没有时才补
        heal_src = os.path.join(PKG_SCRIPTS, HEAL_PKG_NAME)
        if os.path.isfile(heal_src) and not heal_pkg_path():
            try:
                os.makedirs(SCRIPTS_DIR, exist_ok=True)
                dst = os.path.join(SCRIPTS_DIR, HEAL_PKG_NAME)
                shutil.copy2(heal_src, dst)
                os.chmod(dst, 0o755)
                restored.append(HEAL_PKG_NAME)
            except OSError:
                pass
    # 3) 随包模块 .run：外置区缺失、未装、不在待安装区时补回
    if PKG_MODULES and os.path.isdir(PKG_MODULES):
        dst_dir = SHARE_SCRIPTS or SCRIPTS_DIR
        if dst_dir and os.path.abspath(PKG_MODULES) != os.path.abspath(dst_dir):
            for nm in ("SATA兼容.run", "USB兼容.run"):
                src = os.path.join(PKG_MODULES, nm)
                dst = os.path.join(dst_dir, nm)
                if not os.path.isfile(src) or os.path.exists(dst):
                    continue
                if os.path.exists(os.path.join(MOD_INSTALLED, nm)):
                    continue          # 已装归档：不铺回清单，免得出现重复条目
                if os.path.exists(os.path.join(MOD_PENDING, nm)):
                    continue          # 待安装区已有：尊重当前状态
                try:
                    os.makedirs(dst_dir, exist_ok=True)
                    shutil.copy2(src, dst)
                    os.chmod(dst, 0o755)
                    restored.append(nm)
                except OSError:
                    pass
    return restored


def pending_card_items():
    """待安装区里的卡片模块，作为「可安装条目」混进脚本清单。

    条目的 name 就是卡片 id（前端据此调 /api/cards/install），另带 kind="card"
    让前端把它渲染成待安装模块（左键安装、右键丢弃），而不是当脚本执行 ——
    待安装区里放的是卡片目录，不是 .sh/.run，交给脚本执行路径只会失败。
    """
    out = []
    try:
        names = sorted(os.listdir(CARDS_PENDING))
    except OSError:
        return out
    for name in names:
        d = os.path.join(CARDS_PENDING, name)
        cj = os.path.join(d, "card.json")
        if not os.path.isfile(cj):
            continue
        # 已经装回卡片位（例如用户直接用 .run 重装）：这条待安装条目作废，
        # 免得清单里出现一个点了只会回「已经在卡片位上了」的死入口。
        if os.path.isfile(os.path.join(CARDS_LIVE, name, "card.json")):
            continue
        try:
            with open(cj, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:  # noqa
            continue
        if not isinstance(m, dict):
            continue
        size = 0
        try:
            for root, _dirs, files in os.walk(d):
                for fn in files:
                    size += os.path.getsize(os.path.join(root, fn))
        except OSError:
            pass
        try:
            mtime = int(os.path.getmtime(d))
        except OSError:
            mtime = 0
        out.append({"name": name, "path": d, "builtin": False, "ext": True,
                    "size": size, "mtime": mtime, "kind": "card",
                    "title": str(m.get("title") or name),
                    "version": str(m.get("version") or ""),
                    "subclass": str(m.get("subclass") or "")})
    return out


def _mod_basename(name):
    return os.path.basename(str(name or "")).replace("..", "")


def installed_module_ver(name):
    """已装区里那份安装包的版本；没有就是空串（当作最旧）。"""
    return s2pkg_ver(os.path.join(MOD_INSTALLED, _mod_basename(name)))


def pending_module_items(store=True):
    """待安装区里的模块条目，两种形态都折成清单条目：

      <名字>.run   清单里删掉的安装包       → kind="module"
      <模块 id>/   自定义模块区删掉的模块整体 → kind="patchmod"

    和卡片待安装区（kind="card"）一样只当「可安装条目」：既不是 .sh 也不是 .run，
    永不进内置白名单，也不会被当成脚本执行。
    """
    out = []
    try:
        names = sorted(os.listdir(MOD_PENDING))
    except OSError:
        return out
    for nm in names:
        p = os.path.join(MOD_PENDING, nm)
        if os.path.isdir(p):
            cf = os.path.join(p, "module.conf")
            if not os.path.isfile(cf):
                continue
            if os.path.isdir(os.path.join(PATCH_DIR, nm)):
                continue                      # 已经搬回 patches.d 了，这条作废
            kv = read_kv(cf)
            size, mtime = 0, 0
            try:
                for root, _dirs, files in os.walk(p):
                    for fn in files:
                        size += os.path.getsize(os.path.join(root, fn))
                mtime = int(os.path.getmtime(p))
            except OSError:
                pass
            out.append({"name": nm, "path": p, "builtin": False, "ext": True,
                        "pinned": _is_pinned_name(nm),
                        "size": size, "mtime": mtime, "kind": "patchmod",
                        "title": kv.get("TITLE", nm),
                        "version": kv.get("MODULE_VER", "")})
            continue
        if not nm.endswith(".run") or not os.path.isfile(p):
            continue
        if os.path.isfile(os.path.join(SHARE_SCRIPTS, nm)) or \
                os.path.isfile(os.path.join(SCRIPTS_DIR, nm)):
            continue                          # 又放回清单了，别再重复列
        out.append({"name": nm, "path": p, "builtin": False, "ext": True,
                    "pinned": _is_pinned_name(nm),
                    "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p)),
                    "kind": "module", "title": _strip_tail_ver(nm[:-4]),
                    "version": s2pkg_ver(p)})
    return _dedupe_pending(out) if store else out


def _archive_pending(path, name):
    """把待安装区里多余的那份（旧壳/重复）收进已装区存档 —— 不真删。"""
    try:
        os.makedirs(MOD_INSTALLED, exist_ok=True)
        dst = os.path.join(MOD_INSTALLED, name)
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(str(path), dst)
        return True
    except (OSError, shutil.Error):
        return False




def _pending_rank(it):
    """同名的几份里谁该留下：模块整体 > 安装包；同形态看版本谁新。"""
    return (2 if it.get("kind") == "patchmod" else 1, _ver_tuple(it.get("version")))


def _list_installer_index():
    """清单里现有的 .run：规范化名 → (文件名, 版本)。

    用来判断"待安装区那份其实清单里也有"，别让同一份安装包两处同时出现。
    """
    idx = {}
    for d in (SCRIPTS_DIR, SHARE_SCRIPTS):
        if not d or not os.path.isdir(d):
            continue
        for f in sorted(glob.glob(os.path.join(d, "*.run"))):
            nm = os.path.basename(f)
            if nm in BUILTIN_SCRIPT_NAMES:
                continue
            n = _norm_mod_name(nm)
            if n:
                idx.setdefault(n, (nm, s2pkg_ver(f)))
    return idx


def _dedupe_pending(items):
    """待安装区里同一个模块只留一条。

    真机上出现过「关机setmac守卫.run」和「关机setmac守卫-6.2.0.run」两份旧壳并排变成
    两条 📦 待安装（名字只差个尾版本）。这里按"标题去空格、去尾版本"归并：
    谁更像本体谁留下（模块整体 > 安装包，同形态比版本），其余收进已装区存档；
    要是这个模块其实已经装回来了（patches.d 里有），也一并收走。
    """
    installed = _module_title_index(include_pending=False)
    list_idx = _list_installer_index()
    kept = {}
    final = []
    for it in items:
        key = _norm_mod_name(it.get("title") or it.get("name"))
        if not key:
            final.append(it)
            continue
        if key in installed and it.get("kind") != "patchmod":
            if _archive_pending(it["path"], it["name"]):
                continue                      # 模块已装回来，这个旧壳收进存档
        if it.get("kind") == "module":
            li = list_idx.get(key)
            if li and _ver_tuple(it.get("version")) <= _ver_tuple(li[1]):
                if _archive_pending(it["path"], it["name"]):
                    continue                  # 清单里还摆着同一份（或更新）的安装包，这条多余
        if key in kept:
            cur = kept[key]
            if _pending_rank(it) > _pending_rank(cur):
                if _archive_pending(cur["path"], cur["name"]):
                    final[final.index(cur)] = it
                    kept[key] = it
                # 存档失败就两份都留着，不制造"看不见但还占地方"的幽灵
            else:
                _archive_pending(it["path"], it["name"])
            continue
        kept[key] = it
        final.append(it)
    return final


def mod_state_snapshot():
    """当前"在位"的模块集合：自定义模块 id + 卡片位目录名。

    用来判断一次 .run 安装到底有没有落位 —— 有些安装器收尾语句的返回码不是 0，
    只看 rc 会把"其实装好了"误判成失败，安装包就一直赖在清单里。
    """
    ids = set()
    try:
        ids |= set("mod:" + x["id"] for x in scan_patch_modules())
    except Exception:                     # noqa
        pass
    try:
        for n in os.listdir(CARDS_LIVE):
            if os.path.isdir(os.path.join(CARDS_LIVE, n)):
                ids.add("card:" + n)
    except OSError:
        pass
    return ids


def park_installed(path):
    """把外置 .run 安装包搬进「已装」区存档。

    0.0.7.64 起安装成功后**不再自动调用**：安装包留在脚本清单里标「已安装」，
    只有用户手动删除才会进回收站。本函数保留作低层搬运工具（把 .run 从外置
    脚本区移到 MOD_INSTALLED），仅处理外置 .run；内置脚本和 .sh 不动。
    """
    nm = os.path.basename(str(path or ""))
    if not nm.endswith(".run") or nm in BUILTIN_SCRIPT_NAMES:
        return False, ""
    src = os.path.abspath(path)
    for d in (SCRIPTS_DIR, SHARE_SCRIPTS):
        if d and os.path.dirname(src) == os.path.abspath(d):
            break
    else:
        return False, ""                      # 隔离区/别处的文件不归这里管
    try:
        os.makedirs(MOD_INSTALLED, exist_ok=True)
        dst = os.path.join(MOD_INSTALLED, nm)
        if os.path.exists(dst):
            os.remove(dst)          # 同名旧副本（重装同一个包）先清掉，免得 move 闹别扭
        # 外置脚本区在 /vol1（数据卷）、已装区在 /var/lib（系统卷），os.replace 跨
        # 挂载点必报 EXDEV；shutil.move 同盘走 rename、跨盘自动 copy2 + unlink。
        shutil.move(src, dst)
    except (OSError, shutil.Error) as e:
        return False, "搬到已装区失败：%s（安装包先留在清单，可稍后右键再处理）" % e
    return True, "%s 已归入「已装」，清单里自动移走" % nm


def park_pending(src):
    """把清单里的安装包（或已装模块目录）整体搬进待安装区 —— 不真删。

    清单里删掉的 .run、自定义模块区删掉的模块目录，都走这一条：
    文件/目录原样留着，清单里变成 📦 待安装，右键「装回」或「丢弃」。
    """
    if not os.path.exists(src):
        return False, "文件不存在：%s" % src
    try:
        os.makedirs(MOD_PENDING, exist_ok=True)
        dst = os.path.join(MOD_PENDING, os.path.basename(src))
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(src, dst)
    except OSError as e:
        return False, "移到待安装区失败：%s" % e
    return True, "已移入待安装区：%s（右键可「装回」或「丢弃」）" % os.path.basename(src)


def restore_pending(name, kind="module"):
    """把待安装条目装回去。

    module   → 安装包放回外置脚本区（清单里变回 🧩，点一下才装，不会偷偷执行）
    patchmod → 模块目录整体搬回 patches.d，再跑该模块自己的 ENABLE 序列把服务装回来
    """
    name = _mod_basename(name)
    p = os.path.join(MOD_PENDING, name)
    if not os.path.exists(p):
        return False, "待安装区里没有 %s" % name
    if os.path.isdir(p):
        if os.path.isdir(os.path.join(PATCH_DIR, name)):
            return False, "patches.d 里已经有 %s 了，先删掉它再装回" % name
        os.makedirs(PATCH_DIR, exist_ok=True)
        dst = os.path.join(PATCH_DIR, name)
        shutil.move(p, dst)
        m = next((x for x in scan_patch_modules() if x["id"] == name), None)
        if not m:
            return True, "已搬回 %s（模块未通过校验，未自动启用）" % dst
        title = m.get("title") or name
        if not m.get("enable"):
            return True, "已搬回并登记：%s（该模块没声明启用序列）" % title
        ok, msg = op_patch({"id": name, "action": "apply"})
        if ok:
            return True, "已装回并启用：%s" % title
        return False, "已搬回但启用失败：%s" % msg
    base = SHARE_SCRIPTS or SCRIPTS_DIR
    if not base:
        return False, "找不到外置脚本区，%s 留在待安装区" % name
    os.makedirs(base, exist_ok=True)
    dst = os.path.join(base, name)
    if os.path.exists(dst):
        return False, "清单里已有同名文件：%s" % name
    try:
        shutil.move(p, dst)      # 待安装区在 /var/lib、脚本区在 /vol1，跨盘只能 move
    except (OSError, shutil.Error) as e:
        return False, "放回清单失败：%s" % e
    return True, "已放回清单：%s（左键运行即安装）" % name


def discard_pending(name):
    """丢弃待安装区里的条目 —— 只有用户明确要丢才真删。"""
    name = _mod_basename(name)
    if _is_pinned_name(name):
        return False, "随包内置脚本不可丢弃：%s" % name
    p = os.path.join(MOD_PENDING, name)
    if not os.path.exists(p):
        return False, "待安装区里没有 %s" % name
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except OSError as e:
        return False, "丢弃失败：%s" % e
    return True, "已丢弃 %s" % name


def installed_items():
    """回收站内容：已装区里的历史归档安装包 / 模块整体。

    0.0.7.64 起安装成功不再自动收走（安装包留在清单标「已安装」），这里只剩
    旧版本留下的历史归档与待安装区去重存档；能还原、也能真删。
    """
    out = []
    try:
        names = sorted(os.listdir(MOD_INSTALLED))
    except OSError:
        return out
    for nm in names:
        p = os.path.join(MOD_INSTALLED, nm)
        if os.path.isdir(p):
            cf = os.path.join(p, "module.conf")
            if not os.path.isfile(cf):
                continue
            kv = read_kv(cf)
            size = 0
            try:
                for root, _dirs, files in os.walk(p):
                    for fn in files:
                        size += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
            out.append({"name": nm, "kind": "patchmod",
                        "title": kv.get("TITLE", nm),
                        "version": kv.get("MODULE_VER", ""),
                        "size": size, "mtime": int(os.path.getmtime(p))})
            continue
        if not nm.endswith(".run") or not os.path.isfile(p):
            continue
        out.append({"name": nm, "kind": "module",
                    "title": _strip_tail_ver(nm[:-4]),
                    "version": s2pkg_ver(p),
                    "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p))})
    return sorted(out, key=lambda x: -x.get("mtime", 0))


def restore_installed(name):
    """从回收站还原：先搬回待安装区，再走待安装区那套装回逻辑。

    .run → 放回清单（变回 🧩，左键才装，不偷偷跑）
    模块整体 → 搬回 patches.d 并重新启用
    """
    name = _mod_basename(name)
    p = os.path.join(MOD_INSTALLED, name)
    if not os.path.exists(p):
        return False, "回收站里没有 %s" % name
    try:
        os.makedirs(MOD_PENDING, exist_ok=True)
        dst = os.path.join(MOD_PENDING, name)
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(p, dst)              # 系统卷内部，但模块目录可能是目录，move 稳
    except (OSError, shutil.Error) as e:
        return False, "从回收站搬回失败：%s" % e
    return restore_pending(name, "patchmod" if os.path.isdir(dst) else "module")


def discard_installed(name):
    """回收站单项真删 —— 只有用户明确点了才删。"""
    name = _mod_basename(name)
    p = os.path.join(MOD_INSTALLED, name)
    if not os.path.exists(p):
        return False, "回收站里没有 %s" % name
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except OSError as e:
        return False, "删除失败：%s" % e
    return True, "已彻底删除 %s" % name


# ---------------- 脚本回收站（用户主动删掉的 .sh / .run）----------------
# 0.0.7.42：脚本窗口里点「删除」不再 os.remove —— .sh / .run 一律先搬到这里，
# 回收站里可还原、可彻底删除。与 MOD_INSTALLED（装完自动收走）分开存：
# 两者同名文件不会互相覆盖，界面也能按来源区分。
SCRIPT_TRASH_INDEX = os.path.join(SCRIPT_TRASH, ".index.json")


def _script_trash_index():
    """回收站索引：stored 名 → {name: 原名, origin: 原目录, mtime}。

    索引文件坏了就当作空，回收站里的文件由 script_trash_items() 自动认领，
    不会因为一个 json 坏掉就把用户删掉的文件变成看不见的幽灵。
    """
    try:
        with open(SCRIPT_TRASH_INDEX, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def _save_script_trash_index(idx):
    os.makedirs(SCRIPT_TRASH, exist_ok=True)
    _atomic_write(SCRIPT_TRASH_INDEX, json.dumps(idx, ensure_ascii=False, indent=2))


def _is_heal_pkg_name(nm):
    """自愈包安装包判定：S2自愈包-*.run（版本号可升级，按前缀 + .run 认）。

    兼容回收站里的改名副本 name-2.run / name-3.run：先把结尾的 -N 去掉再判。
    """
    base = os.path.basename(str(nm or ""))
    stem, ext = os.path.splitext(base)
    if ext.lower() != ".run":
        return False
    return re.sub(r"-\d+$", "", stem).startswith("S2自愈包")


def _prune_old_heal_pkgs(idx, keep=None):
    """回收站只保留最后删除的一份自愈包，其余旧副本真删。

    keep 指定本次新删的那份（一定是最新的）；没有 keep 时按索引 mtime
    （删除时刻）取最新那份。返回被清掉的 stored 名列表。
    """
    heal = []
    for stored, meta in idx.items():
        if not isinstance(meta, dict):
            continue
        orig = str(meta.get("name") or stored)
        if not _is_heal_pkg_name(orig) and not _is_heal_pkg_name(stored):
            continue
        heal.append((stored, int(meta.get("mtime") or 0)))
    if len(heal) <= 1:
        return []
    names = {n for n, _ in heal}
    keeper = keep if keep in names else max(heal, key=lambda x: x[1])[0]
    removed = []
    for stored, _ in heal:
        if stored == keeper:
            continue
        p = os.path.join(SCRIPT_TRASH, stored)
        if not os.path.isfile(p):
            idx.pop(stored, None)
            continue
        try:
            os.remove(p)
        except OSError:
            continue  # 删不掉就先别动索引，留着下次再清
        idx.pop(stored, None)
        removed.append(stored)
    return removed


def trash_script(src):
    """用户主动删除脚本/安装包：整体搬进回收站，不直接删。

    同名文件可以反复删：回收站里第二份自动改名 name-2.sh，索引记着原名和
    原目录，还原时按原样放回去，不会覆盖脚本区现有文件。
    唯一例外是「自愈包」：它只是可重新下载的安装包，反复删没意义，回收站
    只保留最后删除的那一份，旧副本自动真删，不让界面堆出三条同名条目。
    """
    nm = os.path.basename(str(src or ""))
    if not nm.lower().endswith((".sh", ".run")):
        return False, "只有 .sh / .run 能移入回收站"
    if not os.path.isfile(src):
        return False, "文件不存在：%s" % nm
    origin = os.path.abspath(os.path.dirname(src))
    idx = _script_trash_index()
    stem, ext = os.path.splitext(nm)
    stored, n = nm, 2
    while os.path.exists(os.path.join(SCRIPT_TRASH, stored)) or stored in idx:
        stored = "%s-%d%s" % (stem, n, ext)
        n += 1
    removed = []
    try:
        os.makedirs(SCRIPT_TRASH, exist_ok=True)
        shutil.move(src, os.path.join(SCRIPT_TRASH, stored))
        idx[stored] = {"name": nm, "origin": origin, "mtime": int(time.time())}
        if _is_heal_pkg_name(nm):
            # 只留最后删除的这一份；之前攒下的旧副本真删掉
            removed = _prune_old_heal_pkgs(idx, keep=stored)
        _save_script_trash_index(idx)
    except (OSError, shutil.Error) as e:
        return False, "移入回收站失败：%s" % e
    msg = "已移入回收站：%s（可在回收站还原或彻底删除）" % nm
    if removed:
        msg += "；已自动清理 %d 份旧自愈包" % len(removed)
    return True, msg


def script_trash_items():
    """回收站里用户删掉的 .sh / .run，条目形状与 installed_items() 对齐。"""
    out = []
    idx = _script_trash_index()
    dirty = False
    try:
        names = sorted(os.listdir(SCRIPT_TRASH))
    except OSError:
        return out
    for nm in names:
        if nm.startswith(".") or not nm.lower().endswith((".sh", ".run")):
            continue
        p = os.path.join(SCRIPT_TRASH, nm)
        if not os.path.isfile(p):
            continue
        try:
            size = os.path.getsize(p)
            mtime = int(os.path.getmtime(p))
        except OSError:
            continue
        meta = idx.get(nm)
        if not isinstance(meta, dict):
            # 索引写失败时留下的孤儿文件：按默认脚本区认领，不让它变成幽灵。
            meta = {"name": nm, "origin": SHARE_SCRIPTS or SCRIPTS_DIR,
                    "mtime": mtime}
            idx[nm] = meta
            dirty = True
        out.append({"name": nm, "title": str(meta.get("name") or nm),
                    "kind": "script", "ext": os.path.splitext(nm)[1].lower(),
                    "origin": str(meta.get("origin") or ""), "path": p,
                    "size": size, "mtime": mtime})
    for nm in list(idx):
        if not os.path.isfile(os.path.join(SCRIPT_TRASH, nm)):
            idx.pop(nm, None)
            dirty = True
    # 自愈包只允许留最后删除的一份：这里顺手清掉历史遗留的旧副本
    # （例如升级前 trash_script 还没做清理时攒下的 name-2/-3），界面不再堆叠。
    pruned = _prune_old_heal_pkgs(idx)
    if pruned:
        gone = set(pruned)
        out = [i for i in out if i["name"] not in gone]
        dirty = True
    if dirty:
        try:
            _save_script_trash_index(idx)
        except OSError:
            pass
    return sorted(out, key=lambda x: -x.get("mtime", 0))


def all_trash_items():
    """界面回收站：装完自动收走的 + 用户主动删掉的，按时间倒序合并。"""
    return sorted(installed_items() + script_trash_items(),
                  key=lambda x: -x.get("mtime", 0))


def restore_script_trash(name):
    """把用户删掉的脚本放回原目录；原目录没了就回脚本区。"""
    name = _mod_basename(name)
    p = os.path.join(SCRIPT_TRASH, name)
    if not os.path.isfile(p):
        return False, "回收站里没有 %s" % name
    meta = _script_trash_index().get(name) or {}
    orig = str(meta.get("name") or name)
    origin = str(meta.get("origin") or "")
    dst_dir = origin if origin and os.path.isdir(origin) else (SHARE_SCRIPTS or SCRIPTS_DIR)
    if not dst_dir:
        return False, "找不到原脚本目录，%s 留在回收站" % name
    dst = os.path.join(dst_dir, orig)
    if os.path.exists(dst):
        return False, "脚本区已有同名文件：%s" % orig
    try:
        os.makedirs(dst_dir, exist_ok=True)
        shutil.move(p, dst)
        idx = _script_trash_index()
        idx.pop(name, None)
        _save_script_trash_index(idx)
    except (OSError, shutil.Error) as e:
        return False, "还原失败：%s" % e
    return True, "已还原到脚本区：%s" % orig


def discard_script_trash(name):
    """回收站里单项真删 —— 只有用户明确点了才删。"""
    name = _mod_basename(name)
    p = os.path.join(SCRIPT_TRASH, name)
    if not os.path.isfile(p):
        return False, "回收站里没有 %s" % name
    try:
        os.remove(p)
        idx = _script_trash_index()
        idx.pop(name, None)
        _save_script_trash_index(idx)
    except OSError as e:
        return False, "删除失败：%s" % e
    return True, "已彻底删除 %s" % name


def _restore_trash_any(name, kind=""):
    return restore_script_trash(name) if kind == "script" else restore_installed(name)


def _discard_trash_any(name, kind=""):
    return discard_script_trash(name) if kind == "script" else discard_installed(name)


def _installed_bulk(fn, verb, items=None):
    """回收站整批操作：逐条跑，成功失败都数清，别一句"完成"盖住半失败。"""
    items = items if items is not None else all_trash_items()
    if not items:
        return True, "回收站是空的，没什么可%s" % verb
    done, fail = 0, []
    for it in items:
        ok, msg = fn(it["name"], it.get("kind", ""))
        if ok:
            done += 1
        else:
            fail.append(msg)
    if not fail:
        return True, "已%s %d 项" % (verb, done)
    head = "已%s %d 项，%d 项没成：%s" % (verb, done, len(fail), fail[0])
    if len(fail) > 1:
        head += "（其余同类原因，逐条处理即可）"
    return done > 0, head


def restore_all_installed():
    return _installed_bulk(_restore_trash_any, "还原")


def discard_all_installed():
    return _installed_bulk(_discard_trash_any, "清空")


_MOD_TAIL_VER = re.compile(r"[-\s]v?\d+(\.\d+){1,3}$")


def _strip_tail_ver(s):
    """文件名去掉尾版本再当标题用：关机setmac守卫-6.2.0 → 关机setmac守卫。

    版本号单独在条目里显示（v6.2.0），标题里再来一遍就成了"……-6.2.0（待安装） v6.2.0"。
    """
    s = str(s or "").strip()
    s = _MOD_TAIL_VER.sub("", s)
    return re.sub(r"[\s_\-·]+$", "", s).strip() or str(s or "")


def _norm_mod_name(s):
    """安装包文件名 / 模块标题 → 可比的名字：去后缀、去"-6.2.0"这类尾版本、去空格符号。"""
    s = str(s or "").strip()
    s = re.sub(r"\.(run|sh)$", "", s, flags=re.I)
    s = _MOD_TAIL_VER.sub("", s)
    return re.sub(r"[\s_\-·]+", "", s).lower()


def _module_title_index(include_pending=True):
    """"这个模块现在在哪、什么版本"：规范化标题/ID → MODULE_VER。

    已装的（patches.d）和待在待安装区的都算 —— 后者说明本体已经被用户移出去了，
    清单里那个安装包就是它的旧壳，不该再单独列一条。
    include_pending=False 时只看已装区：待安装区去重用这个参数，否则会绕回自己。
    """
    idx = {}
    try:
        for m in scan_patch_modules():
            ver = m.get("module_ver") or ""
            for key in (m.get("title"), m.get("id")):
                n = _norm_mod_name(key)
                if n:
                    idx[n] = ver
    except Exception:                     # noqa
        pass
    if include_pending:
        try:
            for it in pending_module_items():
                if it.get("kind") != "patchmod":
                    continue
                ver = it.get("version") or ""
                for key in (it.get("title"), it.get("name")):
                    n = _norm_mod_name(key)
                    if n:
                        idx.setdefault(n, ver)
        except Exception:                 # noqa
            pass
    return idx


def list_scripts():
    out = []
    seen = set()
    try:
        _restore_pinned_scripts()   # 随包固化脚本缺失时先补回（不可删除的兜底）
    except Exception:
        pass
    # 0.0.7.64：不再在列清单前把已装过的 .run 自动收进已装区 —— 安装成功的脚本 /
    # 安装包留在清单里显示「已安装」，只有用户手动删除才会进回收站。
    for d in [SCRIPTS_DIR, SHARE_SCRIPTS]:
        if not d or not os.path.isdir(d):
            continue
        for pat in ("*.sh", "*.run"):   # .run = 单文件自解压安装包（模块热插拔入口）
            for f in sorted(glob.glob(os.path.join(d, pat))):
                nm = os.path.basename(f)
                if nm in seen:          # 同名以内置区优先，不重复列
                    continue
                seen.add(nm)
                item = {"name": nm, "path": f,
                        "builtin": nm in BUILTIN_SCRIPT_NAMES,
                        "pinned": _is_pinned_name(nm),
                        "install_state": _script_install_state(nm, f),
                        "ext": d != SCRIPTS_DIR,
                        "size": os.path.getsize(f),
                        "mtime": int(os.path.getmtime(f))}
                if item["ext"] and nm.endswith(".run"):
                    # 清单里这份 / 随包那份 / 已装那份的版本，据此标「⬆ 有新版」：
                    # 已装更旧、随包更新 —— 左键运行（或装回后再运行）就是升级。
                    item["local_ver"] = s2pkg_ver(f)
                    item["pkg_ver"] = s2pkg_ver(os.path.join(PKG_MODULES, nm))
                    _found, iv = _module_installed_info(nm)
                    item["installed_ver"] = iv or installed_module_ver(nm)
                    best = item["pkg_ver"] or item["local_ver"]
                    ref = item["installed_ver"] or item["local_ver"]
                    item["newer"] = bool(best) and s2ver_cmp(best, ref) > 0
                out.append(item)
    # 待安装区：被移除的卡片模块、被删的 .run 安装包、被删的补丁模块整体，
    # 统统按清单条目返回，等用户点一下装回来。放在最后，不改内置判定。
    out.extend(pending_card_items())
    for it in pending_module_items():
        if it["name"] in seen:      # 同名安装包已在清单里，优先那份
            continue
        seen.add(it["name"])
        out.append(it)
    return out


def heal_pkg_paths():
    """自愈包安装包可能出现的位置（脚本窗口三态全口径）。

    0.0.7.1：0.0.7.0 只查 SCRIPTS_DIR，但脚本窗口「跑成功就收进已装区」——
    server.py 的 run 流程会调 park_installed() 把 .run 从外置脚本区搬到
    MOD_INSTALLED。结果用户一旦装了自愈包（正是要展示记录的场景），包就不在
    SCRIPTS_DIR 了，present 变 False，记录反而消失。这里把三态位置全查一遍
    （0.0.7.64 起装完不再自动搬走，四处里的 MOD_INSTALLED 只兜底旧版本归档）：
      未装：外置脚本区 SCRIPTS_DIR / SHARE_SCRIPTS
      已装：MOD_INSTALLED（旧版本 park_installed 的落点）
      待装：MOD_PENDING（清单里删过、等装回）
    """
    return [os.path.join(d, HEAL_PKG_NAME)
            for d in (SCRIPTS_DIR, SHARE_SCRIPTS, MOD_INSTALLED, MOD_PENDING) if d]


def heal_pkg_path():
    """返回自愈包安装包实际所在的路径；四处都没有时返回 ''。"""
    for p in heal_pkg_paths():
        if os.path.isfile(p):
            return p
    return ""


def heal_record():
    """S2 自愈包的安装记录（0.0.7.0 / 0.0.7.1 修判据，0.0.7.4 收紧显示时机）。

    type=patch 的单文件包，走脚本窗口体系，不进 patches.d 模块体系；
    这里只给「自定义模块」卡片提供一条只读展示记录：
      present  - 记录是否该显示（必须「已安装」且安装包本体还在；未运行不显示）
      installed - 系统是否已装（包自己写的 install.state 存在即装过）
      version  - install.state 里 VER= 行记下的安装版本
    判据全部只读，不执行自愈包、不碰 DTB / fnEnv / install.state。
    """
    pkg = heal_pkg_path()
    installed = os.path.isfile(HEAL_STATE)
    ver = ""
    if installed:
        try:
            with open(HEAL_STATE, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("VER="):
                        ver = line.split("=", 1)[1].strip()
                        break
        except OSError:
            pass
    return {
        "name": HEAL_PKG_NAME,
        # 0.0.7.4：只填「present」会让脚本窗口里还没运行的安装包也出现在自定义模块；
        # 记录必须等真正跑过（install.state 存在）才显示。删除记录删掉 pkg 后仍隐藏。
        "present": bool(pkg) and installed,
        "installed": installed,
        "version": ver,
        "path": pkg,
    }


# ---------------- 各 op 实现 ----------------
def op_status(params):
    return True, collect_status()


def op_sensor(params):
    """0.0.2.9 把实时传感器采集纳入 OPS 分发：root 直连与 agent 代理都能走
    统一的 try/except 兜底并正确提权，不再由 server 裸调 collect_sensor。"""
    return True, collect_sensor()


def op_set_power_led(params):
    # 电源灯自 1.4.0 起由 s2hw-daemon 按 /sys/class/leds 的 power:* 标签驱动，统一用 set_led_override 控制。
    # 保留函数以便旧版前端/CLI 调用时得到明确提示（未注册进 OPS）。
    return False, "电源灯由 s2hw-daemon 接管；全灭/恢复请用「灯光覆盖」(set_led_override)"


def op_set_led_override(params):
    """手动覆盖：power=auto|off|restore；sata=auto|orange|off|restore。
    off=强制全灭，orange=盘休眠时橙色常亮（醒着照旧绿闪），优先级最高（固件守护每节拍重读本配置）
    restore=还原系统原生（守护写回出厂态后不再干预；这是新装的默认值）。
    开机闪 / 关机闪是系统级指示，由永久层负责，不在这个卡片里。"""
    updates = {}
    power = params.get("power")
    sata = params.get("sata")
    if power in ("auto", "off", "restore"):
        updates["POWER_LED"] = power
    if sata in ("auto", "breathe"):
        # auto / breathe 与 restore 是同一个行为（绿交回 ata 读写闪、红灭），
        # 界面只留「系统原生（原色）」一项，所以统一存 restore：
        # 不再每拍纠偏，写一次就放手。老前端 / 老配置里的 auto 也落到这一档。
        updates["SATA_LED"] = "restore"
    elif sata in ("off", "orange", "restore"):
        updates["SATA_LED"] = sata
    if not updates:
        return False, "参数应为 power=auto|off|restore，sata=auto|orange|off|restore"
    write_kv(LED_OVERRIDE_CONF, updates,
             header="# S2硬件控制台 灯光手动覆盖（off=全灭优先级最高，orange=盘休眠时橙色常亮，auto=自动，restore=还原原生）")
    msg = []
    if "POWER_LED" in updates:
        v = updates["POWER_LED"]
        power_txt = {
            "off": "全灭",
            "auto": "网络状态自动",
            "restore": "还原 fnOS 原生（守护不再干预这支灯）",
        }[v]
        msg.append("电源灯=%s（%s）" % (v, power_txt))
    if "SATA_LED" in updates:
        v = updates["SATA_LED"]
        if v == "off":
            state_txt = "强制全灭"
        elif v == "orange":
            state_txt = "橙色常亮（盘休眠时：红灯常亮 + 绿灯半亮；醒着照旧绿闪）"
        elif v == "restore":
            state_txt = "系统原生（绿=ata 读写闪、红=灭；守护写一次后彻底放手）"
        else:
            state_txt = "有盘绿灯自动"
        msg.append("硬盘灯=%s（%s）" % (v, state_txt))
    return True, "已保存：" + "，".join(msg) + "（s2hw-daemon 每拍重读本文件，4 秒内生效）"


def op_set_fan(params):
    """三预置温控策略：quiet / performance / custom。

    ＊不写任何厂商驱动 conf，也不重启厂商 fan-control / fan-policy。

    守护每 4 秒按实际 pwm1 回读纠偏；CPU 到内核 passive trip（读 trip_point_*_temp）
    时守护自己给 100%，不去写 cooling_device，也不存在「让位」。

    params:
      tempProfile: quiet|performance|custom
      hdd: {t1,t2,t3,t4,d2,d3}  硬盘路 4 锚点温度(℃) + 中间两锚点转速(%)
      cpu: {t1,t2,t3,t4,d2,d3}  CPU 路同上
      D1=30% 起转、D4=100% 全速固定，不落盘。
    """
    profile = (params.get("tempProfile") or "custom").strip().lower()
    if profile not in ("quiet", "performance", "custom"):
        return False, "tempProfile 只能是 quiet / performance / custom"
    hdd = params.get("hdd") or {}
    cpu = params.get("cpu") or {}

    def _i(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    # ---- 解析锚点，给默认值（与 fan-curve 卡「安静」预设、守护默认值三处一致）----
    h_t1 = _i(hdd.get("t1"), 42); h_t2 = _i(hdd.get("t2"), 48)
    h_t3 = _i(hdd.get("t3"), 52); h_t4 = _i(hdd.get("t4"), 55)
    h_d2 = _i(hdd.get("d2"), 30); h_d3 = _i(hdd.get("d3"), 70)
    c_t1 = _i(cpu.get("t1"), 60); c_t2 = _i(cpu.get("t2"), 65)
    c_t3 = _i(cpu.get("t3"), 72); c_t4 = _i(cpu.get("t4"), 80)
    c_d2 = _i(cpu.get("d2"), 30); c_d3 = _i(cpu.get("d3"), 70)

    # ---- 校验（与前端一致）----
    errs = []
    if h_t1 < 30: errs.append("硬盘 T1 不能低于 30℃")
    if h_t2 <= h_t1: errs.append("硬盘 T2 必须大于 T1")
    if h_t3 <= h_t2: errs.append("硬盘 T3 必须大于 T2")
    if h_t4 <= h_t3 or h_t4 > 55: errs.append("硬盘 T4 必须大于 T3 且 ≤ 55℃")
    if c_t1 < 40: errs.append("CPU T1 不能低于 40℃")
    if c_t2 <= c_t1: errs.append("CPU T2 必须大于 T1")
    if c_t3 <= c_t2: errs.append("CPU T3 必须大于 T2")
    if c_t4 <= c_t3 or c_t4 > 80: errs.append("CPU T4 必须大于 T3 且 ≤ 80℃")
    if not (30 <= h_d2 <= 100): errs.append("硬盘 T2 转速须在 30-100%")
    if h_d3 < h_d2 or h_d3 > 100: errs.append("硬盘 T3 转速必须 ≥ T2")
    if not (30 <= c_d2 <= 100): errs.append("CPU T2 转速须在 30-100%")
    if c_d3 < c_d2 or c_d3 > 100: errs.append("CPU T3 转速必须 ≥ T2")
    if errs:
        return False, "；".join(errs)

    if not fan_hwmon():
        return (False, "未找到 pwm-fan（/sys/class/hwmon 下没有 pwm1），"
                       "风扇曲线无处执行；请确认 DTB 的 pwm-fan 节点已生效")

    updates = {
        "POLICY": "curve", "MODE": "auto", "TEMP_PROFILE": profile, "FAN_UI_MODE": profile,
        "HDD_T1": h_t1, "HDD_T2": h_t2, "HDD_T3": h_t3, "HDD_T4": h_t4,
        "HDD_D2": h_d2, "HDD_D3": h_d3,
        "CPU_T1": c_t1, "CPU_T2": c_t2, "CPU_T3": c_t3, "CPU_T4": c_t4,
        "CPU_D2": c_d2, "CPU_D3": c_d3,
    }
    write_kv(FAN_CONF, {k: str(v) for k, v in updates.items()},
             header="# 风扇曲线锚点（控制台/卡片写入；s2hw-daemon 每拍读取）")

    profile_cn = {"quiet": "节能/安静", "performance": "性能", "custom": "自定义"}[profile]
    return True, ("风扇策略已切换为 %s，曲线写入 %s；s2hw-daemon 下一拍（≤4 秒）按新曲线调速"
                  % (profile_cn, FAN_CONF))


def op_set_beep(params):
    """蜂鸣器设置：beep_ms 管时长；BEEP_PROMPT 是开机 / 关机两声进程提示音的
    总开关（用户口径：要关就一起关，不存在一个开一个关）。报警类蜂鸣不读这个键。"""
    ms = max(BEEP_MS_MIN, min(BEEP_MS_MAX,
                             safe_int(params.get("ms", DEFAULT_BEEP_MS), DEFAULT_BEEP_MS)))
    conf = load_app_conf(APP_BEEP_CONF)
    conf["beep_ms"] = ms

    cur = conf.get("BEEP_PROMPT", None)
    if cur is None:                       # 兼容 1.4.4 的两个旧键
        cur = conf.get("BEEP_BOOT", 1)
    v = params.get("enable", None)
    en = int(cur) if v is None else (1 if str(v).strip().lower() in ("1", "true", "on", "yes") else 0)
    conf["BEEP_PROMPT"] = en
    for k in ("BEEP_BOOT", "BEEP_SHUTDOWN", "boot_beep"):
        conf.pop(k, None)
    save_app_conf(APP_BEEP_CONF, conf)
    return True, ("已保存：提示音 %s（开机、关机各一声），时长 %d ms。"
                  "注意：本应用只写开关与试听，开关机实际发声要靠内置脚本 20-开关机声光特效.sh，"
                  "没装它时这两声不会响。" % ("开" if en else "关", ms))


def op_beep_test(params):
    ms = params.get("ms")
    if ms is None:
        ms = load_app_conf(APP_BEEP_CONF).get("beep_ms", DEFAULT_BEEP_MS)
    ok, msg = beep(ms)
    return ok, msg


def op_service(params):
    name = params.get("name", "")
    action = params.get("action", "restart")
    if name not in HW_SERVICES:
        return False, "不允许操作服务：%s" % name
    if action not in SERVICE_ACTIONS:
        return False, "不允许的服务操作：%s" % action
    # shell=False + 参数数组：service name 与 action 都已被白名单限制，
    # 这里仍不使用 shell，杜绝任何注入可能。
    try:
        p = subprocess.run(["systemctl", action, name], capture_output=True,
                           text=True, timeout=40)
        rc = p.returncode
        out = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[:5]
        out = "\n".join(out)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except OSError as e:
        return False, str(e)
    return rc == 0, out or ("%s %s 完成" % (action, name))


def op_logs(params):
    name = params.get("name", "app")
    paths = {
        "fan": "/var/log/s2hw-daemon.log",      # 灯 + 风扇守护的同一份日志
        "led": "/var/log/s2hw-daemon.log",
        "app": os.path.join(VAR_DIR, "server.log"),
    }
    p = paths.get(name, "")
    if not p or not os.path.exists(p):
        return True, {"lines": ["(暂无日志) %s" % (p or name)]}
    n = safe_int(params.get("n", 120), 120)
    if n <= 0:  # 0.0.3.1 [-0:] 等价于 [0:]，会回传全部日志，负数语义同样错乱
        return True, {"lines": []}
    with open(p, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.read().splitlines()[-n:]
    return True, {"lines": lines}


# ---------------- 原生默认 / 交还 / 一键推荐 / 全部恢复 ----------------
# 「原生」= DTB 出厂口径，本应用一个字节都不写：
#   电源灯 绿=default-on 常亮、红=灭；盘位灯 绿=ataN（读写才闪）、红=灭；
#   温控 交回内核 thermal（thermal_zone/mode=enabled）或 fnOS 原生风扇服务；
#   蜂鸣器不响；定时开关机不设。
NATIVE_LED = {"POWER_LED": "restore", "SATA_LED": "restore"}
NATIVE_FAN = {"MODE": "native", "POLICY": "native", "TEMP_PROFILE": "native",
              "FAN_UI_MODE": "native"}
NATIVE_BEEP = {"BEEP_PROMPT": 0, "beep_ms": DEFAULT_BEEP_MS}
NATIVE_SCHED = {"ENABLED": "0"}
INIT_MARK = os.path.join(APP_CONF_DIR, ".native-defaults")
RUN_STALE = ("/run/led-boot", "/run/led-shutdown", "/run/led-standby",
             "/run/led-boot.done", "/run/s2-glow-pwm.pid", "/run/led-indicator.pid")


def ensure_native_defaults():
    """首次启用 / 新装时，把**还不存在**的配置文件补成系统原生默认。

    已有文件一个字节都不改：升级、覆盖安装、用户改过的设置全靠这一条保住。
    幂等，可反复调用。
    """
    created = []
    if not os.path.exists(LED_OVERRIDE_CONF):
        write_kv(LED_OVERRIDE_CONF, NATIVE_LED,
                 header="# 灯光覆盖（新装默认 restore = 交还 DTB 原生；用户改过才会变）")
        created.append(LED_OVERRIDE_CONF)
    if not os.path.exists(FAN_CONF):
        write_kv(FAN_CONF, NATIVE_FAN,
                 header="# 风扇策略（新装默认 native = 交回系统；曲线锚点由界面/卡片写入）")
        created.append(FAN_CONF)
    if not os.path.exists(APP_BEEP_CONF):
        save_app_conf(APP_BEEP_CONF, dict(NATIVE_BEEP))
        created.append(APP_BEEP_CONF)
    if not os.path.exists(APP_SCHED_CONF):
        write_kv(APP_SCHED_CONF, NATIVE_SCHED, header="# 定时开关机（新装默认 关）")
        created.append(APP_SCHED_CONF)
    # 等价归一：老配置里 SATA_LED=auto / breathe 与 restore 是同一个行为
    # （绿=ata 读写闪、红灭），统一成 restore —— 只有 restore 才会「写一次就放手」，
    # auto 是每拍纠偏，会和内核抢同一支灯。只动这一个等价键，其它键一个字节不改。
    try:
        led = read_kv(LED_OVERRIDE_CONF)
        if _s(led.get("SATA_LED")) in ("auto", "breathe"):
            write_kv(LED_OVERRIDE_CONF, {"SATA_LED": "restore"})
            created.append("SATA_LED:auto→restore")
    except OSError:
        pass
    try:
        if created:
            with open(INIT_MARK, "w", encoding="utf-8") as f:
                f.write("首次写入原生默认：%s\n" % " ".join(created))
    except OSError:
        pass
    return created


def _s(v):
    return "" if v is None else str(v).strip().lower()


def native_flags():
    """每项配置此刻是否等于「系统原生默认」，供界面把被改过的项标橙。"""
    led = read_kv(LED_OVERRIDE_CONF)
    fan = read_fan_conf()
    beepc = load_app_conf(APP_BEEP_CONF)
    sched = read_kv(APP_SCHED_CONF)
    return {
        "power_led": _s(led.get("POWER_LED") or "restore") == "restore",
        # 盘位灯：restore 与旧值 auto / breathe 是同一行为（绿交回 ata、红灭），都算原生
        "sata_led": _s(led.get("SATA_LED") or "restore") in ("restore", "auto", "breathe"),
        "fan": _s(fan.get("MODE") or "native") == "native",
        "beep": _s(beepc.get("BEEP_PROMPT", 0)) in ("0", "false", "off", ""),
        "power_schedule": _s(sched.get("ENABLED", "0")) in ("0", ""),
    }


def _thermal_zone():
    """带 governor 的 thermal_zone：优先 cpu / soc（pwm-fan 绑在它上面）。"""
    cands = []
    for z in sorted(glob.glob(THERMAL_GLOB)):
        if not os.path.exists(os.path.join(z, "mode")):
            continue
        typ = (sysfs_read(os.path.join(z, "type"), "") or "").lower()
        cands.append((0 if ("cpu" in typ or "soc" in typ) else 1, z))
    return sorted(cands)[0][1] if cands else ""


def handback_all(why="应用停用"):
    """不依赖 s2hw-daemon 的兜底交还（守护没装 / 已被删 / 已经挂掉时也成立）。

    风扇：有 pwm-fan 冷却链路 → thermal_zone/mode=enabled；没有 → pwm1_enable=1 + pwm1=255。
    灯：电源绿=default-on、红=灭；盘位绿=ataN（不支持退 disk-activity、再退常亮）、红=灭；
        蜂鸣器 trigger=none + brightness=0。
    另清 /run 指示标记、RTC 闹钟、撤掉定时开关机。幂等，可重复调用。
    """
    done = []
    # 1) 风扇
    hw = fan_hwmon()
    if hw:
        if fan_cooling_cdev():
            z = _thermal_zone()
            if z and sysfs_write(os.path.join(z, "mode"), "enabled"):
                done.append("风扇=内核 thermal 接管(%s)" % os.path.basename(z))
            else:
                done.append("风扇=冷却链路在但 mode 写不进")
        else:
            sysfs_write(os.path.join(hw, "pwm1_enable"), 1)
            sysfs_write(os.path.join(hw, "pwm1"), 255)
            done.append("风扇=无冷却链路，pwm1=255 满速防过热")
    else:
        done.append("风扇=本机无 pwm-fan")

    # 2) 电源灯：绿 default-on 常亮、红灭
    pl = power_leds()
    if pl.get("green"):
        base = os.path.join(LED_DIR, pl["green"])
        sysfs_write(os.path.join(base, "trigger"), "default-on")
        if sysfs_read(os.path.join(base, "trigger"), "").find("[default-on]") < 0:
            sysfs_write(os.path.join(base, "trigger"), "none")
            sysfs_write(os.path.join(base, "brightness"), "1")
        done.append("电源灯绿=常亮")
    if pl.get("red"):
        base = os.path.join(LED_DIR, pl["red"])
        sysfs_write(os.path.join(base, "trigger"), "none")
        sysfs_write(os.path.join(base, "brightness"), "0")
        done.append("电源灯红=灭")

    # 3) 盘位灯：绿 ataN、红灭
    for slot, m in sorted(sata_led_map().items()):
        g, r = m.get("green"), m.get("red")
        if g:
            base = os.path.join(LED_DIR, g)
            trig = "ata%s" % slot
            sysfs_write(os.path.join(base, "trigger"), trig)
            cand = sysfs_read(os.path.join(base, "trigger"), "")
            if ("[%s]" % trig) not in cand:
                sysfs_write(os.path.join(base, "trigger"), "disk-activity")
                if "[disk-activity]" not in sysfs_read(os.path.join(base, "trigger"), ""):
                    sysfs_write(os.path.join(base, "trigger"), "none")
                    sysfs_write(os.path.join(base, "brightness"), "1")
        if r:
            base = os.path.join(LED_DIR, r)
            sysfs_write(os.path.join(base, "trigger"), "none")
            sysfs_write(os.path.join(base, "brightness"), "0")
    done.append("盘位灯=ata 原生")

    # 4) 蜂鸣器归零（beep_test 被打断时它可能停在 1 一直响）
    bz = buzzer_led()
    if bz:
        base = os.path.join(LED_DIR, bz)
        sysfs_write(os.path.join(base, "trigger"), "none")
        sysfs_write(os.path.join(base, "brightness"), "0")
        done.append("蜂鸣器=0")

    # 5) /run 指示标记与残留 pid
    freed = []
    for p in RUN_STALE:
        if os.path.exists(p):
            try:
                os.remove(p)
                freed.append(os.path.basename(p))
            except OSError:
                pass
    if freed:
        done.append("清理标记=%s" % " ".join(freed))

    # 6) RTC 闹钟 + 定时开关机
    if os.path.exists("/sys/class/rtc/rtc0/wakealarm"):
        sysfs_write("/sys/class/rtc/rtc0/wakealarm", "0")
        done.append("RTC 闹钟=清")
    if os.path.exists("/usr/local/sbin/s2-power-schedule.sh"):
        sh("/usr/local/sbin/s2-power-schedule.sh clear 2>&1", timeout=20)
        done.append("定时开关机=撤")
    return True, "交还系统完成（%s）：%s" % (why, "；".join(done))


def op_handback(params):
    """显式交还：停用 / 卸载前调用（幂等）。卸载脚本里还有一份纯 shell 的等价兜底。"""
    return handback_all(params.get("why") or "手动交还")


def op_recommend(params):
    """一键推荐：安静曲线 + 电源灯随网络 + 盘位灯「休眠时亮橙色」+ 提示音关。

    盘位选橙色而不是原生：本机没有 led-set，原生 ataN 只在读写时才闪、空闲全黑，
    多盘机器分不清哪块在睡；橙色让睡下的盘一眼可见，醒着的照旧绿闪。
    推荐值 = 本机实测能用的组合，不覆盖定时开关机（那是用户自己的时间表）。
    """
    ok, msg = op_set_fan({"tempProfile": "quiet"})
    if not ok:
        return False, "推荐失败：%s" % msg
    write_kv(LED_OVERRIDE_CONF, {"POWER_LED": "auto", "SATA_LED": "orange"},
             header="# 灯光覆盖（推荐值：电源随网络、盘位休眠橙）")
    conf = load_app_conf(APP_BEEP_CONF)
    conf["BEEP_PROMPT"] = 0
    conf.setdefault("beep_ms", DEFAULT_BEEP_MS)
    save_app_conf(APP_BEEP_CONF, conf)
    return True, ("已应用推荐：风扇=安静曲线（42/48/52/55 · 60/65/72/80）；"
                  "电源灯=随网络；硬盘灯=休眠时亮橙色；开关机提示音=关。"
                  "定时开关机未动。全部回原生的入口是「全部恢复系统」。")


def op_restore_all(params):
    """全部恢复系统：配置回原生默认 + 立即把硬件交还（风扇/灯/蜂鸣器/标记/RTC）。

    与「一键推荐」的分界：这里是**原生**（灯原色、温控交回系统、提示音关、定时关），
    推荐是**能用的组合**（安静曲线 + 盘位休眠橙）。"""

    write_kv(LED_OVERRIDE_CONF, NATIVE_LED,
             header="# 灯光覆盖（restore = 交还 DTB 原生）")
    write_kv(FAN_CONF, NATIVE_FAN,
             header="# 风扇策略（native = 交回系统）")
    conf = load_app_conf(APP_BEEP_CONF)
    conf["BEEP_PROMPT"] = 0
    conf.setdefault("beep_ms", DEFAULT_BEEP_MS)
    save_app_conf(APP_BEEP_CONF, conf)
    write_kv(APP_SCHED_CONF, NATIVE_SCHED, header="# 定时开关机（关）")
    ok, msg = handback_all("全部恢复系统")
    return ok, "配置已回原生默认；" + msg


def _update_desktop_entry_port(port):
    """同步桌面入口 ui/config 的端口，让 fnOS 桌面图标跟随运行时端口。

    安装 / 升级时 appcenter 会把 `${wizard_port}` 替换成向导端口；之后在页面或
    应用设置里改端口只写 settings.conf，不会回写 ui/config，图标就会留在旧端口。
    这里在改端口时同步改写该 JSON 的 port 字段，保持其它字段不变。
    """
    root = _app_content_root()
    if not root:
        return False, "未找到应用内容目录"
    path = os.path.join(root, "ui", "config")
    if not os.path.isfile(path):
        return False, "桌面入口配置不存在：%s" % path
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        entry = data.get(".url", {}).get("wocyber_S2.main")
        if not isinstance(entry, dict):
            return False, "桌面入口配置格式异常"
        entry["port"] = str(port)
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=4) + "\n")
        return True, path
    except Exception as exc:
        return False, str(exc)


def _sync_wizard_config_port(port):
    """把「应用设置 → 配置」表单里的端口初始值同步为当前运行端口。

    fnOS 的应用设置表单只认 wizard/config 里的 initValue；包内默认写死 18899，
    用户只是保存其它设置（如口令）时也会把 18899 提交回来，导致改过的端口被
    重置。每次改端口 / 启动时把 initValue 改成真实端口，表单默认值就与运行时
    一致，直接保存不会再把端口打回默认值。
    """
    root = _pkg_root()
    if not root:
        return False, "未找到应用包目录"
    path = os.path.join(root, "wizard", "config")
    if not os.path.isfile(path):
        return False, "配置表单不存在：%s" % path
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        hit = False
        if isinstance(data, list):
            for step in data:
                items = step.get("items") if isinstance(step, dict) else None
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, dict) and item.get("field") == "wizard_port":
                        item["initValue"] = str(port)
                        hit = True
        if not hit:
            return False, "配置表单缺少 wizard_port 项"
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=4) + "\n")
        return True, path
    except Exception as exc:
        return False, str(exc)


# fnOS 应用中心把 app_env 的值按这个字节串循环异或后再 base64（无填充）存库。
# 改端口后必须同步 app_env.wizard_port，否则「应用设置 → 常规 → 访问端口」
# （appDetail.services[].urls.port 由 app_service.url 的 ${wizard_port} 展开）
# 仍显示旧端口。
_FNOS_ENV_KEY = b"2fh08923hgsadadasdfa37"


def _encode_fnos_env_value(value):
    raw = str(value).encode("utf-8")
    x = bytes(b ^ _FNOS_ENV_KEY[i % len(_FNOS_ENV_KEY)] for i, b in enumerate(raw))
    return base64.b64encode(x).decode("ascii").rstrip("=")


def _run_psql(db, sql, timeout=5):
    """以 postgres 用户执行一条 SQL（仅用于同步 fnOS 自身元数据，失败不致命）。"""
    psql = shutil.which("psql") or "/usr/bin/psql"
    if not os.path.isfile(psql):
        return False, "未找到 psql"
    cmds = []
    runuser = shutil.which("runuser") or "/usr/sbin/runuser"
    if os.path.isfile(runuser):
        cmds.append([runuser, "-u", "postgres", "--", psql, "-d", db, "-qAt", "-c", sql])
    su = shutil.which("su") or "/bin/su"
    if os.path.isfile(su):
        cmds.append([su, "-s", "/bin/sh", "postgres", "-c",
                     "%s -d %s -qAt -c %s" % (shlex.quote(psql), shlex.quote(db),
                                              shlex.quote(sql))])
    last = "无法切换 postgres 用户"
    for argv in cmds:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:
            last = str(exc)
            continue
        if r.returncode == 0:
            return True, (r.stdout or "").strip()
        last = (r.stderr or r.stdout or "rc=%d" % r.returncode).strip()[:200]
    return False, last


def _sync_appcenter_wizard_port(port):
    """同步 fnOS 应用中心 app_env.wizard_port，让「常规 → 访问端口」跟随。"""
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    enc = _encode_fnos_env_value(port)
    sql = (
        "UPDATE app_env SET v='%s' WHERE k='wizard_port' AND app_id="
        "(SELECT id FROM app WHERE app_name='%s')" % (enc, name.replace("'", "''"))
    )
    ok, msg = _run_psql("appcenter", sql)
    return ok, msg or "已同步 app_env.wizard_port"


def _sync_sac_entry_port(port):
    """同步桌面入口表 trim_sac.entry 的端口，让 fnOS 桌面图标立即跟随。"""
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    sql = (
        "UPDATE entry SET url=jsonb_set(url::jsonb,'{port}',to_jsonb('%d'::text))::text,"
        "update_time=now(),updated_at=now() WHERE app_name='%s' "
        "AND service_name='%s.main'" % (int(port), name.replace("'", "''"),
                                         name.replace("'", "''"))
    )
    ok, msg = _run_psql("trim_sac", sql)
    return ok, msg or "已同步桌面入口"


def sync_port_files(port):
    """启动时把 ui/config 与 wizard/config 的端口对齐到 settings.conf 的 PORT。"""
    ui_ok, ui_msg = _update_desktop_entry_port(port)
    wiz_ok, wiz_msg = _sync_wizard_config_port(port)
    return {"ui": (ui_ok, ui_msg), "wizard": (wiz_ok, wiz_msg)}


def op_set_port(params):
    """改应用自身端口：settings.conf + 桌面入口 + 应用中心/桌面快捷方式元数据"""
    port = safe_int(params.get("port", 0), 0)
    if port < 1 or port > 65535:
        return False, "端口非法"
    etc = os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc")
    settings = os.path.join(etc, "settings.conf")
    write_kv(settings, {"PORT": port})
    desktop_ok, desktop_msg = _update_desktop_entry_port(port)
    wiz_ok, wiz_msg = _sync_wizard_config_port(port)
    env_ok, env_msg = _sync_appcenter_wizard_port(port)
    sac_ok, sac_msg = _sync_sac_entry_port(port)
    fails = []
    if not desktop_ok:
        fails.append("桌面入口:%s" % desktop_msg)
    if not wiz_ok:
        fails.append("配置表单:%s" % wiz_msg)
    if not env_ok:
        fails.append("应用中心端口:%s" % env_msg)
    if not sac_ok:
        fails.append("桌面快捷方式:%s" % sac_msg)
    if not fails:
        return True, "端口已写入 %d，桌面入口与访问端口已同步，正在重启应用…" % port
    return True, "端口已写入 %d，正在重启应用…（部分同步失败：%s）" % (
        port, "；".join(fails))


# ---------------- 补丁模块（可插拔，运行时发现） ----------------
# 模块来源两处：
#   1) BUILTIN_PATCHES —— 随应用内置的默认模块（fpk 部署路径）。
#   2) PATCH_DIR 扫描 —— 由「单文件 .run」通过 SSH 拖入安装的模块。
#      每个模块一个子目录：/etc/s2hwctl/patches.d/<id>/module.conf（KEY=VALUE）+ 脚本文件。
#      目录注册与内置同 id 时，目录优先（覆盖内置）。
#
# module.conf 字段：
#   ID       唯一标识
#   TITLE    卡片标题
#   CODE     卡片徽标字母
#   DESC     说明文字（可含中文/逗号）
#   SCRIPT   负责 apply/remove/status 的脚本（相对本模块目录或绝对路径）
#   CONF     判定「已启用」的标志文件（存在=已启用）
#   SERVICES 随补丁启停的服务名（逗号分隔）
#   ENABLE   「启用」按钮执行的脚本子命令序列（逗号分隔，可多步）
#   DISABLE  「停用」按钮执行的脚本子命令序列
PATCH_DIR = os.environ.get("S2_PATCH_DIR", "/etc/s2hwctl/patches.d")

# 补丁模块接口规范框架版本（模块 module.conf 的 REQUIRES 与该值比较，见《补丁插件接口规范.md》）
FRAMEWORK_VER = "1.0.0"

# 内置补丁列表（当前为空）。所有补丁一律以「单文件 .run 插件」方式安装：
#   python _tool/make_module_run.py modules/<id> -o <id>-patch.run
# 拖入脚本修复窗口（或 SSH 里 ./<id>-patch.run）执行后写入 /etc/s2hwctl/patches.d/<id>/。
BUILTIN_PATCHES = []

# 最近一次扫描发现的问题（坏 module.conf / 版本不兼容等），随 collect_status 暴露
PATCH_SCAN_WARNINGS = []


def _ver_tuple(v):
    parts = str(v).strip().split(".")
    nums = []
    for p in parts[:3]:
        try:
            nums.append(int(p))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _ver_satisfies(need, have):
    """need 是否 <= have（语义版本，最多 3 段）"""
    return _ver_tuple(need) <= _ver_tuple(have)


def validate_patch_module(mid, kv, base):
    """校验一个补丁模块定义，返回错误列表（空=合法）。

    mid : 目录名（必须与 module.conf 的 ID 一致）
    kv  : module.conf 解析出的键值（由 read_kv 产出）
    base: module.conf 所在目录（用于解析相对路径并做越界检查）
    """
    errs = []
    ident = kv.get("ID", "").strip()
    if not ident or not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", ident):
        errs.append("ID 缺失或非法（须 ^[a-z0-9][a-z0-9_-]{0,63}$）")
    elif ident != mid:
        errs.append("ID=%s 与目录名 %s 不一致" % (ident, mid))
    if not kv.get("TITLE", "").strip():
        errs.append("TITLE 缺失")
    code = kv.get("CODE", "PCH").strip()
    if code and not re.match(r"^[A-Z0-9]{1,8}$", code):
        errs.append("CODE 非法（须 ^[A-Z0-9]{1,8}$，默认 PCH）")
    script = kv.get("SCRIPT", "").strip()
    if script and not os.path.isabs(script):
        # 必须按路径层级比较，不能用字符串前缀：normpath 之后
        # `../../foobar/x` 会变成 `patches.d/foobar/x`，
        # startswith("patches.d/foo") 为真，越界检查直接被前缀绕过。
        # realpath + commonpath 与 server.py 静态资源检查同一口径。
        base_real = os.path.realpath(base)
        full_real = os.path.realpath(os.path.join(base, script))
        try:
            inside = os.path.commonpath([base_real, full_real]) == base_real
        except ValueError:
            inside = False      # 不同盘符，或绝对/相对混用
        if not inside:
            errs.append("SCRIPT 越出模块目录: %s" % script)
    for field in ("MODULE_VER", "REQUIRES"):
        v = kv.get(field, "").strip()
        if v and not re.match(r"^\d+(\.\d+){0,2}$", v):
            errs.append("%s 非法（应为语义版本如 1.0.0）: %s" % (field, v))
    for field in ("ENABLE", "DISABLE", "SERVICES"):
        for item in kv.get(field, "").split(","):
            s = item.strip()
            if s and re.search(r"\s", s):
                errs.append("%s 含空格项: %s" % (field, s))
    return errs


def scan_patch_modules():
    """扫描内置 + 注册目录，返回全部合法补丁模块。
    坏 module.conf / 版本不兼容的模块被跳过并计入 PATCH_SCAN_WARNINGS（随 collect_status 暴露）。
    """
    global PATCH_SCAN_WARNINGS
    PATCH_SCAN_WARNINGS = []
    out = {}
    for m in BUILTIN_PATCHES:
        out[m["id"]] = dict(m)
    if os.path.isdir(PATCH_DIR):
        for d in sorted(os.listdir(PATCH_DIR)):
            base = os.path.join(PATCH_DIR, d)
            if not os.path.isdir(base):
                continue
            cf = os.path.join(base, "module.conf")
            if not os.path.isfile(cf):
                PATCH_SCAN_WARNINGS.append("%s: 缺少 module.conf" % d)
                continue
            kv = read_kv(cf)
            errs = validate_patch_module(d, kv, base)
            if errs:
                PATCH_SCAN_WARNINGS.append("%s: 校验失败 -> %s" % (d, "; ".join(errs)))
                continue
            req = kv.get("REQUIRES", "0").strip() or "0"
            if not _ver_satisfies(req, FRAMEWORK_VER):
                PATCH_SCAN_WARNINGS.append(
                    "%s: 需要框架 v%s，当前 v%s，已跳过" % (d, req, FRAMEWORK_VER))
                continue
            script = kv.get("SCRIPT", "").strip()
            if script and not os.path.isabs(script):
                script = os.path.join(base, script)
            conf = kv.get("CONF", "").strip()
            if conf and not os.path.isabs(conf):
                conf = os.path.join(base, conf)
            out[d] = {
                "id": d,
                "title": kv.get("TITLE", d),
                "code": kv.get("CODE", "PCH"),
                "desc": kv.get("DESC", ""),
                "script": script,
                "conf": conf,
                "services": [s.strip() for s in kv.get("SERVICES", "").split(",") if s.strip()],
                "enable": [s.strip() for s in kv.get("ENABLE", "").split(",") if s.strip()],
                "disable": [s.strip() for s in kv.get("DISABLE", "").split(",") if s.strip()],
                "module_ver": kv.get("MODULE_VER", ""),
                "requires": kv.get("REQUIRES", "0"),
            }
    return list(out.values())


def patch_view(m):
    """把一个补丁模块折叠成前端可渲染的字典"""
    svc = {}
    for s in m.get("services", []):
        svc[s] = service_active(s)
    # "已启用"的判据：配置文件存在，或它声明的服务确实在跑。
    # 有些模块的启用并不落配置文件——USB 兼容就是把现场 vid:pid 固化到
    # /etc/modprobe.d/s2-uas-static.conf，没插 U 盘时没有可固化的内容，文件
    # 自然不存在；只看 conf 会把它误判成"未启用/安装失败"。
    enabled = bool(m["conf"]) and os.path.exists(m["conf"])
    if not enabled and svc:
        enabled = any(v in ("active", "done") for v in svc.values())
    status = {"deployed": False, "text": ""}
    if m["script"] and os.path.exists(m["script"]):
        # 0.0.6.9 引入缓存 / 0.0.7.1 重写：「自定义模块」状态要跑 status + status-static
        # 两个脚本，真机最坏 15s×2/模块，是服务卡最慢的一环。stale-while-revalidate
        # 先返回旧值让首屏秒开、后台刷新；key 带脚本 mtime，模块升级后自动失效，
        # 写操作另有 invalidate_state_cache 兜底。
        try:
            _sig = "%s:%d" % (m["script"], int(os.path.getmtime(m["script"])))
        except OSError:
            _sig = m["script"]
        def _probe():
            # 0.0.2.9 路径含空格/中文时 shell 会按空格切词导致执行失败，统一 quote。
            _q = shlex.quote(m["script"])
            rc, out = sh("%s status 2>/dev/null" % _q, timeout=15)
            rc2, out2 = sh("%s status-static 2>/dev/null" % _q, timeout=15)
            return {
                "deployed": True,
                "text": ((out or "").strip() + "\n" + (out2 or "").strip()).strip()[:300],
            }
        status = _state_cached("patch:" + _sig, _probe)
    return {
        "id": m["id"],
        "title": m["title"],
        "code": m["code"],
        "desc": m["desc"],
        "enabled": enabled,
        "services": svc,
        "status": status,
    }


def op_patch(params):
    """补丁模块操作：启用/停用/查看状态。
    params: {id, action}  action ∈ apply(启用) | remove(停用) | status(查看)
    启用/停用按模块声明的 enable/disable 子命令序列逐条执行（如先动态回退、再静态固化）。
    """
    mid = params.get("id", "")
    action = params.get("action", "status")
    m = next((x for x in scan_patch_modules() if x["id"] == mid), None)
    if not m:
        return False, "未知补丁模块：%s" % mid
    if action == "remove_module":
        return _remove_module(mid, m)
    if not m["script"]:
        # 无脚本的纯声明型模块：仅能看状态
        if action == "status":
            return True, patch_view(m)
        return False, "该补丁模块未绑定可执行脚本"
    _q = shlex.quote(m["script"])
    if action == "status":
        rc, out = sh("%s status 2>&1" % _q, timeout=15)
        return rc == 0, out.strip() or ("%s 状态读取完成" % m["title"])
    seq = m.get("enable") if action == "apply" else (m.get("disable") if action == "remove" else None)
    if seq is None:
        return False, "未知动作：%s" % action
    if not seq:
        return False, "该补丁模块未声明 %s 动作序列" % ("启用" if action == "apply" else "停用")
    msgs = []
    for a in seq:
        rc, out = sh("%s %s 2>&1" % (_q, a), timeout=30)
        msgs.append(out.strip() or ("%s %s 完成" % (m["title"], a)))
        if rc != 0:
            return False, "；".join(msgs) or "%s 失败（退出码 %s）" % (a, rc)
    return True, "；".join(msgs) or "完成"


def _remove_module(mid, m):
    """卸载一个补丁模块：把系统还原到安装前状态，模块本体整体移进待安装区。

    顺序：
      1) 执行 DISABLE 序列，还原补丁对系统的改动
         （如清 quirks、删 modprobe 静态固化、恢复 ALPM link_power_management_policy 等）
      2) 停 SERVICES、删除随模块安装到系统的 *.service / *.rules
      3) daemon-reload + udevadm reload，模块目录整体搬进待安装区
         （不 rmtree：和清单里删 .run 同一套口径，右键「装回」能原样回来，
          「丢弃」才真删。搬走以后模块目录已不在 patches.d，效果等同卸载，
          DISABLE 序列也已经把系统改动还原了。）
    """
    msgs = []
    mod_dir = os.path.join(PATCH_DIR, mid)
    script = m.get("script", "")
    # 1) 还原系统效果（DISABLE 序列幂等）
    for a in (m.get("disable") or []):
        if not script:
            break
        _q = shlex.quote(script)  # 0.0.3.1 路径含空格/中文时还原不失败（与 op_patch 同口径）
        rc, out = sh("%s %s 2>&1" % (_q, a), timeout=30)
        msgs.append(out.strip() or ("还原 %s 完成" % a))
        if rc != 0:
            return False, "还原失败，已中止：%s" % "；".join(msgs)
    # 2) 停服务、删随模块安装到系统的 service / rules
    for s in (m.get("services") or []):
        sh("systemctl disable --now %s 2>/dev/null" % s, timeout=20)
        msgs.append("服务已停用: %s" % s)
    import glob
    for pat, sys_dir in (("*.service", "/etc/systemd/system"),
                         ("*.rules", "/etc/udev/rules.d")):
        for f in glob.glob(os.path.join(mod_dir, pat)):
            tgt = os.path.join(sys_dir, os.path.basename(f))
            if os.path.exists(tgt):
                try:
                    os.remove(tgt)
                    msgs.append("已删除: %s" % tgt)
                except OSError as e:
                    msgs.append("删除失败: %s (%s)" % (tgt, e))
    sh("systemctl daemon-reload 2>/dev/null")
    sh("udevadm control --reload-rules 2>/dev/null")
    # 3) 模块目录整体移入待安装区（不删文件）
    if os.path.isdir(mod_dir):
        okp, pmsg = park_pending(mod_dir)
        msgs.append(pmsg if okp else ("移入待安装区失败：%s" % pmsg))
        if not okp:
            return False, "；".join(msgs)
    return True, "；".join(msgs) or "模块已卸载"


OPS = {
    "status": op_status,
    "sensor": op_sensor,          # 0.0.2.9 实时传感器采集纳入统一分发
    "set_led_override": op_set_led_override,
    "set_fan": op_set_fan,
    "set_beep": op_set_beep,
    "beep_test": op_beep_test,
    "set_power_schedule": op_set_power_schedule,
    "service": op_service,
    "logs": op_logs,
    "set_port": op_set_port,
    "patch": op_patch,
    "handback": op_handback,        # 停用 / 卸载前：把风扇、灯、蜂鸣器、标记全交还
    "recommend": op_recommend,      # 总览「一键推荐」
    "restore_all": op_restore_all,  # 总览「全部恢复系统」
}


def dispatch(op, params):
    fn = OPS.get(op)
    if not fn:
        return False, "未知操作：%s" % op
    try:
        ok, data = fn(params or {})
        # 0.0.6.9 引入 / 0.0.7.1 保留：任何写操作成功后清只读探测缓存，
        # 下一帧状态采集同步读到真实结果，「点启用 → 立即看到新状态」不被缓存挡住。
        # 只读 op 不动缓存。
        if ok and op not in ("status", "sensor", "logs"):
            invalidate_state_cache()
        return ok, data
    except Exception as e:  # noqa
        return False, "执行异常：%s" % e
