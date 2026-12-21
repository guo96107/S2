#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""纯 Python 的 ed25519 实现（RFC 8032），只依赖 hashlib。

设备上不引入 cryptography / pynacl 等第三方库，升级包清单的签名校验
全部走标准库。提供三个函数：

    publickey(seed32)        -> 32 字节公钥
    sign(msg, seed32)        -> 64 字节签名
    verify(msg, sig64, pk32) -> bool

曲线 edwards25519，哈希 SHA-512，点运算用扩展坐标（验签时只归一化一次）。
"""

import hashlib

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _sha512(data):
    return hashlib.sha512(data).digest()


def _sha512_int(data):
    return int.from_bytes(_sha512(data), "little")


def _add(p, q):
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(point, scalar):
    result = (0, 1, 1, 0)
    if scalar == 0:
        return result
    for bit in bin(scalar)[2:]:
        result = _add(result, result)
        if bit == "1":
            result = _add(result, point)
    return result


_BY = 4 * pow(5, _P - 2, _P) % _P


def _recover_x(y, sign):
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _I % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BX = _recover_x(_BY, 0)
_B = (_BX, _BY, 1, _BX * _BY % _P)


def _encode_point(point):
    x, y, z, _ = point
    zi = pow(z, _P - 2, _P)
    x = x * zi % _P
    y = y * zi % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode_point(raw):
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _expand(seed):
    if len(seed) != 32:
        raise ValueError("seed 必须是 32 字节")
    h = _sha512(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 255) - 1
    a |= 1 << 254
    a &= ~7
    return a, h[32:]


def publickey(seed):
    a, _ = _expand(seed)
    return _encode_point(_mul(_B, a))


def sign(msg, seed):
    a, prefix = _expand(seed)
    pk = publickey(seed)
    r = _sha512_int(prefix + msg) % _L
    r_bytes = _encode_point(_mul(_B, r))
    k = _sha512_int(r_bytes + pk + msg) % _L
    s = (r + k * a) % _L
    return r_bytes + s.to_bytes(32, "little")


def verify(msg, sig, pk):
    if len(sig) != 64 or len(pk) != 32:
        return False
    rs = _decode_point(sig[:32])
    a = _decode_point(pk)
    if rs is None or a is None:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _L:
        return False
    k = _sha512_int(sig[:32] + pk + msg) % _L
    left = _mul(_B, s)
    right = _add(rs, _mul(a, k))
    return _encode_point(left) == _encode_point(right)
