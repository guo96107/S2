"""Rebuild wocyber_S2 FPK: replace selected members, keep original tar metadata/order."""
import gzip, hashlib, io, re, sys, tarfile, time
from pathlib import Path

W = Path(__file__).parent
if str(W) not in sys.path:
    sys.path.insert(0, str(W))
import sign_update  # noqa: E402  清单 ed25519 签名（checksum 更新后重签）
import pkg_integrity  # noqa: E402  顶层成员完整性摘要（manifest 内 pkg_checksum）
SRC = Path(sys.argv[1])
OUT = Path(sys.argv[2])
NOW = int(time.time())

# 从基础包中删除的成员：源码已删除、且旧 FPK 里仍残留的文件。
# rebuild() 默认只替换/新增，不会删除；删文件时必须在这里列出，否则旧文件
# 会随基础包原样带进新包（0.0.7.75 曾因此把已删的 apple-design.css 打进包）。
APP_DROP = {
    "server/public/apple-design.css",
}

# 旧版 app.tgz 里不存在、需要随包新增的文件（只增不改：已有文件走 APP_REPL）。
# 漏列会让新模块代码只在源码里、打不进包，设备升级后 import 直接失败。
APP_ADD = {
    n: W / "app" / n for n in (
        "agent/hw_temp.py",
        "server/login_desktop.html",
        "server/ed25519.py",
        "server/s2update_sig.py",
        "server/s2update_runner.py",
        "server/s2post.py",
        "server/s2update_pubkey.txt",
    )
}

APP_REPL = {n: W / "app" / n for n in (
    "power/s2-power-schedule.sh",
    "server/hwctl.py",
    "server/s2gate.py",
    "server/public/style.css",
    "server/public/cards.css",
    "server/public/app.js",
    "server/public/index.html",
    "server/server.py",
    "server/public/linear-design.css",
    "server/public/wocyber-compat.css",
    # CLI 默认蜂鸣时长与服务端同源，漏掉白名单会让包内 CLI 停留在旧默认值。
    "bin/s2hwctl-cli",
    # 守护/代理：硬盘温度采集（先判休眠、逐盘取最高温）在 daemon 里实现；
    # 不列进白名单，daemon 的安全采集修复就永远进不了 app.tgz（旧包会唤醒休眠盘）。
    "agent/s2hw-daemon.py",
    "agent/s2hw-agent.py",
    # systemd 单元：R7 的资源上限写在 .service 里。不列进白名单的话，
    # app.tgz 会继承上一个包的旧单元（0.0.7.59 首发包就漏了 LimitNOFILE）。
    "agent/s2hw-daemon.service",
    "agent/s2hw-agent.service",
    # 内置脚本与随包模块：文件名曾因编码问题乱码，现按源码正确名重新打包；
    # 不列进白名单的话，这些文件的改动（含改名）永远进不了 app.tgz。
    "scripts/00-硬件自检.sh",
    "scripts/10-收集诊断信息.sh",
    "scripts/20-开关机声光特效.sh",
    "scripts/S2自愈包-1.1.17-r10.run",
    "scripts/_common.sh",
    "modules/SATA兼容.run",
    "modules/USB兼容.run",
)}
PKG_REPL = {
    "cmd/main": W / "pkg/cmd/main",
    "cmd/install_init": W / "pkg/cmd/install_init",
    "cmd/install_callback": W / "pkg/cmd/install_callback",
    "cmd/config_init": W / "pkg/cmd/config_init",
    "cmd/config_callback": W / "pkg/cmd/config_callback",
    # 9 个生命周期脚本必须全列：漏掉 upgrade_init / uninstall_init 时，
    # 工作区改了、FPK 里却还是旧字节，测试又只查源码，问题会一直藏着。
    "cmd/upgrade_init": W / "pkg/cmd/upgrade_init",
    "cmd/upgrade_callback": W / "pkg/cmd/upgrade_callback",
    "cmd/uninstall_init": W / "pkg/cmd/uninstall_init",
    "cmd/uninstall_callback": W / "pkg/cmd/uninstall_callback",
    # 4 个向导 JSON 与随包 README 同理：漏列时文案改了却打不进包。
    # wizard/README.md 在 0.0.7.78 曾漏列，包内仍是旧端口说明。
    "wizard/install": W / "pkg/wizard/install",
    "wizard/config": W / "pkg/wizard/config",
    "wizard/upgrade": W / "pkg/wizard/upgrade",
    "wizard/uninstall": W / "pkg/wizard/uninstall",
    "wizard/README.md": W / "pkg/wizard/README.md",
    "manifest": W / "pkg/manifest",
}

for p in list(APP_REPL.values()) + list(PKG_REPL.values()) + list(APP_ADD.values()):
    if b"\r\n" in p.read_bytes():
        sys.exit(f"CRLF found in {p}")


def rebuild(src_bytes: bytes, repl: dict, extra=None, add=None, drop=None) -> bytes:
    buf = io.BytesIO()
    add = add or {}
    drop = drop or set()
    with tarfile.open(fileobj=io.BytesIO(src_bytes), mode="r:*") as tin, \
         tarfile.open(fileobj=buf, mode="w", format=tin.format, encoding="utf-8") as tout:
        seen = set()
        add_seen = set()
        for m in tin.getmembers():
            if m.name in drop:
                continue
            # 旧包里可能已有多次注入的同名成员（如 server/VERSION）：
            # 只保留第一个并就地覆盖，后续重复成员丢弃，避免每打一次包就多一份。
            if m.name in add and m.name in add_seen:
                continue
            data = tin.extractfile(m).read() if m.isfile() else None
            if m.name in repl:
                data = repl[m.name]
                seen.add(m.name)
            if extra and m.name in extra:
                data = extra[m.name]
                seen.add(m.name)
            if m.name in add:
                data = add[m.name]
                seen.add(m.name)
                add_seen.add(m.name)
            if data is not None:
                m.size = len(data)
                if m.name in seen:
                    m.mtime = NOW
                tout.addfile(m, io.BytesIO(data))
            else:
                tout.addfile(m)
        missing = (set(repl) | set(extra or {})) - seen
        if missing:
            sys.exit(f"members not found: {missing}")
        # 新增成员：旧版 app.tgz 里确实没有的文件（如首次随包注入 server/VERSION）
        for name, data in add.items():
            if name in seen:
                continue
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.mtime = NOW
            tout.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def gz(data: bytes) -> bytes:
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=NOW, compresslevel=9) as f:
        f.write(data)
    return out.getvalue()


outer = SRC.read_bytes()
with tarfile.open(fileobj=io.BytesIO(outer), mode="r:*") as t:
    app_tgz = t.extractfile("app.tgz").read()

manifest = PKG_REPL["manifest"].read_bytes().decode("utf-8")
m_ver = re.search(r"(?m)^version\s*=\s*(\S+)\s*$", manifest)
if not m_ver:
    sys.exit("manifest has no version")
APP_VERSION = m_ver.group(1)

add_map = {"server/VERSION": (APP_VERSION + "\n").encode("utf-8")}
for name, p in APP_ADD.items():
    add_map[name] = p.read_bytes()
new_app = gz(rebuild(app_tgz, {k: v.read_bytes() for k, v in APP_REPL.items()},
                     add=add_map, drop=APP_DROP))
md5 = hashlib.md5(new_app).hexdigest()

manifest = re.sub(r"(?m)^checksum=.*$", f"checksum={md5}", manifest)
# 顶层成员完整性：除 manifest 外全部成员（含 cmd/、wizard/、config/、ui/）的摘要。
# 先按最终成员集合计算（manifest 不参与），写入 manifest 后再重签。
manifest = re.sub(r"(?m)^pkg_checksum=.*\n?", "", manifest).rstrip("\n") + "\n"
pkg = {k: v.read_bytes() for k, v in PKG_REPL.items() if k != "manifest"}
pkg["app.tgz"] = new_app
pkg_entries = []
with tarfile.open(fileobj=io.BytesIO(outer), mode="r:*") as t:
    for m in t.getmembers():
        if m.name == "manifest":
            continue
        if m.name in pkg:
            data = pkg[m.name]
            kind = "f"
        elif m.isfile():
            data = t.extractfile(m).read()
            kind = "f"
        elif m.isdir():
            data = b""
            kind = "d"
        else:
            data = b""
            kind = "o"
        pkg_entries.append((m.name, kind, data))
pkg_digest = pkg_integrity.members_digest(pkg_entries)
manifest = manifest + "pkg_checksum=%s\n" % pkg_digest
PKG_REPL["manifest"].write_bytes(manifest.encode("utf-8"))
# 签名覆盖 manifest 全部字段（含 checksum 与 pkg_checksum），必须在改写之后重签，
# 否则包里仍是旧摘要的签名，设备侧验签必失败。
sign_update.sign_file(str(PKG_REPL["manifest"]))

pkg["manifest"] = PKG_REPL["manifest"].read_bytes()
OUT.write_bytes(gz(rebuild(outer, pkg)))
# Keep the working-tree app.tgz in sync with the release. Several tests read
# s2hwctl/pkg/app.tgz directly; without this they silently guard the old build.
(W / "pkg" / "app.tgz").write_bytes(new_app)
print(f"app.tgz md5={md5}  pkg_checksum={pkg_digest}  size={len(new_app)}")
print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
