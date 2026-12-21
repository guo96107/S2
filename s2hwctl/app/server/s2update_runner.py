#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升级执行器（由 systemd 独立单元或脱离会话的子进程运行）。

为什么单独一个脚本：install-local 会停止并卸载旧版应用，升级期间应用目录
可能被清空，执行器必须放在应用目录之外（备份目录里），并且不 import 任何
应用模块。它负责：

  1. 运行 `appcenter-cli install-local ...`，带超时（默认 300 秒）；
  2. 写阶段标记到 install.log（兼容旧前端：__S2_INSTALL_RC__ / __S2_START_RC__ / __S2_DONE__）；
  3. install-local 失败或超时 → 自动回滚到升级前的备份并重启旧版；
  4. 把结构化结果写入 install-result.json（含回滚状态）。

只使用 Python 标准库。手工补跑：
    python3 s2update_runner.py --job /path/to/update-job.json
"""

import argparse
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time

MARK_INSTALL = "__S2_INSTALL_RC__="
MARK_START = "__S2_START_RC__="
MARK_DONE = "__S2_DONE__=1"
START_TIMEOUT = 120
ROLLBACK_INSTALL_TIMEOUT = 240
SKIP_APP_DIRS = {"var", "etc", "upgrade-backup", "__pycache__"}
PKG_TOP_FILES = ("manifest", "cmd", "wizard", "config")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class Runner(object):
    def __init__(self, job, job_path):
        self.job = job
        self.job_path = job_path
        self.log_path = job.get("log_path") or os.path.join(
            os.path.dirname(job_path), "install.log")
        self.result_path = job.get("result_path") or os.path.join(
            os.path.dirname(job_path), "install-result.json")
        self.backup_dir = job.get("backup_dir") or ""
        self.timed_out = False
        self.rollback_attempted = False
        self.rolled_back = False
        self.rollback_msg = ""
        self.rollback_method = ""
        self.error = ""

    # ---------------- 日志与标记 ----------------
    def log(self, msg):
        try:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write("%s\n" % msg)
        except OSError:
            pass

    def marker(self, line):
        self.log(line)

    # ---------------- 执行命令 ----------------
    def run_cmd(self, cmd, timeout):
        """运行命令，输出直接追加到日志，超时杀进程组；返回 (rc, timed_out)。"""
        self.log("$ %s" % " ".join(str(x) for x in cmd))
        try:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            lf = open(self.log_path, "a", encoding="utf-8", errors="replace")
        except OSError:
            lf = None
        try:
            p = subprocess.Popen(
                [str(x) for x in cmd],
                stdout=lf if lf is not None else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        except OSError as e:
            if lf is not None:
                lf.close()
            self.log("启动命令失败：%s" % e)
            return 127, False
        deadline = time.time() + max(1, int(timeout))
        timed_out = False
        try:
            while True:
                rc = p.poll()
                if rc is not None:
                    break
                if time.time() >= deadline:
                    timed_out = True
                    self.log("命令执行超时（%d 秒），终止进程组" % int(timeout))
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                    except Exception:
                        try:
                            p.kill()
                        except Exception:
                            pass
                    try:
                        p.wait(timeout=10)
                    except Exception:
                        pass
                    rc = 124
                    break
                time.sleep(0.2)
        finally:
            if lf is not None:
                try:
                    lf.flush()
                    lf.close()
                except Exception:
                    pass
        return (124 if timed_out else rc), timed_out

    # ---------------- 校验（appcenter-cli 失败也返回 0） ----------------
    def _cli(self):
        return self.job.get("cli") or shutil.which("appcenter-cli") or ""

    def _cli_out(self, args, timeout=30):
        """运行 appcenter-cli 并返回合并输出；不可用时返回 None。"""
        cli = self._cli()
        if not cli:
            return None
        try:
            r = subprocess.run([str(cli)] + list(args), stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, timeout=timeout)
            return r.stdout.decode("utf-8", "replace").strip()
        except Exception as e:  # noqa: BLE001
            self.log("执行 appcenter-cli %s 失败：%s" % (" ".join(args), e))
            return None

    def _read_version(self):
        """读安装后的版本：pkg_root/manifest 优先，回退 app_root/server/VERSION。"""
        pkg_root = self.job.get("pkg_root") or ""
        app_root = self.job.get("app_root") or ""
        for p in (os.path.join(pkg_root, "manifest") if pkg_root else "",
                  os.path.join(app_root, "manifest") if app_root else ""):
            if not p or not os.path.isfile(p):
                continue
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for ln in f:
                        s = ln.strip()
                        if s.startswith("version") and "=" in s:
                            return s.split("=", 1)[1].strip()
            except OSError:
                pass
        p = os.path.join(app_root, "server", "VERSION") if app_root else ""
        if p and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    return f.read().strip()
            except OSError:
                pass
        return ""

    def verify_install(self):
        """核对实际安装结果。

        真机实测：install-local 安装失败（如读不到 wizard.env 报
        wizard_port not found）仍返回退出码 0，必须核对版本与安装状态。
        """
        want = str(self.job.get("to_version") or "").strip()
        has_roots = bool(self.job.get("pkg_root") or self.job.get("app_root"))
        got = self._read_version()
        if want and has_roots and got != want:
            return False, "安装后版本不符：期望 %s，实际 %s" % (want, got or "未安装")
        out = self._cli_out(["check", self.job.get("app_name") or "wocyber_S2"])
        if out is not None and "Not Installed" in out:
            return False, "应用中心显示未安装"
        return True, ""

    def verify_running(self):
        """核对应用确实在运行（appcenter-cli start 对未安装应用也返回 0）。"""
        out = self._cli_out(["status", self.job.get("app_name") or "wocyber_S2"])
        if out is not None:
            if "running" not in out:
                return False, "应用中心状态：%s" % (out or "未知")
            return True, ""
        main = os.path.join(self.job.get("pkg_root") or "", "cmd", "main")
        if os.path.isfile(main):
            try:
                r = subprocess.run([main, "status"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=30)
                if r.returncode != 0:
                    return False, "cmd/main status 退出码 %s" % r.returncode
            except Exception as e:  # noqa: BLE001
                return False, "检查运行状态失败：%s" % e
        return True, ""

    # ---------------- 回滚 ----------------
    def _meta(self):
        try:
            with open(os.path.join(self.backup_dir, "meta.json"),
                      "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:  # noqa: BLE001
            self.log("回滚：读备份元数据失败：%s" % e)
            return {}

    @staticmethod
    def _rm_tree(path):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        elif os.path.lexists(path):
            os.unlink(path)

    @staticmethod
    def _copy_tree(src, dst):
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, dst, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)

    def _restore_app_tree(self, meta):
        app_root = meta.get("app_root") or ""
        backup_app = os.path.join(self.backup_dir, "app")
        if not app_root or not os.path.isdir(backup_app):
            return False, "备份缺少应用目录"
        os.makedirs(app_root, exist_ok=True)
        # 保留 var / etc（用户数据、配置与升级备份本身），其余旧文件清掉再拷回
        try:
            for name in os.listdir(app_root):
                if name in ("var", "etc", "upgrade-backup"):
                    continue
                self._rm_tree(os.path.join(app_root, name))
            for name in os.listdir(backup_app):
                src = os.path.join(backup_app, name)
                dst = os.path.join(app_root, name)
                if os.path.isdir(src) and not os.path.islink(src):
                    shutil.copytree(src, dst, symlinks=True,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                else:
                    shutil.copy2(src, dst, follow_symlinks=False)
        except Exception as e:  # noqa: BLE001
            return False, "恢复应用目录失败：%s" % e
        # 恢复 etc（只覆盖/补回，不删除 upgrade-backup）
        etc_dir = meta.get("etc_dir") or ""
        backup_etc = os.path.join(self.backup_dir, "etc")
        if etc_dir and os.path.isdir(backup_etc):
            try:
                os.makedirs(etc_dir, exist_ok=True)
                for name in os.listdir(backup_etc):
                    if name == "upgrade-backup":
                        continue
                    src = os.path.join(backup_etc, name)
                    dst = os.path.join(etc_dir, name)
                    if os.path.isdir(src) and not os.path.islink(src):
                        if os.path.isdir(dst):
                            shutil.rmtree(dst)
                        shutil.copytree(src, dst, symlinks=True)
                    else:
                        shutil.copy2(src, dst, follow_symlinks=False)
            except Exception as e:  # noqa: BLE001
                return False, "恢复配置目录失败：%s" % e
        # 恢复应用目录之外的顶层安装文件（真机布局：pkg_root=/var/apps/<app>，
        # 与内容根目录 app_root=/volN/@appcenter/<app> 不是同一层）
        pkg_root = meta.get("pkg_root") or ""
        if pkg_root and os.path.realpath(pkg_root) != os.path.realpath(app_root):
            try:
                os.makedirs(pkg_root, exist_ok=True)
                for name in PKG_TOP_FILES:
                    src = os.path.join(self.backup_dir, name)
                    if not os.path.exists(src):
                        continue
                    dst = os.path.join(pkg_root, name)
                    self._rm_tree(dst)
                    self._copy_tree(src, dst)
            except Exception as e:  # noqa: BLE001
                return False, "恢复安装目录失败：%s" % e
            self._restore_pkg_links(meta)
        # 恢复应用目录之外的系统文件（daemon / unit / 标记 / 声光脚本）
        for item in meta.get("system_files") or []:
            rel = item.get("rel") or ""
            orig = item.get("orig") or ""
            src = os.path.join(self.backup_dir, rel)
            if not rel or not orig or not os.path.exists(src):
                continue
            try:
                os.makedirs(os.path.dirname(orig) or ".", exist_ok=True)
                shutil.copy2(src, orig, follow_symlinks=False)
            except Exception as e:  # noqa: BLE001
                self.log("回滚：恢复系统文件 %s 失败：%s" % (orig, e))
        return True, ""

    def _restore_pkg_links(self, meta):
        """恢复卸载时被删掉的 /var/apps/<app> 软链（etc/var/target/home/meta/tmp）。

        没有这些软链，即使文件恢复了 cmd/main 也找不到配置与数据目录；
        新备份在 meta.json 的 pkg_links 里记录了全部软链，旧备份按目录兜底。
        """
        pkg_root = meta.get("pkg_root") or ""
        app_root = meta.get("app_root") or ""
        if not pkg_root:
            return
        links = meta.get("pkg_links") or {}
        if not isinstance(links, dict) or not links:
            links = {}
            if meta.get("etc_dir"):
                links["etc"] = meta["etc_dir"]
            if meta.get("var_dir"):
                links["var"] = meta["var_dir"]
            if app_root:
                links["target"] = app_root
        for name, target in links.items():
            if not name or not target:
                continue
            dst = os.path.join(pkg_root, name)
            try:
                if os.path.islink(dst):
                    if os.path.realpath(dst) == os.path.realpath(target):
                        continue
                    os.unlink(dst)
                elif os.path.isdir(dst):
                    # 卸载后可能留下空目录（失败期间写进的日志合并回真实目录）
                    if os.path.exists(target):
                        for root, _dirs, files in os.walk(dst):
                            rel = os.path.relpath(root, dst)
                            troot = target if rel == "." else os.path.join(target, rel)
                            os.makedirs(troot, exist_ok=True)
                            for fn in files:
                                src = os.path.join(root, fn)
                                d = os.path.join(troot, fn)
                                if not os.path.exists(d):
                                    shutil.move(src, d)
                    shutil.rmtree(dst, ignore_errors=True)
                elif os.path.lexists(dst):
                    os.unlink(dst)
                os.symlink(target, dst)
            except OSError as e:
                self.log("回滚：恢复软链 %s 失败：%s" % (dst, e))

    def _build_rollback_pkg(self, meta):
        """用备份重建一个可交给 install-local 的旧版解包目录。"""
        backup_app = os.path.join(self.backup_dir, "app")
        if not os.path.isdir(backup_app):
            return "", "备份缺少应用目录"
        pkg = os.path.join(self.backup_dir, "rollback-pkg")
        if os.path.exists(pkg):
            shutil.rmtree(pkg)
        os.makedirs(pkg, exist_ok=True)
        # app.tgz：备份应用目录里除 fpk 顶层成员之外的文件
        # 注意 config/ 在 app.tgz 里（app 内容自带 config/privilege、config/resource），
        # 不能当顶层成员跳过，否则重建的旧包会丢权限配置。
        skip_top = {"cmd", "manifest", "wizard", "ICON.PNG",
                    "ICON_256.PNG", "var", "etc", "upgrade-backup"}
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as t:
            for name in sorted(os.listdir(backup_app)):
                if name in skip_top:
                    continue
                src = os.path.join(backup_app, name)
                t.add(src, arcname=name, recursive=True)
        app_bytes = buf.getvalue()
        with open(os.path.join(pkg, "app.tgz"), "wb") as f:
            f.write(app_bytes)
        # manifest：从备份读取，重算 checksum，去掉失效签名
        man_src = os.path.join(self.backup_dir, "manifest")
        if not os.path.isfile(man_src):
            man_src = os.path.join(backup_app, "manifest")
        if not os.path.isfile(man_src):
            return "", "备份缺少 manifest"
        with open(man_src, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        md5 = hashlib.md5(app_bytes).hexdigest()
        out = []
        seen_cs = False
        for ln in lines:
            s = ln.strip()
            if s.startswith("sig_alg") and "=" in s:
                continue
            if s.startswith("sig") and "=" in s:
                continue
            if s.startswith("checksum") and "=" in s:
                out.append("checksum=%s" % md5)
                seen_cs = True
                continue
            out.append(ln)
        if not seen_cs:
            out.append("checksum=%s" % md5)
        with open(os.path.join(pkg, "manifest"), "w", encoding="utf-8",
                  newline="\n") as f:
            f.write("\n".join(out) + "\n")
        # cmd / wizard / config 顶层目录
        for name in ("cmd", "wizard", "config"):
            src = os.path.join(self.backup_dir, name)
            if not os.path.isdir(src):
                src = os.path.join(backup_app, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(pkg, name), symlinks=True)
        if not os.path.isfile(os.path.join(pkg, "cmd", "main")):
            return "", "备份缺少 cmd/main"
        return pkg, ""

    def _start_old(self):
        cmd = self.job.get("start_cmd") or []
        if not cmd:
            return 0
        rc, _to = self.run_cmd(cmd, START_TIMEOUT)
        if rc != 0:
            time.sleep(2)
            rc, _to = self.run_cmd(cmd, START_TIMEOUT)
        return rc

    def rollback(self):
        self.rollback_attempted = True
        if not self.backup_dir or not os.path.isdir(self.backup_dir):
            self.rollback_msg = "没有可用的升级前备份"
            return False
        meta = self._meta()
        self.log("开始回滚到 v%s..." % (meta.get("from_version") or "旧版"))
        ok, why = self._restore_app_tree(meta)
        if ok:
            self._reload_systemd()
            rc = self._start_old()
            if rc == 0:
                self.rolled_back = True
                self.rollback_method = "restore+start"
                self.rollback_msg = "已从备份恢复旧版并重新启动"
                self.log(self.rollback_msg)
                return True
            self.log("回滚：直接恢复后启动失败（rc=%s），尝试用旧版包重装" % rc)
        else:
            self.log("回滚：%s，尝试用旧版包重装" % why)
        # 兜底：重建旧版解包目录，再走一次 install-local
        pkg, why2 = self._build_rollback_pkg(meta)
        if not pkg:
            self.rollback_msg = why if not ok else why2
            self.log("回滚失败：%s" % self.rollback_msg)
            return False
        cli = self.job.get("cli") or shutil.which("appcenter-cli") or "appcenter-cli"
        cmd = [cli, "install-local", "-d", pkg]
        env_path = self.job.get("env_path") or ""
        if env_path and os.path.isfile(env_path):
            cmd += ["-e", env_path]
        vol = str(self.job.get("volume") or "")
        if vol:
            cmd += ["-v", vol]
        cmd += ["-a", "yes"]
        rc, to = self.run_cmd(cmd, ROLLBACK_INSTALL_TIMEOUT)
        if rc != 0 or to:
            self.rollback_msg = "旧版重装失败（退出码 %s）" % rc
            self.log("回滚失败：%s" % self.rollback_msg)
            return False
        rc = self._start_old()
        if rc != 0:
            self.rollback_msg = "旧版已装回但启动失败（退出码 %s）" % rc
            self.log("回滚失败：%s" % self.rollback_msg)
            return False
        self.rolled_back = True
        self.rollback_method = "install-local"
        self.rollback_msg = "已重新安装旧版并启动"
        self.log(self.rollback_msg)
        return True

    @staticmethod
    def _reload_systemd():
        if not os.path.isdir("/run/systemd/system"):
            return
        sc = shutil.which("systemctl")
        if not sc:
            return
        try:
            subprocess.run([sc, "daemon-reload"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=20)
        except Exception:
            pass

    # ---------------- 结果 ----------------
    def write_result(self, started_at, install_rc, start_rc):
        result = {
            "ok": bool(install_rc == 0 and not self.timed_out and not self.error),
            "done": True,
            "from_version": self.job.get("from_version") or "",
            "to_version": self.job.get("to_version") or "",
            "install_rc": install_rc,
            "start_rc": start_rc,
            "timed_out": bool(self.timed_out),
            "rollback_attempted": bool(self.rollback_attempted),
            "rolled_back": bool(self.rolled_back),
            "rollback_method": self.rollback_method,
            "rollback_msg": self.rollback_msg,
            "error": self.error,
            "started_at": started_at,
            "finished_at": _now(),
        }
        tmp = self.result_path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.result_path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.result_path)
        except OSError as e:
            self.log("写结果文件失败：%s" % e)
        return result

    # ---------------- 主流程 ----------------
    def run(self):
        started_at = _now()
        self.log("=== S2 升级开始 %s（v%s -> v%s）===" % (
            started_at, self.job.get("from_version") or "?",
            self.job.get("to_version") or "?"))
        cmd = self.job.get("cmd") or []
        install_rc = 127
        start_rc = None
        if not cmd:
            self.error = "缺少安装命令"
        else:
            install_rc, self.timed_out = self.run_cmd(
                cmd, int(self.job.get("timeout") or 300))
            if self.timed_out:
                self.error = "安装超时"
            elif install_rc != 0:
                self.error = "安装命令退出码 %s" % install_rc
            elif install_rc == 0:
                ok_inst, why = self.verify_install()
                if not ok_inst:
                    install_rc = 1
                    self.error = "安装校验失败：%s" % why
                    self.log(self.error)
        self.marker("%s%s" % (MARK_INSTALL, install_rc))
        if install_rc == 0 and not self.timed_out:
            start_cmd = self.job.get("start_cmd") or []
            if start_cmd:
                start_rc, _to = self.run_cmd(start_cmd, START_TIMEOUT)
                if start_rc != 0:
                    time.sleep(2)
                    start_rc, _to = self.run_cmd(start_cmd, START_TIMEOUT)
                if start_rc == 0:
                    ok_run, why_run = self.verify_running()
                    if not ok_run:
                        start_rc = 1
                        self.log("启动校验失败：%s" % why_run)
                self.marker("%s%s" % (MARK_START, start_rc))
                if start_rc != 0 and not self.error:
                    self.error = "应用启动失败（退出码 %s）" % start_rc
                    # 新版本装上了但起不来：同样回滚旧版并重启，别留下不能用的系统
                    try:
                        self.rollback()
                    except Exception as e:  # noqa: BLE001
                        self.rollback_msg = "回滚异常：%r" % (e,)
                        self.log(self.rollback_msg)
                    self._clear_post_pending()
        else:
            # 失败/超时：回滚旧版并重启
            try:
                self.rollback()
            except Exception as e:  # noqa: BLE001
                self.rollback_msg = "回滚异常：%r" % (e,)
                self.log(self.rollback_msg)
            self._clear_post_pending()
        env_path = self.job.get("env_path") or ""
        if env_path:
            try:
                os.remove(env_path)
            except OSError:
                pass
        result = self.write_result(started_at, install_rc, start_rc)
        self.marker(MARK_DONE)
        self.log("=== S2 升级结束：%s ===" % (
            "成功" if result["ok"] else
            ("已回滚" if result["rolled_back"] else "失败")))
        return result

    def _clear_post_pending(self):
        pp = self.job.get("post_pending") or ""
        if pp:
            try:
                os.remove(pp)
            except OSError:
                pass


def run_job(job_path):
    with open(job_path, "r", encoding="utf-8") as f:
        job = json.load(f)
    r = Runner(job, job_path)
    try:
        return r.run()
    except Exception as e:  # noqa: BLE001
        # 执行器自身异常也必须留下结果与结束标记，前端才不会一直转圈
        r.error = "升级执行器异常：%r" % (e,)
        r.log(r.error)
        res = r.write_result(_now(), 1, None)
        r.marker(MARK_INSTALL + "1")
        r.marker(MARK_DONE)
        return res


def main(argv=None):
    ap = argparse.ArgumentParser(description="S2 升级执行器")
    ap.add_argument("--job", required=True, help="update-job.json 路径")
    args = ap.parse_args(argv)
    run_job(args.job)
    return 0


if __name__ == "__main__":
    sys.exit(main())
