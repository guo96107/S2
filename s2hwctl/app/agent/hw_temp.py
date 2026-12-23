#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""s2hw-daemon 与 hwctl 共用的硬盘温度读取策略。

统一口径（0.0.7.77）：
  1. 先判 ATA 电源状态：standby / sleeping 只用缓存，绝不读 hwmon / SMART；
  2. 有真实 IO 时才允许按缓存 TTL 刷新；无 IO 时继续用缓存，不主动轮询；
  3. 需要刷新时 drivetemp hwmon 优先，失败的 SMART 兜底；
  4. 活动盘缓存 30 秒；休眠盘长期保留最后一次有效温度，不因 TTL 丢弃；
  5. 两者都失败时保留上一次有效温度；从未读过则本盘不返回，界面显示 N/A。

缓存与来源标记都是进程内共享对象：守护与服务端各自 import 本模块，
通过 hdd_temps() 的返回值/HDD_TEMP_LAST_SRC 取同一套口径，不再各写一份。
"""
import glob
import os
import re
import subprocess
import threading
import time


HDD_DEVS = ("sda", "sdb")
CACHE_TTL = 30.0
POWER_CACHE_TTL = 12.0       # ATA CHECK POWER MODE 结果缓存：一天 43200 次 hdparm → 7200 次
SMARTCTL_BIN = "/usr/sbin/smartctl"
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
# 不同厂商把温度放在不同属性：194 最常见，部分盘是 190，少数用 220。
SMART_TEMP_ATTRS = ("190", "194", "220")

HDD_TEMP_CACHE = {}
HDD_TEMP_LAST_SRC = "none"
HDD_POWER_STATES = {}
_POWER_CACHE = {}
_IO_LAST = {}
_TEMP_LOCK = threading.Lock()


def _read(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, IOError):
        return default


def _read_int(path, default=None):
    try:
        return int(_read(path, ""))
    except (TypeError, ValueError):
        return default


def disk_power(dev, run=None, now=None, cache=None, ttl=POWER_CACHE_TTL):
    """ATA 电源状态：active / standby / sleeping / unknown。

    `hdparm -C` 只发 CHECK POWER MODE，不读扇区、不唤醒盘，
    也不会重置盘的 spindown 倒计时。真实调用按 12 秒缓存，注入 run 的
    测试路径不缓存（保证每次断言都拿到真实调用）。
    """
    if not dev:
        return "unknown"
    real_run = run is None
    cache = _POWER_CACHE if cache is None else cache
    now = time.monotonic() if now is None else now
    if real_run:
        with _TEMP_LOCK:
            hit = cache.get(dev)
        if hit and now - hit[0] < ttl:
            return hit[1]
    runner = run or subprocess.run
    try:
        r = runner(["hdparm", "-C", "/dev/" + dev],
                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   timeout=3, universal_newlines=True)
        t = (r.stdout or "").lower()
    except Exception:
        return "unknown"
    if "sleeping" in t:
        val = "sleeping"
    elif "standby" in t:
        val = "standby"
    elif "active" in t or "idle" in t:
        val = "active"
    else:
        val = "unknown"
    if real_run:
        with _TEMP_LOCK:
            cache[dev] = (now, val)
    return val


def smartctl_hdd_temp(dev, run=None, bin_path=SMARTCTL_BIN):
    """SMART 温度；-n standby 是竞态保护，休眠盘不会被唤醒。"""
    if not dev or not os.path.exists(bin_path):
        return None
    runner = run or subprocess.run
    try:
        r = runner([bin_path, "-n", "standby", "-A", "/dev/" + dev],
                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   timeout=4, universal_newlines=True)
        txt = r.stdout or ""
        if re.search(r"standby", txt, re.I) and not any(
                ln.split() and ln.split()[0] in SMART_TEMP_ATTRS
                and "temp" in ln.split()[1].lower()
                for ln in txt.splitlines() if len(ln.split()) > 1):
            return None
        for ln in txt.splitlines():
            parts = ln.split()
            if len(parts) < 4 or parts[0] not in SMART_TEMP_ATTRS \
               or "temp" not in parts[1].lower():
                continue
            # SMART 属性行末尾是归一化当前值：194/190/220 都按同一口径取。
            for v in reversed(parts[2:]):
                if v.isdigit():
                    return float(v)
        return None
    except Exception:
        return None


def drivetemp_hdd_temp(dev, glob_fn=None, exists_fn=None, realpath_fn=None,
                       listdir_fn=None, isdir_fn=None, read_fn=None,
                       read_int_fn=None):
    """drivetemp/sata hwmon 温度；只在调用方已确认盘活动时调用。

    必须按 device/block 映射回具体盘，不能按 hwmon 编号猜，否则多盘机器
    会把 A 盘温度当成 B 盘。
    """
    if not dev:
        return None
    glob_fn = glob_fn or glob.glob
    exists_fn = exists_fn or os.path.exists
    realpath_fn = realpath_fn or os.path.realpath
    listdir_fn = listdir_fn or os.listdir
    isdir_fn = isdir_fn or os.path.isdir
    read_fn = read_fn or _read
    read_int_fn = read_int_fn or _read_int
    for hw in glob_fn(HWMON_GLOB):
        if read_fn(os.path.join(hw, "name"), "") not in ("drivetemp", "sata"):
            continue
        devlink = os.path.join(hw, "device")
        rp = realpath_fn(devlink) if exists_fn(devlink) else ""
        blk = os.path.join(rp, "block") if rp else ""
        try:
            names = sorted(listdir_fn(blk)) if isdir_fn(blk) else []
        except OSError:
            names = []
        mapped = names[0] if names else os.path.basename(rp)
        if mapped != dev:
            continue
        raw = read_int_fn(os.path.join(hw, "temp1_input"))
        if raw is not None and raw > 0:
            return raw / 1000.0
    return None


def disk_io_active(dev, read_fn=None):
    """最近一拍是否有真实扇区读写（只读内核计数，不下发 ATA 命令）。

    首次调用只建基线，返回 False；之后 read sectors + write sectors 增长
    才认为有真实 IO。`/sys/block/stat` 缺失时保守返回 False。
    """
    if not dev:
        return False
    try:
        fields = (read_fn or _read)("/sys/block/%s/stat" % dev, "").split()
        if len(fields) < 7:
            return False
        cur = int(fields[2]) + int(fields[6])
    except (TypeError, ValueError):
        return False
    prev = _IO_LAST.get(dev)
    _IO_LAST[dev] = cur
    return prev is not None and cur > prev


def hdd_temps(devs=HDD_DEVS, power_fn=None, smart_fn=None, hwmon_fn=None,
              io_fn=None, exists_fn=None, now=None, cache=None):
    """统一温度读取；返回 [(dev, temp)]，并更新 HDD_TEMP_LAST_SRC。"""
    global HDD_TEMP_LAST_SRC
    now = time.time() if now is None else now
    cache = HDD_TEMP_CACHE if cache is None else cache
    power_fn = power_fn or disk_power
    smart_fn = smart_fn or smartctl_hdd_temp
    hwmon_fn = hwmon_fn or drivetemp_hdd_temp
    io_fn = io_fn or disk_io_active
    exists_fn = exists_fn or os.path.exists

    out = []
    sources = set()
    with _TEMP_LOCK:
        HDD_POWER_STATES.clear()

    for dev in devs:
        if not exists_fn("/dev/" + dev):
            continue
        power = power_fn(dev)
        with _TEMP_LOCK:
            HDD_POWER_STATES[dev] = power
        cached = cache.get(dev)
        cached_val = None if not cached else cached.get("val")

        if power in ("standby", "sleeping"):
            if cached_val is not None:
                out.append((dev, cached_val))
                sources.add("cached")
            else:
                sources.add("asleep")
            continue

        io = bool(io_fn(dev))
        age = None if not cached else now - cached.get("t", 0)
        # 无 IO 时缓存优先，不主动读；有 IO 时按 30 秒 TTL 刷新。
        if cached_val is not None and (not io or age < CACHE_TTL):
            out.append((dev, cached_val))
            sources.add(cached.get("src") or "smartctl")
            continue

        temp = None
        src = None
        # hwmon 只在确认盘活动时读；unknown 状态不允许碰 hwmon。
        if power in ("active", "idle"):
            temp = hwmon_fn(dev)
            if temp is not None:
                src = "hwmon"
                sources.add(src)
        if temp is None:
            temp = smart_fn(dev)
            if temp is not None:
                src = "smartctl"
                sources.add(src)

        if temp is not None:
            with _TEMP_LOCK:
                cache[dev] = {"t": now, "val": temp, "src": src}
            out.append((dev, temp))
        elif cached_val is not None:
            # 读取失败：保留上一次有效温度，不因 TTL 到期把它抹掉。
            out.append((dev, cached_val))
            sources.add("cached")
        else:
            sources.add("none")

    # 多盘同框时优先报告最新鲜的来源：hwmon 实读 > SMART 实读 > 缓存 > 休眠。
    with _TEMP_LOCK:
        if "hwmon" in sources:
            HDD_TEMP_LAST_SRC = "hwmon"
        elif "smartctl" in sources:
            HDD_TEMP_LAST_SRC = "smartctl"
        elif "cached" in sources:
            HDD_TEMP_LAST_SRC = "cached"
        elif "asleep" in sources:
            HDD_TEMP_LAST_SRC = "asleep"
        else:
            HDD_TEMP_LAST_SRC = "none"
    return out
