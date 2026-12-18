#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""preview_server —— 本地界面预览服务（开发用，不打包、不发布）

为什么需要它
------------
产品服务 s2hwctl/app/server/server.py 依赖 fcntl / termios / pty.fork，
三者都是 Unix-only；hwctl.py 顶部同样 import fcntl。所以在 Windows 开发机上
直接跑 server.py 会在导入阶段就 ImportError，看不到界面。

这个脚本只做两件事：
  1. 把 s2hwctl/app/server/public 当静态目录服务出去；
  2. 用假接口（mock）应答 /api/*，让前端能正常渲染。

数据口径（重要）
----------------
真实：CPU 型号/核心数/频率/占用率（注册表 + GetSystemTimes）、内存（GlobalMemoryStatusEx）
演示：温度、风扇、硬盘、LED、服务状态 —— Windows 上没有对应内核接口，
      这些值只是为了让卡片有内容可看，不代表任何真实读数。

用法
----
    python tools/preview_server.py              # 默认 18899，自动开浏览器
    python tools/preview_server.py --port 8899
    python tools/preview_server.py --no-open
"""

import argparse
import ctypes
import json
import os
import platform
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PUBLIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "s2hwctl", "app", "server", "public")
DEFAULT_BEEP_MS = 130


# ---------------- 真实硬件采集（Windows） ----------------
def _reg_str(path, name):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            return str(winreg.QueryValueEx(k, name)[0]).strip()
    except Exception:
        return ""


def _reg_int(path, name):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            return int(winreg.QueryValueEx(k, name)[0])
    except Exception:
        return None


_CPU_PATH = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"


def cpu_model():
    m = _reg_str(_CPU_PATH, "ProcessorNameString")
    if m:
        return m
    return platform.processor() or ""


def cpu_cores():
    return os.cpu_count() or 0


def cpu_freq():
    """注册表 ~MHz 是标称频率，Windows 没有通用的实时频率接口。"""
    mhz = _reg_int(_CPU_PATH, "~MHz")
    return (mhz, mhz) if mhz else (None, None)


class _FILETIME(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    def value(self):
        return (self.high << 32) | self.low


_CPU_PREV = {"idle": 0, "total": 0, "t": 0.0}
_CPU_LAST = {"usage": None}
_CPU_LOCK = threading.Lock()


def cpu_usage():
    """GetSystemTimes 两次差分。注意 kernel 时间包含 idle，所以
    total = kernel + user，idle 要单独减掉，否则算出来永远偏低。

    与产品侧 hwctl._cpu_usage 同口径：间隔太近时返回上次结果而不是 None，
    否则 /api/state 与 /api/sensor 交替调用会让界面一秒有数、一秒变「—」。"""
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    i, t = idle.value(), kernel.value() + user.value()
    now = time.monotonic()
    with _CPU_LOCK:
        prev = dict(_CPU_PREV)
        if not prev["total"]:
            _CPU_PREV.update(idle=i, total=t, t=now)
            return None
        if (now - prev["t"]) < 0.4:
            return _CPU_LAST["usage"]
        di, dt = i - prev["idle"], t - prev["total"]
        _CPU_PREV.update(idle=i, total=t, t=now)
        if dt <= 0:
            return _CPU_LAST["usage"]
        val = max(0, min(100, int(round(100.0 * (dt - di) / dt))))
        _CPU_LAST["usage"] = val
        return val


def cpu_block():
    """与 hwctl.cpu_info() 返回同结构。state 和 sensor 共用，别写成两份。"""
    cur, mx = cpu_freq()
    usage = cpu_usage()
    return {
        "model": cpu_model(),
        "cores": cpu_cores(),
        "cur_mhz": cur,
        "max_mhz": mx,
        "usage": usage,
        "load": (round(usage / 100.0 * max(1, cpu_cores()), 2)
                 if usage is not None else None),
    }


def mem_info():
    class MS(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = MS()
    st.dwLength = ctypes.sizeof(MS)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return (None, None, None)
    total = st.ullTotalPhys / 1073741824.0
    used = (st.ullTotalPhys - st.ullAvailPhys) / 1073741824.0
    return (int(st.dwMemoryLoad), round(used, 1), round(total, 1))


def host_model():
    """设备型号（硬件出厂标识）。Windows 走注册表 BIOS 键：
    SystemProductName 是整机型号，BaseBoardProduct 是主板型号。
    OEM 没填时会留 "System Product Name" / "To be filled by O.E.M." 这类占位串，
    当空处理，退回 platform.node()。"""
    _placeholder = ("to be filled by o.e.m.", "system product name",
                    "default string", "not specified", "unknown", "o.e.m.")
    for key, name in ((r"HARDWARE\DESCRIPTION\System\BIOS", "SystemProductName"),
                      (r"HARDWARE\DESCRIPTION\System\BIOS", "BaseBoardProduct"),
                      (r"HARDWARE\DESCRIPTION\System\BIOS", "SystemManufacturer")):
        v = _reg_str(key, name)
        if v and v.lower() not in _placeholder:
            return v
    return platform.node() or ""


def uptime():
    return int(ctypes.windll.kernel32.GetTickCount64() / 1000)


def boot_time_str():
    """Windows 没有 /proc/stat 的 btime，用当前时间减 GetTickCount64 反推。"""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - uptime()))


# ---------------- mock 状态 ----------------
# 预览只有一块演示盘（与「硬盘温度 1 块盘」「系统信息卡 硬盘 1 块」对齐）
DEMO_DISKS = "sda=43"


def demo_io():
    """网络吞吐 / 磁盘读写演示值（Windows 没有 /proc/net/dev、/proc/diskstats）。
    用时间做小幅波动，数字会像真实读数一样轻微跳动，方便观察排版与刷新节奏。
    磁盘块数取自 DEMO_DISKS，和 /api/sensor 的 "disks" 同一个来源 ——
    两边写死不同的数会出现「硬盘温度 1 块盘、磁盘读写 2 块磁盘」。"""
    tick = int(time.time() / 2)
    net_total = 107600 + (tick * 137 % 12000) - 6000
    net_rx = int(net_total * 0.91)
    disk_total = 11800 + (tick * 271 % 6000) - 3000
    disk_rd = int(disk_total * 0.04)
    return {
        "net_io": {"rx": net_rx, "tx": net_total - net_rx, "total": net_total,
                   "iface": "eth0", "speed": 1000},
        "disk_io": {"read": disk_rd, "write": disk_total - disk_rd,
                    "total": disk_total, "busy": 0, "disks": DEMO_DISKS.count("=")},
    }


def build_state():
    mp, mu, mt = mem_info()
    return {
        "root": False,
        "uid": 0,
        "hostname": platform.node() or "windows-preview",
        "arch": platform.machine() or "",
        "kernel": platform.version(),
        "sys_version": "Windows " + platform.release(),
        "boot_time": boot_time_str(),
        "cpu": cpu_block(),
        "host_model": host_model(),
        "uptime": uptime(),
        "port": PORT_HOLDER["port"],
        "mem_pct": mp, "mem_used": mu, "mem_total": mt,
        # 以下为演示值：Windows 没有 leds/hwmon/thermal 对应接口
        "cpu_temp": 56,
        "hdd_max_temp": 43,
        "fan_level": 45,
        "fan_mode": "auto",
        "fan_source": "演示数据",
        "duty_source": "curve",
        "hdd_pwr": "active",
        "disks": DEMO_DISKS,
        "sata_state": "work none",
        "power_led": "on",
        "services": {"s2hw-daemon": "active", "s2-power-schedule": "inactive"},
        "net_link": {"deployed": True, "up": True, "iface": "eth0"},
        **demo_io(),
        "led_override": {"power": "auto", "sata": "auto"},
        "conf": {
            "led_override": {"power": "auto", "sata": "auto"},
            "fan": {"TEMP_PROFILE": "quiet",
                    "HDD_T1": 45, "HDD_T2": 50, "HDD_T3": 55, "HDD_T4": 60,
                    "HDD_D2": 30, "HDD_D3": 70,
                    "CPU_T1": 60, "CPU_T2": 65, "CPU_T3": 72, "CPU_T4": 80,
                    "CPU_D2": 30, "CPU_D3": 70},
            "beep": {"beep_ms": DEFAULT_BEEP_MS, "BEEP_PROMPT": 1},
            "power_schedule": {"enabled": "0", "shutdown_time": "", "boot_time": "",
                               "rtc_wake": 1},
        },
        "scripts": _preview_scripts(),
        "patches": [
            {"id": "usb_compat", "title": "USB 兼容", "code": "USB",
             "desc": "禁用 USB UAS（回退 BOT），修复硬盘盒掉盘与启动慢。",
             "enabled": True,
             "services": {"usb-uas-fix": "done", "usb-uas-reload": "active"},
             "status": {"deployed": True, "text": "预览模式：不读真实模块状态"}},
            {"id": "sata_compat", "title": "SATA 兼容", "code": "SATA",
             "desc": "禁用 SATA ALPM，修复磁盘掉盘。",
             "enabled": False, "services": {},
             "status": {"deployed": False, "text": "未部署"}},
        ],
        "patch_warnings": [],
        "heal_record": {
            "name": _HEAL_NAME,
            "present": os.path.isfile(os.path.join(PREVIEW_SCRIPTS, _HEAL_NAME)),
            "installed": True, "version": "1.1.17",
        },
        "hardware": {"power_led": "power:green", "sata_leds": ["sda", "sdb"],
                     "buzzer": "input:beep", "fan_hwmon": "hwmon3",
                     "thermal_cooling": "cooling_device0"},
        "native": {},
        "agent": "",
    }


def build_sensor():
    """顶栏四个仪表盘 + 系统信息卡用。字段与 collect_sensor 对齐。
    必须带 cpu/host_model —— 前端每 2 秒拿本接口刷系统信息卡。"""
    mp, mu, mt = mem_info()
    return {
        "root": False,
        "uid": 0,
        "hostname": platform.node() or "windows-preview",
        "arch": platform.machine() or "",
        "kernel": platform.version(),
        "sys_version": "Windows " + platform.release(),
        "boot_time": boot_time_str(),
        "cpu": cpu_block(),
        "host_model": host_model(),
        "port": PORT_HOLDER["port"],
        "agent": "",
        "mem_pct": mp, "mem_used": mu, "mem_total": mt,
        "cpu_temp": 56,
        "hdd_max_temp": 43,
        "fan_level": 45,
        "fan_mode": "auto",
        "fan_source": "演示数据",
        "duty_source": "curve",
        "hdd_pwr": "active",
        "disks": DEMO_DISKS,
        "sata_state": "work none",
        "power_led": "on",
        "services": {"s2hw-daemon": "active", "s2-power-schedule": "inactive"},
        "net_link": {"deployed": True, "up": True, "iface": "eth0"},
        **demo_io(),
        "uptime": uptime(),
        "led_override": {"power": "auto", "sata": "auto"},
        "leds": [],
        "conf": {"led_override": {"power": "auto", "sata": "auto"}},
    }


PORT_HOLDER = {"port": 18899}


# ---------------- 本地预览用的脚本区 / 回收站 ----------------
# 预览模式原本所有 POST 都是 no-op，没法验证「删了进回收站 → 还原 / 彻底删除」。
# 这里在 %TEMP% 下做一个独立的小仓库，前后端走同一套接口，动的都是临时文件，
# 绝不碰产品目录（SCRIPTS_DIR / /var/lib/s2-modules）。
_TMP_ROOT = os.environ.get("TEMP") or os.environ.get("TMP") or "."
PREVIEW_SCRIPTS = os.path.join(_TMP_ROOT, "s2-preview-scripts")
PREVIEW_TRASH = os.path.join(_TMP_ROOT, "s2-preview-trash")
PREVIEW_INDEX = os.path.join(PREVIEW_TRASH, ".index.json")
_PREVIEW_LOCK = threading.Lock()
_HEAL_NAME = "S2自愈包-1.1.17-r10.run"

# 重启预览服务时补齐测试文件：删掉 / 彻底删除后，重启就能重新测一轮。
PREVIEW_SAMPLE_FILES = {
    "测试脚本-风扇调节.sh":
        "#!/bin/bash\n# 预览测试：点删除应进回收站，可还原\n echo preview-fan\n",
    "测试脚本-灯光切换.sh":
        "#!/bin/bash\n# 预览测试：点删除应进回收站，可还原\n echo preview-led\n",
    "测试安装包-示例.run":
        "#!/bin/bash\n# 预览测试安装包（假）：删除后应进回收站\n echo preview-run\n",
    _HEAL_NAME:
        "#!/bin/bash\n# 预览测试：自愈包安装包，删除记录后进回收站\n echo preview-heal\n",
}

# 装完自动收走的示例：回收站里名字后带绿勾，与用户主动删掉的区分。
PREVIEW_SAMPLE_TRASH = {
    "已装示例模块.run":
        "#!/bin/bash\n# 预览测试：装完自动收走的示例，回收站里带绿勾\n echo preview-installed\n",
}


def _safe_name(name):
    return os.path.basename(str(name or "")).replace("..", "")


def _preview_init():
    os.makedirs(PREVIEW_SCRIPTS, exist_ok=True)
    os.makedirs(PREVIEW_TRASH, exist_ok=True)
    with _PREVIEW_LOCK:
        # 回收站里已经有一份的，不再补种到脚本区 —— 否则同名副本会让「还原」永远撞名。
        for nm, txt in PREVIEW_SAMPLE_FILES.items():
            p = os.path.join(PREVIEW_SCRIPTS, nm)
            if os.path.isfile(p) or os.path.isfile(os.path.join(PREVIEW_TRASH, nm)):
                continue
            with open(p, "w", encoding="utf-8") as f:
                f.write(txt)
        # 早期补种留下的同名副本：脚本区已有原件时，回收站那份是重复的，清掉。
        for nm in list(PREVIEW_SAMPLE_FILES):
            if (os.path.isfile(os.path.join(PREVIEW_TRASH, nm))
                    and os.path.isfile(os.path.join(PREVIEW_SCRIPTS, nm))):
                try:
                    os.remove(os.path.join(PREVIEW_TRASH, nm))
                except OSError:
                    pass
                idx = _preview_index()
                idx.pop(nm, None)
                _preview_save_index(idx)
        for nm, txt in PREVIEW_SAMPLE_TRASH.items():
            p = os.path.join(PREVIEW_TRASH, nm)
            if not os.path.isfile(p):
                with open(p, "w", encoding="utf-8") as f:
                    f.write(txt)
            # 索引可能被其他写操作覆盖而丢掉 kind；每次启动都补齐示例条目的来源标记。
            idx = _preview_index()
            meta = idx.get(nm)
            if not isinstance(meta, dict) or meta.get("kind") != "module":
                idx[nm] = {"name": nm, "origin": PREVIEW_SCRIPTS,
                           "kind": "module", "installed": True,
                           "mtime": int(time.time())}
                _preview_save_index(idx)


def _preview_scripts():
    """脚本窗口清单：内置只读项 + %TEMP% 里的测试脚本 / 安装包。

    install_state 对齐真机 hwctl._script_install_state：00/10 内置为 builtin，
    20 与自愈包预览按已安装展示，其余外置 .sh/.run 默认未安装
    （索引里标记 installed 的算已安装），让脚本窗口的「已安装 / 未安装 /
    内置」状态徽标在预览里也能看到。
    """
    out = [
        {"name": "00-硬件自检.sh", "builtin": True, "install_state": "builtin"},
        {"name": "10-收集诊断信息.sh", "builtin": True, "install_state": "builtin"},
        {"name": "20-开关机声光特效.sh", "builtin": True, "install_state": "installed"},
    ]
    with _PREVIEW_LOCK:
        try:
            names = sorted(os.listdir(PREVIEW_SCRIPTS))
        except OSError:
            names = []
    idx = _preview_index()
    for nm in names:
        if nm.lower().endswith((".sh", ".run")):
            item = {"name": nm, "builtin": False}
            if nm == _HEAL_NAME:
                item["local_ver"] = "1.1.17"
            meta = idx.get(nm) or {}
            item["install_state"] = (
                "installed" if (nm == _HEAL_NAME or meta.get("installed"))
                else "not_installed")
            out.append(item)
    return out


def _preview_index():
    try:
        with open(PREVIEW_INDEX, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _preview_save_index(idx):
    with open(PREVIEW_INDEX, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=2)


def _preview_trash_items():
    out = []
    idx = _preview_index()
    with _PREVIEW_LOCK:
        try:
            names = sorted(os.listdir(PREVIEW_TRASH))
        except OSError:
            names = []
        for nm in names:
            if nm.startswith(".") or not nm.lower().endswith((".sh", ".run")):
                continue
            p = os.path.join(PREVIEW_TRASH, nm)
            if not os.path.isfile(p):
                continue
            meta = idx.get(nm) or {}
            out.append({
                "name": nm, "title": str(meta.get("name") or nm),
                "kind": str(meta.get("kind") or
                            ("module" if nm in PREVIEW_SAMPLE_TRASH else "script")),
                "ext": os.path.splitext(nm)[1].lower(),
                "origin": str(meta.get("origin") or PREVIEW_SCRIPTS), "path": p,
                "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p)),
            })
    return sorted(out, key=lambda x: -x["mtime"])


def _preview_trash_one(name):
    name = _safe_name(name)
    if not name.lower().endswith((".sh", ".run")):
        return False, "只有 .sh / .run 能移入回收站"
    src = os.path.join(PREVIEW_SCRIPTS, name)
    if not os.path.isfile(src):
        return False, "预览脚本区里没有 %s" % name
    with _PREVIEW_LOCK:
        idx = _preview_index()
        stem, ext = os.path.splitext(name)
        stored, n = name, 2
        while os.path.exists(os.path.join(PREVIEW_TRASH, stored)) or stored in idx:
            stored = "%s-%d%s" % (stem, n, ext)
            n += 1
        try:
            os.replace(src, os.path.join(PREVIEW_TRASH, stored))
            idx[stored] = {"name": name, "origin": PREVIEW_SCRIPTS,
                           "mtime": int(time.time())}
            _preview_save_index(idx)
        except OSError as e:
            return False, "移入回收站失败：%s" % e
    return True, "已移入回收站：%s（可在回收站还原或彻底删除）" % name


def _preview_restore_one(name):
    name = _safe_name(name)
    p = os.path.join(PREVIEW_TRASH, name)
    if not os.path.isfile(p):
        return False, "回收站里没有 %s" % name
    with _PREVIEW_LOCK:
        meta = _preview_index().get(name) or {}
        orig = str(meta.get("name") or name)
        dst = os.path.join(PREVIEW_SCRIPTS, orig)
        if os.path.exists(dst):
            return False, "脚本区已有同名文件：%s" % orig
        try:
            os.replace(p, dst)
            idx = _preview_index()
            idx.pop(name, None)
            _preview_save_index(idx)
        except OSError as e:
            return False, "还原失败：%s" % e
    return True, "已还原到脚本区：%s" % orig


def _preview_discard_one(name):
    name = _safe_name(name)
    p = os.path.join(PREVIEW_TRASH, name)
    if not os.path.isfile(p):
        return False, "回收站里没有 %s" % name
    with _PREVIEW_LOCK:
        try:
            os.remove(p)
            idx = _preview_index()
            idx.pop(name, None)
            _preview_save_index(idx)
        except OSError as e:
            return False, "删除失败：%s" % e
    return True, "已彻底删除 %s" % name


def _preview_bulk(action):
    items = _preview_trash_items()
    if not items:
        return True, "回收站是空的，没什么可处理"
    fn = _preview_restore_one if action == "restore" else _preview_discard_one
    done, fail = 0, []
    for it in items:
        ok, msg = fn(it["name"])
        if ok:
            done += 1
        else:
            fail.append(msg)
    if not fail:
        return True, "已处理 %d 项" % done
    return done > 0, "已处理 %d 项，%d 项没成：%s" % (done, len(fail), fail[0])


def _preview_payload(msg, ok=True):
    """写接口统一回传脚本清单 + 回收站，前端一次刷新到位。"""
    return {"ok": ok, "msg": msg,
            "items": _preview_trash_items(), "scripts": _preview_scripts()}


_preview_init()

# 访问日志：每条请求带时间戳与客户端类型（区分有界面浏览器 / HeadlessEdge / WebView2），
# /api/ 轮询按客户端每 5 秒聚合一行，避免 0.5Hz×多标签把文件刷爆。
# 排查「某个标签页到底有没有在请求服务器」时用，属于 tools/ 下的调试辅助，不进包。
ACCESS_LOG = os.path.join(os.environ.get("TEMP") or os.environ.get("TMP") or ".",
                          "s2-preview-access.log")
_ACCESS_LOCK = threading.Lock()
_ACCESS_AGG = {"key": "", "n": 0, "t": 0.0}


def _client_tag(ua):
    ua = ua or ""
    if "HeadlessChrome" in ua:
        return "HeadlessEdge"
    if "Edg/" in ua:
        return "Edge"
    m = __import__("re").search(r"(Chrome|Firefox|Safari|Edg|OPR)/[\d.]+", ua)
    return m.group(0) if m else (ua[:40] or "no-ua")


def _access_line(kind, path, tag, code):
    return "%s %-4s %-14s %s %s\n" % (time.strftime("%H:%M:%S"), code, tag, kind, path)


def _access_flush_locked():
    a = _ACCESS_AGG
    if a["n"]:
        with open(ACCESS_LOG, "a", encoding="utf-8") as f:
            f.write("%s 200  %-14s api  x%d (5s)\n" % (time.strftime("%H:%M:%S"), a["key"], a["n"]))
        a["n"] = 0


def _access_record(path, tag, code):
    """path 以 /api/ 开头时聚合，其余每条一行。"""
    with _ACCESS_LOCK:
        if path.startswith("/api/"):
            a = _ACCESS_AGG
            now = time.time()
            if a["key"] != tag or now - a["t"] >= 5:
                _access_flush_locked()
                a["key"], a["t"] = tag, now
            a["n"] += 1
            return
        _access_flush_locked()
        with open(ACCESS_LOG, "a", encoding="utf-8") as f:
            f.write(_access_line("get", path, tag, code))


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 2 秒一次的轮询会把终端刷满，只记非 /api 的请求
        if "/api/" not in (self.path or ""):
            sys.stderr.write("  %s\n" % (fmt % args))

    def log_request(self, code="-", size="-"):
        try:
            _access_record((self.path or "").split("?")[0], _client_tag(self.headers.get("User-Agent")), code)
        except Exception:
            pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # 缓存头统一由 end_headers 补，这里不再重复发，避免出现两个 Cache-Control
        self._cache_header_done = True
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError):
            pass

    def _route_api(self):
        p = self.path.split("?")[0]
        if p == "/api/state":
            return self._json({"ok": True, "msg": "", "data": build_state()})
        if p == "/api/sensor":
            return self._json({"ok": True, "msg": "", "data": build_sensor()})
        if p == "/api/access/state":
            return self._json({"ok": True, "authenticated": True})
        if p == "/api/log":
            return self._json({"ok": True, "data": "// 预览模式没有真实日志\n"})
        if p == "/api/script/poll":
            return self._json({"ok": True, "data": {"phase": 0, "out": "", "code": None}})
        if p == "/api/installed/list":
            # 回收站是 %TEMP% 下的模拟仓库，可真删/真还原，便于本地验收。
            return self._json({"ok": True, "items": _preview_trash_items()})
        return self._json({"ok": True, "msg": "预览模式：接口为假数据", "data": {}})

    def end_headers(self):
        # 静态文件也禁止缓存：预览服务是本地改完就要立刻看到的场景，
        # 浏览器对无缓存头的静态资源会走启发式缓存，导致改了 CSS/JS 刷新仍是旧版。
        # 生产端由 server.py 自己发 immutable/动态版本号，不受影响。
        if not getattr(self, "_cache_header_done", False):
            try:
                self.send_header("Cache-Control", "no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                # 旧标签可能缓存了 no-store 生效前建立的 ?v=xxx CSS 条目；
                # 刷新 HTML 时清一次 HTTP 缓存，避免继续用旧版样式。
                # 只对页面入口发，API 轮询不重复清。
                if self.path.split("?")[0] in ("/", "/index.html", "/login"):
                    self.send_header("Clear-Site-Data", '"cache"')
                self._cache_header_done = True
            except Exception:
                pass
        super().end_headers()

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self._route_api()
        if self.path in ("/", "/login"):
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        if self.path.startswith("/api/"):
            p = self.path.split("?")[0]
            body = {}
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                except Exception:
                    body = {}
            if p == "/api/access/login":
                return self._json({"ok": True})
            # 前端 api(path,{}) 传的是空对象，走 POST；真实 server 也把
            # /api/installed/list 放在 POST 分支，这里必须一致。
            if p == "/api/installed/list":
                return self._json({"ok": True, "items": _preview_trash_items()})
            # 回收站相关写操作在 %TEMP% 模拟仓库里真实执行，其余仍是 no-op。
            if p == "/api/script/delete":
                ok, msg = _preview_trash_one(body.get("name"))
                return self._json(_preview_payload(msg, ok))
            if p in ("/api/installed/restore", "/api/installed/discard"):
                fn = (_preview_restore_one if p.endswith("restore")
                      else _preview_discard_one)
                ok, msg = fn(body.get("name"))
                return self._json(_preview_payload(msg, ok))
            if p in ("/api/installed/restore_all", "/api/installed/discard_all"):
                ok, msg = _preview_bulk("restore" if "restore" in p else "discard")
                return self._json(_preview_payload(msg, ok))
            return self._json({"ok": True, "msg": "预览模式：未执行实际操作"})
        self.send_error(404)


def main():
    ap = argparse.ArgumentParser(description="S2 控制台本地预览服务")
    ap.add_argument("--port", type=int, default=18899)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()

    if not os.path.isdir(PUBLIC):
        sys.exit("找不到静态目录：%s" % PUBLIC)

    handler = partial(Handler, directory=PUBLIC)
    httpd = None
    port = args.port
    for _ in range(20):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
            break
        except OSError:
            port += 1
    if httpd is None:
        sys.exit("端口 %d 起 20 个都占用了" % args.port)
    PORT_HOLDER["port"] = port

    url = "http://127.0.0.1:%d/" % port
    print("S2 控制台预览服务")
    print("  静态目录  %s" % PUBLIC)
    print("  地址      %s" % url)
    print("  真实数据  CPU 型号/核心数/频率/占用率、内存")
    print("  演示数据  温度、风扇、硬盘、LED、服务状态（Windows 无对应接口）")
    print("  回收站测试  %s" % PREVIEW_SCRIPTS)
    print("            → %s（重启自动补齐测试文件）" % PREVIEW_TRASH)
    print("  Ctrl+C 停止\n")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
