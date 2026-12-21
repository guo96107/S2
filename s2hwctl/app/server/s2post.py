#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升级收尾（由升级后的新代码在应用启动后执行）。

为什么单独一个文件：升级器在内存里跑的是升级前那份旧代码，升级过程中新增
的收尾动作只有交给新装目录里的 s2post.py 才能保证任何旧版本升上来都会执行。

三步彼此独立，单步失败只记日志、绝不判升级失败（代码已经换好并启动）：

  1) 回调同步  把升级包解包目录里的 install_callback / uninstall_callback
               与已安装目录比对，不同则先 bash -n 预检、备份、再替换。
  2) 清单盖章  已安装 manifest 与升级包不一致时，用升级包里已签名的 manifest
               对齐（version / display_name / changelog 随之更新，签名保持有效）。
  3) 卡片对齐  随包 cards/ 里 auto_update=true 的卡片同步到卡片目录（本应用
               当前没有随包卡片时跳过，不影响结果）。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time

CMD_FILES = ("install_callback", "uninstall_callback")
DEFAULT_APP_ROOT = os.environ.get("S2_APP_DEST", "/var/apps/wocyber_S2")


def log(msg):
    line = "[s2post %s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)


def _updates_dir():
    var = os.environ.get("S2_VAR_DIR", "/var/apps/wocyber_S2/var")
    # 与 hwctl.UPDATE_DIR 同口径：升级期间 /var/apps/<app> 会被卸载清掉，
    # 升级标记必须落在数据卷真实路径上。
    return os.path.join(os.path.realpath(var), "updates")


def _pkg_root_candidates():
    """含 manifest / cmd 的安装包根目录候选（真机为 /var/apps/<app>）。"""
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    cands = []
    cmd = (os.environ.get("S2_APP_CMD") or "").strip()
    if cmd:
        cands.append(os.path.dirname(os.path.dirname(cmd)))
    dest = (os.environ.get("S2_APP_DEST") or "").strip()
    if dest:
        cands += [dest, os.path.join(dest, "target")]
    cands += ["/var/apps/" + name, "/var/apps/%s/target" % name]
    return cands


def _content_root_candidates():
    """含 server/ 或 cards/ 的应用内容根目录候选（真机为 /volN/@appcenter/<app>）。"""
    name = os.environ.get("S2_APP_NAME", "wocyber_S2")
    cands = []
    dest = (os.environ.get("S2_APP_DEST") or "").strip()
    if dest:
        cands += [dest, os.path.join(dest, "target")]
    cmd = (os.environ.get("S2_APP_CMD") or "").strip()
    if cmd:
        pkg = os.path.dirname(os.path.dirname(cmd))
        cands += [pkg, os.path.join(pkg, "target")]
    cands += ["/var/apps/" + name, "/var/apps/%s/target" % name]
    return cands


def app_root():
    """安装包根目录（manifest / cmd 所在层）。"""
    cands = _pkg_root_candidates()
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
    return "/var/apps/" + os.environ.get("S2_APP_NAME", "wocyber_S2")


def app_dest():
    """应用内容根目录（server/、cards/ 所在层）。"""
    cands = _content_root_candidates()
    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if (os.path.isdir(os.path.join(c, "server"))
                or os.path.isdir(os.path.join(c, "cards"))):
            return os.path.realpath(c)
    for c in cands:
        if c and os.path.isdir(c):
            return os.path.realpath(c)
    return ""


def app_cmd_dir(root):
    v = (os.environ.get("S2_APP_CMD") or "").strip()
    if v:
        d = os.path.dirname(v.rstrip("/"))
        if os.path.basename(d) == "cmd":
            return d
    return os.path.join(root, "cmd")


def manifest_path(root):
    return os.path.join(root, "manifest")


def _run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log("执行失败 %r：%r" % (cmd, e))
        return None


def sync_cmd(stage, root, upd):
    """同步应用中心回调；内容相同跳过，先 bash -n 预检，备份后替换。"""
    src = os.path.join(stage or "", "cmd")
    if not stage or not os.path.isdir(src):
        log("升级包解包目录里没有 cmd/，跳过回调同步")
        return {"ok": True, "skipped": True, "updated": []}
    dst = app_cmd_dir(root)
    todo = []
    for name in CMD_FILES:
        sp, dp = os.path.join(src, name), os.path.join(dst, name)
        if not os.path.isfile(sp):
            continue
        try:
            if os.path.isfile(dp):
                with open(sp, "rb") as f1, open(dp, "rb") as f2:
                    if f1.read() == f2.read():
                        continue
        except OSError:
            pass
        todo.append((name, sp, dp))
    if not todo:
        log("应用回调已是最新，未改动")
        return {"ok": True, "updated": []}
    for name, sp, _ in todo:
        r = _run(["bash", "-n", sp], timeout=30)
        if not r or r.returncode != 0:
            err = ((r.stderr or r.stdout) if r else b"").decode("utf-8", "replace")
            log("回调预检失败（%s），本次不改回调：%s" % (name, err[-200:]))
            return {"ok": False, "updated": [], "error": "bash -n failed: " + name}
    try:
        os.makedirs(upd, exist_ok=True)
        bak = os.path.join(upd, "cmd-prev-%s" % time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(bak, exist_ok=True)
        for name, _sp, dp in todo:
            if os.path.isfile(dp):
                shutil.copy2(dp, os.path.join(bak, name))
        for name, sp, dp in todo:
            os.makedirs(dst, exist_ok=True)
            shutil.copy2(sp, dp)
            os.chmod(dp, 0o755)
            log("应用回调已更新：cmd/%s" % name)
        _run(["sync"], timeout=30)
        return {"ok": True, "updated": [n for n, _s, _d in todo], "backup": bak}
    except Exception as e:  # noqa: BLE001
        log("回调写入失败：%r" % (e,))
        return {"ok": False, "updated": [], "error": repr(e)}


def _stamp_fields(text, version, notes):
    """无升级包 manifest 时的兜底盖章（只动 version/display_name/changelog）。"""
    ver = str(version or "").strip()
    if not ver:
        return text, []
    note = " ".join(str(notes or "").split())
    if len(note) > 180:
        note = note[:180] + "…"
    changed, out = [], []
    for ln in text.splitlines():
        m = re.match(r"^(\s*version\s*=\s*)(.*)$", ln)
        if m and m.group(2).strip() != ver:
            out.append(m.group(1) + ver)
            changed.append("version")
            continue
        m = re.match(r"^(\s*display_name\s*=\s*)(.*?)(\d+\.\d+\.\d+(?:\.\d+)?)\s*$", ln)
        if m and m.group(3) != ver:
            out.append(m.group(1) + m.group(2) + ver)
            changed.append("display_name")
            continue
        m = re.match(r"^(\s*changelog\s*=\s*)(.*)$", ln)
        if m and not m.group(2).startswith("v" + ver):
            head = ("v%s｜%s｜" % (ver, note)) if note else ("v%s｜" % ver)
            out.append(m.group(1) + head + m.group(2))
            changed.append("changelog")
            continue
        out.append(ln)
    if not changed:
        return text, []
    return "\n".join(out) + "\n", changed


def stamp_manifest(root, version, notes="", stage="", upd=""):
    """清单盖章：已安装 manifest 与升级包不一致时用升级包清单对齐。"""
    path = manifest_path(root)
    if not os.path.isfile(path):
        log("已安装目录没有 manifest，跳过盖章")
        return {"ok": True, "skipped": True}
    staged = os.path.join(stage or "", "manifest")
    if stage and os.path.isfile(staged):
        try:
            with open(path, "rb") as f1, open(staged, "rb") as f2:
                cur, new = f1.read(), f2.read()
        except OSError as e:
            log("读清单失败：%r" % (e,))
            return {"ok": False, "error": repr(e)}
        if cur == new:
            log("清单已是最新（v%s），未改动" % (version or "?"))
            return {"ok": True, "changed": []}
        try:
            if upd:
                os.makedirs(upd, exist_ok=True)
                shutil.copy2(path, os.path.join(upd, "manifest.prev"))
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(new)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass
            log("清单已按升级包对齐（v%s，签名保留）" % (version or "?"))
            return {"ok": True, "changed": ["manifest"]}
        except OSError as e:
            log("清单写入失败（不影响升级）：%r" % (e,))
            return {"ok": False, "error": repr(e)}
    # 没有升级包清单：仅对无签名清单做字段兜底盖章，避免破坏签名
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError as e:
        log("清单读不出来，跳过盖章：%r" % (e,))
        return {"ok": False, "error": repr(e)}
    if re.search(r"(?m)^\s*sig\s*=", text):
        log("已安装清单带签名但没有升级包清单可比对，保持原样")
        return {"ok": True, "skipped": True}
    new_text, changed = _stamp_fields(text, version, notes)
    if not changed:
        log("清单已是 v%s，未改动" % version)
        return {"ok": True, "changed": []}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_text)
        os.replace(tmp, path)
        log("应用清单已盖章：%s（%s）" % (version, "、".join(changed)))
        return {"ok": True, "changed": changed}
    except OSError as e:
        log("清单写入失败（不影响升级）：%r" % (e,))
        return {"ok": False, "error": repr(e)}


def sync_cards(root, target=None):
    """把随包 cards/ 中 auto_update=true 的卡片对齐到卡片目录。"""
    src = os.path.join(root, "cards")
    if not os.path.isdir(src):
        log("包内没有 cards/，跳过卡片对齐")
        return {"ok": True, "skipped": True, "updated": []}
    dst_base = target or os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")
    updated = []
    for cid in sorted(os.listdir(src)):
        d = os.path.join(src, cid)
        cj = os.path.join(d, "card.json")
        if not os.path.isfile(cj):
            continue
        try:
            with open(cj, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(meta, dict) or not meta.get("auto_update"):
            continue
        dst = os.path.join(dst_base, cid)
        try:
            os.makedirs(dst, exist_ok=True)
            for name in sorted(os.listdir(d)):
                sp = os.path.join(d, name)
                if not os.path.isfile(sp):
                    continue
                dp = os.path.join(dst, name)
                shutil.copy2(sp, dp)
                if name.endswith(".sh"):
                    os.chmod(dp, 0o755)
            updated.append(cid)
            log("随包卡片已对齐：%s" % cid)
        except Exception as e:  # noqa: BLE001
            log("卡片对齐失败（%s）：%r" % (cid, e))
    return {"ok": True, "updated": updated}


def run_pending(updates=None, root=None):
    """执行一次升级收尾；没有 post-pending.json 时直接返回。"""
    upd = updates or _updates_dir()
    pending_path = os.path.join(upd, "post-pending.json")
    if not os.path.isfile(pending_path):
        return {"ran": False}
    try:
        with open(pending_path, "r", encoding="utf-8") as f:
            pending = json.load(f)
    except Exception as e:  # noqa: BLE001
        log("读待收尾标记失败：%r" % (e,))
        try:
            os.remove(pending_path)
        except OSError:
            pass
        return {"ran": False, "error": repr(e)}
    root = root or app_root()
    cards_root = root
    if not os.path.isdir(os.path.join(root, "cards")):
        cards_root = app_dest() or root
    version = str(pending.get("version") or "")
    stage = str(pending.get("stage") or "")
    log("收尾开始：root=%s version=%s stage=%s" % (root, version, stage))
    results = {}
    steps = (
        ("cmd", lambda: sync_cmd(stage, root, upd)),
        ("manifest", lambda: stamp_manifest(root, version, "", stage, upd)),
        ("cards", lambda: sync_cards(cards_root)),
    )
    for name, fn in steps:
        try:
            results[name] = fn()
        except Exception as e:  # noqa: BLE001
            # 单步失败只记日志，不判升级失败
            log("步骤 %s 异常（忽略）：%r" % (name, e))
            results[name] = {"ok": False, "error": repr(e)}
    try:
        out = {"version": version, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "steps": results}
        tmp = os.path.join(upd, "post-result.json.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        os.replace(tmp, os.path.join(upd, "post-result.json"))
    except OSError as e:
        log("写收尾结果失败：%r" % (e,))
    try:
        os.remove(pending_path)
    except OSError:
        pass
    _cleanup_backup()
    log("收尾结束")
    return {"ran": True, "version": version, "steps": results}


def _cleanup_backup():
    """升级成功且收尾跑完后清理升级备份（best-effort）。"""
    try:
        res_path = os.path.join(_updates_dir(), "install-result.json")
        with open(res_path, "r", encoding="utf-8") as f:
            res = json.load(f)
        if not res.get("ok"):
            return
    except Exception:  # noqa: BLE001
        return
    etc = os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc")
    bak = os.path.join(etc, "upgrade-backup")
    try:
        if os.path.isdir(bak):
            shutil.rmtree(bak)
            log("已清理升级备份")
    except OSError:
        pass


def main():
    if "--run" in sys.argv[1:]:
        r = run_pending()
        print(json.dumps(r, ensure_ascii=False))
        return 0
    print("用法：s2post.py --run（读取 updates/post-pending.json 执行收尾）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
