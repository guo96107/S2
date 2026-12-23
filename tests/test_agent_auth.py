"""硬件代理 (s2hw-agent) 本地鉴权与请求边界测试。"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-agent.py'


class AgentAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        (cls.base / 'empty').mkdir(exist_ok=True)
        cls.modules = patch.dict(sys.modules, {'hwctl': None})
        cls.modules.start()
        cls.env = patch.dict(os.environ, {
            'S2_HWCTL_DIR': str(cls.base / 'empty'),
            'S2_AGENT_TOKEN_FILE': str(cls.base / 'agent.token'),
        })
        cls.env.start()
        spec = importlib.util.spec_from_file_location('s2hw_agent_test', AGENT)
        cls.agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.agent)

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.modules.stop()
        cls.tmp.cleanup()

    def setUp(self):
        self.token = self.agent.write_token()
        self.agent.hwctl = types.SimpleNamespace(
            dispatch=lambda op, params: (True, {'op': op, 'params': params}))
        from http.server import ThreadingHTTPServer
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), self.agent.H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:%d' % self.httpd.server_port
        self.addCleanup(self.httpd.shutdown)
        self.addCleanup(self.httpd.server_close)

    def _request(self, path, body=None, token=None, raw=None):
        headers = {}
        data = raw
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if token is not None:
            headers['X-S2-Agent-Token'] = token
        req = urllib.request.Request(self.url + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode('utf-8'))

    def test_post_hw_requires_valid_token(self):
        code, data = self._request('/hw', {'op': 'sensor', 'params': {}})
        self.assertEqual(code, 401)
        code, data = self._request('/hw', {'op': 'sensor', 'params': {}},
                                   token='wrong-token')
        self.assertEqual(code, 401)
        code, data = self._request('/hw', {'op': 'sensor', 'params': {}},
                                   token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(data['ok'])
        self.assertEqual(data['data']['op'], 'sensor')

    def test_only_hw_path_and_bounded_body(self):
        code, _ = self._request('/other', {'op': 'sensor'}, token=self.token)
        self.assertEqual(code, 404)
        code, _ = self._request('/hw', token=self.token,
                                raw=b'x' * (self.agent.MAX_BODY + 1))
        self.assertEqual(code, 413)
        code, _ = self._request('/hw', token=self.token, raw=b'not json')
        self.assertEqual(code, 200)
        self.assertFalse(_['ok'])

    def test_non_ascii_token_never_raises(self):
        """F-007：非 ASCII 令牌不得让 compare_digest 抛 TypeError 而崩溃/重置连接。"""
        expected = self.token
        self.assertTrue(self.agent.token_matches(expected, expected))
        self.assertFalse(self.agent.token_matches('wrong-token', expected))
        # 含非 ASCII 的畸形头：恒返回 False，绝不抛异常。
        for bad in ('\xff\xfe\xfd', 'tökén', '令牌', 'ab\x00cd', '\ud800'):
            self.assertFalse(self.agent.token_matches(bad, expected), repr(bad))
        self.assertFalse(self.agent.token_matches('', ''))
        self.assertFalse(self.agent.token_matches(expected, ''))

    def test_write_token_does_not_follow_symlink(self):
        """F-008：令牌文件是软链时不得以 O_TRUNC 跟随清空目标文件。"""
        if not hasattr(os, 'O_NOFOLLOW'):
            self.skipTest('Windows 无 O_NOFOLLOW，symlink 攻击面不适用')
        victim = self.base / 'victim.conf'
        victim.write_text('keep-me', encoding='utf-8')
        link = self.base / 'agent.token.link'
        try:
            os.symlink(str(victim), str(link))
        except (OSError, NotImplementedError):
            self.skipTest('无法创建 symlink')
        with patch.dict(os.environ, {'S2_AGENT_TOKEN_FILE': str(link)}):
            with self.assertRaises(OSError):
                self.agent.write_token()
        # 目标文件未被清空/覆盖。
        self.assertEqual(victim.read_text(encoding='utf-8'), 'keep-me')

    def test_ping_stays_available_and_token_is_random(self):
        code, data = self._request('/ping')
        self.assertEqual(code, 200)
        self.assertTrue(data['ok'])
        first = self.token
        second = self.agent.write_token()
        self.assertNotEqual(first, second)
        self.assertEqual(self.agent.load_token(), second)


if __name__ == '__main__':
    unittest.main()
