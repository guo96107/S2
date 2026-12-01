import os, sys, tempfile
sys.path.insert(0, sys.argv[1])
import hwctl

d = tempfile.mkdtemp()
conf = os.path.join(d, "s2-power-schedule.conf")
with open(conf, "w") as f:
    f.write("# header\nENABLED=0\nSHUTDOWN_TIME=14:39\nBOOT_TIME=14:41\nWEEKDAYS=0,1,2\nSKIP_DATES=\nMAINTENANCE_UNTIL=0\n")
hwctl.APP_SCHED_CONF = conf
calls = []
def fake_sh(cmd, timeout=0):
    calls.append(cmd)
    if "status" in cmd:
        return 0, "wake_ok=yes\n"
    return 0, "ok"
hwctl.sh = fake_sh
hwctl.rtc_wake_supported = lambda: True

def run(name, params):
    calls.clear()
    ok, msg = hwctl.op_set_power_schedule(params)
    kv = hwctl.read_kv(conf)
    applied = any("apply" in c for c in calls)
    print("%-28s ok=%s applied=%s msg=%s conf=%s" % (name, ok, applied, msg, kv))
    return ok, applied, kv

ok, ap, kv = run("off: change time", {"enabled": 0, "shutdown_time": "22:00", "boot_time": "08:00", "save_only": 1})
assert ok and not ap and kv["ENABLED"] == "0" and kv["SHUTDOWN_TIME"] == "22:00"
assert not any(k in kv for k in ("WEEKDAYS", "SKIP_DATES", "MAINTENANCE_UNTIL"))
ok, ap, kv = run("switch on", {"enabled": 1, "shutdown_time": "22:00", "boot_time": "08:00", "save_only": 0})
assert ok and ap and kv["ENABLED"] == "1"
ok, ap, kv = run("on: change time (silent)", {"enabled": 1, "shutdown_time": "23:00", "boot_time": "08:00", "save_only": 0})
assert ok and ap and kv["SHUTDOWN_TIME"] == "23:00"
ok, ap, kv = run("switch off", {"enabled": 0, "shutdown_time": "23:00", "boot_time": "08:00", "save_only": 0})
assert ok and ap and kv["ENABLED"] == "0"
ok, ap, kv = run("switch on w/o times", {"enabled": 1, "shutdown_time": "", "boot_time": "", "save_only": 0})
assert not ok and not ap and kv["ENABLED"] == "0"
print(open(conf).read())
print("ALL OK")
