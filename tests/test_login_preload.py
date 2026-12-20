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

    def test_mobile_login_defers_first_screen_preloads(self):
        """0.0.7.68：手机页不在 <head> 里静态 preload（会和登录页抢带宽），
        改为密码框渲染后由 warmFirstScreen 在空闲时动态注入首屏资源。"""
        _, _, body = self._get('/login?mobile=1')
        html = body.decode('utf-8')
        self.assertEqual(html.count('rel="preload"'), 0)
        self.assertIn('warmFirstScreen', html)
        self.assertIn("l.rel = 'preload'", html)
        self.assertIn('requestIdleCallback', html)
        # 资源清单仍是运行时从 index.html 解析出来的 6 个首屏版本化资源
        # （apple-design.css 已合并进 linear-design.css，少一个请求）
        self.assertGreaterEqual(html.count('"as": "'), 6)

    def test_desktop_login_keeps_static_first_screen_preloads(self):
        """桌面 3D 页仍保留静态 preload（1MB 内联脚本，早预取收益大）。"""
        _, _, body = self._get('/login?desktop=1')
        html = body.decode('utf-8')
        self.assertGreaterEqual(html.count('rel="preload"'), 6)

    def test_mobile_root_serves_login_page_directly_without_redirect(self):
        """手机端首访首页直接给密码页（200），省掉 302 → /login 一次往返。"""
        import urllib.request
        req = urllib.request.Request(
            self.base + '/',
            headers={'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) '
                                   'AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1'})
        with urllib.request.urlopen(req, timeout=3) as r:
            html = r.read().decode('utf-8')
            self.assertEqual(r.status, 200)
            self.assertEqual(r.geturl(), self.base + '/', '手机端首页不应再 302 到 /login')
        self.assertIn('class="login-box"', html)
        self.assertNotIn('WebGLRenderer', html)

    def test_desktop_root_still_redirects_to_login(self):
        import urllib.request
        req = urllib.request.Request(
            self.base + '/',
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120'})
        with urllib.request.urlopen(req, timeout=3) as r:
            self.assertTrue(r.geturl().endswith('/login'))

    def test_unauthenticated_favicon_returns_204(self):
        """未登录时浏览器自动要的 favicon 直接 204，不再 302 去白下整张登录页。"""
        status, headers, body = self._get('/favicon.ico')
        self.assertEqual(status, 204)
        self.assertEqual(body, b'')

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

    def test_login_flood_does_not_spawn_thread_per_request(self):
        """R5：连打 30 次 /login，预热采集只应发生一次。"""
        import time
        hw = self.s.hwctl
        real_warm = hw.warm_boot_snapshot
        calls = []
        hw.warm_boot_snapshot = lambda: calls.append(1)
        self.s._WARM_LAST = None
        try:
            for _ in range(30):
                status, _, _ = self._get('/login?mobile=1')
                self.assertEqual(status, 200)
            time.sleep(0.2)          # 等后台线程落地
        finally:
            hw.warm_boot_snapshot = real_warm
        self.assertEqual(len(calls), 1, '30 次 /login 只该采一次快照')


class WarmSpawnThrottleTests(unittest.TestCase):
    """R5：/login 起线程预热本身也要节流。

    旧实现每来一个 /login 就 `threading.Thread(target=warm).start()`，
    线程进来只做一次判断（`_BOOT_BUSY` / 刷新间隔）就退出，等于纯浪费。
    /login 免鉴权、无频控，局域网刷它就能刷出成百上千个短命线程。
    这里直接对 server 模块的 `_warm_login_snapshot()` 验证节流语义。
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = pathlib.Path(__import__('tempfile').mkdtemp(prefix='s2-warm-throttle-'))
        real_hw = load('warm_throttle_hwctl', SERVER_DIR / 'hwctl.py')
        real_hw.collect_sensor = lambda: {'cpu_temp': 40}
        real_hw.collect_status = lambda: {'services': {}}
        real_hw.dispatch = lambda op, params: (True, {})
        real_hw.is_root = lambda: True
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('warm_throttle_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('warm_throttle_server', SERVER_DIR / 'server.py')
        cls.hw = real_hw
        cls.s.ACCESS_TOKEN = 'throttle-secret'
        cls.s.VAR_DIR = str(cls.tmp)
        cls.s.Handler.log_message = lambda *a: None

    def setUp(self):
        self.s._WARM_LAST = None
        self.warm = Mock()
        self.hw.warm_boot_snapshot = self.warm
        self.spawned = []
        outer = self

        class FakeThread:
            def __init__(self, target=None, daemon=None, args=(), kwargs=None):
                outer.spawned.append(target)

            def start(self):
                pass

        # 只在本用例内把 server 看到的 threading 换掉，避免真的起线程，
        # 也不去 patch 全局 threading 模块（那会影响 unittest 自己）。
        self._threading_shim = types.SimpleNamespace(
            Thread=FakeThread, Lock=threading.Lock)
        self._patch = patch.object(self.s, 'threading', self._threading_shim)
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_burst_of_logins_starts_at_most_one_thread(self):
        for _ in range(50):
            self.s._warm_login_snapshot()
        self.assertEqual(len(self.spawned), 1, '同一间隔内只该起一个预热线程')
        self.assertIs(self.spawned[0], self.warm)

    def test_warm_starts_again_after_gap_elapses(self):
        gap = self.hw._BOOT_REFRESH_GAP
        self.s._warm_login_snapshot()
        self.assertEqual(len(self.spawned), 1)
        self.s._WARM_LAST -= (gap + 1.0)          # 把上次时刻往前推，模拟间隔已过
        self.s._warm_login_snapshot()
        self.assertEqual(len(self.spawned), 2)

    def test_gap_follows_hwctl_constant(self):
        """间隔取 hwctl._BOOT_REFRESH_GAP，两边不各自维护常量。"""
        self.hw._BOOT_REFRESH_GAP = 100.0
        self.s._warm_login_snapshot()
        self.s._WARM_LAST -= 50.0
        self.s._warm_login_snapshot()
        self.assertEqual(len(self.spawned), 1, '50 < 100，仍应被节流')
        self.s._WARM_LAST -= 60.0
        self.s._warm_login_snapshot()
        self.assertEqual(len(self.spawned), 2)

    def test_no_thread_when_hwctl_has_no_warm(self):
        with patch.object(self.hw, 'warm_boot_snapshot', None, create=True):
            self.s._warm_login_snapshot()
        self.assertEqual(self.spawned, [])

    def test_thread_start_failure_is_swallowed(self):
        class Boom:
            def __init__(self, *a, **kw):
                pass

            def start(self):
                raise RuntimeError('cannot start new thread')

        self._threading_shim.Thread = Boom
        self.s._warm_login_snapshot()      # 不许把异常抛给登录页
        # 失败也记了时间戳：同一间隔内不会反复重试，最多每 gap 一次。
        self.assertIsNotNone(self.s._WARM_LAST)
        self.s._warm_login_snapshot()
        self.assertIsNotNone(self.s._WARM_LAST)

    def test_login_page_does_not_start_threads_directly(self):
        """`_access_login_page` 里不许再直接起线程（否则节流被绕过）。"""
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        start = src.index('def _access_login_page(self):')
        end = src.index('\n    def ', start + 10)
        body = src[start:end]
        self.assertNotIn('threading.Thread(', body)
        self.assertIn('_warm_login_snapshot()', body)


if __name__ == '__main__':
    unittest.main()
