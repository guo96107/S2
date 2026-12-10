#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real-device reversible hardware write tests for S2 0.0.7.27.

Scope is intentionally limited to operations that can be restored exactly:

  * fan curve config + daemon-applied PWM
  * LED override config + LED sysfs state
  * beep config + one short beep
  * power schedule config in save_only mode (never apply, never enable)

Excluded: self-heal package installation, handback/restore_all, RTC apply,
disk sleep/wake probes, service restart, port change. Those are either not
reversible byte-for-byte or can trigger real system actions.

Credentials come from environment variables; no secret is written to output.

    S2_HOST=<device> S2_SSH_USER=<user> S2_SSH_PASS=... S2_SUDO_PASS=... \
        python s2-uitest/real_write_ops_test.py
"""
import base64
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
OUT = os.environ.get("S2_OUT", ".workbuddy-ai/real-write-ops-0.0.7.27.json")

FILES = {
    "fan": "/etc/s2hwctl/fan.conf",
    "led": "/etc/s2hwctl/led-override.conf",
    "beep": "/etc/s2hwctl/beep.conf",
    "schedule": "/etc/s2-power-schedule.conf",
}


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
        return {"cmd": cmd, "rc": rc,
                "out": redact(raw_out, self.secrets),
                "err": redact(raw_err, self.secrets),
                "out_raw": raw_out}

    def read_file(self, path):
        got = self.run("base64 -w0 " + shlex.quote(path), sudo=True)
        candidates = [line.strip() for line in got["out_raw"].splitlines()
                      if re.fullmatch(r"[A-Za-z0-9+/=]{40,}", line.strip())]
        if not candidates:
            raise RuntimeError("读取文件失败：%s" % path)
        return base64.b64decode(candidates[-1])

    def write_file(self, path, data):
        b64 = base64.b64encode(data).decode("ascii")
        cmd = ("printf '%s' " + shlex.quote(b64) +
               " | base64 -d > /tmp/s2-write-restore && "
               "cat /tmp/s2-write-restore > " + shlex.quote(path) +
               " && rm -f /tmp/s2-write-restore")
        return self.run(cmd, sudo=True)

    def close(self):
        self.client.close()


def http_json(path, body=None, cookie=None, timeout=20):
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
    return resp.status, parsed, resp.headers.get("Set-Cookie", "")


def hw(cookie, op, params=None):
    return http_json("/api/hw", {"op": op, "params": params or {}}, cookie)


def snapshot(remote, cookie):
    snap = {"files": {}, "hardware": {}}
    for key, path in FILES.items():
        raw = remote.read_file(path)
        snap["files"][key] = {"path": path, "b64": base64.b64encode(raw).decode("ascii"),
                              "len": len(raw)}
    snap["hardware"]["sysfs"] = remote.run(
        r'''echo "=== PWM"; for h in /sys/class/hwmon/hwmon*/pwm1; do [ -f "$h" ] && echo "$h=$(cat "$h")"; done; echo "=== LED"; for d in /sys/class/leds/*; do case "$(basename "$d")" in power:*|sata*:*|buzzer) echo "$(basename "$d") trigger=$(cat "$d/trigger" 2>/dev/null | tr '\n' ' ') brightness=$(cat "$d/brightness" 2>/dev/null)";; esac; done; echo "=== RTC"; cat /sys/class/rtc/rtc0/wakealarm 2>/dev/null; echo "=== TIMER"; /usr/local/sbin/s2-power-schedule.sh status 2>/dev/null; echo "=== FANSTATUS"; cat /var/lib/s2hwctl/fan-status 2>/dev/null''',
        sudo=True)["out"]
    status = hw(cookie, "status")
    snap["status"] = {"status": status[0], "body": status[1]}
    return snap


def parse_pwm(text):
    values = {}
    for match in re.finditer(r"(/sys/class/hwmon/hwmon\d+/pwm1)=(\d+)", text):
        values[match.group(1)] = int(match.group(2))
    return values


def parse_led(text):
    leds = {}
    for line in text.splitlines():
        match = re.match(r"^(\S+) trigger=.* brightness=(\d+)$", line.strip())
        if match:
            leds[match.group(1)] = int(match.group(2))
    return leds


def parse_rtc(text):
    match = re.search(r"=== RTC[ \t]*\r?\n([^\r\n]*)", text)
    return match.group(1).strip() if match else ""


def parse_timer(text):
    match = re.search(r"=== TIMER[ \t]*\r?\n([\s\S]*?)(?=\r?\n=== |\Z)", text)
    return match.group(1).strip() if match else ""


def parse_fan_mode(text):
    match = re.search(r"(?m)^mode=(\S+)$", text)
    return match.group(1) if match else ""


def status_conf(resp):
    body = resp[1] if isinstance(resp, tuple) else resp
    data = body.get("data") if isinstance(body, dict) else None
    return data.get("conf", {}) if isinstance(data, dict) else {}


def run_case(name, fn, cookie, report):
    case = {"name": name, "steps": [], "error": None}
    report["cases"].append(case)
    try:
        fn(case, cookie)
    except Exception as exc:  # noqa
        case["error"] = "%s: %s" % (type(exc).__name__, redact(str(exc), report.get("_secrets", [])))
    case["ok"] = case["error"] is None and all(
        step.get("ok", True) for step in case["steps"])
    return case


def main():
    if not HOST:
        raise SystemExit("请设置 S2_HOST 环境变量")
    if not SSH_USER:
        raise SystemExit("请设置 S2_SSH_USER 环境变量")
    if not SSH_PASS:
        raise SystemExit("请设置 S2_SSH_PASS 环境变量")
    secrets = [SSH_PASS, SUDO_PASS]
    report = {"host": HOST, "base_url": BASE_URL, "scope": "reversible hardware writes only",
              "cases": [], "_secrets": secrets}
    remote = Remote(secrets)
    cookie = ""
    snapshot_before = None
    try:
        conf = remote.run(
            "grep -E '^ACCESS_TOKEN=' /vol1/@appconf/wocyber_S2/settings.conf | head -1",
            sudo=True)
        match = re.search(r"(?m)^ACCESS_TOKEN=(.*)$", conf["out_raw"])
        token = match.group(1).strip() if match else ""
        if not token:
            raise RuntimeError("未能读取 ACCESS_TOKEN")
        secrets.append(token)

        login = http_json("/api/access/login", {"token": token})
        if login[0] != 200 or not login[1].get("ok"):
            raise RuntimeError("S2 控制台登录失败")
        cookie = login[2].split(";", 1)[0]
        report["login"] = {"status": login[0], "ok": True}

        snapshot_before = snapshot(remote, cookie)
        report["before"] = snapshot_before

        def fan_case(case, c):
            before = parse_pwm(snapshot_before["hardware"]["sysfs"])
            resp = hw(c, "set_fan", {
                "tempProfile": "custom",
                "hdd": {"t1": 30, "t2": 40, "t3": 45, "t4": 55, "d2": 50, "d3": 70},
                "cpu": {"t1": 40, "t2": 45, "t3": 50, "t4": 70, "d2": 60, "d3": 80},
            })
            time.sleep(6)
            after = parse_pwm(remote.run(
                'for h in /sys/class/hwmon/hwmon*/pwm1; do [ -f "$h" ] && echo "$h=$(cat "$h")"; done',
                sudo=True)["out"])
            conf_now = status_conf(hw(c, "status"))
            case["steps"].append({
                "name": "set_fan API", "status": resp[0], "body": resp[1],
                "ok": resp[0] == 200 and bool(resp[1].get("ok")),
            })
            case["steps"].append({
                "name": "config applied", "profile": conf_now.get("fan", {}).get("TEMP_PROFILE"),
                "ok": conf_now.get("fan", {}).get("TEMP_PROFILE") == "custom",
            })
            case["steps"].append({
                "name": "pwm changed", "before": before, "after": after,
                "ok": any(after.get(k) != v for k, v in before.items()),
            })

        def led_case(case, c):
            resp = hw(c, "set_led_override", {"power": "off", "sata": "off"})
            time.sleep(6)
            after_text = remote.run(
                'for d in /sys/class/leds/power:green /sys/class/leds/power:red /sys/class/leds/sata1:green /sys/class/leds/sata1:red; do echo "$(basename "$d") trigger=$(cat "$d/trigger" 2>/dev/null | tr \'\\n\' \' \') brightness=$(cat "$d/brightness")"; done',
                sudo=True)["out"]
            leds = parse_led(after_text)
            conf_now = status_conf(hw(c, "status"))
            case["steps"].append({
                "name": "set_led_override API", "status": resp[0], "body": resp[1],
                "ok": resp[0] == 200 and bool(resp[1].get("ok")),
            })
            case["steps"].append({
                "name": "config applied", "conf": conf_now.get("led_override"),
                "ok": str(conf_now.get("led_override", {}).get("power")).lower() == "off",
            })
            case["steps"].append({
                "name": "LEDs forced off", "brightness": leds,
                "ok": all(v == 0 for v in leds.values()),
            })

        def beep_case(case, c):
            set_resp = hw(c, "set_beep", {"ms": 300, "enable": 0})
            test_resp = hw(c, "beep_test", {"ms": 80})
            time.sleep(1)
            conf_now = status_conf(hw(c, "status"))
            buzzer = remote.run('cat /sys/class/leds/buzzer/brightness', sudo=True)["out"].strip()
            case["steps"].append({
                "name": "set_beep API", "status": set_resp[0], "body": set_resp[1],
                "ok": set_resp[0] == 200 and bool(set_resp[1].get("ok")),
            })
            case["steps"].append({
                "name": "config applied", "beep": conf_now.get("beep"),
                "ok": str(conf_now.get("beep", {}).get("beep_ms")) == "300",
            })
            case["steps"].append({
                "name": "beep_test API", "status": test_resp[0], "body": test_resp[1],
                "ok": test_resp[0] == 200 and bool(test_resp[1].get("ok")),
            })
            case["steps"].append({
                "name": "buzzer settles to 0", "brightness": buzzer,
                "ok": buzzer.splitlines()[-1].strip() == "0" if buzzer.strip() else False,
            })

        def schedule_case(case, c):
            before = snapshot_before["hardware"]["sysfs"]
            resp = hw(c, "set_power_schedule", {
                "enabled": 0, "shutdown_time": "22:30", "boot_time": "07:30",
                "save_only": 1,
            })
            after_text = remote.run(
                'echo "=== RTC"; cat /sys/class/rtc/rtc0/wakealarm 2>/dev/null; echo "=== TIMER"; /usr/local/sbin/s2-power-schedule.sh status 2>/dev/null',
                sudo=True)["out"]
            case["steps"].append({
                "name": "set_power_schedule save_only API", "status": resp[0], "body": resp[1],
                "ok": resp[0] == 200 and bool(resp[1].get("ok")),
            })
            case["steps"].append({
                "name": "schedule time config changed",
                "before": parse_timer(before), "after": parse_timer(after_text),
                "ok": parse_timer(before) != parse_timer(after_text),
            })
            case["steps"].append({
                "name": "RTC untouched", "before": parse_rtc(before), "after": parse_rtc(after_text),
                "ok": parse_rtc(before) == parse_rtc(after_text),
            })
            case["steps"].append({
                "name": "timer not activated", "after": parse_timer(after_text),
                "ok": "enabled=0" in parse_timer(after_text) and "timer=inactive" in parse_timer(after_text),
            })

        run_case("fan", fan_case, cookie, report)
        run_case("led", led_case, cookie, report)
        run_case("beep", beep_case, cookie, report)
        run_case("power_schedule_save_only", schedule_case, cookie, report)

        # Restore exact config bytes first, then verify after the daemon settles.
        primary_restore_errors = []
        for key, item in snapshot_before["files"].items():
            try:
                got = remote.write_file(item["path"], base64.b64decode(item["b64"]))
                if got["rc"] != 0:
                    primary_restore_errors.append({"key": key, "rc": got["rc"], "err": got["err"]})
            except Exception as exc:  # noqa
                primary_restore_errors.append({"key": key, "error": redact(str(exc), secrets)})
        report["restore_errors"] = primary_restore_errors

        time.sleep(6)
        after = snapshot(remote, cookie)
        report["after_restore"] = after
        restore_checks = {}
        for key, path in FILES.items():
            restore_checks[key + "_config_restored"] = (
                after["files"][key]["b64"] == snapshot_before["files"][key]["b64"])
        led_before = parse_led(snapshot_before["hardware"]["sysfs"])
        led_after = parse_led(after["hardware"]["sysfs"])
        restore_checks["led_sysfs_restored"] = led_before == led_after
        restore_checks["rtc_restored"] = parse_rtc(snapshot_before["hardware"]["sysfs"]) == parse_rtc(after["hardware"]["sysfs"])
        restore_checks["timer_restored"] = parse_timer(snapshot_before["hardware"]["sysfs"]) == parse_timer(after["hardware"]["sysfs"])
        pwm_before = parse_pwm(snapshot_before["hardware"]["sysfs"])
        pwm_after = parse_pwm(after["hardware"]["sysfs"])
        restore_checks["fan_mode_restored"] = (
            parse_fan_mode(snapshot_before["hardware"]["sysfs"]) ==
            parse_fan_mode(after["hardware"]["sysfs"]))
        restore_checks["pwm_before"] = pwm_before
        restore_checks["pwm_after"] = pwm_after
        restore_checks["pwm_note"] = (
            "pwm1 是守护进程按温度动态重算的瞬时值；配置与策略模式恢复一致即可，"
            "不把前后数值相等作为判定条件")
        report["restore_checks"] = restore_checks
    finally:
        if snapshot_before:
            for key, item in snapshot_before["files"].items():
                try:
                    got = remote.write_file(item["path"], base64.b64decode(item["b64"]))
                    if got["rc"] != 0:
                        report.setdefault("restore_errors", []).append(
                            {"key": key, "rc": got["rc"], "err": got["err"]})
                except Exception as exc:  # noqa
                    report.setdefault("restore_errors", []).append(
                        {"key": key, "error": redact(str(exc), secrets)})
        remote.close()

    report.pop("_secrets", None)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(json.dumps({
        "cases": {c["name"]: c.get("ok") for c in report.get("cases", [])},
        "restore_errors": report.get("restore_errors"),
        "restore_checks": report.get("restore_checks"),
        "out": OUT,
    }, ensure_ascii=False, indent=2))
    return 0 if (all(c.get("ok") for c in report.get("cases", []))
                 and not report.get("restore_errors")
                 and all(v for k, v in report.get("restore_checks", {}).items()
                         if isinstance(v, bool))) else 1


if __name__ == "__main__":
    sys.exit(main())
