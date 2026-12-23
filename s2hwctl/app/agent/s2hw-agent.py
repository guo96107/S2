#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
s2hw-agent —— 以 root 常驻的硬件操作代理（可选组件）

用途：当 fpk 应用因平台限制只能以「应用用户」身份运行时，页面无法直接
      写 /sys/class/leds、/etc/*.conf 或重启 systemd 服务。此时把本脚本
      以 root 部署为 systemd 服务（监听 127.0.0.1:8899），页面把 {op, params}
      原样转发过来，由它代执行。

鉴权：启动时在 /run/s2hwctl/agent.token 生成随机令牌（root 所有，组可读
      wocyber_S2 时为 0640，否则 0600），POST /hw 必须带 X-S2-Agent-Token；
      只接受 /hw，请求体上限 256KB。令牌文件不可写时拒绝启动（fail-closed）。

部署（在设备上以 root 执行）：
    install -m 755 s2hw-agent.py /usr/local/sbin/s2hw-agent.py
    install -m 644 s2hw-agent.service /etc/systemd/system/s2hw-agent.service
    systemctl daemon-reload && systemctl enable --now s2hw-agent
"""
import hmac
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("S2_AGENT_PORT", "8899"))
HWCTL_DIR = os.environ.get("S2_HWCTL_DIR", "/var/apps/wocyber_S2/target/server")
MAX_BODY = 256 * 1024
if HWCTL_DIR not in sys.path:
    sys.path.insert(0, HWCTL_DIR)

try:
    import hwctl
except Exception as e:  # noqa
    hwctl = None
    IMPORT_ERR = str(e)


def token_file():
    return os.environ.get("S2_AGENT_TOKEN_FILE", "/run/s2hwctl/agent.token")


def write_token():
    """生成新令牌并写入仅 root/应用组可读的文件，返回令牌字符串。"""
    path = token_file()
    token = secrets.token_hex(32)
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    # 目录权限显式收紧，避免 umask=002 时变成组可写、被植入 symlink。
    try:
        os.chmod(d, 0o755)
    except OSError:
        pass
    # O_NOFOLLOW 防止 path 本身是软链（指向任意文件被 root 用 O_TRUNC 清空）。
    # Windows 无此标志，降级为普通打开（测试环境不涉及 symlink 攻击面）。
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    os.chmod(path, 0o600)
    group = os.environ.get("S2_AGENT_GROUP", "wocyber_S2")
    try:
        import grp
        gid = grp.getgrnam(group).gr_gid
        os.chown(path, 0, gid)
        os.chmod(path, 0o640)
    except Exception:
        pass
    return token


def load_token():
    try:
        with open(token_file(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def token_matches(got, expected):
    """定时安全地比较令牌；任何输入（含非 ASCII 头）都恒返回 bool，不抛异常。

    hmac.compare_digest 对含非 ASCII 的 str 会抛 TypeError，直接比较 str 会让
    do_POST 崩溃并重置连接。编码成 bytes 后比较既保留定时安全，又对任意输入稳健。
    """
    if not expected:
        return False
    try:
        got_b = got.encode("utf-8", "replace") if isinstance(got, str) else bytes(got)
        exp_b = expected.encode("utf-8", "replace")
        return hmac.compare_digest(got_b, exp_b)
    except Exception:  # noqa: BLE001 - 畸形输入也只判为不匹配，绝不让请求处理崩溃
        return False


class H(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/ping"):
            self._json({"ok": True,
                        "root": getattr(os, "geteuid", lambda: 0)() == 0,
                        "hwctl": hwctl is not None})
        else:
            self._json({"ok": False, "msg": "not found"}, 404)

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/hw":
            self._json({"ok": False, "msg": "not found"}, 404)
            return
        expected = load_token()
        got = self.headers.get("X-S2-Agent-Token", "")
        if not token_matches(got, expected):
            self._json({"ok": False, "msg": "unauthorized"}, 401)
            return
        raw_len = self.headers.get("Content-Length", "")
        try:
            n = int(raw_len)
        except (TypeError, ValueError):
            self._json({"ok": False, "msg": "invalid Content-Length"}, 400)
            return
        if n < 0:
            self._json({"ok": False, "msg": "invalid Content-Length"}, 400)
            return
        if n > MAX_BODY:
            self._json({"ok": False, "msg": "request too large"}, 413)
            return
        try:
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError("short body")
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json({"ok": False, "msg": "请求体解析失败"})
            return
        if not isinstance(body, dict):
            self._json({"ok": False, "msg": "请求体解析失败"})
            return
        if hwctl is None:
            self._json({"ok": False, "msg": "hwctl 导入失败：%s" % IMPORT_ERR})
            return
        op = body.get("op", "")
        params = body.get("params", {})
        if not isinstance(op, str) or not isinstance(params, dict):
            self._json({"ok": False, "msg": "请求参数格式错误"})
            return
        ok, data = hwctl.dispatch(op, params)
        if isinstance(data, str):
            self._json({"ok": ok, "msg": data})
        else:
            self._json({"ok": ok, "msg": "ok", "data": data})


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.stderr.write("警告：非 root 运行，硬件写入会失败\n")
    try:
        write_token()
    except OSError as e:
        sys.stderr.write("s2hw-agent 启动失败：无法写入鉴权令牌 %s（%s）\n"
                         % (token_file(), e))
        sys.exit(1)
    sys.stderr.write("s2hw-agent 监听 127.0.0.1:%d\n" % PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
