#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real-device verification for the 0.0.7.27 script privilege-drop fix.

Credentials are read from environment variables and are never written to the
report:

    S2_HOST=<device> S2_SSH_USER=<user> S2_SSH_PASS=... S2_SUDO_PASS=... \
        python s2-uitest/real_privilege_drop_test.py

Optional overrides: S2_BASE_URL, S2_OUT.
"""
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.request

import paramiko

HOST = os.environ.get("S2_HOST", "")
SSH_USER = os.environ.get("S2_SSH_USER", "")
SSH_PASS = os.environ.get("S2_SSH_PASS", "")
SUDO_PASS = os.environ.get("S2_SUDO_PASS", SSH_PASS)
BASE_URL = os.environ.get("S2_BASE_URL", "http://%s:18899" % HOST)
OUT = os.environ.get("S2_OUT", ".workbuddy-ai/real-privilege-drop-0.0.7.27.json")

ROOT0 = "s2_privtest_root0.sh"
ROOT1 = "s2_privtest_root1.sh"

SCRIPT_TMPL = """#!/bin/bash
#S2PKG:type=diag ver=1.0.0 root={root} target=server
echo "UID=$(id -u)"
echo "GID=$(id -g)"
echo "USER=$(id -un)"
echo "GROUPS=$(id -G)"
echo "HOME=${{HOME:-unset}}"
echo "LOGNAME=${{LOGNAME:-unset}}"
echo "USERENV=${{USER:-unset}}"
if [ -w /etc ]; then echo "ETC_WRITABLE=yes"; else echo "ETC_WRITABLE=no"; fi
if [ -w / ]; then echo "ROOT_WRITABLE=yes"; else echo "ROOT_WRITABLE=no"; fi
echo "MARKER=PRIVTEST_DONE"
"""


def redact(text, secrets):
    if text is None:
        return ""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


class Remote:
    def __init__(self, secrets):
        self.secrets = secrets
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(HOST, 22, SSH_USER, SSH_PASS, timeout=20)

    def run(self, cmd, sudo=False):
        full = "sudo -S -p '' sh -c " + shlex.quote(cmd) if sudo else cmd
        stdin, stdout, stderr = self.client.exec_command(full, get_pty=True)
        if sudo:
            stdin.write(SUDO_PASS + "\n")
            stdin.flush()
        raw_out = stdout.read().decode("utf-8", "replace")
        raw_err = stderr.read().decode("utf-8", "replace")
        rc = stdout.channel.recv_exit_status()
        return {
            "cmd": cmd,
            "rc": rc,
            "out_raw": raw_out,
            "err_raw": raw_err,
            "out": redact(raw_out, self.secrets),
            "err": redact(raw_err, self.secrets),
        }

    def close(self):
        self.client.close()


def http_json(path, body=None, cookie=None, timeout=15):
    headers = {"X-S2-Request": "1", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE_URL + path, headers=headers, data=data)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        resp = exc
    raw = resp.read().decode("utf-8", "replace")
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {"raw": raw}
    set_cookie = resp.headers.get("Set-Cookie", "")
    return resp.status, parsed, set_cookie


def kv_from_output(text):
    out = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if match:
            out[match.group(1)] = match.group(2)
    return out


def poll_job(cookie, job):
    chunks = []
    for _ in range(150):
        status, data, _ = http_json("/api/script/poll?job=" + job, cookie=cookie)
        if status != 200 or not data.get("ok"):
            return {"ok": False, "status": status, "data": data, "text": "".join(chunks)}
        chunks.append(data.get("data", ""))
        if data.get("done"):
            return {"ok": True, "rc": data.get("rc"), "text": "".join(chunks)}
        time.sleep(0.2)
    return {"ok": False, "data": "timeout", "text": "".join(chunks)}


def run_script(cookie, name, content):
    saved = http_json("/api/script/save", {"name": name, "content": content}, cookie)
    analyzed = http_json("/api/script/analyze", {"name": name}, cookie)
    started = http_json("/api/script/start", {"name": name, "confirm": "yes"}, cookie)
    result = {
        "save": {"status": saved[0], "body": saved[1]},
        "analyze": {"status": analyzed[0], "body": analyzed[1]},
        "start": {"status": started[0], "body": started[1]},
    }
    if started[0] != 200 or not started[1].get("ok"):
        result["poll"] = {"ok": False, "skipped": True}
        return result
    result["poll"] = poll_job(cookie, started[1]["job"])
    result["parsed"] = kv_from_output(result["poll"].get("text", ""))
    return result


def main():
    if not HOST:
        raise SystemExit("请设置 S2_HOST 环境变量")
    if not SSH_USER:
        raise SystemExit("请设置 S2_SSH_USER 环境变量")
    if not SSH_PASS:
        raise SystemExit("请设置 S2_SSH_PASS 环境变量")
    secrets = [SSH_PASS, SUDO_PASS]
    report = {"host": HOST, "base_url": BASE_URL, "version_expected": "0.0.7.27"}
    remote = Remote(secrets)
    cleanup = []
    try:
        ver = remote.run("appcenter-cli list | grep -i wocyber_S2", sudo=True)
        report["appcenter"] = ver["out"]
        version_running = None
        for line in ver["out"].splitlines():
            if "wocyber_S2" in line and "running" in line:
                match = re.search(r"(\d+\.\d+\.\d+\.\d+)", line)
                if match:
                    version_running = match.group(1)
                    break
        report["version_running"] = version_running

        low = remote.run("id -u wocyber_S2", sudo=True)
        home = remote.run("getent passwd wocyber_S2 | cut -d: -f6", sudo=True)
        low_uid_lines = [x.strip() for x in low["out_raw"].splitlines() if x.strip().isdigit()]
        home_lines = [x.strip() for x in home["out_raw"].splitlines() if x.strip().startswith("/")]
        report["gate_user"] = {
            "uid": int(low_uid_lines[-1]) if low_uid_lines else None,
            "home": home_lines[-1] if home_lines else None,
        }

        conf = remote.run(
            "grep -E '^ACCESS_TOKEN=' /vol1/@appconf/wocyber_S2/settings.conf | head -1",
            sudo=True)
        token_match = re.search(r"(?m)^ACCESS_TOKEN=(.*)$", conf["out_raw"])
        token = token_match.group(1).strip() if token_match else ""
        if not token:
            raise RuntimeError("未能从设备配置读取 ACCESS_TOKEN")
        secrets.append(token)

        status, login, set_cookie = http_json("/api/access/login", {"token": token})
        report["login"] = {"status": status, "ok": bool(login.get("ok"))}
        if status != 200 or not login.get("ok"):
            raise RuntimeError("S2 控制台登录失败")
        cookie = set_cookie.split(";", 1)[0]

        root0 = run_script(cookie, ROOT0, SCRIPT_TMPL.format(root=0))
        root1 = run_script(cookie, ROOT1, SCRIPT_TMPL.format(root=1))
        report["root0"] = root0
        report["root1"] = root1

        logs = []
        for candidate in (
            "/var/lib/wocyber_S2/script-exec.log",
            "/vol1/@appconf/wocyber_S2/s2-scripts-exec.log",
        ):
            got = remote.run("test -f %s && tail -n 100 %s || true" % (candidate, candidate),
                             sudo=True)
            if got["out_raw"].strip():
                logs.append(got["out"])
        report["audit_log"] = "\n".join(logs)
        report["audit_lines"] = {
            ROOT0: [x for x in report["audit_log"].splitlines() if ROOT0 in x],
            ROOT1: [x for x in report["audit_log"].splitlines() if ROOT1 in x],
        }

        p0 = root0.get("parsed", {})
        p1 = root1.get("parsed", {})
        g0 = [x for x in p0.get("GROUPS", "").split(",") if x]
        checks = {
            "version_is_002727": report["version_running"] == "0.0.7.27",
            "gate_user_is_non_root": bool(report["gate_user"]["uid"]) and report["gate_user"]["uid"] != 0,
            "root0_script_done": bool(root0.get("poll", {}).get("ok")),
            "root0_uid_is_gate_user": p0.get("UID") == str(report["gate_user"]["uid"]),
            "root0_uid_not_zero": p0.get("UID") not in (None, "0"),
            "root0_groups_cleared": bool(g0) and all(x != "0" for x in g0),
            "root0_home_matches_gate_user": p0.get("HOME") == report["gate_user"]["home"],
            "root0_cannot_write_etc": p0.get("ETC_WRITABLE") == "no",
            "root0_cannot_write_root": p0.get("ROOT_WRITABLE") == "no",
            "root1_script_done": bool(root1.get("poll", {}).get("ok")),
            "root1_uid_is_zero": p1.get("UID") == "0",
            "root1_can_write_etc": p1.get("ETC_WRITABLE") == "yes",
            "root0_log_sudo_zero": any("sudo=0" in x and "start" in x
                                       for x in report["audit_lines"][ROOT0]),
            "root1_log_sudo_one": any("sudo=1" in x and "start" in x
                                      for x in report["audit_lines"][ROOT1]),
        }
        report["checks"] = checks
        report["pass"] = all(checks.values())
    finally:
        try:
            for name in (ROOT0, ROOT1):
                status, body, _ = http_json("/api/script/delete", {"name": name}, cookie)
                cleanup.append({"name": name, "api_status": status, "ok": bool(body.get("ok"))})
            allow_cmd = (
                "for f in $(find /var/lib/wocyber_S2 /vol1/@appconf/wocyber_S2 -maxdepth 2 "
                "-name 's2-scripts.allow' 2>/dev/null); do "
                "grep -v -E 's2_privtest_(root0|root1)\\.sh' \"$f\" > \"$f.tmp\" && "
                "cat \"$f.tmp\" > \"$f\" && rm -f \"$f.tmp\"; done"
            )
            cleanup.append({"allow_cleanup": remote.run(allow_cmd, sudo=True)["out"]})
        except Exception as exc:  # noqa
            cleanup.append({"error": redact(str(exc), secrets)})
        report["cleanup"] = cleanup
        remote.close()

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(json.dumps({
        "pass": report.get("pass"),
        "version": report.get("version_running"),
        "gate_user": report.get("gate_user"),
        "root0": report.get("root0", {}).get("parsed"),
        "root1": report.get("root1", {}).get("parsed"),
        "failed_checks": [k for k, v in report.get("checks", {}).items() if not v],
        "out": OUT,
    }, ensure_ascii=False, indent=2))
    return 0 if report.get("pass") else 1


if __name__ == "__main__":
    sys.exit(main())
