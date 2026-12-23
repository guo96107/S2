"""FPK 顶层成员完整性摘要（打包 / 发布校验共用算法）。

设备侧 `hwctl._verify_update_fpk()` 内置了同一算法：摘要覆盖除 `manifest`
之外的全部成员（按成员名排序），每条记录为
``name\\0kind\\0sha256(content)``，其中 kind 为 ``f``（普通文件）、``d``（目录）
或 ``o``（其他）。`manifest` 自身由 ed25519 签名保护，`pkg_checksum` 写在
manifest 内，因此同时覆盖 `cmd/`、`wizard/`、`config/`、`ui/` 等顶层文件。
"""
import hashlib
import tarfile


def members_digest(entries):
    """entries: 可迭代的 (name, kind, data_bytes)。"""
    items = sorted(entries, key=lambda x: x[0])
    h = hashlib.sha256()
    for name, kind, data in items:
        h.update(name.encode("utf-8"))
        h.update(b"\0")
        h.update(kind.encode("ascii"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()


def digest_from_tar(tf, skip=("manifest",)):
    entries = []
    for m in tf.getmembers():
        if m.name in skip:
            continue
        if m.isfile():
            data = tf.extractfile(m).read()
            kind = "f"
        elif m.isdir():
            data = b""
            kind = "d"
        else:
            data = b""
            kind = "o"
        entries.append((m.name, kind, data))
    return members_digest(entries)


def digest_from_path(path):
    with tarfile.open(path, "r:gz", encoding="utf-8") as tf:
        return digest_from_tar(tf)
