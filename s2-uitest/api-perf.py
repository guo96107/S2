"""真实设备 API 性能测试：延迟分布 + 并发读取。只读接口，不触发硬件写操作。
用法：S2_BASE_URL=http://<设备地址>:<端口> python s2-uitest/api-perf.py <cookie> [rounds] [concurrency]
"""
import concurrent.futures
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
ROUNDS = int(sys.argv[2]) if len(sys.argv) > 2 else 30
CONC = int(sys.argv[3]) if len(sys.argv) > 3 else 8

cj = http.cookiejar.CookieJar()
opener = build_opener(HTTPCookieProcessor(cj))
opener.add_handler(HTTPCookieProcessor(cj))
# 直接注入会话 cookie，避免每次重新登录影响测量
cookie = http.cookiejar.Cookie(0, "s2access", COOKIE, None, False, urlsplit(BASE).hostname,
                               False, False, "/", True, False, None, True, None, None, {})
cj.set_cookie(cookie)


def call(path, timeout=10):
    req = Request(BASE + path, headers={"X-S2-Request": "1"})
    t0 = time.perf_counter()
    try:
        r = opener.open(req, timeout=timeout)
        body = r.read()
        return (time.perf_counter() - t0) * 1000, r.status, len(body)
    except urllib.error.HTTPError as e:
        return (time.perf_counter() - t0) * 1000, e.code, len(e.read())
    except Exception as e:
        return (time.perf_counter() - t0) * 1000, -1, repr(e)


def pct(data, p):
    s = sorted(data)
    if not s:
        return None
    k = (len(s) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 1)


def summarize(name, rows):
    ok = [r for r in rows if r[1] == 200]
    ms = [r[0] for r in rows]
    oms = [r[0] for r in ok]
    return {
        "api": name, "n": len(rows), "ok": len(ok), "fail": len(rows) - len(ok),
        "min_ms": round(min(ms), 1), "p50_ms": pct(oms, 50), "p90_ms": pct(oms, 90),
        "p95_ms": pct(oms, 95), "p99_ms": pct(oms, 99), "max_ms": round(max(ms), 1),
        "avg_ms": round(statistics.mean(oms), 1) if oms else None,
        "bytes": ok[0][2] if ok else None,
    }


ENDPOINTS = ["/api/sensor", "/api/state", "/api/cards", "/api/log", "/api/access/state"]

print("=== 串行延迟分布 (rounds=%d) ===" % ROUNDS)
serial = {}
for ep in ENDPOINTS:
    # 预热
    call(ep)
    rows = [call(ep) for _ in range(ROUNDS)]
    serial[ep] = summarize(ep, rows)
    print(json.dumps(serial[ep], ensure_ascii=False))

print("\n=== 并发读取 (concurrency=%d, 每端点 %d 次) ===" % (CONC, ROUNDS))
for ep in ["/api/sensor", "/api/state"]:
    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=CONC) as ex:
        rows = list(ex.map(lambda _: call(ep), range(ROUNDS)))
    wall = (time.perf_counter() - t0) * 1000
    ok = [r for r in rows if r[1] == 200]
    print(json.dumps({
        "api": ep, "requests": len(rows), "ok": len(ok), "fail": len(rows) - len(ok),
        "wall_ms": round(wall, 1), "throughput_rps": round(len(rows) / (wall / 1000), 1),
        **{k: v for k, v in summarize(ep, rows).items() if k.startswith("p")},
    }, ensure_ascii=False))

print("\n=== 混合并发 (8 线程 x 40 请求, 按 4:3:2:1 分配 sensor/state/cards/log) ===")
mix = ["/api/sensor"] * 16 + ["/api/state"] * 12 + ["/api/cards"] * 8 + ["/api/log"] * 4
t0 = time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    rows = list(ex.map(call, mix))
wall = (time.perf_counter() - t0) * 1000
ok = [r for r in rows if r[1] == 200]
print(json.dumps({
    "requests": len(rows), "ok": len(ok), "fail": len(rows) - len(ok),
    "wall_ms": round(wall, 1), "throughput_rps": round(len(rows) / (wall / 1000), 1),
    "p50_ms": pct([r[0] for r in ok], 50), "p95_ms": pct([r[0] for r in ok], 95),
    "max_ms": round(max(r[0] for r in rows), 1),
    "statuses": {str(st): sum(1 for r in rows if r[1] == st) for st in set(r[1] for r in rows)},
}, ensure_ascii=False))
