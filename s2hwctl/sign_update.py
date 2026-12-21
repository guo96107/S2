#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""更新清单签名工具（发布/打包侧使用，不随包运行）。

用法：
  python s2hwctl/sign_update.py --keygen
  python s2hwctl/sign_update.py --sign-manifest s2hwctl/pkg/manifest
  python s2hwctl/sign_update.py --verify-manifest s2hwctl/pkg/manifest
  python s2hwctl/sign_update.py --pubkey

私钥默认放在 ~/.s2update/ed25519.key（可用环境变量 S2_UPDATE_KEY 指定），
不进仓库；公钥写到 s2hwctl/app/server/s2update_pubkey.txt 随包发布。
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER_DIR = os.path.join(HERE, "app", "server")
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import ed25519  # noqa: E402
import s2update_sig  # noqa: E402

PUBKEY_FILE = os.path.join(SERVER_DIR, "s2update_pubkey.txt")


def default_key_path():
    env = os.environ.get("S2_UPDATE_KEY", "").strip()
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".s2update", "ed25519.key")


def load_seed(path=None):
    p = path or default_key_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = f.read().strip().splitlines()[0].strip()
    except (OSError, IndexError):
        raise SystemExit("更新签名私钥不存在或为空：%s\n"
                         "请先运行 python s2hwctl/sign_update.py --keygen" % p)
    if len(raw) != 64 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        raise SystemExit("更新签名私钥格式错误（需要 64 位 hex）：%s" % p)
    return bytes.fromhex(raw)


def keygen(path=None):
    p = path or default_key_path()
    seed = os.urandom(32)
    pub = ed25519.publickey(seed).hex()
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(seed.hex() + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return p, pub


def pubkey_from_key(path=None):
    return ed25519.publickey(load_seed(path)).hex()


def write_pubkey(pub_hex, path=None):
    p = path or PUBKEY_FILE
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write("# S2 更新清单验签公钥（ed25519）\n"
                "# 对应私钥只在本机保存，切勿提交仓库；换公钥必须随应用包发布一次\n"
                "%s\n" % pub_hex)
    return p


def sign_file(manifest_path, key_path=None, pubkey_path=None):
    with open(manifest_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    seed = load_seed(key_path)
    pub = ed25519.publickey(seed).hex()
    expected = pubkey_from_file(pubkey_path)
    if expected and expected != pub:
        raise SystemExit("私钥与随包公钥不匹配：拒绝签名（key=%s pubkey=%s）"
                         % (pub[:16], expected[:16]))
    signed = s2update_sig.sign_manifest_text(text, seed)
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(signed)
    return pub


def pubkey_from_file(path=None):
    p = path or PUBKEY_FILE
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#"):
                    return s.lower()
    except OSError:
        return ""
    return ""


def main(argv=None):
    ap = argparse.ArgumentParser(description="S2 更新清单 ed25519 签名工具")
    ap.add_argument("--keygen", action="store_true", help="生成新密钥对")
    ap.add_argument("--sign-manifest", metavar="FILE", help="给 manifest 追加签名")
    ap.add_argument("--verify-manifest", metavar="FILE", help="校验 manifest 签名")
    ap.add_argument("--pubkey", action="store_true", help="打印当前公钥")
    ap.add_argument("--key", help="私钥路径（默认 ~/.s2update/ed25519.key）")
    ap.add_argument("--write-pubkey", action="store_true",
                    help="把当前私钥对应公钥写入随包公钥文件")
    args = ap.parse_args(argv)

    if args.keygen:
        p, pub = keygen(args.key)
        print("已生成私钥：%s" % p)
        print("公钥：%s" % pub)
        return 0
    if args.pubkey:
        print(pubkey_from_key(args.key))
        return 0
    if args.write_pubkey:
        p = write_pubkey(pubkey_from_key(args.key))
        print("已写入公钥：%s" % p)
        return 0
    if args.sign_manifest:
        pub = sign_file(args.sign_manifest, args.key)
        print("已签名：%s（key=%s）" % (args.sign_manifest, pub[:16]))
        return 0
    if args.verify_manifest:
        with open(args.verify_manifest, "r", encoding="utf-8", errors="replace") as f:
            ok, why, fields = s2update_sig.verify_manifest_text(f.read())
        print("%s%s" % ("签名有效" if ok else "验签失败：", "" if ok else why))
        return 0 if ok else 2
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
