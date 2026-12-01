"""First-screen acceleration: login page preloads UI assets so the口令 input
window is not wasted; versioned static assets are reachable before auth while
API and HTML stay strictly gated. Guards against regressing either side.
"""
import importlib.util
import os
import pathlib
import re
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch


ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "s2hwctl" / "app" / "server"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FirstScreenPreloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hw = types.ModuleType("hwctl")
        hw.BUILTIN_SCRIPT_NAMES = frozenset()
        hw.share_scripts_dir = lambda: ""
        hw.CARDS_PENDING = tempfile.mkdtemp()
        hw.is_root = lambda: True
        modules = {"hwctl": hw}
        if sys.platform == "win32":
            modules.update({name: types.ModuleType(name) for name in ("fcntl", "termios", "pty", "pwd")})
        with patch.dict(sys.modules, modules):
            gate = load("preload_s2gate", SERVER_DIR / "s2gate.py")
            with patch.dict(sys.modules, {"s2gate": gate}):
                cls.s = load("preload_server", SERVER_DIR / "server.py")
        cls.s.ACCESS_TOKEN = "preload-secret"
        cls.s.VAR_DIR = tempfile.mkdtemp()
        cls.s.Handler.log_message = lambda *a: None
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), cls.s.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%s" % cls.http.server_port

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def _get(self, path):
        import urllib.request
        import urllib.error
        req = urllib.request.Request(self.base + path, headers={"X-S2-Request": "1"})
        try:
            r = urllib.request.urlopen(req, timeout=3)
            return r.status, r.read().decode("utf-8", "replace"), r.geturl()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), e.geturl()

    def _get_raw(self, path, headers=None):
        import urllib.request
        h = {"X-S2-Request": "1"}
        if headers:
            h.update(headers)
        req = urllib.request.Request(self.base + path, headers=h)
        r = urllib.request.urlopen(req, timeout=3)
        return r.status, r.headers, r.read()

    def test_versioned_static_asset_gzip(self):
        import gzip
        idx = (SERVER_DIR / "public" / "index.html").read_text(encoding="utf-8")
        style = re.search(r'rel="stylesheet" href="([^"]*style\.css\?v=[^"]+)"', idx)
        self.assertTrue(style)
        status, headers, body = self._get_raw("/" + style.group(1),
                                              {"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertEqual(headers.get("Vary"), "Accept-Encoding")
        raw = (SERVER_DIR / "public" / "style.css").read_bytes()
        self.assertEqual(gzip.decompress(body), raw)
        # 不支持 gzip 的客户端仍拿到原始字节，且响应未标 Content-Encoding。
        status2, headers2, body2 = self._get_raw("/" + style.group(1))
        self.assertEqual(status2, 200)
        self.assertIsNone(headers2.get("Content-Encoding"))
        self.assertEqual(body2, raw)

    def test_login_page_contains_preload_tags_for_first_screen(self):
        status, body, _ = self._get("/login")
        self.assertEqual(status, 200)
        # Derive versions from index.html so asset bumps do not require
        # editing this test every time.
        idx = (SERVER_DIR / "public" / "index.html").read_text(encoding="utf-8")
        style = re.search(r'<link rel="stylesheet" href="(style\.css\?v=[^"]+)"', idx)
        self.assertTrue(style, "index.html has no versioned style.css reference")
        self.assertIn('<link rel="preload" as="style" href="%s">' % style.group(1), body)
        m = re.search(r'<script src="(app\.js\?v=[^"]+)"', idx)
        self.assertTrue(m, "index.html has no versioned app.js reference")
        self.assertIn('rel="preload" as="script" href="%s"' % m.group(1), body)
        self.assertGreaterEqual(body.count('rel="preload"'), 7)

    def test_preload_urls_match_index_html_versions(self):
        # Every preloaded URL must be an actual versioned asset in index.html.
        idx = (SERVER_DIR / "public" / "index.html").read_text(encoding="utf-8")
        urls = re.findall(r'href="([^"]+\.(?:css|js)\?v=[^"]+)"', self.s.FIRST_SCREEN_PRELOADS)
        self.assertTrue(urls)
        for url in urls:
            self.assertIn(url, idx)

    def test_versioned_static_asset_reachable_before_login(self):
        status, body, final = self._get("/style.css?v=306")
        self.assertEqual(status, 200)
        self.assertIn(":root", body)
        self.assertNotIn("/login", final)   # not redirected

    def test_light_sensor_refresh_precedes_full_state_at_boot(self):
        js = (SERVER_DIR / "public" / "app.js").read_text(encoding="utf-8")
        boot = js[js.index("initFanControls();"):js.index("initV1488Features();")]
        self.assertLess(boot.index("refresh();"), boot.index("refreshFull();"),
                        "first frame must not wait for the heavy /api/state call")

    def test_api_still_gated_before_login(self):
        status, body, final = self._get("/api/state?v=306")
        self.assertEqual(status, 401)
        self.assertIn("access_required", body)

    def test_html_still_gated_before_login(self):
        # urllib follows the 302 to /login, so the final URL (not status) proves gating.
        status, body, final = self._get("/index.html?v=306")
        self.assertTrue(final.endswith("/login"), "HTML must redirect to login before auth")
        self.assertIn("S2 硬件控制台", body)


if __name__ == "__main__":
    unittest.main()
