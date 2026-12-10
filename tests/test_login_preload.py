"""登录页阶段的性能优化（2026-12-09）：

1. 手机/桌面登录页 HTML 走 gzip（Vary: Accept-Encoding），慢网首屏更快；
   桌面内联 three.js ~1MB，gzip 后显著缩小；手机页也一并压缩。
2. /login 被请求时在后台采一份 sensor/status 快照，登录后首帧
   /api/sensor 与 /api/state 各取一次，省掉一轮 sysfs/配置扫描；
   快照只在服务端内存，必须经鉴权接口才能拿到，登录前拿不到任何数据。
"""
import gzip
import importlib.util
import pathlib
import sys
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1] / 's2hwctl'
SERVER_DIR = ROOT / 'app' / 'server'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BootSnapshotTests(unittest.TestCase):
    """快照的采集/取用语义，直接对 hwctl 验证（与 test_io_tiles 同款桩）。"""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault('fcntl', types.ModuleType('fcntl'))
        cls.hw = load('boot_snapshot_hwctl', SERVER_DIR / 'hwctl.py')

    def setUp(self):
        self.hw._BOOT_SNAPSHOT.update(t=0.0, sensor=None, state=None)

    def test_snapshot_is_one_shot_per_endpoint(self):
        with patch.object(self.hw, 'collect_sensor', return_value={'cpu_temp': 41}), \
             patch.object(self.hw, 'collect_status', return_value={'services': {}}), \
             patch.object(self.hw.time, 'monotonic', return_value=100.0):
            self.hw.warm_boot_snapshot()
            self.assertEqual(self.hw.take_boot_snapshot('sensor'), {'cpu_temp': 41})
            self.assertIsNone(self.hw.take_boot_snapshot('sensor'))  # 取走后不再给
            self.assertEqual(self.hw.take_boot_snapshot('status'), {'services': {}})
            self.assertIsNone(self.hw.take_boot_snapshot('status'))

    def test_snapshot_expires_after_ttl(self):
        with patch.object(self.hw, 'collect_sensor', return_value={'x': 1}), \
             patch.object(self.hw, 'collect_status', return_value={}), \
             patch.object(self.hw.time, 'monotonic', return_value=100.0):
            self.hw.warm_boot_snapshot()
        with patch.object(self.hw.time, 'monotonic', return_value=100.0 + self.hw._BOOT_TTL + 1):
            self.assertIsNone(self.hw.take_boot_snapshot('sensor'))

    def test_refresh_gap_avoids_duplicate_collection(self):
        sensor = Mock(return_value={})
        status = Mock(return_value={})
        with patch.object(self.hw, 'collect_sensor', sensor), \
             patch.object(self.hw, 'collect_status', status), \
             patch.object(self.hw.time, 'monotonic', side_effect=[100.0, 100.5, 100.6]):
            self.hw.warm_boot_snapshot()
            self.hw.warm_boot_snapshot()
        self.assertEqual(sensor.call_count, 1)


class LoginGzipAndWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempdir = pathlib.Path(
            __import__('tempfile').mkdtemp(prefix='s2-login-preload-'))
        real_hw = load('login_preload_hwctl', SERVER_DIR / 'hwctl.py')

        # server 用真 hwctl（快照函数才存在），但把采集函数换成桩，避免读真机 sysfs。
        real_hw.collect_sensor = lambda: {'cpu_temp': 42, 'host_model': 'stub'}
        real_hw.collect_status = lambda: {'services': {}}
        real_hw.dispatch = lambda op, params: (True, {'stub': op})
        real_hw.is_root = lambda: True
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('login_preload_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('login_preload_server', SERVER_DIR / 'server.py')
        cls.s.ACCESS_TOKEN = 'preload-secret'
        cls.s.VAR_DIR = str(tempdir)
        cls.s.Handler.log_message = lambda *a: None
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), cls.s.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%s' % cls.http.server_port

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def _get(self, path, headers=None):
        h = dict(headers or {})
        req = urllib.request.Request(self.base + path, headers=h)
        try:
            r = urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            return r.status, r.headers, r.read()

    def test_mobile_login_gzip_when_accepted(self):
        status, headers, body = self._get('/login?mobile=1', {'Accept-Encoding': 'gzip'})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('Content-Encoding'), 'gzip')
        self.assertEqual(headers.get('Vary'), 'Accept-Encoding')
        self.assertEqual(headers.get('Cache-Control'), 'no-store')
        html = gzip.decompress(body).decode('utf-8')
        self.assertIn('class="login-box"', html)
        self.assertNotIn('WebGLRenderer', html)

    def test_mobile_login_plain_without_gzip_header(self):
        status, headers, body = self._get('/login?mobile=1')
        self.assertIsNone(headers.get('Content-Encoding'))
        self.assertIn(b'class="login-box"', body)

    def test_login_page_still_has_first_screen_preloads(self):
        _, _, body = self._get('/login?mobile=1')
        html = body.decode('utf-8')
        self.assertGreaterEqual(html.count('rel="preload"'), 7)

    def test_boot_snapshot_wired_into_login_and_hw_call(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('threading.Thread(target=warm, daemon=True).start()', src)
        self.assertIn('take = getattr(hwctl, "take_boot_snapshot", None)', src)
        self.assertIn('warm = getattr(hwctl, "warm_boot_snapshot", None)', src)

    def test_data_not_reachable_before_login(self):
        # 鉴权边界不能被快照绕过：登录前 /api/sensor 仍要 access_required。
        status, _, body = self._get('/api/sensor')
        self.assertEqual(status, 401)
        self.assertIn(b'access_required', body)

    def test_first_frame_after_login_uses_warm_snapshot(self):
        """登录页预热 → 登录后首帧命中 boot-cache，第二拍回落真实采集。"""
        # 用带 cookie 的 opener 走完整链路
        import http.cookiejar
        import json
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

        def call(path, data=None):
            h = {'X-S2-Request': '1', 'Content-Type': 'application/json'}
            body = json.dumps(data).encode() if data is not None else None
            r = urllib.request.Request(self.base + path, headers=h, data=body)
            try:
                resp = opener.open(r, timeout=3)
            except urllib.error.HTTPError as e:
                resp = e
            with resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))

        # 打开登录页触发后台快照（等待守护线程采完桩数据）
        self._get('/login?mobile=1')
        import time
        time.sleep(0.3)
        self.assertEqual(call('/api/access/login', {'token': 'preload-secret'})[0], 200)
        # 首帧：sensor 与 state 各取一次快照
        _, sensor = call('/api/sensor')
        self.assertEqual(sensor.get('msg'), 'boot-cache')
        self.assertEqual(sensor['data']['cpu_temp'], 42)
        _, state = call('/api/state')
        self.assertEqual(state.get('msg'), 'boot-cache')
        # 第二拍：快照已取走，回落真实 dispatch
        _, sensor2 = call('/api/sensor')
        self.assertNotEqual(sensor2.get('msg'), 'boot-cache')


if __name__ == '__main__':
    unittest.main()
