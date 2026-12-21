#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升级包清单验签（fail-closed）。

清单就是 FPK 里的 `manifest`（KEY=VALUE 文本）。签名覆盖除 `sig` / `sig_alg`
之外的全部字段：按字段名排序后拼成 `k=v` 行、UTF-8 编码，交给 ed25519。

规则：
  · 内置公钥缺失 / 格式错误 → 拒绝全部更新（不降级放行）；
  · 清单缺少签名 / 算法不是 ed25519 / 签名不匹配 → 拒绝；
  · `payload_type` 必须在白名单内（当前只有 app，系统载荷类型不接受）。
"""

import os
import re

import ed25519

HERE = os.path.dirname(os.path.abspath(__file__))
SIG_ALG = "ed25519"
SIG_FIELDS = ("sig", "sig_alg")
ALLOWED_PAYLOAD_TYPES = ("app",)
PUBKEY_FILE = os.environ.get("S2_UPDATE_PUBKEY",
                             os.path.join(HERE, "s2update_pubkey.txt"))
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


class ManifestError(ValueError):
    pass


def parse_fields(text):
    """把 manifest 解析成 {key: value}；重复键 / 无键行直接报错。"""
    fields = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ManifestError("清单行缺少等号：%s" % line[:60])
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise ManifestError("清单存在空字段名")
        if key in fields:
            raise ManifestError("清单字段重复：%s" % key)
        fields[key] = value
    return fields


def manifest_sig_payload(fields):
    """被签名字节：去掉 sig / sig_alg 后按 key 排序的 `k=v` 行。"""
    items = [(k, v) for k, v in fields.items() if k not in SIG_FIELDS]
    items.sort(key=lambda kv: kv[0])
    return "\n".join("%s=%s" % (k, v) for k, v in items).encode("utf-8")


def load_pubkey(path=None):
    """读内置公钥；返回 (ok, 32 字节公钥, 错误原因)。"""
    p = path or os.environ.get("S2_UPDATE_PUBKEY", PUBKEY_FILE)
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return False, b"", "内置更新公钥缺失，已拒绝全部更新"
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not _HEX_RE.match(s) or len(s) != 64:
            return False, b"", "内置更新公钥格式错误，已拒绝全部更新"
        return True, bytes.fromhex(s), ""
    return False, b"", "内置更新公钥为空，已拒绝全部更新"


def verify_manifest_text(text, pubkey_path=None):
    """校验清单文本，返回 (ok, 原因, 字段字典)。"""
    ok, pub, why = load_pubkey(pubkey_path)
    if not ok:
        return False, why, {}
    try:
        fields = parse_fields(text)
    except ManifestError as e:
        return False, str(e), {}
    alg = fields.get("sig_alg", "")
    if alg != SIG_ALG:
        return False, "清单签名算法无效（%s）" % (alg or "缺失"), fields
    sig_hex = fields.get("sig", "")
    if not _HEX_RE.match(sig_hex) or len(sig_hex) != 128:
        return False, "清单缺少有效签名", fields
    ptype = fields.get("payload_type", "")
    if ptype not in ALLOWED_PAYLOAD_TYPES:
        return False, "不支持的更新载荷类型：%s" % (ptype or "缺失"), fields
    try:
        if not ed25519.verify(manifest_sig_payload(fields),
                              bytes.fromhex(sig_hex), pub):
            return False, "清单签名校验失败", fields
    except Exception as e:  # noqa: BLE001
        return False, "清单验签异常：%s" % e, fields
    return True, "", fields


def check_builtin_pubkey(pubkey_path=None):
    """只检查内置公钥可用（检查更新时先过这一关，失败即拒绝全部更新）。"""
    ok, _pub, why = load_pubkey(pubkey_path)
    return ok, why


def sign_manifest_text(text, seed):
    """给清单文本签名：覆盖除 sig/sig_alg 外全部字段，返回新的清单文本。"""
    fields = parse_fields(text)
    fields.pop("sig", None)
    fields.pop("sig_alg", None)
    sig = ed25519.sign(manifest_sig_payload(fields), seed)
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in SIG_FIELDS:
                continue
        out.append(raw.rstrip("\r"))
    out.append("sig_alg=%s" % SIG_ALG)
    out.append("sig=%s" % sig.hex())
    return "\n".join(out) + "\n"
