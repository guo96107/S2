"""改端口后的兼容监听（0.0.7.68）：

manifest 的 service_port 固定是 18899，应用中心入口 / 反向代理 / 旧书签 / 手机桌面
快捷方式都还指着 18899。用户把访问端口改成 18898 后，主端口换成了 18898，但那些
仍走 18899 的入口（手机端最常见）就全部落空——表现为「改成 18898 手机登录不了，
改回 18899 就好」。服务端因此在主端口之外再兼容监听一次默认端口 18899，共用同一套
Handler 与会话表（Cookie 不区分端口），旧入口照常可用。
"""
import http.cookiejar
import importlib.util
import json
import pathlib
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1] / 's2hwctl'
SERVER_DIR = ROOT / 'app' / 'server'
SRC = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PortCompatSourceTests(unittest.TestCase):
    def test_default_port_constant_is_manifest_service_port(self):
        self.assertIn('DEFAULT_PORT = 18899', SRC)
        self.assertIn('PORT = int(os.environ.get("PORT", str(DEFAULT_PORT)))', SRC)
        manifest = (ROOT / 'pkg' / 'manifest').read_text(encoding='utf-8')
        self.assertIn('service_port          = 18899', manifest)

    def test_main_binds_compat_listener_when_port_changed(self):
        self.assertIn('if PORT != DEFAULT_PORT:', SRC)
        self.assertIn('compat = BoundedHTTPServer((bind_host, DEFAULT_PORT), Handler)', SRC)
        self.assertIn('target=compat.serve_forever', SRC)
        # 兼容端口被别的程序占着时只记日志跳过，不能拖垮主端口
        self.assertIn('except OSError as e:', SRC)
        # 主端口仍保持原有绑定写法（防回归：别把主监听改成条件式的）
        self.assertIn('srv = BoundedHTTPServer((bind_host, PORT), Handler)', SRC)


class DualPortSessionTests(unittest.TestCase):
    """两个监听端口（模拟 18898 主端口 + 18899 兼容端口）共用同一套会话。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='s2-port-compat-')
        real_hw = load('port_compat_hwctl', SERVER_DIR / 'hwctl.py')
        real_hw.collect_sensor = lambda: {'cpu_temp': 42}
        real_hw.collect_status = lambda: {'services': {}}
        real_hw.dispatch = lambda op, params: (True, {'stub': op})
        real_hw.is_root = lambda: True
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('port_compat_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('port_compat_server', SERVER_DIR / 'server.py')
        cls.s.ACCESS_TOKEN = 'port-secret'
        cls.s.VAR_DIR = cls.tmp
        cls.s.Handler.log_message = lambda *a: None
        cls.a = ThreadingHTTPServer(('127.0.0.1', 0), cls.s.Handler)
        cls.b = ThreadingHTTPServer(('127.0.0.1', 0), cls.s.Handler)
        cls.ta = threading.Thread(target=cls.a.serve_forever, daemon=True)
        cls.tb = threading.Thread(target=cls.b.serve_forever, daemon=True)
        cls.ta.start()
        cls.tb.start()
        cls.base_a = 'http://127.0.0.1:%d' % cls.a.server_port
        cls.base_b = 'http://127.0.0.1:%d' % cls.b.server_port

    @classmethod
    def tearDownClass(cls):
        for srv, th in ((cls.a, cls.ta), (cls.b, cls.tb)):
            srv.shutdown()
            srv.server_close()
            th.join()

    @staticmethod
    def _get(url):
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.status, json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode('utf-8'))

    def test_session_from_one_port_is_accepted_on_the_other(self):
        s = self.s
        with s.ACCESS_LOCK:
            s.ACCESS_SESSIONS.clear()
            s.ACCESS_FAILS.clear()
        # 未登录时两边都是未认证
        self.assertFalse(self._get(self.base_a + '/api/access/state')[1]['authenticated'])
        self.assertFalse(self._get(self.base_b + '/api/access/state')[1]['authenticated'])
        # 在主端口（18898 角色）登录，拿到的 Cookie 不区分端口
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        req = urllib.request.Request(
            self.base_a + '/api/access/login',
            data=json.dumps({'token': 'port-secret'}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-S2-Request': '1'})
        with opener.open(req, timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['ok'])
        self.assertEqual([c.name for c in cj], ['s2access'])
        # 兼容端口（18899 角色）带同一 Cookie 访问：同一个会话表，直接认
        req_b = urllib.request.Request(self.base_b + '/api/access/state')
        with opener.open(req_b, timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['authenticated'])
        # 不带 Cookie 打兼容端口仍然要登录（证明不是兼容端口放开了鉴权）
        self.assertFalse(self._get(self.base_b + '/api/access/state')[1]['authenticated'])
        # 反过来：在兼容端口登录，主端口也认
        cj2 = http.cookiejar.CookieJar()
        opener2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj2))
        req2 = urllib.request.Request(
            self.base_b + '/api/access/login',
            data=json.dumps({'token': 'port-secret'}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-S2-Request': '1'})
        with opener2.open(req2, timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['ok'])
        with opener2.open(self.base_a + '/api/access/state', timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['authenticated'])


if __name__ == '__main__':
    unittest.main()
