#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""随包 .run 模块（SATA/USB 兼容）解包 / 重打包 / 校验工具。

为什么需要它：模块是「外壳 + tar.gz 负载 + 内层自解压包」的双层结构，
内层脚本里的 PAYLOAD_LINE 与外壳头部注释里的内层 sha256 都是硬编码。
过去改一行内层内容就得手工算行号和哈希，容易把包打坏；本工具负责：

  1. 解析外层 `#__S2_PAYLOAD_BELOW__` 独占行标记与内层 PAYLOAD_LINE；
  2. 解出内层文件（module.conf / *.sh / *.rules / *.service）供审计；
  3. 重打包：更新 MODULE_VER / 外壳 ver 与 sha256 / PAYLOAD_LINE，
     固定 mtime 生成确定性 tar.gz，并做完整回读校验；
  4. `--verify` 校验现有模块（结构、sha、gzip 魔数、bash -n、无 UTF-8 替换符）。

用法：
  python s2hwctl/pack_modules.py --verify s2hwctl/app/modules/SATA兼容.run
  python s2hwctl/pack_modules.py --list s2hwctl/app/modules/USB兼容.run
  python s2hwctl/pack_modules.py --rebuild s2hwctl/app/modules/USB兼容.run --ver 1.0.2
"""
import argparse
import gzip
import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time

MARKER = b"#__S2_PAYLOAD_BELOW__"
MTIME = 1766300000  # 固定时间戳：同内容重复打包得到相同字节


def payload_offset(raw):
    """外层/内层 .run 的负载起点：标记必须独占一行（跳过注释里提到的文字）。"""
    lines = raw.split(b"\n")
    pos = 0
    for line in lines:
        if line.rstrip(b"\r") == MARKER:
            return pos + len(line) + 1
        pos += len(line) + 1
    return -1


def read_outer(path):
    """读外层 .run，返回 (prefix_bytes, inner_name, inner_bytes)。"""
    with open(path, "rb") as f:
        raw = f.read()
    off = payload_offset(raw)
    if off < 0:
        raise ValueError("外层缺少独占行的 #__S2_PAYLOAD_BELOW__")
    if raw[off:off + 2] != b"\x1f\x8b":
        raise ValueError("外层负载不是 gzip（可能被截断/文本损坏）")
    prefix = raw[:off]
    m = re.search(rb"# \xe5\x86\x85\xe5\xb1\x82: (\S+)", prefix)
    if not m:
        raise ValueError("外层头部缺少「# 内层:」声明")
    inner_name = m.group(1).decode("utf-8")
    with tarfile.open(fileobj=io.BytesIO(raw[off:]), mode="r:gz") as t:
        members = [m for m in t.getmembers() if m.isfile()]
        if len(members) != 1:
            raise ValueError("外层负载应只含一个内层文件，实际 %d 个" % len(members))
        inner = t.extractfile(members[0]).read()
    return prefix, inner_name, inner


def split_inner(inner):
    """拆内层自解压包：返回 (script_prefix, payload_line, files{name:(mode,data)})。"""
    m = re.search(rb"(?m)^PAYLOAD_LINE=(\d+)\s*$", inner)
    if not m:
        raise ValueError("内层缺少 PAYLOAD_LINE")
    pl = int(m.group(1))
    lines = inner.split(b"\n")
    # tail -n +PL => 负载从第 PL 行开始（1 起）
    prefix = b"\n".join(lines[:pl - 1]) + b"\n"
    payload = b"\n".join(lines[pl - 1:])
    if payload[:2] != b"\x1f\x8b":
        raise ValueError("内层负载不是 gzip")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as t:
        for mem in t.getmembers():
            if mem.isfile():
                files[mem.name] = (mem.mode, t.extractfile(mem).read())
    return prefix, pl, files


def _tar_gz(entries):
    """entries: [(name, mode, data)] → 确定性 tar.gz（固定 mtime/uid/gid）。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
        for name, mode, data in entries:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = MTIME
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            t.addfile(ti, io.BytesIO(data))
    return gzip.compress(buf.getvalue(), compresslevel=9, mtime=MTIME)


def build_inner(inner_name, prefix, files, mod_ver=None):
    """重建内层 .run（更新 PAYLOAD_LINE / module.conf 版本）。返回 bytes。"""
    files = dict(files)
    if mod_ver and "module.conf" in files:
        mode, data = files["module.conf"]
        text = data.decode("utf-8")
        text = re.sub(r"(?m)^MODULE_VER=.*$", "MODULE_VER=" + mod_ver, text)
        files["module.conf"] = (mode, text.encode("utf-8"))
    entries = [(n, files[n][0], files[n][1]) for n in sorted(files)]
    payload = _tar_gz(entries)
    # 先按现有 prefix 估算 PAYLOAD_LINE，再替换行号并重新拼装
    text = prefix.decode("utf-8")
    pl = text.count("\n") + 1
    text = re.sub(r"(?m)^PAYLOAD_LINE=\d+\s*$", "PAYLOAD_LINE=%d" % pl, text, count=1)
    # 替换后行数不变（PAYLOAD_LINE 数字长度变化不影响行号）
    return text.encode("utf-8") + payload


def build_outer(prefix, inner_name, inner, mod_ver=None):
    """重建外层 .run：更新 ver / 内层 sha256 / 生成时间。返回 bytes。"""
    text = prefix.decode("utf-8")
    if mod_ver:
        text = re.sub(r"(?m)^(#S2PKG:type=module )ver=\S+",
                      lambda m: m.group(1) + "ver=" + mod_ver, text, count=1)
        text = re.sub(r"(?m)^(# 判定: type=module root=1 )ver=\S+",
                      lambda m: m.group(1) + "ver=" + mod_ver, text, count=1)
    sha16 = hashlib.sha256(inner).hexdigest()[:16]
    text = re.sub(r"(?m)^(# 内层 sha256: )\w+",
                  lambda m: m.group(1) + sha16, text, count=1)
    text = re.sub(r"(?m)^(# 生成: ).*$",
                  lambda m: m.group(1) + time.strftime("%Y-%m-%d %H:%M:%S"),
                  text, count=1)
    payload = _tar_gz([(inner_name, 0o755, inner)])
    return text.encode("utf-8") + payload


def verify(path, verbose=True):
    """完整校验一个 .run 模块，返回问题列表（空 = 通过）。"""
    problems = []
    with open(path, "rb") as f:
        raw = f.read()
    if b"\xef\xbf\xbd" in raw:
        problems.append("含 UTF-8 替换符（传输/另存已损坏）")
    try:
        prefix, inner_name, inner = read_outer(path)
    except Exception as e:  # noqa: BLE001
        return ["外层解析失败：%s" % e]
    m = re.search(rb"(?m)^# \xe5\x86\x85\xe5\xb1\x82 sha256: (\w+)", prefix)
    if not m:
        problems.append("外层缺少内层 sha256")
    elif m.group(1).decode() != hashlib.sha256(inner).hexdigest()[:16]:
        problems.append("外层内层 sha256 与实际不一致")
    ver = re.search(rb"(?m)^#S2PKG:type=module ver=(\S+)", prefix)
    try:
        _prefix, _pl, files = split_inner(inner)
    except Exception as e:  # noqa: BLE001
        problems.append("内层解析失败：%s" % e)
        return problems
    if "module.conf" not in files:
        problems.append("缺少 module.conf")
    else:
        conf = files["module.conf"][1].decode("utf-8", "replace")
        mv = re.search(r"(?m)^MODULE_VER=(\S+)", conf)
        if not mv:
            problems.append("module.conf 缺少 MODULE_VER")
        elif ver and mv.group(1) != ver.group(1).decode():
            problems.append("module.conf MODULE_VER(%s) 与外层 ver(%s) 不一致"
                            % (mv.group(1), ver.group(1).decode()))
        if b"\xef\xbf\xbd" in files["module.conf"][1]:
            problems.append("module.conf 含替换符")
    # 内层 shell 脚本 bash -n（无 bash 时跳过）
    bash = None
    for cand in ("bash", "/bin/bash", "/usr/bin/bash"):
        try:
            if subprocess.run([cand, "-c", "exit 0"], timeout=5).returncode == 0:
                bash = cand
                break
        except Exception:  # noqa: BLE001
            continue
    for name, (_mode, data) in sorted(files.items()):
        if b"\xef\xbf\xbd" in data:
            problems.append("%s 含替换符" % name)
        if name.endswith((".sh", ".run")) and bash:
            fd, tmp = tempfile.mkstemp(suffix=".sh")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                r = subprocess.run([bash, "-n", tmp], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=10)
                if r.returncode != 0:
                    problems.append("%s bash -n 失败：%s" % (
                        name, (r.stderr or b"").decode("utf-8", "replace")[-120:]))
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    if verbose:
        names = ", ".join("%s(%d)" % (n, len(v[1])) for n, v in sorted(files.items()))
        print("%s: %s | 内层 %s | 文件: %s" % (
            "OK" if not problems else "FAIL", os.path.basename(path),
            inner_name, names))
        for p in problems:
            print("  - " + p)
    return problems


def rebuild(path, mod_ver=None):
    """按现有内容重打包（可指定新版本），写回原路径并返回校验问题列表。"""
    prefix, inner_name, inner = read_outer(path)
    _prefix, _pl, files = split_inner(inner)
    if mod_ver and "module.conf" in files:
        mode, data = files["module.conf"]
        text = data.decode("utf-8")
        # 记一行来源注释（可重复执行不叠加）
        text = re.sub(r"(?m)^# 版本: .*\n", "", text)
        text = "# 版本: %s（0.0.7.76 随包重打包，内容与原版一致，仅版本号对齐）\n%s" % (
            mod_ver, text)
        files["module.conf"] = (mode, text.encode("utf-8"))
    new_inner = build_inner(inner_name, _prefix, files, mod_ver)
    new_outer = build_outer(prefix, inner_name, new_inner, mod_ver)
    with open(path, "wb") as f:
        f.write(new_outer)
    return verify(path)


def list_files(path):
    _prefix, inner_name, inner = read_outer(path)
    _prefix2, pl, files = split_inner(inner)
    print("%s（内层 %s，PAYLOAD_LINE=%d）" % (os.path.basename(path), inner_name, pl))
    for n in sorted(files):
        mode, data = files[n]
        print("  %-28s %6d B  mode=%o" % (n, len(data), mode))


def main(argv=None):
    ap = argparse.ArgumentParser(description="S2 .run 模块打包/校验工具")
    ap.add_argument("--verify", metavar="FILE")
    ap.add_argument("--list", metavar="FILE")
    ap.add_argument("--rebuild", metavar="FILE")
    ap.add_argument("--ver", help="配合 --rebuild 更新模块版本号")
    args = ap.parse_args(argv)
    if args.verify:
        return 1 if verify(args.verify) else 0
    if args.list:
        list_files(args.list)
        return 0
    if args.rebuild:
        problems = rebuild(args.rebuild, args.ver)
        return 1 if problems else 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
