"""Optional unattended watcher: rebuild the FPK when source files change.

This is a local helper for continuous desktop development. It polls the same
source hash that auto_pack.py uses; when the hash changes and stays stable for
a few seconds (debounce), it invokes auto_pack.py once. auto_pack.py writes a
stamp, so a completed build is never repeated.

Usage:
  python s2hwctl/watch_and_pack.py                 # poll every 30s
  python s2hwctl/watch_and_pack.py --interval 10 --stable 5

Keep this process running while you want automatic builds. The agent workflow
also calls auto_pack.py directly after each code change; both paths share the
same stamp and therefore never double-package.
"""
import argparse
import datetime
import importlib.util
import pathlib
import subprocess
import sys
import time


W = pathlib.Path(__file__).resolve().parent
AUTO_PACK = W / "auto_pack.py"


def load_auto_pack():
    spec = importlib.util.spec_from_file_location("s2_auto_pack", AUTO_PACK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def log(msg):
    now = datetime.datetime.now().strftime("%H:%M:%S")
    print("[%s] %s" % (now, msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="Watch source changes and auto package")
    ap.add_argument("--interval", type=int, default=30,
                    help="poll interval in seconds (default: 30)")
    ap.add_argument("--stable", type=int, default=5,
                    help="seconds the hash must stay changed before build (default: 5)")
    args = ap.parse_args()

    ap_mod = load_auto_pack()
    last_hash = ap_mod.source_hash()
    stamp = ap_mod.load_stamp()
    if stamp:
        last_hash = stamp.get("hash", last_hash)
    log("watching source changes; last hash=%s" % last_hash[:12])

    candidate = None
    candidate_since = 0.0
    try:
        while True:
            time.sleep(args.interval)
            current = ap_mod.source_hash()
            stamp = ap_mod.load_stamp()
            packaged_hash = stamp.get("hash") if stamp else None
            if current == packaged_hash:
                if candidate:
                    log("change reverted or already packaged; dropping candidate")
                    candidate = None
                continue

            if candidate != current:
                candidate = current
                candidate_since = time.time()
                log("source changed (%s); waiting %ss for stability" %
                    (current[:12], args.stable))
                continue

            if time.time() - candidate_since < args.stable:
                continue

            message = "自动打包：检测到源码变更 %s" % \
                datetime.datetime.now().strftime("%m-%d %H:%M")
            log("building with message: %s" % message)
            result = subprocess.run(
                [sys.executable, str(AUTO_PACK), "--message", message],
                cwd=str(W.parent),
            )
            if result.returncode == 0:
                log("build finished; new stamp=%s" % ap_mod.source_hash()[:12])
            else:
                log("build failed (exit %d); will retry after next stable poll" %
                    result.returncode)
            candidate = None
            candidate_since = 0.0
    except KeyboardInterrupt:
        log("stopped")


if __name__ == "__main__":
    main()
