"""端口监听契约（0.0.7.78）：改端口后只监听当前端口，不再兼容 18899。

原先为了应用中心入口/旧书签保留过 18899 兼容监听，用户明确要求取消：
一个服务只开一个端口，改端口后旧端口必须不再监听。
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


class SinglePortSourceTests(unittest.TestCase):
    def test_default_port_is_manifest_service_port_and_env_fallback(self):
        self.assertIn('DEFAULT_PORT = 18899', SRC)
        self.assertIn('PORT = int(os.environ.get("PORT", str(DEFAULT_PORT)))', SRC)
        manifest = (ROOT / 'pkg' / 'manifest').read_text(encoding='utf-8')
        self.assertIn('service_port          = 18899', manifest)

    def test_only_one_http_listener_is_created(self):
        self.assertIn('srv = BoundedHTTPServer((bind_host, PORT), Handler)', SRC)
        self.assertEqual(SRC.count('BoundedHTTPServer(('), 1,
                         'server.py 不应创建第二个监听端口')
        for token in ('if PORT != DEFAULT_PORT:',
                      'compat = BoundedHTTPServer',
                      'target=compat.serve_forever',
                      's2-compat-port'):
            self.assertNotIn(token, SRC, token)


class SinglePortSessionTests(unittest.TestCase):
    """单端口下鉴权仍正常；不再有跨端口共享会话的语义。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='s2-single-port-')
        # Windows 没有这些模块；hwctl 只是被 stub 掉函数调用，不需要真实实现。
        for name in ('fcntl', 'termios', 'pty', 'pwd'):
            sys.modules.setdefault(name, types.ModuleType(name))
        real_hw = load('single_port_hwctl', SERVER_DIR / 'hwctl.py')
        real_hw.collect_sensor = lambda: {'cpu_temp': 42}
        real_hw.collect_status = lambda: {'services': {}}
        real_hw.dispatch = lambda op, params: (True, {'stub': op})
        real_hw.is_root = lambda: True
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('single_port_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('single_port_server', SERVER_DIR / 'server.py')
        cls.s.ACCESS_TOKEN = 'port-secret'
        cls.s.VAR_DIR = cls.tmp
        cls.s.Handler.log_message = lambda *a: None
        cls.httpd = ThreadingHTTPServer(('127.0.0.1', 0), cls.s.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%d' % cls.httpd.server_port

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join()

    @staticmethod
    def _get(url):
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.status, json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode('utf-8'))

    def test_login_state_works_on_the_only_port(self):
        with self.s.ACCESS_LOCK:
            self.s.ACCESS_SESSIONS.clear()
            self.s.ACCESS_FAILS.clear()
        self.assertFalse(self._get(self.base + '/api/access/state')[1]['authenticated'])
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        req = urllib.request.Request(
            self.base + '/api/access/login',
            data=json.dumps({'token': 'port-secret'}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-S2-Request': '1'})
        with opener.open(req, timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['ok'])
        with opener.open(self.base + '/api/access/state', timeout=3) as r:
            self.assertTrue(json.loads(r.read().decode('utf-8'))['authenticated'])
        self.assertFalse(self._get(self.base + '/api/access/state')[1]['authenticated'])


if __name__ == '__main__':
    unittest.main()
