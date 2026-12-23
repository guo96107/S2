"""Auto packaging entry point for the S2 console project.

What it does, in order:
  1. Hash the package-relevant source files.
  2. Read the current version from pkg/manifest and bump the 4th segment.
  3. Update pkg/manifest (version + changelog) and README.md version.
  4. Pick the newest release FPK as the repack input.
  5. Call repack.py to build the new FPK (it also syncs pkg/app.tgz), named
     S2-hwctl-<version>-arm.fpk in releases/ (no Chinese-named copy since
     0.0.7.82; --message only goes into the manifest changelog).
  6. Verify release structure, checksum and source/package byte equality.
  7. Write a stamp file so unchanged sources are not packaged twice.

Usage:
  python s2hwctl/auto_pack.py --message "手机端左右滑动切页"
  python s2hwctl/auto_pack.py --message "..." --version 0.0.8.1
  python s2hwctl/auto_pack.py --message "..." --force

Version rule:
  0.0.7.18 -> 0.0.7.19. The 4th segment is the release revision. When it
  reaches 99, roll over to the 3rd segment and reset the revision to 1
  (0.0.7.99 -> 0.0.8.1). Use --version only for an explicit override.
"""
import argparse
import datetime
import hashlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tarfile


W = pathlib.Path(__file__).resolve().parent
ROOT = W.parent
if str(W) not in sys.path:
    sys.path.insert(0, str(W))
import sign_update  # noqa: E402  更新清单 ed25519 签名
import pkg_integrity  # noqa: E402  FPK 顶层成员完整性摘要
MANIFEST = W / "pkg" / "manifest"
README = ROOT / "README.md"
RELEASES = ROOT / "releases"
REPACK = W / "repack.py"
STAMP = W / ".pack_state.json"

# Files whose content defines a new build. Build artifacts, release outputs and
# version text are intentionally excluded so packaging itself never re-triggers.
HASH_PATHS = [
    W / "app",
    W / "pkg" / "cmd",
    W / "pkg" / "wizard",
    W / "pkg" / "config",
    REPACK,
]


def version_tuple(v):
    return tuple(int(x) for x in v.split("."))


def current_version():
    text = MANIFEST.read_text(encoding="utf-8")
    m = re.search(r"(?m)^version\s*=\s*(\d+\.\d+\.\d+\.\d+)\s*$", text)
    if not m:
        raise RuntimeError("cannot read version from pkg/manifest")
    return m.group(1)


def next_version(v):
    parts = list(version_tuple(v))
    if parts[3] >= 99:
        parts[2] += 1
        parts[3] = 1
    else:
        parts[3] += 1
    return ".".join(str(x) for x in parts)


def iter_source_files():
    for base in HASH_PATHS:
        if base.is_file():
            yield base
            continue
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix == ".pyc":
                continue
            yield p


def source_hash():
    h = hashlib.sha256()
    for p in iter_source_files():
        rel = p.resolve().relative_to(ROOT).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def load_stamp():
    if not STAMP.exists():
        return None
    try:
        return json.loads(STAMP.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def latest_release():
    candidates = []
    for p in RELEASES.glob("*.fpk"):
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", p.name)
        if m:
            candidates.append((version_tuple(m.group(1)), p.stat().st_mtime, p))
    if not candidates:
        raise RuntimeError("no versioned .fpk found in releases/")
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[-1][2]


def release_name(version):
    """发布包文件名固定为纯 ASCII：S2-hwctl-<版本>-arm.fpk。

    0.0.7.82 起不再生成「S2控制台-<版本>-<摘要>.fpk」那份中文名副本：更新器与
    GitHub Release 的资产名都按 S2-hwctl-<版本>-arm.fpk 找，两份同名内容只会让人
    分不清哪份是发布的；本次改动摘要仍然写进 manifest 的 changelog。
    """
    return "S2-hwctl-%s-arm.fpk" % version


def update_manifest(version, message):
    text = MANIFEST.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^version\s*=.*$", "version = " + version, text, count=1)
    changelog = "%s｜%s" % (version, message)
    text = re.sub(r"(?m)^(changelog\s*=\s*).*$",
                  lambda m: m.group(1) + changelog, text, count=1)
    MANIFEST.write_text(text, encoding="utf-8", newline="\n")


def update_readme(version):
    text = README.read_text(encoding="utf-8")
    text, n = re.subn(r"(当前源码版本以 `s2hwctl/pkg/manifest` 为准（)\d+\.\d+\.\d+\.\d+()）",
                      lambda m: m.group(1) + version + m.group(2) + "）", text, count=1)
    if n != 1:
        raise RuntimeError("cannot update version in README.md")
    README.write_text(text, encoding="utf-8", newline="\n")


def verify_package(fp, version):
    with tarfile.open(fp, "r:gz", encoding="utf-8") as t:
        names = set(t.getnames())
        required = {"app.tgz", "manifest", "cmd/main", "cmd/install_callback",
                    "cmd/uninstall_callback", "cmd/upgrade_callback"}
        missing = required - names
        if missing:
            raise RuntimeError("release missing members: %s" % sorted(missing))
        manifest = t.extractfile("manifest").read().decode("utf-8")
        app = t.extractfile("app.tgz").read()
        pkg_digest = pkg_integrity.digest_from_tar(t)
        wizard_files = {}
        for rel in ("wizard/install", "wizard/config", "wizard/upgrade",
                    "wizard/uninstall", "wizard/README.md"):
            if rel not in names:
                raise RuntimeError("release missing %s" % rel)
            wizard_files[rel] = t.extractfile(rel).read()

    m = re.search(r"(?m)^version\s*=\s*(\S+)\s*$", manifest)
    if not m or m.group(1) != version:
        raise RuntimeError("release version mismatch")
    c = re.search(r"(?m)^checksum=(\S+)", manifest)
    if not c:
        raise RuntimeError("release manifest has no checksum")
    md5 = hashlib.md5(app).hexdigest()
    if c.group(1) != md5:
        raise RuntimeError("checksum != app.tgz md5")
    # 清单 ed25519 验签：设备侧是 fail-closed 的，包里签名无效等于发布一个升不动的版本。
    ok_sig, why_sig, fields = sign_update.s2update_sig.verify_manifest_text(manifest)
    if not ok_sig:
        raise RuntimeError("release manifest signature invalid: %s" % why_sig)
    if fields.get("version") != version:
        raise RuntimeError("release manifest signed version mismatch")
    if fields.get("payload_type") != "app":
        raise RuntimeError("release manifest payload_type != app")
    pcs = fields.get("pkg_checksum", "")
    if not pcs:
        raise RuntimeError("release manifest has no pkg_checksum")
    if pcs != pkg_digest:
        raise RuntimeError("release pkg_checksum mismatch")

    # 向导与随包说明必须和源码逐字节一致；repack 的 PKG_REPL 漏列会让
    # 文案只在源码里修改，包内仍是旧版本（0.0.7.78 的 wizard/README.md）。
    for rel, data in wizard_files.items():
        src = (W / "pkg" / rel).read_bytes()
        if data != src:
            raise RuntimeError("packaged %s is stale" % rel)

    with tarfile.open(fileobj=io.BytesIO(app), mode="r:gz", encoding="utf-8") as a:
        names = set(a.getnames())
        for rel in ("linear-design.css", "index.html", "app.js"):
            src = (W / "app" / "server" / "public" / rel).read_bytes()
            pkg = a.extractfile("server/public/" + rel).read()
            if src != pkg:
                raise RuntimeError("packaged %s is stale" % rel)
        # 新增的共享温度模块与更新安全模块（验签/执行器/收尾）必须随包，
        # 且必须与源码逐字节一致；漏掉会让 daemon 启动后 import 失败。
        for rel in ("agent/hw_temp.py", "server/login_desktop.html",
                    "server/ed25519.py", "server/s2update_sig.py",
                    "server/s2update_runner.py", "server/s2post.py",
                    "server/s2update_pubkey.txt"):
            if rel not in names:
                raise RuntimeError("packaged %s missing" % rel)
            src = (W / "app" / rel).read_bytes()
            if a.extractfile(rel).read() != src:
                raise RuntimeError("packaged %s is stale" % rel)
        # 随包注入的 server/VERSION 必须与 manifest 版本一致（自动升级靠它判断当前版本）。
        # repack 每轮从上一版 FPK 继承 app.tgz，曾每打一次包就多留一份 VERSION；
        # 这里强制只能有一份，避免重复成员继续累积。
        vers = [m for m in a.getmembers() if m.name == "server/VERSION" and m.isfile()]
        if len(vers) != 1:
            raise RuntimeError("packaged server/VERSION count != 1: %d" % len(vers))
        try:
            ver_in_app = a.extractfile("server/VERSION").read().decode("utf-8").strip()
        except KeyError:
            raise RuntimeError("packaged server/VERSION missing")
        if ver_in_app != version:
            raise RuntimeError("packaged server/VERSION mismatch: %s" % ver_in_app)
    return md5


def main():
    ap = argparse.ArgumentParser(description="Auto bump version and build FPK")
    ap.add_argument("--message", default="自动打包：源码更新",
                    help="changelog text for this build")
    ap.add_argument("--version", help="explicit version override")
    ap.add_argument("--force", action="store_true",
                    help="build even when source hash is unchanged")
    args = ap.parse_args()

    digest = source_hash()
    stamp = load_stamp()
    if not args.force and stamp and stamp.get("hash") == digest:
        print(json.dumps({"skipped": True, "reason": "no source changes",
                          "hash": digest, "version": stamp.get("version")},
                         ensure_ascii=False))
        return 0

    version = args.version or next_version(current_version())
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version):
        raise SystemExit("invalid version: %s" % version)
    if any(version == x.group(1) for x in
           [re.search(r"(\d+\.\d+\.\d+\.\d+)", p.name)
            for p in RELEASES.glob("*.fpk")] if x):
        raise SystemExit("version already released: %s" % version)

    src_fp = latest_release()
    out_fp = RELEASES / release_name(version)
    if out_fp.exists():
        raise SystemExit("output already exists: %s" % out_fp)

    old_manifest = MANIFEST.read_bytes()
    old_readme = README.read_bytes()
    try:
        update_manifest(version, args.message)
        # 清单必须带 ed25519 签名：设备侧 _verify_update_fpk 会验签，无签名/签名不对
        # 一律拒绝升级（fail-closed）。私钥不在仓库内，默认 ~/.s2update/ed25519.key。
        sign_update.sign_file(str(MANIFEST))
        update_readme(version)
        subprocess.run([sys.executable, str(REPACK), str(src_fp), str(out_fp)],
                       check=True)
        md5 = verify_package(out_fp, version)
    except BaseException:
        MANIFEST.write_bytes(old_manifest)
        README.write_bytes(old_readme)
        if out_fp.exists():
            out_fp.unlink()
        raise

    STAMP.write_text(json.dumps({
        "version": version,
        "hash": digest,
        "package": str(out_fp),
        "message": args.message,
        "built_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    print(json.dumps({
        "built": True,
        "version": version,
        "input": str(src_fp),
        "package": str(out_fp),
        "size": out_fp.stat().st_size,
        "checksum": md5,
        "hash": digest,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
