"""稳定性/资源/弱网测试：持续轮询观察内存与延迟漂移 + 超时与断连行为。
用法：S2_BASE_URL=http://<设备地址>:<端口> python s2-uitest/stability-perf.py <cookie> [duration_sec]
"""
import http.cookiejar
import json
import os
import statistics
import sys
import time
import urllib.error
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

BASE = (os.environ.get("S2_BASE_URL") or "http://127.0.0.1:18899").rstrip("/")
COOKIE = sys.argv[1]
DURATION = int(sys.argv[2]) if len(sys.argv) > 2 else 60

cj = http.cookiejar.CookieJar()
opener = build_opener(HTTPCookieProcessor(cj))
cookie = http.cookiejar.Cookie(0, "s2access", COOKIE, None, False, urlsplit(BASE).hostname,
                               False, False, "/", True, False, None, True, None, None, {})
cj.set_cookie(cookie)


def call(path, timeout=10):
    t0 = time.perf_counter()
    try:
        r = opener.open(Request(BASE + path, headers={"X-S2-Request": "1"}), timeout=timeout)
        body = r.read()
        return (time.perf_counter() - t0) * 1000, r.status, body
    except Exception as e:
        return (time.perf_counter() - t0) * 1000, -1, repr(e).encode()


def pct(data, p):
    s = sorted(data)
    if not s:
        return None
    k = (len(s) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 1)


print("=== 持续轮询 %d 秒（每 2 秒一次 /api/sensor，与前端节奏一致） ===" % DURATION)
mem, lat, temps, errs = [], [], [], []
start = time.time()
n = 0
while time.time() - start < DURATION:
    ms, st, body = call("/api/sensor")
    lat.append(ms)
    if st == 200:
        try:
            d = json.loads(body.decode())["data"]
            mem.append(float(d.get("mem_pct", 0)))
            temps.append(float(d.get("cpu_temp", 0)))
        except Exception:
            errs.append("parse")
    else:
        errs.append(st)
    n += 1
    time.sleep(2)

print(json.dumps({
    "samples": n, "duration_s": round(time.time() - start, 1),
    "ok": len(mem), "errors": len(errs),
    "latency_p50_ms": pct(lat, 50), "latency_p95_ms": pct(lat, 95), "latency_max_ms": round(max(lat), 1),
    "mem_pct_first": mem[0] if mem else None, "mem_pct_last": mem[-1] if mem else None,
    "mem_pct_min": min(mem) if mem else None, "mem_pct_max": max(mem) if mem else None,
    "mem_pct_avg": round(statistics.mean(mem), 1) if mem else None,
    "cpu_temp_first": temps[0] if temps else None, "cpu_temp_last": temps[-1] if temps else None,
    "cpu_temp_min": min(temps) if temps else None, "cpu_temp_max": max(temps) if temps else None,
}, ensure_ascii=False))

print("\n=== 弱网/超时行为 ===")
# 1. 极小 timeout：模拟弱网超时
t0 = time.perf_counter()
ms, st, body = call("/api/state", timeout=0.001)
print(json.dumps({"case": "timeout=1ms", "elapsed_ms": round((time.perf_counter()-t0)*1000, 1),
                  "status": st, "is_timeout_err": "timed out" in body.decode("utf-8", "replace").lower()},
                 ensure_ascii=False))
# 2. 无效 cookie：模拟会话过期
bad = build_opener()
bad_cj = http.cookiejar.CookieJar()
bad = build_opener(HTTPCookieProcessor(bad_cj))
try:
    r = bad.open(Request(BASE + "/api/state", headers={"X-S2-Request": "1"}), timeout=8)
    print(json.dumps({"case": "no-cookie", "status": r.status, "body": r.read().decode()[:120]}, ensure_ascii=False))
except urllib.error.HTTPError as e:
    print(json.dumps({"case": "no-cookie", "status": e.code, "body": e.read().decode()[:120]}, ensure_ascii=False))
# 3. 缺少安全头：模拟异常客户端
try:
    r = urllib.request.urlopen(Request(BASE + "/api/state"), timeout=8)
    print(json.dumps({"case": "no-X-S2-Request", "status": r.status}, ensure_ascii=False))
except urllib.error.HTTPError as e:
    print(json.dumps({"case": "no-X-S2-Request", "status": e.code, "body": e.read().decode()[:120]}, ensure_ascii=False))
except Exception as e:
    print(json.dumps({"case": "no-X-S2-Request", "error": repr(e)[:120]}, ensure_ascii=False))
