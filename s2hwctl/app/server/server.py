#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件控制台 —— HTTP 服务（仅用 Python 标准库）

路由
----
GET  /                     静态页面
GET  /api/state            综合状态
POST /api/hw               {op, params}  硬件操作（root 直控 / agent 代理）
POST /api/script/save      {name, content}
POST /api/script/analyze   {name}         未知脚本跑之前先看风险（自家 #S2PKG 包免扫）
POST /api/script/start     {name}          以 pty 方式启动脚本（支持交互）
GET  /api/script/poll?job= 拉取 pty 增量输出
POST /api/script/write     {job, data}     往脚本 stdin 注入输入
POST /api/script/kill      {job}           强制结束脚本
GET  /api/log?name=        日志尾部
POST /api/restart          {port} 改端口并自重启
"""

import fcntl
import glob
import gzip
import hashlib
import json
import os
import stat
import pty
import pwd
import re
import secrets
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hwctl  # noqa: E402
import s2gate  # noqa: E402  脚本窗口准入/留痕层（脚本网关-1.0.0）

HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(HERE, "public")

# 版本化静态资产内容固定，启动时预压缩一次；请求时按 Accept-Encoding 选用。
# 7 个首屏资源合计约 407KB，gzip 后约 131KB（32%），对手机弱网收益最大。
GZIP_STATIC = {}
for _name in ("app.js", "cards.js", "style.css", "cards.css",
              "wocyber-compat.css", "apple-design.css", "linear-design.css"):
    try:
        with open(os.path.join(PUBLIC, _name), "rb") as _f:
            GZIP_STATIC[_name] = gzip.compress(_f.read(), 9)
    except OSError:
        pass


def _first_screen_preloads():
    """从 index.html 解析首屏版本化资源，生成 <link rel=preload> 注入登录页。

    版本号只在 index.html 维护；这里解析而非硬编码，避免升级时两处漂移。
    解析失败时安全返回空串（登录页退化为不预取，不影响功能）。
    """
    try:
        with open(os.path.join(PUBLIC, "index.html"), encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return ""
    tags = []
    for m in re.finditer(r'<(link|script)[^>]+(?:href|src)="([^"]+\.(?:css|js)\?v=[^"]+)"', html):
        url = m.group(2)
        as_type = "style" if ".css" in url else "script"
        tags.append('<link rel="preload" as="%s" href="%s">' % (as_type, url))
    return "".join(tags)


FIRST_SCREEN_PRELOADS = _first_screen_preloads()
PORT = int(os.environ.get("PORT", "18899"))
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "").strip()
AGENT = os.environ.get("S2_AGENT_URL", "http://127.0.0.1:8899")
VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/wocyber_S2/var")
ETC_DIR = os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc")
SETTINGS_FILE = os.path.join(ETC_DIR, "settings.conf")
# 控制台操作统一使用网页访问会话授权。
SCRIPTS_DIR = os.path.join(VAR_DIR, "scripts")

# 内置脚本白名单：只有这几个是"随应用发的一键脚本"，不可删、显示为内置。
# 判定"是否内置"只能看名单，不能看目录 —— 因为上传落点一旦回退到 SCRIPTS_DIR，
# 目录判定会把所有外来脚本误判成内置，结果就是"能上传、删不掉"。
# 单一真源：名单只在 hwctl 里维护一份。这里原本抄了一份，
# 结果加了 20-开关机声光特效.sh 只改了 hwctl，server.py 这份还是旧的三项：
# 脚本列表显示"内置"，执行 / 网关 / 删除三处却按外来脚本处理，照样弹危险确认。
BUILTIN_SCRIPT_NAMES = hwctl.BUILTIN_SCRIPT_NAMES

# 用户脚本落点：直接复用 hwctl 的解析结果，不在这一层另写一份 ——
# 两处各写一份是上一版的坑：server.py 算对了、hwctl.list_scripts() 还是空，
# 于是文件被搬去外置区、列表里却一个都不显示。
SHARE_SCRIPTS = hwctl.share_scripts_dir()


def script_target_dir():
    return SHARE_SCRIPTS if SHARE_SCRIPTS else SCRIPTS_DIR


def _is_builtin_script(path):
    return os.path.basename(path) in BUILTIN_SCRIPT_NAMES



_S2PKG_VER_RE = re.compile(r"#S2PKG:.*ver=([0-9][0-9A-Za-z.]*)")


def s2pkg_ver(path):
    """读模块包声明头里的版本（前 5 行那行 #S2PKG:... ver=x.y.z）。

    与 cmd/install_callback 里的 s2mod_ver() 同口径：取不到返回空字符串。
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


def _move_file(src, dst):
    try:
        os.replace(src, dst)
        return True
    except Exception:
        try:
            shutil.copy2(src, dst)
            os.remove(src)
            return True
        except Exception:
            return False


def s2pkg_ver_bytes(raw):
    """从上传的原始字节里取声明头版本（还没落盘就要判版本，只能读内存）。"""
    try:
        head = raw[:4096].decode("utf-8", "replace")
    except Exception:
        return ""
    m = _S2PKG_VER_RE.search("\n".join(head.splitlines()[:5]))
    return m.group(1) if m else ""


def _mod_existing(name):
    """同名模块现在处在哪一态、版本多少。三态互斥，取版本最高的那份作对照。

    返回 {"where": 已装/清单/待安装, "ver": "x.y.z"} 或 None。
    """
    cands = ((hwctl.MOD_INSTALLED, "已装"),
             (hwctl.MOD_PENDING, "待安装"),
             (SHARE_SCRIPTS, "清单"),
             (SCRIPTS_DIR, "清单"))
    best = None
    for d, label in cands:
        if not d:
            continue
        p = os.path.join(d, name)
        if not os.path.exists(p):
            continue
        v = s2pkg_ver(p)
        if best is None or s2ver_cmp(v, best["ver"]) > 0:
            best = {"where": label, "ver": v, "path": p}
    return best


def _migrate_ext_scripts():
    """把误落在内置区的外来脚本搬回外置目录。幂等，失败不阻断启动。"""
    if not SHARE_SCRIPTS or os.path.abspath(SHARE_SCRIPTS) == os.path.abspath(SCRIPTS_DIR):
        return 0
    moved = 0
    # 目录不存在时由我们自己建：属主必须给降权用户，否则全局 700 + root 属主
    # 会让 wocyber_S2 连目录都进不去，脚本执行直接 Permission denied(126)。
    # 已存在（fnOS 建的 wocyber_S2:wocyber_S2 700）就一律不动它 —— 那是它的 ACL 领地。
    need_own = not os.path.isdir(SHARE_SCRIPTS)
    try:
        os.makedirs(SHARE_SCRIPTS, mode=0o755, exist_ok=True)
    except Exception:
        return 0
    # 目录可能由安装器（root）先建好，也可能本就是 fnOS 给的 wocyber_S2 700。
    # 判据只看属主：不是降权用户就移交 + 给 750；已经是它就原样不动，
    # 免得把 fnOS 的 ACL 领地改成全局可读。
    try:
        _ids = s2gate.drop_ids()
        if _ids and (need_own or os.stat(SHARE_SCRIPTS).st_uid != _ids[0]):
            os.chown(SHARE_SCRIPTS, _ids[0], _ids[1])
            os.chmod(SHARE_SCRIPTS, 0o750)
    except Exception:
        pass
    for pat in ("*.sh", "*.run"):
        for f in glob.glob(os.path.join(SCRIPTS_DIR, pat)):
            if _is_builtin_script(f):
                continue
            dst = os.path.join(SHARE_SCRIPTS, os.path.basename(f))
            # 同名已在共享区：先比声明头版本，绝不盲目覆盖 —— os.replace 本身会盖掉
            # 同名，那就是"拿私有区残留的老模块顶掉共享区的新版本"。
            if os.path.isfile(dst) and s2ver_cmp(s2pkg_ver(f), s2pkg_ver(dst)) <= 0:
                # 不比共享区新（同版 / 更旧 / 两边都读不到版本）：删掉这份残留。
                # 留着不管更糟 —— list_scripts 先扫 SCRIPTS_DIR，会让旧版本在清单里
                # 顶替共享区那个新版本，变成"看得见却永远升不上去"。
                try:
                    os.remove(f)
                    moved += 1
                except Exception:
                    pass
                continue
            if _move_file(f, dst):
                moved += 1
    return moved


try:
    _moved = _migrate_ext_scripts()
except Exception:
    _moved = 0


# ---------------- 外来卡片（由 .run 安装的卡片模块） ----------------
# 卡片只做"呈现 + 把策略递到执行层"，不碰硬件；执行层文件由驱动包负责。
CARDS_DIR = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")
CARDS_STATE = os.environ.get("S2_CARDS_STATE", "/var/lib/s2-cards/active.json")
CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,40}$")
CARD_FILE_OK = (".js", ".css", ".html", ".png", ".svg", ".json")

# 卡片待安装区：单一真源在 hwctl（脚本清单要和这里读同一份目录）。
# 「移除这张卡」把卡片目录整体搬过去，卡片位真空出来；清单里随即多出一条
# 「待安装」条目，点一下就原样装回来。搬不动时退回"只记账隐藏"，不假装成功。
CARDS_PENDING = hwctl.CARDS_PENDING

# 内置卡片登记表：只登记"子类归属"，用于同子类出现多张卡时装配容器。
# span >= 6 的大卡走标签切换，span < 6 的小卡走下拉选择（也可由 card.json 显式声明）。
# 风扇不再登记内置位：该子类完全由卡片模块构成（随包带一张 fan-curve，也可另装同类卡；
# 用户把卡片全删完时 /api/cards 里就没有 fan 组了，前端据此整块隐藏，风扇转由
# s2hw-daemon 按 /etc/s2hwctl/fan.conf 继续跑）。
BUILTIN_CARDS = [
    {"id": "power-led-builtin", "title": "电源灯", "subclass": "power-led", "span": 4, "builtin": True},
    {"id": "disk-led-builtin", "title": "硬盘灯", "subclass": "disk-led", "span": 4, "builtin": True},
    {"id": "beeper-builtin", "title": "蜂鸣器", "subclass": "beeper", "span": 4, "builtin": True},
    {"id": "schedule-builtin", "title": "定时开关机", "subclass": "schedule", "span": 4, "builtin": True},
]


def _pres_of(span, decl):
    """呈现形态：显式声明优先；否则大卡标签、小卡下拉。"""
    if decl in ("tabs", "select"):
        return decl
    try:
        return "tabs" if int(span) >= 6 else "select"
    except (TypeError, ValueError):
        return "tabs"


def _cards_scan():
    """扫描 CARDS_DIR/<id>/card.json。坏文件直接跳过，不抛错（一张坏卡不能拖垮整页）。"""
    out = []
    try:
        names = sorted(os.listdir(CARDS_DIR))
    except OSError:
        return out
    for name in names:
        if not CARD_ID_RE.match(name):
            continue
        p = os.path.join(CARDS_DIR, name, "card.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:  # noqa
            continue
        if not isinstance(m, dict):
            continue
        sub = str(m.get("subclass", "")).strip()
        if not sub:
            continue
        try:
            span = int(m.get("span", 4) or 4)
        except (TypeError, ValueError):
            span = 4
        out.append({
            "id": name,
            "title": str(m.get("title", name)),
            "subclass": sub,
            "span": span,
            "presentation": _pres_of(span, m.get("presentation")),
            "version": str(m.get("version", "")),
            "ops": list(m.get("ops") or []),
            "builtin": False,
        })
    return out


def _cards_state_read():
    try:
        with open(CARDS_STATE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}
    except Exception:  # noqa
        return {}
    # 0.0.4.3：老状态里默认激活的 fan-curve 扩展卡已并入内置风扇卡，
    # 继续装配只会多出隐藏的标签栏与重复卡片。读取时一次性迁移到待安装区，
    # 卡文件不删，用户需要时仍可从待安装区装回。
    off = set(_cards_disabled(d))
    cur, lk = _sub_state(d, "fan")
    if "fan-curve" not in off and (cur == "fan-curve" or lk == "fan-curve"):
        off.add("fan-curve")
        _cards_disabled_set(d, sorted(off))
        d["fan"] = {"active": "", "locked": ""}
        try:
            _cards_state_write(d)
        except Exception:  # noqa
            pass
    return d


def _cards_state_write(d):
    with hwctl._file_lock(CARDS_STATE):
        hwctl._atomic_write(CARDS_STATE, json.dumps(d, ensure_ascii=False, indent=2))


READONLY_OPS = ("status", "list", "read", "get", "info")


def _sub_state(act, sub):
    """返回 (active_id, locked_id)。兼容旧的扁平格式 {sub: id} 与新的 {sub: {active, locked}}。"""
    v = act.get(sub)
    if isinstance(v, dict):
        return str(v.get("active") or ""), str(v.get("locked") or "")
    if isinstance(v, str):
        return v, ""
    return "", ""


def _sub_state_set(act, sub, active=None, locked=None):
    cur_id, cur_lk = _sub_state(act, sub)
    nid = cur_id if active is None else active
    nlk = cur_lk if locked is None else locked
    act[sub] = {"active": nid, "locked": nlk}
    return nid, nlk


def _cards_disabled(act):
    v = act.get("__disabled__")
    return [str(x) for x in v] if isinstance(v, list) else []


def _cards_disabled_set(act, ids):
    act["__disabled__"] = sorted(set(str(x) for x in ids))


# ---- 卡片位 ↔ 待安装区 ------------------------------------------------------
def _card_dir(cid):
    return os.path.join(CARDS_DIR, cid)


def _card_move_to_pending(cid):
    """把已装卡片整体搬到待安装区。返回 (ok, 说明文案)，失败不抛错。

    搬走而不是删掉：卡片只是"从卡片位退下"，本体留着，随时能从清单装回来。
    """
    src = _card_dir(cid)
    dst = os.path.join(CARDS_PENDING, cid)
    if not os.path.isdir(src):
        return False, "卡片目录已不在磁盘上（此前可能已被搬走）"
    try:
        os.makedirs(CARDS_PENDING, exist_ok=True)
        if os.path.isdir(dst):                       # 旧待安装副本一律作废，避免叠壳
            shutil.rmtree(dst, ignore_errors=True)
        shutil.move(src, dst)
        return True, "已移到待安装区，脚本窗口的清单里会多出一条「待安装」，点它即可装回来"
    except Exception as e:  # noqa
        return False, "移到待安装区失败（%s）；卡片文件仍留在卡片位，只是界面上被隐藏" % e


def _card_install_from_pending(cid):
    """把待安装区里的卡片装回卡片位并切到它。返回 (ok, 文案)。"""
    if not CARD_ID_RE.match(cid or ""):
        return False, "卡片 id 不合法"
    src = os.path.join(CARDS_PENDING, cid)
    dst = _card_dir(cid)
    if not os.path.isfile(os.path.join(src, "card.json")):
        return False, "待安装区里没有这张卡"
    if os.path.isdir(dst):
        return False, "这张卡已经在卡片位上了"
    meta = {}
    try:
        with open(os.path.join(src, "card.json"), "r", encoding="utf-8") as f:
            meta = json.load(f) or {}
    except Exception:  # noqa
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    try:
        os.makedirs(CARDS_DIR, exist_ok=True)
        shutil.move(src, dst)
    except Exception as e:  # noqa
        return False, "安装失败：%s" % e
    st = _cards_state_read()
    _cards_disabled_set(st, [x for x in _cards_disabled(st) if x != cid])
    sub = str(meta.get("subclass") or "").strip()
    if sub:
        _sub_state_set(st, sub, active=cid, locked="")
    _cards_state_write(st)
    return True, "已安装「%s」并切换到它" % str(meta.get("title") or cid)


def cards_payload():
    """所有子类的成员清单 + 当前生效卡片 + 锁定状态。

    前端只要该子类出现外来卡就装配容器（单卡也出标签条）。
    BUILTIN_CARDS 只登记"确有内置控件的子类"；风扇这类纯卡片子类不登记，
    卡片全被移除时这里就没有该子类的组，前端据此把整块卡片位隐藏。
    """
    act = _cards_state_read()
    off = set(_cards_disabled(act))
    groups = {}
    for c in BUILTIN_CARDS:
        groups.setdefault(c["subclass"], []).append(
            dict(c, presentation=_pres_of(c["span"], None), ops=[]))
    for c in _cards_scan():
        if c["id"] in off:
            continue
        groups.setdefault(c["subclass"], []).append(c)
    out = []
    for sub, members in groups.items():
        pres = "tabs" if any(m["presentation"] == "tabs" for m in members) else "select"
        ids = [m["id"] for m in members]
        ext = [m["id"] for m in members if not m.get("builtin")]
        cur, lock = _sub_state(act, sub)
        if cur in ids and (cur in ext or not ext):
            active = cur
        else:
            # 有外来卡时内置位只当挂载锚点，不占「生效」名额：哪怕旧状态里存的是 builtin，
            # 也落到外来卡上，否则 cards_guard 会把这张卡自己的写操作判成待机
            active = ext[0] if ext else ids[0]
        out.append({"subclass": sub, "presentation": pres, "active": active,
                    "locked": lock if lock in ids else "",
                    "members": members, "disabled": sorted(off)})
    return {"ok": True, "data": {"dir": CARDS_DIR, "groups": out}}


# ---- 风扇子类的兜底：卡片全移除后回到应用自带默认曲线 --------------------------
# 卡片全部移除时交还系统原生温控（与 hwctl.NATIVE_FAN 口径一致），不再留自定义曲线。
# 后面的温度/占空比锚点仅作字段占位，native 模式下 daemon 不读取。
FAN_PARAMS_CONF = os.environ.get("S2_FAN_CONF", "/etc/s2hwctl/fan.conf")
FAN_PARAMS_DEFAULTS = [
    ("POLICY", "native"), ("MODE", "native"), ("TEMP_PROFILE", "native"), ("FAN_UI_MODE", "native"),
    ("HDD_T1", "42"), ("HDD_T2", "48"), ("HDD_T3", "52"), ("HDD_T4", "55"),
    ("HDD_D2", "30"), ("HDD_D3", "70"),
    ("CPU_T1", "60"), ("CPU_T2", "65"), ("CPU_T3", "72"), ("CPU_T4", "80"),
    ("CPU_D2", "30"), ("CPU_D3", "70"),
]


def _fan_restore_defaults():
    """把 fan.conf 复位成系统原生温控（与 hwctl.NATIVE_FAN 一致），白名单外的键原样保留。返回是否真的写了盘。"""
    if not os.path.isdir(os.path.dirname(FAN_PARAMS_CONF)):
        return False                        # 控制台自己的配置目录还没建，不动任何文件
    keys = set(k for k, _ in FAN_PARAMS_DEFAULTS)
    keep = []
    try:
        with open(FAN_PARAMS_CONF, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.split("=", 1)[0].strip() in keys:
                    continue
                keep.append(s)
    except OSError:
        keep = []
    body = ["# 控制台卡片框架复位：风扇卡片已全部移除，交还系统原生温控"]
    body += ["%s=%s" % (k, v) for k, v in FAN_PARAMS_DEFAULTS]
    body += keep
    try:
        with hwctl._file_lock(FAN_PARAMS_CONF):
            hwctl._atomic_write(FAN_PARAMS_CONF, "\n".join(body) + "\n")
    except OSError:
        return False
    return True


def _after_card_removed(subclass):
    """卡片被移除后的收尾。风扇子类一张不剩就复位策略参数，返回要拼进提示的短句。"""
    if subclass != "fan":
        return ""
    for g in cards_payload()["data"]["groups"]:
        if g["subclass"] == "fan":
            return ""                       # 还有别的风扇卡在，交给它继续管
    if _fan_restore_defaults():
        return "；风扇卡片已全部移除，已交还系统原生温控"
    return ""


def cards_find(cid):
    """(group, member) 或 None"""
    for g in cards_payload()["data"]["groups"]:
        for m in g["members"]:
            if m["id"] == cid:
                return g, m
    return None


def cards_guard(cid, op):
    """互锁：同一子类里只有当前生效的卡片允许写操作，待机卡只读。
    返回 (ok, msg)。"""
    hit = cards_find(cid)
    if not hit:
        return False, "卡片不存在：%s" % cid
    g, m = hit
    if m.get("builtin") or op in READONLY_OPS:
        return True, ""
    if g["active"] != cid:
        name = g["active"]
        for x in g["members"]:
            if x["id"] == name:
                name = x.get("title") or name
                break
        return False, "「%s」当前处于待机（生效的是「%s」）。互锁：同一子类同时只有一张卡能写，先切到它再操作。" % (
            m.get("title") or cid, name)
    return True, ""



def card_dir(cid):
    if not CARD_ID_RE.match(cid or ""):
        return None
    d = os.path.join(CARDS_DIR, cid)
    return d if os.path.isdir(d) else None


def card_run(cid, op, params, timeout=20):
    """执行卡片自带的 run.sh —— 卡片唯一的写面，argv: op + JSON。"""
    okg, msgg = cards_guard(cid, op)
    if not okg:
        return {"ok": False, "code": "standby", "msg": msgg}
    d = card_dir(cid)
    if not d:
        return {"ok": False, "msg": "卡片不存在：%s" % cid}
    try:
        with open(os.path.join(d, "card.json"), "r", encoding="utf-8") as f:
            ops = list(json.load(f).get("ops") or [])
    except Exception:  # noqa
        return {"ok": False, "msg": "card.json 读取失败"}
    if op not in ops:
        return {"ok": False, "msg": "不支持的 op：%s" % op}
    sh = os.path.join(d, "run.sh")
    if not os.path.isfile(sh):
        return {"ok": False, "msg": "卡片缺少 run.sh"}
    try:
        r = subprocess.run(["/bin/bash", sh, str(op), json.dumps(params or {}, ensure_ascii=False)],
                           cwd=d, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "执行超时"}
    out = (r.stdout or b"").decode("utf-8", errors="replace").strip()
    if r.returncode != 0 and not out:
        return {"ok": False, "msg": (r.stderr or b"").decode("utf-8", errors="replace").strip()[:400] or "执行失败"}
    try:
        return json.loads(out.splitlines()[-1])
    except Exception:  # noqa
        return {"ok": r.returncode == 0, "msg": out[:400]}

JOBS = {}
JOB_LOCK = threading.Lock()
AGENT_OK = None


# ---------------- pid ----------------
def write_pid():
    p = os.environ.get("S2_PID_FILE")
    if p:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(str(os.getpid()))
        except Exception:
            pass


# ---------------- 硬件操作分发 ----------------
def agent_call(op, params):
    try:
        req = urllib.request.Request(
            AGENT + "/hw",
            data=json.dumps({"op": op, "params": params}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, timeout=15)
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa
        return {"ok": False, "msg": "硬件代理不可用：%s" % e}


def hw_call(op, params):
    global AGENT_OK
    if hwctl.is_root():
        ok, data = hwctl.dispatch(op, params)
        return {"ok": ok, "msg": data if isinstance(data, str) else "",
                "data": data if not isinstance(data, str) else None}
    if AGENT_OK is None:
        try:
            with urllib.request.urlopen(AGENT + "/ping", timeout=2) as r:
                AGENT_OK = (r.status == 200)
        except Exception:
            AGENT_OK = False
    if AGENT_OK:
        return agent_call(op, params)
    # 0.0.2.9 非 root 且无 agent 的只读兜底：采集函数内任一文件竞态/格式异常
    # 不能让整个接口 500；失败时返回结构化错误，前端可读到 msg 而非空白。
    if op in ("status", "sensor"):
        try:
            data = hwctl.collect_status() if op == "status" else hwctl.collect_sensor()
            return {"ok": True, "msg": "readonly", "data": data}
        except Exception as e:  # noqa
            return {"ok": False, "msg": "状态采集失败：%s" % e}
    return {"ok": False, "msg": "当前为应用用户且未部署硬件代理，无法写入硬件；"
                               "请以 root 部署 s2hw-agent，或在应用中心改用 root 安装。"}


# ---------------- 脚本任务（pty 交互会话） ----------------
# 用 pty.fork() 跑脚本而不是管道采集，这样脚本里的 read / select / y-n
# 都能通过网页输入框实时应答；同时也能拿到真正的退出码和 ANSI 颜色。
def _sudo_requires_drop(sudo):
    """s2gate 的 sudo=0 表示脚本声明 root=0，必须降权执行。"""
    try:
        return int(sudo) == 0
    except (TypeError, ValueError):
        return False


def _prepare_script_child(cwd, sudo):
    """在 pty 子进程 execv 前设置环境并按网关判定降权；失败由调用方 fail closed。"""
    os.environ["TERM"] = "xterm-256color"
    os.environ.setdefault(
        "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    if _sudo_requires_drop(sudo) and hasattr(os, "geteuid") and os.geteuid() == 0:
        pw = pwd.getpwnam(s2gate.GATE_USER)
        if pw.pw_uid == 0 or pw.pw_gid == 0:
            raise RuntimeError("脚本降权用户 %s 不能是 root" % s2gate.GATE_USER)
        os.environ["HOME"] = pw.pw_dir
        os.environ["LOGNAME"] = pw.pw_name
        os.environ["USER"] = pw.pw_name
        setgroups = getattr(os, "setgroups", None)
        if setgroups:
            setgroups([])
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
    else:
        os.environ.setdefault("HOME", os.path.expanduser("~"))
    os.chdir(cwd or "/")


def _pty_run(job, argv, cwd, sudo=1):
    """按 s2gate 判定运行脚本，采集交互输出和退出码。"""
    pid, fd = pty.fork()
    if pid == 0:
        try:
            _prepare_script_child(cwd, sudo)
        except Exception as e:  # noqa
            try:
                os.write(2, ("[脚本启动失败] 降权或环境准备失败：%s\n" % e).encode(
                    "utf-8", "replace"))
            except Exception:  # noqa
                pass
            os._exit(127)
        try:
            os.execv(argv[0], argv)
        except Exception:
            os._exit(127)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
    except Exception:
        pass
    with JOB_LOCK:
        JOBS[job]["fd"] = fd
        JOBS[job]["pid"] = pid
        JOBS[job]["phase"] = 2
    while True:
        try:
            r, _, _ = select.select([fd], [], [], 0.2)
        except OSError:
            break
        if not r:
            if JOBS.get(job, {}).get("killed"):
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            continue
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        with JOB_LOCK:
            JOBS[job]["buf"].extend(data)
            if len(JOBS[job]["buf"]) > 65536:
                del JOBS[job]["buf"][:8192]
    try:
        _, status = os.waitpid(pid, 0)
        rc = (os.waitstatus_to_exitcode(status)
              if hasattr(os, "waitstatus_to_exitcode") else (status >> 8))
    except Exception:
        rc = None
    try:
        os.close(fd)
    except Exception:
        pass
    with JOB_LOCK:
        JOBS[job]["fd"] = None
    return rc


def start_job(path, builtin=False, remote="", session="", sudo=1):
    """通过网页访问授权后，按 s2gate 判定身份运行脚本并记录任务来源。"""
    job = "j%d" % int(time.time() * 1000)
    with JOB_LOCK:
        JOBS[job] = {"buf": bytearray(), "fd": None, "pid": None,
                     "killed": False, "done": False, "rc": None,
                      "t": time.time(), "phase": 0, "remote": remote, "session": session,
                     "builtin": bool(builtin) or _is_builtin_script(path)}
    def run():
        try:
            # .run 安装包：跑之前先记下"在位模块"，跑完后拿它判断到底装没装成。
            is_run = str(path).endswith(".run")
            before = set()
            if is_run:
                try:
                    before = hwctl.mod_state_snapshot()
                except Exception:  # noqa
                    before = set()
            run_as = "降权身份" if _sudo_requires_drop(sudo) else "控制台服务权限"
            with JOB_LOCK:
                JOBS[job]["buf"].extend(
                    (u"\n[脚本启动] 以%s执行\n\n" % run_as).encode("utf-8"))
            rc = _pty_run(job, ["/bin/bash", path], os.path.dirname(path), sudo=sudo)
            # 装成功了就把安装包收进「已装」区：清单里不再留一个已经装完的安装包，
            # 否则待安装条目一出现就有两个同名（一个安装包 + 一个待安装）。
            # 判据①退出码 0；判据②退出码非 0、但模块确实落位了（有的安装器收尾语句
            # 的返回码不是 0，只看 rc 会把装好的包又赖在清单里）。
            parked = ("", False)
            if is_run:
                ok_run = (rc == 0)
                if not ok_run:
                    try:
                        landed = hwctl.mod_state_snapshot() - before
                    except Exception:      # noqa
                        landed = set()
                    if landed:
                        ok_run = True
                        names = u"、".join(sorted(x.split(":", 1)[1] for x in landed))
                        with JOB_LOCK:
                            JOBS[job]["buf"].extend(
                                (u"\n[三态] 返回码 %s，但模块已落位（%s），按装成处理\n"
                                 % (rc, names)).encode("utf-8"))
                if ok_run:
                    try:
                        parked = hwctl.park_installed(path)
                    except Exception:          # noqa
                        parked = (False, "搬到已装区失败（异常）")
            with JOB_LOCK:
                if parked[1]:
                    JOBS[job]["buf"].extend((u"\n[三态] %s\n" % parked[1]).encode("utf-8"))
                JOBS[job]["rc"] = rc
                JOBS[job]["done"] = True
            s2gate.log_rc(os.path.dirname(path), os.path.basename(path), job, rc)
        except Exception as e:  # noqa
            with JOB_LOCK:
                JOBS[job]["buf"].extend(("执行异常：%s\n" % e).encode("utf-8"))
                JOBS[job]["done"] = True
                JOBS[job]["rc"] = 1

    threading.Thread(target=run, daemon=True).start()
    return job


def script_info(name, scratch=False):
    """按名字取脚本的完整信息（含 builtin 标记）。"""
    for s in hwctl.list_scripts():
        if s["name"] == name:
            return s
    if scratch:                      # 隔离区里的脚本可试跑，但不进列表
        p = os.path.join(script_target_dir(), s2gate.SCRATCH, name)
        if os.path.isfile(p):
            return {"name": name, "path": p, "builtin": False, "scratch": True}
    return None


def script_by_name(name, scratch=False):
    s = script_info(name, scratch)
    return s["path"] if s else None


# ---------------- 控制台访问边界 ----------------
# 控制台只许局域网来。要公网访问必须显式设 S2_ALLOW_ANY_IP=1。
LAN_ONLY = os.environ.get("S2_ALLOW_ANY_IP", "") != "1"



def _is_lan_ip(ip):
    """来源是否本机/局域网。IPv4 私网段 + 回环 + link-local，IPv6 fc00::/7 与 fe80::/10。"""
    ip = (ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    if ip in ("", "127.0.0.1", "::1"):
        return True
    parts = ip.split(".")
    if len(parts) == 4:
        try:
            a, b = int(parts[0]), int(parts[1])
        except Exception:
            return False
        if a in (10, 127):
            return True
        if a == 192 and b == 168:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if a == 169 and b == 254:
            return True
        return False
    low = ip.lower()
    return low.startswith(("fc", "fd", "fe8", "fe9", "fea", "feb"))


AUDIT_LOCK = threading.Lock()
AUDIT_LIMIT = 2 * 1024 * 1024
ACCESS_LOCK = threading.Lock()
ACCESS_SESSIONS = {}             # random cookie -> source IP and expiry
ACCESS_FAILS = {}                # source IP -> failed access-token timestamps
ACCESS_COOKIE = "s2access"
ACCESS_TTL = 12 * 60 * 60
ACCESS_FAIL_LIMIT = 8
ACCESS_FAIL_WINDOW = 300


def _same_secret(left, right):
    return secrets.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


def _audit_event(event, path, remote, actor="none"):
    """Append a bounded audit record; never include request bodies or query strings."""
    record = json.dumps({"time": int(time.time()), "event": event,
                         "path": path, "remote": remote, "actor": actor},
                        ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    target = os.path.join(VAR_DIR, "audit.log")
    with AUDIT_LOCK:
        try:
            os.makedirs(VAR_DIR, mode=0o700, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(target, flags, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
                if st.st_size >= AUDIT_LIMIT:
                    os.ftruncate(fd, 0)
                    os.write(fd, b'{"event":"rotation"}\n')
                os.write(fd, record)
            finally:
                os.close(fd)
        except OSError:
            pass


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "S2HW/1.0"

    def log_message(self, fmt, *args):  # 精简访问日志
        sys.stderr.write("[%s] %s\n" % (time.strftime("%F %T"), fmt % args))

    # ---- helpers ----
    def _session_token(self):
        for part in (self.headers.get("Cookie", "") or "").split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == ACCESS_COOKIE:
                return urllib.parse.unquote(value)[:128]
        return ""

    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _access_ok(self):
        if not ACCESS_TOKEN:
            return True
        sid = self._session_token()
        remote = self.client_address[0] if self.client_address else ""
        now = time.time()
        with ACCESS_LOCK:
            for key in [k for k, v in ACCESS_SESSIONS.items() if v[1] <= now]:
                ACCESS_SESSIONS.pop(key, None)
            session = ACCESS_SESSIONS.get(sid)
            return bool(session and session[0] == remote and session[1] > now)

    def _access_denied(self):
        if self.path.split("?", 1)[0].startswith("/api/"):
            self._json({"ok": False, "code": "access_required", "access_required": True,
                        "msg": "请先输入控制台访问口令"}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

    def _access_login_page(self):
        html = ('''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>S2 控制台验证</title>''' + FIRST_SCREEN_PRELOADS + '''<style>body{font:16px system-ui;background:#101722;color:#eef;margin:0;min-height:100vh;display:grid;place-items:center}.box{width:min(360px,85vw);padding:28px;border:1px solid #35445c;border-radius:16px;background:#182334}input,button{box-sizing:border-box;width:100%;padding:12px;margin-top:12px;border-radius:9px}input{background:#0e1725;color:#fff;border:1px solid #52627b}button{background:#4b8cff;color:white;border:0;font-weight:700}#err{color:#ff9b9b;min-height:1.4em}</style><main class="box"><h2>S2 硬件控制台</h2><p>请输入安装时设置的访问口令</p><form id="f"><input id="t" type="password" autocomplete="current-password" required autofocus maxlength="128"><button>进入控制台</button><div id="err" role="alert"></div></form></main><script>f.onsubmit=async e=>{e.preventDefault();err.textContent='正在验证…';try{let r=await fetch('/api/access/login',{method:'POST',headers:{'Content-Type':'application/json','X-S2-Request':'1'},credentials:'same-origin',body:JSON.stringify({token:t.value})});let d=await r.json();if(d.ok)location.replace('/');else{err.textContent=d.msg||'验证失败';t.value='';t.focus()}}catch(_){err.textContent='连接失败，请重试'}}</script></html>''').encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(html)

    def _access_login(self, body):
        remote = self.client_address[0] if self.client_address else ""
        now = time.time()
        with ACCESS_LOCK:
            recent = [t for t in ACCESS_FAILS.get(remote, ()) if now - t < ACCESS_FAIL_WINDOW]
            if recent:
                ACCESS_FAILS[remote] = recent
            else:
                ACCESS_FAILS.pop(remote, None)
            locked = len(recent) >= ACCESS_FAIL_LIMIT
        if locked:
            return self._json({"ok": False, "msg": "尝试次数过多，请 5 分钟后再试"}, 429)
        got = str(body.get("token", "")) if isinstance(body, dict) else ""
        if not ACCESS_TOKEN or not _same_secret(got, ACCESS_TOKEN):
            with ACCESS_LOCK:
                ACCESS_FAILS.setdefault(remote, []).append(now)
            _audit_event("access:fail", "/api/access/login", remote)
            return self._json({"ok": False, "msg": "访问口令不正确"}, 401)
        with ACCESS_LOCK:
            ACCESS_FAILS.pop(remote, None)
            if len(ACCESS_SESSIONS) >= 512:
                for key in [k for k, v in ACCESS_SESSIONS.items() if v[1] <= now]:
                    ACCESS_SESSIONS.pop(key, None)
            sid = secrets.token_urlsafe(32)
            ACCESS_SESSIONS[sid] = (remote, now + ACCESS_TTL)
        _audit_event("access:success", "/api/access/login", remote)
        return self._json({"ok": True}, headers={
            "Set-Cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict"
                          % (ACCESS_COOKIE, sid, ACCESS_TTL)})

    def _write_origin_ok(self):
        site = self.headers.get("Sec-Fetch-Site", "")
        if site:
            return site in ("same-origin", "none")
        origin = self.headers.get("Origin")
        if not origin:
            return True  # Non-browser clients still need a valid web access session.
        try:
            parsed = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        if (parsed.scheme not in ("http", "https") or parsed.username is not None
                or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
            return False
        # Forwarding headers are client-controlled unless a trusted proxy strips and
        # rewrites them. This service has no trusted-proxy configuration, so do not
        # use X-Forwarded-Host as an alternate same-origin authority.
        return parsed.netloc.lower() == self.headers.get("Host", "").lower()

    def _body(self):
        self._body_error = None
        if (self.headers.get("Transfer-Encoding", "") or "").strip().lower() not in ("", "identity"):
            self.close_connection = True
            self._body_error = 400
            return {}
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            self._body_error = 400
            return {}
        if n < 0:
            self.close_connection = True
            self._body_error = 400
            return {}
        if n > 512 * 1024:
            self.close_connection = True
            self._body_error = 413
            return {}
        if not n:
            return {}
        raw = self.rfile.read(n)
        if len(raw) != n:
            self.close_connection = True
            self._body_error = 400
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            self._body_error = 400
            return {}
        if not isinstance(obj, dict):
            self._body_error = 400
            return {}
        return obj

    def _require_scope(self, scope):
        if not self._access_ok():
            self._access_denied()
            return False
        remote = self.client_address[0] if self.client_address else ""
        _audit_event("authz:allow", urllib.parse.urlsplit(self.path).path,
                     remote, "web-access:" + scope)
        return True

    def _lan_denied(self):
        """控制台只许局域网/本机来。默认开启；S2_ALLOW_ANY_IP=1 才放开。"""
        if not LAN_ONLY:
            return False
        ip = self.client_address[0] if self.client_address else ""
        if _is_lan_ip(ip):
            return False
        self._json({"ok": False, "code": "lan_only",
                    "msg": "控制台只允许局域网访问（本次来源 %s）。"
                           "确实需要公网访问：设置环境变量 S2_ALLOW_ANY_IP=1 后重启应用。" % ip}, 403)
        return True

    def _static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = path.lstrip("/").split("?")[0]
        if ".." in rel:
            self.send_error(403)
            return
        if rel.startswith("cards/"):
            self._card_static(rel[len("cards/"):])
            return
        full = os.path.join(PUBLIC, rel)
        if not os.path.isfile(full):
            full = os.path.join(PUBLIC, "index.html")
        ctype = "text/html; charset=utf-8"
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        # Versioned JS/CSS URLs are immutable per query version; long-lived
        # caching avoids retransferring the UI bundle on repeat mobile visits.
        # HTML and unversioned assets still revalidate so releases take effect.
        versioned_asset = (
            os.path.splitext(full)[1] in (".js", ".css")
            and re.search(r"(?:^|&)v=[0-9A-Za-z._-]+(?:&|$)", urllib.parse.urlsplit(self.path).query)
        )
        use_gzip = (versioned_asset and rel in GZIP_STATIC
                    and "gzip" in self.headers.get("Accept-Encoding", "").lower())
        if use_gzip:
            data = GZIP_STATIC[rel]
        else:
            with open(full, "rb") as f:
                data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header(
            "Cache-Control",
            "private, max-age=31536000, immutable" if versioned_asset else "no-cache",
        )
        self.end_headers()
        self.wfile.write(data)

    def _card_static(self, rel):
        """/cards/<id>/<file> —— 只服务已安装卡片目录内的静态资源。"""
        parts = rel.split("/")
        if len(parts) < 2 or not CARD_ID_RE.match(parts[0]):
            self.send_error(404)
            return
        d = card_dir(parts[0])
        fn = "/".join(parts[1:])
        # 0.0.3.1 路径穿越加固：原判断只挡 ".."，若 fn 以 / 开头，
        # os.path.join(d, "/etc/x.js") 会丢弃 d 直接落到绝对路径。
        # 归一化 + lstrip("/") 后再用 realpath 确认仍落在卡片目录内。
        fn = os.path.normpath(fn).lstrip("/")
        if not d or fn.startswith("..") or os.path.isabs(fn) or ".." in fn.split(os.sep) or not fn.endswith(CARD_FILE_OK):
            self.send_error(404)
            return
        full = os.path.join(d, fn)
        try:
            root_real = os.path.realpath(d)
            full_real = os.path.realpath(full)
            if os.path.commonpath([root_real, full_real]) != root_real:
                self.send_error(404)
                return
        except (ValueError, OSError):
            self.send_error(404)
            return
        if not os.path.isfile(full):
            self.send_error(404)
            return
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        else:
            ctype = "image/svg+xml"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---- GET ----
    def do_GET(self):
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        if path == "/login":
            self._access_login_page()
            return
        if path == "/api/access/state":
            self._json({"ok": True, "enabled": bool(ACCESS_TOKEN),
                        "authenticated": self._access_ok()})
            return
        # 首屏加速：版本化的 UI 静态资产（?v=）是公开样式/脚本，不含任何数据或口令，
        # 允许在登录页阶段预取。这样用户输入口令的几秒里浏览器已把首屏 CSS/JS 下载并
        # 缓存（immutable），登录后跳转立即可用；/api/* 与主页面 HTML 仍严格鉴权。
        preloadable = (re.search(r"(?:^|&)v=[0-9A-Za-z._-]+(?:&|$)", urllib.parse.urlsplit(self.path).query)
                       and os.path.splitext(path)[1].lower() in (".css", ".js", ".png", ".svg"))
        if ACCESS_TOKEN and not self._access_ok() and not preloadable:
            self._access_denied()
            return
        if not path.startswith("/api/"):
            self._static(path)
            return
        if path == "/api/state":
            self._json(hw_call("status", {}))
        elif path == "/api/sensor":
            # 0.0.2.9 统一走 hw_call：root/agent 两条路径都经 dispatch 的异常兜底，
            # 非 root 无 agent 时走下方 readonly 兜底，不再裸调导致 500。
            self._json(hw_call("sensor", {}))
        elif path == "/api/log":
            name = self.path.split("name=")[-1].split("&")[0] if "name=" in self.path else "app"
            self._json(hw_call("logs", {"name": name}))
        elif path == "/api/script/poll":
            job = self.path.split("job=")[-1].split("&")[0] if "job=" in self.path else ""
            remote = self.client_address[0] if self.client_address else ""
            with JOB_LOCK:
                info = JOBS.get(job)
                if not info:
                    self._json({"ok": True, "data": "", "done": True, "rc": None})
                    return
                if (info.get("remote") != (self.client_address[0] if self.client_address else "")
                        or not _same_secret(info.get("session", ""), self._session_token())):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
                data = bytes(info["buf"])
                info["buf"].clear()
            self._json({"ok": True, "data": data.decode("utf-8", errors="replace"),
                        "done": info["done"], "rc": info["rc"]})
        elif path == "/api/script/get":
            name = os.path.basename(urllib.parse.unquote(
                self.path.split("name=")[-1].split("&")[0])).replace("..", "")
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "读取失败：%s" % e})
                return
            self._json({"ok": True, "name": name, "content": content,
                        "size": os.path.getsize(p),
                        "builtin": _is_builtin_script(p)})
        elif path == "/api/cards":
            self._json(cards_payload())
        elif path == "/api/script/gate":
            # 脚本网关状态：开关、领证表、日志尾巴（脚本网关-1.0.0）
            base = script_target_dir()
            table = s2gate.load_allow(base)
            lp = s2gate.EXEC_LOG if os.path.isfile(s2gate.EXEC_LOG) else s2gate.log_file(base)
            tail = []
            try:
                with open(lp, "r", encoding="utf-8", errors="replace") as f:
                    tail = f.read().splitlines()[-20:]
            except Exception:
                pass
            self._json({"ok": True, "data": {
                "enabled": s2gate.enabled(),
                "user": s2gate.GATE_USER,
                "allow_count": len(table),
                "allow": {k: {"sudo": v.get("sudo", 1), "flags": v["flags"],
                              "sha": v["sha"][:16]} for k, v in table.items()},
                "log_path": lp,
                "log_tail": tail,
            }})
        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)

    # ---- POST ----
    def do_POST(self):
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        if not self._write_origin_ok():
            self.close_connection = True
            self._json({"ok": False, "code": "cross_site", "msg": "拒绝跨站写请求"}, 403)
            return
        if self.headers.get("X-S2-Request") != "1":
            self.close_connection = True
            self._json({"ok": False, "code": "missing_request_header",
                        "msg": "请求缺少安全校验头"}, 403)
            return

        if ACCESS_TOKEN and path != "/api/access/login" and not self._access_ok():
            self._access_denied()
            return

        if path == "/api/script/upload":
            if not self._require_scope("scripts"):
                return
            # 原始字节上传（.run 自解压安装包含二进制负载，必须最先读请求体。
            # 不能用 _body()：它会把 body 读空并做 JSON 解析，破坏二进制内容。）
            # 1.0.0 起过脚本网关：协议声明 + 语法闸 + 大小上限 + ?scratch=1 隔离区。
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            name = os.path.basename(urllib.parse.unquote(qs.get("name", [""])[0])).replace("..", "")
            if not name:
                self._json({"ok": False, "code": "no_name", "msg": "缺少 name"})
                return
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            # 0.0.3.1：内置脚本名是受信任的 root 脚本标识，随包自带且 UI 只读。
            # 若允许上传同名文件覆盖，LAN 内任意客户端即可免口令写入并以 root 执行。
            # 上传/保存一律拒绝内置保留名（隔离区 scratch 同样拒绝，避免发布时进入信任链）。
            if name in BUILTIN_SCRIPT_NAMES:
                self._json({"ok": False, "code": "builtin_name",
                            "msg": "「%s」是内置保留脚本（随包自带、只读），不能上传覆盖" % name})
                return
            if (self.headers.get("Transfer-Encoding", "") or "").strip().lower() not in ("", "identity"):
                self.close_connection = True
                self._json({"ok": False, "msg": "不支持分块上传"}, 400)
                return
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                self.close_connection = True
                self._json({"ok": False, "msg": "上传长度无效"}, 400)
                return
            if n <= 0:
                self._json({"ok": False, "code": "empty", "msg": "空文件"})
                return
            if n > s2gate.MAX_UPLOAD:
                self.close_connection = True
                self._json({"ok": False, "code": "too_big",
                            "msg": "超过 %d KB 上限" % (s2gate.MAX_UPLOAD // 1024)}, 413)
                return
            raw = self.rfile.read(n)
            if len(raw) != n:
                self.close_connection = True
                self._json({"ok": False, "msg": "上传数据不完整"}, 400)
                return
            base = script_target_dir()
            scratch = str(qs.get("scratch", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            # 拖入即比对版本：同名模块已在这台机器上（已装 / 清单里 / 待安装区）时，
            # 不比就盖等于"拿旧的把新的顶掉"。不更新就把判断权交回用户 ——
            # 前端弹一句确认，用户认了才带 force=1 重传。
            force = str(qs.get("force", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            incoming = s2pkg_ver_bytes(raw)
            ex = _mod_existing(name) if not scratch else None
            up_from = ""
            if not scratch and incoming and ex and ex["ver"]:
                c = s2ver_cmp(incoming, ex["ver"])
                if c == 0:
                    # 同版本且逐字节一致，而且它本来就在清单里：这份已经在这儿了，
                    # 不用再问一遍也不用重放。已装/待安装区里那份不适用 —— 那正是
                    # 用户想重新放回清单的情况，得让他自己确认覆盖。
                    try:
                        same = (ex["where"] == "清单"
                                and s2gate.sha256_file(ex["path"]) == s2gate.sha256_bytes(raw))
                    except Exception:
                        same = False
                    if same:
                        self._json({"ok": True,
                                    "msg": "「%s」已在%s（v%s），内容完全一致，不需要再放一遍"
                                           % (name, ex["where"], ex["ver"]),
                                    "scripts": hwctl.list_scripts()})
                        return
                if c > 0:
                    up_from = ex["ver"]
                elif not force:
                    self._json({"ok": False, "code": "ver_not_newer", "need_confirm": True,
                                "cmp": {"name": name, "new_ver": incoming,
                                        "old_ver": ex["ver"], "where": ex["where"]},
                                "msg": "「%s」已有%s的 v%s，这次拖入的是 v%s，不是更新的版本。"
                                       "要用这份覆盖 v%s 吗？" % (
                                           name, ex["where"], ex["ver"], incoming, ex["ver"])})
                    return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=scratch)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            if up_from:
                msg = "已升级 %s：v%s → v%s（%s）" % (
                    os.path.basename(dst), up_from, incoming, detail)
            elif ex and incoming and s2ver_cmp(incoming, ex["ver"]) == 0:
                msg = "已用 v%s 覆盖%s那份（%s）" % (incoming, ex["where"], detail)
            else:
                msg = "已保存 %s（%s）" % (os.path.basename(dst), detail)
            self._json({"ok": True, "msg": msg,
                        "gate": {"code": code, "detail": detail, "scratch": scratch},
                        "scripts": hwctl.list_scripts()})
            return

        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            self.close_connection = True
            self._json({"ok": False, "msg": "请求必须使用 JSON 格式"}, 415)
            return

        body = self._body()
        if self._body_error:
            self._json({"ok": False, "msg": "请求体格式错误" if self._body_error == 400 else "请求体过大"},
                       self._body_error)
            return

        # 网页会话统一授权；脚本输入、终止还需核对任务来源。
        if path == "/api/access/login":
            pass
        elif path == "/api/script/start":
            name = os.path.basename(str(body.get("name", ""))) if isinstance(body, dict) else ""
            info = script_info(name, scratch=bool(body.get("scratch"))) if name else None
            required = "control" if info and info.get("builtin") else "scripts"
            if not self._require_scope(required):
                return
        elif path == "/api/script/write":
            job = str(body.get("job", "")) if isinstance(body, dict) else ""
            with JOB_LOCK:
                info = JOBS.get(job) if job else None
                if (info and (info.get("remote") != (self.client_address[0] if self.client_address else "")
                              or not _same_secret(info.get("session", ""), self._session_token()))):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
            if info and not self._require_scope("control" if info.get("builtin") else "scripts"):
                return
        elif path == "/api/script/kill":
            job = str(body.get("job", "")) if isinstance(body, dict) else ""
            with JOB_LOCK:
                info = JOBS.get(job) if job else None
                if (info and (info.get("remote") != (self.client_address[0] if self.client_address else "")
                              or not _same_secret(info.get("session", ""), self._session_token()))):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
                builtin_job = bool(info and info.get("builtin"))
            if not self._require_scope("control" if builtin_job else "scripts"):
                return
        elif path.startswith("/api/script/"):
            if not self._require_scope("scripts"):
                return
        elif path == "/api/hw":
            op = body.get("op") if isinstance(body, dict) else None
            if op not in ("status", "sensor", "hwinfo", "logs", "schedule_info"):
                if not self._require_scope("control"):
                    return
        elif path == "/api/cards/run":
            if not self._require_scope("control"):
                return
        elif path.startswith(("/api/cards/", "/api/modules/", "/api/installed/")) or path == "/api/restart":
            if not self._require_scope("control"):
                return
        else:
            if not self._require_scope("control"):
                return

        if path == "/api/cards/activate":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            lock = body.get("lock")          # None=不变 / True=锁定 / False=解锁
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # locked 只当展示字段，不再拦切换：当前前端没有任何加锁/解锁手势
            # （1.0.2 的"双击锁卡"没随包移植），拿它拦住切换只会让旧版本留下的
            # locked 把整个子类钉死在一张卡上，用户既切不走也删不掉。
            # 带 lock 指令的请求照写照存（协议保留），只是不再据此拒绝请求。
            if lock is True:
                _sub_state_set(st, g["subclass"], active=cid, locked=cid)
            elif lock is False:
                _sub_state_set(st, g["subclass"], active=cid, locked="")
            else:
                _sub_state_set(st, g["subclass"], active=cid,
                               locked=(cid if cur_lk == cid else ""))
            _cards_state_write(st)
            msg = "已切到「%s」" % m["title"]
            if lock is True:
                msg = "已锁定「%s」" % m["title"]
            elif lock is False:
                msg = "已解锁「%s」" % m["title"]
            if not m.get("builtin"):
                sh = os.path.join(card_dir(cid) or "", "activate.sh")
                if os.path.isfile(sh) and lock is None:
                    try:
                        r = subprocess.run(["/bin/bash", sh, g["subclass"]],
                                           capture_output=True, timeout=20)
                        if r.returncode != 0:
                            msg += "（激活脚本返回 %d）" % r.returncode
                    except subprocess.TimeoutExpired:
                        msg += "（激活脚本超时）"
            self._json({"ok": True, "msg": msg, "data": cards_payload()["data"]})

        elif path == "/api/cards/remove":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            if m.get("builtin"):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置卡片是底卡，不能移除（移除后这个子类就没有任何实现了）"})
                return
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # 不再因为"这张卡被锁"拒绝移除：界面没有解锁手势，锁只会让卡片永远删不掉，
            # 于是"把卡片全部删掉、整块卡片位隐藏"这条口径根本无法达成。locked 照旧
            # 在移除后顺手清掉（见下面 _sub_state_set 的 locked 参数）。
            # 先把卡片本体搬到待安装区（真退位），搬不动才退回"只记账隐藏"。
            moved, note = _card_move_to_pending(cid)
            off = _cards_disabled(st)
            if cid not in off:
                off.append(cid)
            _cards_disabled_set(st, off)
            if cur_id == cid:
                rest = [x["id"] for x in g["members"] if x["id"] != cid]
                _sub_state_set(st, g["subclass"], active=(rest[0] if rest else ""),
                               locked=(cur_lk if cur_lk in rest else ""))
            _cards_state_write(st)
            extra = _after_card_removed(g["subclass"])
            self._json({"ok": True,
                        "msg": "已从「%s」的卡片位移除：%s%s" % (g["subclass"], note, extra),
                        "pending": bool(moved),
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/install":
            # 待安装区 → 卡片位（脚本清单里点「待安装」条目走这里）
            cid = str(body.get("id", ""))
            ok, msg = _card_install_from_pending(cid)
            self._json({"ok": ok, "msg": msg,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/discard":
            # 待安装区的条目被右键「丢弃」：真的删掉本体，这一步不可恢复
            cid = str(body.get("id", ""))
            if not CARD_ID_RE.match(cid or ""):
                self._json({"ok": False, "msg": "卡片 id 不合法"})
                return
            d = os.path.join(CARDS_PENDING, cid)
            if not os.path.isdir(d):
                self._json({"ok": False, "msg": "待安装区里没有这张卡"})
                return
            try:
                shutil.rmtree(d)
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "丢弃失败：%s" % e})
                return
            self._json({"ok": True, "msg": "已丢弃待安装的卡片「%s」（本体已删除）" % cid,
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/restore":
            # 兼容旧调用：待安装区里有本体就装回来，没有就只清移除记忆。
            cid = str(body.get("id", ""))
            if os.path.isdir(os.path.join(CARDS_PENDING, cid)):
                ok, msg = _card_install_from_pending(cid)
                self._json({"ok": ok, "msg": msg, "data": cards_payload()["data"],
                            "scripts": hwctl.list_scripts()})
                return
            st = _cards_state_read()
            off = [x for x in _cards_disabled(st) if x != cid]
            _cards_disabled_set(st, off)
            _cards_state_write(st)
            self._json({"ok": True, "msg": "已恢复「%s」" % cid,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})


        elif path == "/api/cards/run":
            self._json(card_run(str(body.get("id", "")), str(body.get("op", "")),
                                body.get("params") or {}))

        # 0.0.3.4：此处原为独立的 `if`，导致上面整条 cards/* elif 链命中后
        # 不 return、继续穿透到本链末端 else 再写一次 404 —— 真机每个 cards/run
        # 请求都产生 200 + 404 两条响应日志（BaseHTTPRequestHandler 允许写两次头，
        # 客户端只认第一次，但日志噪音+多余响应确实存在）。改为 elif 并成单一链，
        # 命中任一分支即不再落到 else，消除双写。
        elif path == "/api/hw":
            self._json(hw_call(body.get("op", ""), body.get("params", {})))

        elif path == "/api/script/save":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            content = body.get("content", "")
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            # 0.0.3.1：与上传同口径，禁止保存覆盖内置保留名（免口令 root 执行凭据）
            if name in BUILTIN_SCRIPT_NAMES:
                self._json({"ok": False, "code": "builtin_name",
                            "msg": "「%s」是内置保留脚本（随包自带、只读），不能保存覆盖" % name})
                return
            # 同一道闸：文本保存也走协议声明 + 语法校验（.run 二进制负载不走这里）
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            base = script_target_dir()
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=False)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            self._json({"ok": True,
                        "msg": "已保存 %s（%s）" % (os.path.basename(dst), detail),
                        "gate": {"code": code, "detail": detail},
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/analyze":
            # 未知脚本跑之前先看它会动什么。自家 #S2PKG 安装包直接给 level 0。
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False, "msg": "待安装区里的条目不是可执行脚本"})
                return
            lv, lb, items = s2gate.risk(info["path"], builtin=bool(info.get("builtin")))
            self._json({"ok": True, "name": nm, "level": lv, "label": lb,
                        "items": items, "need_yes": lv >= 1})

        elif path == "/api/script/start":
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 待安装区里的条目不是"可执行脚本"：卡片/模块目录不是脚本，安装包也得先装回
            # 清单再跑 —— 直接从待安装区执行，它就装成功了却还留在待安装区，又变成两条同名。
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False,
                            "msg": "「%s」在待安装区：先右键「装回」回到清单/模块区，再来运行" % nm})
                return
            p = info["path"]
            base = os.path.dirname(p)
            # 只认名单（hwctl.list_scripts() 已按 BUILTIN_SCRIPT_NAMES 标好）。
            # 这里原先还有一条 `or (base == SCRIPTS_DIR)` 的按目录兜底 —— 那是同一个坑的
            # 第三处残留：外来脚本一旦搬迁失败留在内置区，列表里标"外置可删"，
            # 执行时却被判成 builtin 用 root 直跑，两份判定又打架。
            builtin = bool(info.get("builtin"))
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, sudo = s2gate.check_file(p, base, builtin=builtin)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "这个文件不能直接跑：%s" % detail,
                            "hint": "脚本得是完整的 Shell 脚本；安装包要是应用自己打包的那种"})
                return
            # 登录网页访问口令后操作；不再二次询问设备系统密码。
            remote = self.client_address[0] if self.client_address else ""
            session = self._session_token()
            # 未知脚本动手前确认：自家 #S2PKG 安装包和只读脚本不问；
            # 会改系统 / 夹带二进制的，要前端带着用户亲手敲的 yes（confirm=yes）才放行。
            lv, lb, items = s2gate.risk(p, builtin=builtin)
            if lv >= 1 and str(body.get("confirm", "")) != "yes":
                self._json({"ok": False, "code": "need_confirm",
                            "risk": {"level": lv, "label": lb, "items": items},
                            "msg": "「%s」不是应用自带的安装包，跑起来会改动系统：%s"
                                   % (nm, "、".join(items[:3]) or lb)})
                return
            job = start_job(p, builtin=builtin, remote=remote, session=session, sudo=sudo)
            s2gate.log_exec(base, os.path.basename(p), job, p,
                            sudo=int(sudo), mode="service")
            self._json({"ok": True, "job": job, "name": os.path.basename(p),
                        "gate": {"code": code, "detail": detail,
                                 "mode": ("builtin" if builtin else "service"),
                                 "builtin": builtin}})

        elif path == "/api/script/write":
            # 把网页输入注入到脚本 pty 的 stdin（应答脚本里的 read / y-n）
            job = str(body.get("job", ""))
            data = str(body.get("data", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                fd = info["fd"] if info else None
            if fd is None:
                self._json({"ok": False, "msg": "当前没有等待输入的脚本"}, 409)
                return
            try:
                os.write(fd, data.encode("utf-8"))
            except OSError as e:
                self._json({"ok": False, "msg": "写入失败：%s" % e})
                return
            self._json({"ok": True})

        elif path == "/api/script/kill":
            # 强制结束当前脚本；任务来源仍由 job ID 与会话绑定校验。
            job = str(body.get("job", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                pid = info["pid"] if info else None
                if info:
                    info["killed"] = True
            if pid is None:
                self._json({"ok": False, "msg": "会话不存在"})
                return
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            self._json({"ok": True, "msg": "已发送终止信号"})

        elif path == "/api/script/publish":
            # 把隔离区（scratch/）里的脚本"发布"到顶层，发布后才进列表
            nm = os.path.basename(str(body.get("name", ""))).replace("..", "")
            base = script_target_dir()
            src = os.path.join(base, s2gate.SCRATCH, nm)
            if not os.path.isfile(src):
                self._json({"ok": False, "msg": "隔离区里没有 %s" % nm})
                return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, _sudo = s2gate.check_file(src, base)
                if not ok:
                    self._json({"ok": False, "code": code,
                                "msg": "脚本网关拦截：%s" % detail})
                    return
                os.replace(src, os.path.join(base, nm))
            self._json({"ok": True, "msg": "已发布 %s（%s）" % (nm, detail),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/delete":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            # 0.0.7.1：自愈包装完后会被 park_installed() 收进 MOD_INSTALLED，
            # 不在 list_scripts() 清单里，script_by_name 找不到。自定义模块卡片那条
            # 「删除记录」要能把它从三态任一位置真删掉，所以先走专用全口径定位。
            if name == hwctl.HEAL_PKG_NAME:
                hp = hwctl.heal_pkg_path()
                if not hp:
                    self._json({"ok": False, "msg": "自愈包安装包不存在（可能已删除）"})
                    return
                try:
                    os.remove(hp)
                except Exception as e:  # noqa
                    self._json({"ok": False, "msg": "删除失败：%s" % e})
                    return
                self._json({"ok": True,
                            "msg": "已删除自愈包安装包（系统已装状态未动）",
                            "scripts": hwctl.list_scripts()})
                return
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 只看名单：随应用发的 7 个一键脚本不可删，其余（包括历史遗留在内置区的）
            # 一律可删。按目录判会把这些外来脚本误锁死。
            if _is_builtin_script(p):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置脚本不可删除（只允许删外置脚本）"}, 403)
                return
            # 已经在待安装区里的条目不能再"删"一遍 —— 那等于把文件自己搬给自己；
            # 真删只有右键「丢弃」那一条路。
            if os.path.dirname(os.path.abspath(p)) == os.path.abspath(hwctl.MOD_PENDING):
                self._json({"ok": False,
                            "msg": "它已经在待安装区：右键用「丢弃」才真删"})
                return
            if name.endswith(".run"):
                # 清单右键就是"真删"：这份安装包从外置脚本区彻底删掉。已装的模块本体在
                # patches.d / 卡片位，删安装包动不到它；已装区里那份同版备份也不动（那是
                # "装过"的记录）。想装回去，把原包重新拖进来即可。
                try:
                    os.remove(p)
                except Exception as e:  # noqa
                    self._json({"ok": False, "msg": "删除失败：%s" % e})
                    return
                self._json({"ok": True,
                            "msg": "已删除安装包 %s（已装模块不受影响）" % name,
                            "scripts": hwctl.list_scripts()})
                return
            try:
                os.remove(p)
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "删除失败：%s" % e})
                return
            self._json({"ok": True, "msg": "已删除 %s" % name, "scripts": hwctl.list_scripts()})

        elif path in ("/api/modules/restore", "/api/modules/discard"):
            # 待安装区（.run 安装包 / 补丁模块整体）的两个手势：装回、丢弃。
            # 丢弃是唯一真删的入口，由用户明确点。
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            kind = str(body.get("kind", "module") or "module")
            if not name:
                self._json({"ok": False, "msg": "缺少 name"})
                return
            if path.endswith("restore"):
                ok, msg = hwctl.restore_pending(name, kind)
            else:
                ok, msg = hwctl.discard_pending(name)
            self._json({"ok": ok, "msg": msg, "scripts": hwctl.list_scripts()})

        elif path in ("/api/installed/list", "/api/installed/restore",
                      "/api/installed/discard", "/api/installed/restore_all",
                      "/api/installed/discard_all"):
            # 回收站（已装区）：装完自动从清单收走的安装包/模块整体都放这儿。
            # 四个手势：单项还原、单项删除、全部还原、全部清空。删是真删，只由用户点。
            if path.endswith("/list"):
                self._json({"ok": True, "items": hwctl.installed_items()})
                return
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            if path.endswith("restore_all"):
                ok, msg = hwctl.restore_all_installed()
            elif path.endswith("discard_all"):
                ok, msg = hwctl.discard_all_installed()
            elif path.endswith("restore"):
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = hwctl.restore_installed(name)
            else:
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = hwctl.discard_installed(name)
            self._json({"ok": ok, "msg": msg, "items": hwctl.installed_items(),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/restart":
            port = body.get("port")
            msg = ""
            if port not in (None, ""):
                try:
                    port_i = int(port)
                except (TypeError, ValueError):
                    self._json({"ok": False, "msg": "端口必须是数字"})
                    return
                if not 1 <= port_i <= 65535:
                    self._json({"ok": False, "msg": "端口范围必须是 1–65535"})
                    return
                r = hw_call("set_port", {"port": port_i})
                msg = r.get("msg", "")
                if not r.get("ok"):
                    self._json(r)
                    return
            cmd = os.environ.get("S2_APP_CMD", "/var/apps/wocyber_S2/cmd/main")
            subprocess.Popen(
                ["bash", "-c", "sleep 1; %s stop >/dev/null 2>&1; sleep 2; %s start >/dev/null 2>&1" % (cmd, cmd)],
                start_new_session=True)
            self._json({"ok": True, "msg": msg or "应用正在重启"})

        elif path == "/api/access/login":
            self._access_login(body)

        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)


def main():
    write_pid()
    # 把实际监听端口写回环境变量，供 hwctl.collect_sensor() / collect_status() 读取
    # （否则启动脚本没显式 export PORT 时，hwctl 读到空字符串，前端显示"端口 —"）
    os.environ["PORT"] = str(PORT)
    # 首次启用 / 新装：只补「还不存在」的配置为系统原生默认；升级或已有配置一个字节不动。
    # 放在起监听之前，保证首屏读到的就是原生默认。
    try:
        created = hwctl.ensure_native_defaults()
        if created:
            sys.stderr.write("已写入原生默认配置：%s\n" % " ".join(created))
            sys.stderr.flush()
    except Exception as e:
        sys.stderr.write("原生默认初始化跳过：%r\n" % (e,))
        sys.stderr.flush()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write("S2 硬件控制台 监听 0.0.0.0:%d (root=%s) 网页访问口令保护=%s\n"
                     % (PORT, hwctl.is_root(), bool(ACCESS_TOKEN)))
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
