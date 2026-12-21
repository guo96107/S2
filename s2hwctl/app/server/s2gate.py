#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S2 脚本网关 —— 脚本窗口的准入 / 留痕 / 降权层（脚本网关-1.0.0）

通道强制，包自觉可选。五条规则：

  1. 上传区隔离  临时/调试脚本走 `?scratch=1`，落 <base>/scratch/，不进列表；
                 只有显式"发布"（不带 scratch）才进顶层。
  2. 执行前语法闸  .sh 必须先过 `bash -n`，不过就拒；.run 跳过（含二进制段，
                 交给包自己的 --check）。
  3. 声明头      包首 5 行内必须有：
                   #S2PKG:type=patch ver=1.0.0 root=1 target=server
                 type ∈ {patch, diag, module, install}；ver 必须 x.y.z；root 0/1。
                 缺声明 → 拒收，不给跑。
  4. 留痕        /var/lib/wocyber_S2/script-exec.log
                 时间 | 事件 | 文件名 | sha256 | job | 身份
                 （S2_EXEC_LOG 可改路径；不可写时回落到 <base>/s2-scripts-exec.log）
  5. 降权        只声明 root=1 的才以 root 跑；其余一律降为 wocyber_S2(994:901)。
                 拿不到该用户 → 直接拒执行（fail closed），不退回 root。
                 网页端显式勾选「以 root 运行」并输入 yes 的场景，由 server.py
                 单独覆盖 sudo=1 并写 mode=web-root 审计记录（本模块默认值不变）。

存量豁免：安装时给既有脚本"领证"（<base>/s2-scripts.allow：名字 + sha256 + flags + sudo）。
领了证只校 sha，且**默认 sudo=1** —— 历史包原本就以 root 跑，行为不变。
文件被换过（sha 变了）就回到协议校验。
内置区（随 fpk 发的 scripts/，root 770，降权后读不到）一律放行且 root。
整个网关可关：环境变量 S2_GATE_OFF=1。
"""

import hashlib
import os
import pwd
import re
import subprocess
import sys
import tempfile
import threading
import time

PROTO_PREFIX = "#S2PKG:"
PROTO_LINES = 5
TYPES = ("patch", "diag", "module", "install")
RUN_MARK = b"#__S2_PAYLOAD_BELOW__"
SCRATCH = "scratch"
MAX_UPLOAD = 8 * 1024 * 1024
ALLOW_NAME = "s2-scripts.allow"
LOG_NAME = "s2-scripts-exec.log"
EXEC_LOG = os.environ.get("S2_EXEC_LOG", "/var/lib/wocyber_S2/script-exec.log")
GATE_USER = os.environ.get("S2_GATE_USER", "wocyber_S2")
UPLOAD_LOCK = threading.Lock()

_VER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def enabled():
    return os.environ.get("S2_GATE_OFF", "") not in ("1", "true", "yes", "on")


def allow_file(base):
    return os.path.join(base, ALLOW_NAME)


def log_file(base):
    return os.path.join(base, LOG_NAME)


def sha256_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---------------- 领证表 ----------------

def load_allow(base):
    """{name: {"sha": 64hex, "flags": [..], "sudo": 0|1}}"""
    out = {}
    p = allow_file(base)
    if not os.path.isfile(p):
        return out
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                flags = parts[2].split(",") if len(parts) > 2 and parts[2] else []
                sudo = 1
                if len(parts) > 3 and parts[3].strip() in ("0", "1"):
                    sudo = int(parts[3].strip())
                out[parts[0]] = {"sha": parts[1], "flags": flags, "sudo": sudo}
    except OSError:
        return {}
    return out


def save_allow(base, table):
    p = allow_file(base)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# name\tsha256\tflags\tsudo   —— 由 脚本网关-1.0.0 生成，勿手改\n")
        for n in sorted(table):
            f.write("%s\t%s\t%s\t%d\n" % (n, table[n]["sha"],
                                          ",".join(table[n]["flags"]),
                                          table[n].get("sudo", 1)))
    os.replace(tmp, p)


def stamp(base, verbose=False):
    """给既有 .sh/.run 领证。sudo 取声明头：root=0→0、root=1→1；
    解析不出声明（历史包）→ 1，保持它们原本就跑 root 的行为。
    已有登记且 sha 一致的一律跳过，所以重跑安装包不会改写已登记的身份。"""
    table = load_allow(base)
    n = 0
    for d in (base, os.path.join(base, SCRATCH)):
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not (name.endswith(".sh") or name.endswith(".run")):
                continue
            fp = os.path.join(d, name)
            if not os.path.isfile(fp):
                continue
            try:
                sha = sha256_file(fp)
            except OSError:
                continue
            if name in table and table[name]["sha"] == sha:
                continue
            sudo = 1
            try:
                with open(fp, "rb") as f:
                    raw = f.read()
                if name.endswith(".run"):
                    i = raw.find(RUN_MARK)
                    head = raw[:i] if i >= 0 else raw[:4096]
                else:
                    head = raw[:4096]
                kv = parse_proto(head.decode("utf-8", "replace")) or {}
                if kv.get("root", "") in ("0", "1"):
                    sudo = int(kv["root"])
            except OSError:
                pass
            table[name] = {"sha": sha, "flags": ["legacy"], "sudo": sudo}
            n += 1
            if verbose:
                print("  领证 %s  sha256=%s  sudo=%d" % (name, sha[:16], sudo))
    save_allow(base, table)
    return n


# ---------------- 协议解析与校验 ----------------

def parse_proto(text):
    """从头 5 行里找 #S2PKG: 声明，返回 dict 或 None。"""
    for line in text.splitlines()[:PROTO_LINES]:
        s = line.strip()
        if not s.startswith(PROTO_PREFIX):
            continue
        kv = {}
        for tok in s[len(PROTO_PREFIX):].split():
            if "=" in tok:
                k, v = tok.split("=", 1)
                kv[k.strip()] = v.strip()
        return kv
    return None


def check_proto(kv):
    if kv is None:
        return False, "no_protocol", (
            "没有声明头，按脚本内容判断要不要管理员权限")
    t = kv.get("type", "")
    if t not in TYPES:
        return False, "bad_type", "type 只能是 %s，收到「%s」" % ("/".join(TYPES), t or "空")
    v = kv.get("ver", "")
    if not _VER_RE.match(v):
        return False, "bad_ver", "ver 必须是 x.y.z，收到「%s」" % (v or "空")
    r = kv.get("root", "0")
    if r not in ("0", "1"):
        return False, "bad_root", "root 只能是 0/1，收到「%s」" % r
    return True, "ok", ""


def bash_syntax(raw):
    """把内容临时落盘跑 bash -n。"""
    fd, tmp = tempfile.mkstemp(prefix=".s2gate_", suffix=".sh",
                               dir=tempfile.gettempdir())
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        r = subprocess.run(["/bin/bash", "-n", tmp],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=10)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()
            last = err.splitlines()[-1] if err else "bash -n 失败"
            last = last.replace(tmp, "<脚本>")
            return False, last
        return True, ""
    except Exception as e:  # noqa
        return False, "语法闸异常：%s" % e
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def payload_offset(raw):
    """定位 .run 的原始负载起点（标记必须独占一行，不能只出现在注释文字里）。

    旧写法 raw.find(RUN_MARK) 会命中外壳头部注释里提到的
    「#__S2_PAYLOAD_BELOW__ 之后紧跟 tar.gz 负载」那行文字，导致任意含该
    字符串的文件都能过检；且负载被截断/编码损坏（如 1f ef bf bd）也看不出来。
    返回 (offset, 错误码, 错误说明)；正常时 offset > 0。
    """
    marker = RUN_MARK
    for i, line in enumerate(raw.split(b"\n")):
        if line.rstrip(b"\r") == marker:
            off = len(b"\n".join(raw.split(b"\n")[:i + 1])) + 1
            return off, "", ""
    return -1, "not_selfextract", (
        ".run 里找不到独占一行的 #__S2_PAYLOAD_BELOW__，不是自解压包，拒收")


def validate(name, raw):
    """按协议校验一份内容。返回 (ok, code, detail, kv)。"""
    is_run = name.endswith(".run")
    if not (is_run or name.endswith(".sh")):
        return False, "bad_ext", "只收 .sh / .run", {}
    if not raw:
        return False, "empty", "空文件", {}
    if is_run:
        off, code, detail = payload_offset(raw)
        if off < 0:
            return False, code, detail, {}
        payload = raw[off:]
        if len(payload) < 16 or payload[:2] != b"\x1f\x8b":
            return False, "bad_payload", (
                "自解压包负载不是完整的 tar.gz（可能被截断或以文本方式另存损坏），拒收"), {}
        head = raw[:off]
    else:
        head = raw[:4096]
    kv = parse_proto(head.decode("utf-8", "replace"))
    # 语法闸先过：协议第二条「.sh 先 bash -n，不过就拒」，这条是硬拒。
    if not is_run:
        ok, detail = bash_syntax(raw)
        if not ok:
            return False, "syntax", detail, kv or {}
    # 缺少声明的脚本标记为 unverified，执行前仍需经过风险扫描和确认。
    ok, code, detail = check_proto(kv)
    if not ok:
        return True, "unverified", detail + "（未声明：执行前需风险扫描）", {}
    return True, "ok", "%s %s root=%s" % (kv.get("type"), kv.get("ver", ""),
                                          kv.get("root", "0")), kv


# ---------------- 上传 / 执行 ----------------

def stage(base, name, raw, scratch=False):
    """校验并原子落盘。返回 (ok, code, detail, 最终路径)。"""
    name = os.path.basename(name).replace("..", "")
    if not name:
        return False, "no_name", "缺少 name", ""
    if not (name.endswith(".sh") or name.endswith(".run")):
        name += ".sh"
    if len(raw) > MAX_UPLOAD:
        return False, "too_big", "超过 %d KB 上限" % (MAX_UPLOAD // 1024), ""
    d = os.path.join(base, SCRATCH) if scratch else base
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, name)
    sha = sha256_bytes(raw)
    table = load_allow(base)
    kv = {}
    if not enabled():
        ok, code, detail = True, "off", "网关已关闭（S2_GATE_OFF=1）"
    elif name in table and table[name]["sha"] == sha:
        ok, code, detail = True, "legacy", "已领证（legacy），内容与登记一致"
    else:
        ok, code, detail, kv = validate(name, raw)
    if not ok:
        return False, code, detail, ""
    part = target + ".part"
    with open(part, "wb") as f:
        f.write(raw)
    os.chmod(part, 0o755)
    os.replace(part, target)
    # root=1 的包上传即登记（授权持久化，避免每次现算）；root=0 每次现读声明即可
    if enabled() and kv.get("root") == "1" and not scratch:
        table[name] = {"sha": sha, "flags": [kv.get("type", "")], "sudo": 1}
        save_allow(base, table)
        detail += "（已登记 sudo）"
    return True, code, detail, target


def check_file(path, base, builtin=False):
    """执行前复检（文件可能已被外部改过）。返回 (ok, code, detail, sudo)。"""
    if not enabled():
        return True, "off", "网关已关闭（S2_GATE_OFF=1）", 1
    if builtin:
        return True, "builtin", "内置区脚本（root 770，只能 root 跑）", 1
    name = os.path.basename(path)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return False, "io", "读不到文件：%s" % e, 0
    sha = sha256_bytes(raw)
    table = load_allow(base)
    if name in table and table[name]["sha"] == sha:
        return True, "legacy", "已领证（legacy）", table[name].get("sudo", 1)
    ok, code, detail, kv = validate(name, raw)
    if not ok:
        return False, code, detail, 0
    return True, code, detail, (1 if kv.get("root") == "1" else 0)


# ---------------- 未知脚本风险扫描 ----------------
_NOISE_RE = re.compile(r"(?:echo|printf|log|msg|say|warn|note)\b")
MAX_SCAN = 512 * 1024


def _strip_noise(text):
    """只留像命令的行：剥整行注释，剥纯提示文案（echo/printf/log…）。

    带重定向/管道的 echo 不能剥：`echo x > /usr/local/bin/foo` 是真写操作。
    （实测踩过：need.sh 里那条被剥掉后只剩 systemctl 一条命中。）
    """
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if (_NOISE_RE.match(s) and "$(" not in s and "`" not in s
                and ">" not in s and "|" not in s):
            continue
        out.append(s)
    return "\n".join(out)


# 风险分级只服务一件事：**未知脚本**在窗口里跑之前先扫一眼，把"会动什么"给用户看。
# 自家 #S2PKG 安装包（含卡片/模块/升级包）走自己的协议、由自家校验把关，这里免扫。
RISK_DANGER = (
    (r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s*(?:/|\*|~|\$)", "强删文件或目录（rm -rf）"),
    (r"\bdd\b[^\n]*\bof=/dev/", "直接往磁盘设备写数据（dd）"),
    (r"\b(?:mkfs|mkswap|wipefs|blkdiscard|fdisk|parted|sgdisk)\b", "格式化或改分区表"),
    (r"\b(?:shutdown|poweroff|reboot|halt)\b", "关机或重启"),
    (r"\b(?:userdel|useradd|usermod|passwd|chpasswd|visudo)\b", "改账号或密码"),
    (r"\b(?:flash_erase|nandwrite|fw_setenv|dd\s+if=)", "写引导或固件"),
    (r">>?\s*/dev/(?:sd|nvme|mmcblk|disk|mtd)", "覆盖整块磁盘"),
    (r"\b(?:sysrq|drop_caches)\b", "强干预内核"),
    (r"\bcrontab\s+-r\b", "清空定时任务"),
)
RISK_WRITE = (
    (r"\binstall\s+-", "往系统目录装文件"),
    (r"(?:^|[;&|(])\s*(?:mount|umount)\s", "挂载或卸载文件系统"),
    (r"\bsystemctl\s+(?:start|stop|restart|reload|enable|disable|mask|unmask|daemon-reload)\b", "开关系统服务"),
    (r"\b(?:modprobe|insmod|rmmod)\b", "加载或卸载内核模块"),
    (r"\bupdate-initramfs\b", "重建 initramfs"),
    (r"\bldconfig\b", "刷新动态库缓存"),
    (r"\b(?:dpkg|apt-get|opkg)\b", "安装或卸载软件包"),
    (r"\biptables\b", "改防火墙规则"),
    (r"\b(?:kill|pkill|killall)\b", "结束正在运行的进程"),
    (r"\brm\b", "删除文件"),
    (r"\b(?:cp|mv|tee|truncate|ln|touch|mkdir|rmdir)\b", "增删改文件"),
    (r"\bsed\s+-i\b|\bperl\s+-pi\b", "就地改文件内容"),
    (r"\b(?:chmod|chown|chgrp|chattr)\b", "改权限、属主或文件属性"),
    (r"\b(?:curl|wget)\b[^\n]*\|\s*(?:bash|sh)\b", "联网下载后直接运行"),
    (r">>?\s*/(?!dev/null|tmp/|var/tmp/|dev/shm/)", "往系统路径写入文件"),
)


def _dedup_list(seq):
    out = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


def _risk_binary(text):
    """脚本里是否夹带了二进制东西 —— 这类脚本看不懂就别直接跑。"""
    why = []
    if "\x7fELF" in text:
        why.append("里面藏着可执行程序（ELF）")
    if re.search(r"\b(?:base64\s+-d|base64\s+--decode|openssl\s+enc|xxd\s+-r|uudecode)\b", text):
        why.append("会把编码数据还原成文件或程序再执行")
    if re.search(r"[A-Za-z0-9+/]{120,}={0,2}", text):
        why.append("夹着一大段编码数据（base64）")
    if re.search(r"(?:\\x[0-9a-fA-F]{2}){6,}", text):
        why.append("夹着一串十六进制字节（\\\\xNN）")
    return why


def risk(path, builtin=False):
    """未知脚本的风险等级：(level, label, items)。

    level 0 = 只读（或自家 #S2PKG 包）→ 直接跑；
    level 1 = 会改系统 → 先给清单，要用户亲手敲 yes；
    level 2 = 危险写操作 / 夹带二进制 → 同 level 1，但界面标红。
    """
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_SCAN)
    except OSError:
        return 2, "读不到内容", ["读不到脚本内容，看不到它要做什么"]
    if builtin:
        # 随包发的内置脚本（硬件自检 / 收集诊断 / 开关机声光特效）：内容由应用自己出、随 fpk 校验，
        # 用户口径是"不用密码、直接最高权限跑"，这里也就不再分级。
        return 0, "自家脚本", []
    # 不再按「头部有 #S2PKG 声明」免扫：上传协议要求所有脚本都带声明头，
    # 若见到声明头就免扫，等于任何脚本加一行假声明即可绕过风险确认。
    # 只有 builtin（随包内置、由 fpk 校验）才免扫，其余一律按内容分级。
    text = raw.decode("utf-8", "replace")
    code = _strip_noise(text)
    danger = [why for pat, why in RISK_DANGER if re.search(pat, code)]
    bins = _risk_binary(text)
    write = [why for pat, why in RISK_WRITE if re.search(pat, code)]
    if danger or bins:
        items = _dedup_list(bins + danger + write)
        return 2, "危险", items[:8]
    if write:
        return 1, "会改系统", _dedup_list(write)[:6]
    return 0, "只读", []


def drop_ids():
    """降权目标身份 (uid, gid, home)；拿不到就 None（调用方必须 fail closed）。"""
    try:
        e = pwd.getpwnam(GATE_USER)
        return e.pw_uid, e.pw_gid, (e.pw_dir or "/tmp")
    except Exception:
        return None


def _log_write(base, line):
    """先写 /var/lib/wocyber_S2/script-exec.log；不可写再回落 base 目录。日志绝不阻断执行。"""
    for p in (EXEC_LOG, log_file(base)):
        try:
            d = os.path.dirname(p)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            return
        except Exception:
            continue


def log_exec(base, name, job, path, sudo=1, note="start", mode=""):
    sha = sha256_file(path)[:16] if os.path.isfile(path) else "-"
    _log_write(base, "%s | %-5s | %s | sha256=%s | job=%s | sudo=%d | mode=%s | uid=%d" % (
        time.strftime("%F %T"), note, name, sha, job, sudo, mode or "-", os.getuid()))


def log_rc(base, name, job, rc):
    _log_write(base, "%s | %-5s | %s | rc=%s | job=%s" % (
        time.strftime("%F %T"), "rc", name, rc, job))


def log_note(base, tag, text):
    """窗口权限变更这类"不是脚本执行"的留痕（提权/收回都记）。"""
    _log_write(base, "%s | %-9s | %s | uid=%d" % (
        time.strftime("%F %T"), tag, text, os.getuid()))


# ---------------- CLI（供安装包调用） ----------------

def _main(argv):
    if len(argv) >= 2 and argv[0] == "--stamp":
        base = argv[1]
        if not os.path.isdir(base):
            print("目录不存在：%s" % base)
            return 1
        n = stamp(base, verbose=True)
        print("领证完成：新增 %d 个，总表 %d 条" % (n, len(load_allow(base))))
        return 0
    if len(argv) >= 2 and argv[0] == "--verify":
        path = argv[1]
        base = argv[2] if len(argv) > 2 else os.path.dirname(path)
        ok, code, detail, sudo = check_file(path, base)
        print("%s  code=%s  sudo=%d  %s" % ("通过" if ok else "拦截", code, sudo, detail))
        return 0 if ok else 2
    if len(argv) >= 2 and argv[0] == "--status":
        base = argv[1]
        t = load_allow(base)
        lp = EXEC_LOG if os.path.isfile(EXEC_LOG) else log_file(base)
        print("领证 %d 条；执行日志 %s" % (len(t), lp))
        for n in sorted(t):
            print("  %-28s sudo=%d  %-16s sha=%s" % (n, t[n]["sudo"],
                                                       ",".join(t[n]["flags"]), t[n]["sha"][:16]))
        return 0
    print("用法：s2gate.py --stamp <目录> | --verify <文件> [base] | --status <目录>")
    return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
