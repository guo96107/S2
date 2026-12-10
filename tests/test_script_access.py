"""Windows regression checks; Linux PTY/hardware calls are isolated test doubles."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / 's2hwctl'

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class ScriptAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.script = Path(cls.tmp.name) / 'sample.sh'
        cls.script.write_text('#!/bin/bash\necho sample\n', encoding='utf-8')
        hw = types.ModuleType('hwctl')
        hw.BUILTIN_SCRIPT_NAMES = frozenset()
        hw.share_scripts_dir = lambda: ''
        hw.CARDS_PENDING = cls.tmp.name
        hw.is_root = lambda: True
        # /api/script/delete 与 /api/installed/* 用到的桩：这套测试只验路由分发，
        # 真正的搬移/还原逻辑由 test_script_trash.py 直接对 hwctl 验证。
        hw.MOD_PENDING = str(Path(cls.tmp.name) / 'pending')
        hw.SCRIPT_TRASH = str(Path(cls.tmp.name) / 'trash')
        hw.HEAL_PKG_NAME = 'S2自愈包-1.1.17-r10.run'
        hw.list_scripts = lambda: []
        hw.installed_items = lambda: []
        hw.script_trash_items = lambda: []
        hw.all_trash_items = lambda: []
        hw.trash_script = lambda src: (True, '已移入回收站')
        hw.restore_script_trash = lambda name: (True, '已还原到脚本区')
        hw.discard_script_trash = lambda name: (True, '已彻底删除')
        hw.restore_installed = lambda name: (True, '已还原')
        hw.discard_installed = lambda name: (True, '已彻底删除')
        hw.restore_pending = lambda name, kind='module': (True, '已装回')
        hw.discard_pending = lambda name: (True, '已丢弃')
        hw.restore_all_installed = lambda: (True, '已全部还原')
        hw.discard_all_installed = lambda: (True, '已全部清空')
        modules = {'hwctl': hw}
        if sys.platform == 'win32':
            modules.update({name: types.ModuleType(name) for name in ('fcntl', 'termios', 'pty', 'pwd')})
        with patch.dict(sys.modules, modules):
            cls.gate = load('s2gate_test', ROOT / 'app/server/s2gate.py')
            with patch.dict(sys.modules, {'s2gate': cls.gate}):
                cls.s = load('server_test', ROOT / 'app/server/server.py')
        cls.s.ACCESS_TOKEN = 'regression-secret'
        cls.s.VAR_DIR = cls.tmp.name
        cls.s.script_info = lambda *a, **kw: {'path': str(cls.script), 'builtin': False}
        cls.gate.check_file = lambda *a, **kw: (True, 'ok', 'test', 0)
        cls.gate.log_exec = Mock()
        cls.gate.log_rc = Mock()
        cls.s._pty_run = Mock(return_value=0)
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
        cls.tmp.cleanup()

    def setUp(self):
        self.s._pty_run.reset_mock()
        self.gate.log_exec.reset_mock()

    def request(self, path, data=None, cookie='', extra=None):
        headers = {'X-S2-Request': '1', 'Content-Type': 'application/json'}
        if cookie:
            headers['Cookie'] = cookie
        headers.update(extra or {})
        req = urllib.request.Request(self.base + path, headers=headers,
                                     data=data if isinstance(data, bytes) else
                                     (None if data is None else json.dumps(data).encode()))
        try:
            response = urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, json.loads(response.read())

    def login(self):
        status, headers, data = self.request('/api/access/login', {'token': self.s.ACCESS_TOKEN})
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        return headers['Set-Cookie'].split(';')[0]

    def test_web_access_and_removed_routes(self):
        for route, body in [('/api/script/start', {'name': 'sample.sh'}),
                            ('/api/script/poll?job=no', None)]:
            status, _, data = self.request(route, body)
            self.assertEqual(status, 401)
            self.assertTrue(data['access_required'])
        status, _, _ = self.request('/api/access/login', {'token': 'wrong'})
        self.assertEqual(status, 401)
        cookie = self.login()
        for route in ('/api/auth/input', '/api/auth/drop'):
            status, _, _ = self.request(route, {}, cookie)
            self.assertEqual(status, 404)
        self.assertTrue(self.request('/api/access/state', cookie=cookie)[2]['authenticated'])

    def test_script_lifecycle_and_session_ownership(self):
        self.script.write_text('#!/bin/bash\necho sample\n', encoding='utf-8')
        cookie = self.login()
        status, _, data = self.request('/api/script/start', {'name': 'sample.sh'}, cookie)
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        job = data['job']
        for _ in range(100):
            if self.s.JOBS[job]['done']:
                break
            time.sleep(.01)
        self.assertEqual(self.s.JOBS[job]['rc'], 0)
        self.s._pty_run.assert_called()
        self.assertEqual(self.s._pty_run.call_args.kwargs['sudo'], 0)
        self.assertEqual(self.gate.log_exec.call_args.kwargs['sudo'], 0)
        status, _, data = self.request('/api/script/poll?job=' + job, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(data['done'])
        other = self.login()
        for route, body in [('/api/script/poll?job=' + job, None),
                            ('/api/script/write', {'job': job, 'data': 'x\n'}),
                            ('/api/script/kill', {'job': job})]:
            self.assertEqual(self.request(route, body, other)[0], 403)
        self.assertEqual(self.request('/api/script/write', {'job': job, 'data': 'x'}, cookie)[0], 409)

    def test_risk_confirmation_and_cross_site(self):
        self.script.write_text('#!/bin/bash\ntouch /tmp/s2-regression\n', encoding='utf-8')
        cookie = self.login()
        _, _, data = self.request('/api/script/start', {'name': 'sample.sh'}, cookie)
        self.assertEqual(data['code'], 'need_confirm')
        _, _, data = self.request('/api/script/start', {'name': 'sample.sh', 'confirm': 'yes'}, cookie)
        self.assertTrue(data['ok'])
        status, _, data = self.request('/api/script/start', b'', cookie,
                                      {'Origin': 'http://other.example'})
        self.assertEqual(status, 403)
        self.assertEqual(data['code'], 'cross_site')

    def test_scope_helper_rechecks_web_access(self):
        handler = object.__new__(self.s.Handler)
        handler.headers = {}
        handler.client_address = ('127.0.0.1', 1)
        handler.path = '/api/script/start'
        handler._json = Mock()
        self.assertFalse(handler._require_scope('scripts'))
        self.assertEqual(handler._json.call_args.args[1], 401)

    def test_sudo_requires_drop(self):
        self.assertTrue(self.s._sudo_requires_drop(0))
        self.assertTrue(self.s._sudo_requires_drop('0'))
        self.assertFalse(self.s._sudo_requires_drop(1))
        self.assertFalse(self.s._sudo_requires_drop('1'))
        self.assertFalse(self.s._sudo_requires_drop(None))

    def test_prepare_child_drops_root_for_sudo_zero(self):
        pw = types.SimpleNamespace(pw_uid=901, pw_gid=900,
                                   pw_name='wocyber_S2', pw_dir='/home/wocyber_S2')
        old_cwd = os.getcwd()
        try:
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(self.s.os, 'geteuid', return_value=0, create=True), \
                    patch.object(self.s.os, 'setgroups', create=True) as setgroups, \
                    patch.object(self.s.os, 'setgid', create=True) as setgid, \
                    patch.object(self.s.os, 'setuid', create=True) as setuid, \
                    patch.object(self.s.pwd, 'getpwnam', return_value=pw, create=True) as getpwnam:
                self.s._prepare_script_child(self.tmp.name, 0)
                getpwnam.assert_called_once_with(self.s.s2gate.GATE_USER)
                setgroups.assert_called_once_with([])
                setgid.assert_called_once_with(900)
                setuid.assert_called_once_with(901)
                self.assertEqual(os.environ['HOME'], '/home/wocyber_S2')
                self.assertEqual(os.environ['USER'], 'wocyber_S2')
                self.assertEqual(os.environ['LOGNAME'], 'wocyber_S2')
        finally:
            os.chdir(old_cwd)

    def test_prepare_child_keeps_root_for_sudo_one(self):
        old_cwd = os.getcwd()
        try:
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(self.s.os, 'geteuid', return_value=0, create=True), \
                    patch.object(self.s.os, 'setuid', create=True) as setuid, \
                    patch.object(self.s.pwd, 'getpwnam', create=True) as getpwnam:
                self.s._prepare_script_child(self.tmp.name, 1)
                getpwnam.assert_not_called()
                setuid.assert_not_called()
        finally:
            os.chdir(old_cwd)

    def test_prepare_child_skips_drop_when_not_root(self):
        old_cwd = os.getcwd()
        try:
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(self.s.os, 'geteuid', return_value=1000, create=True), \
                    patch.object(self.s.os, 'setuid', create=True) as setuid, \
                    patch.object(self.s.pwd, 'getpwnam', create=True) as getpwnam:
                self.s._prepare_script_child(self.tmp.name, 0)
                getpwnam.assert_not_called()
                setuid.assert_not_called()
        finally:
            os.chdir(old_cwd)

    def test_prepare_child_fails_closed_on_drop_error(self):
        pw = types.SimpleNamespace(pw_uid=901, pw_gid=900,
                                   pw_name='wocyber_S2', pw_dir='/home/wocyber_S2')
        old_cwd = os.getcwd()
        try:
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(self.s.os, 'geteuid', return_value=0, create=True), \
                    patch.object(self.s.os, 'setgroups', side_effect=OSError('boom'), create=True), \
                    patch.object(self.s.os, 'setuid', create=True) as setuid, \
                    patch.object(self.s.pwd, 'getpwnam', return_value=pw, create=True):
                with self.assertRaises(OSError):
                    self.s._prepare_script_child(self.tmp.name, 0)
                setuid.assert_not_called()
        finally:
            os.chdir(old_cwd)

    def test_prepare_child_rejects_root_gate_user(self):
        pw = types.SimpleNamespace(pw_uid=0, pw_gid=0,
                                   pw_name='root', pw_dir='/root')
        old_cwd = os.getcwd()
        try:
            with patch.dict(os.environ, {}, clear=False), \
                    patch.object(self.s.os, 'geteuid', return_value=0, create=True), \
                    patch.object(self.s.os, 'setuid', create=True) as setuid, \
                    patch.object(self.s.pwd, 'getpwnam', return_value=pw, create=True):
                with self.assertRaises(RuntimeError):
                    self.s._prepare_script_child(self.tmp.name, 0)
                setuid.assert_not_called()
        finally:
            os.chdir(old_cwd)

    # ---- 0.0.7.42 网页显式提权 ----
    def test_web_root_requires_both_confirm_and_root(self):
        """只勾不用 yes、或只用 yes 不勾，都不能提权。"""
        self.script.write_text('#!/bin/bash\necho sample\n', encoding='utf-8')
        cookie = self.login()

        # 无风险脚本：只传 root=yes（没有 confirm=yes）→ 不提权
        _, _, data = self.request('/api/script/start',
                                  {'name': 'sample.sh', 'root': 'yes'}, cookie)
        self.assertTrue(data['ok'])
        self.assertEqual(self.s._pty_run.call_args.kwargs['sudo'], 0)
        self.assertEqual(self.gate.log_exec.call_args.kwargs['mode'], 'service')

        # 只传 confirm=yes（没有 root=yes）→ 不提权
        _, _, data = self.request('/api/script/start',
                                  {'name': 'sample.sh', 'confirm': 'yes'}, cookie)
        self.assertTrue(data['ok'])
        self.assertEqual(self.s._pty_run.call_args.kwargs['sudo'], 0)

        # 两者同时成立 → 提权，审计标记 web-root
        _, _, data = self.request('/api/script/start',
                                  {'name': 'sample.sh', 'confirm': 'yes', 'root': 'yes'}, cookie)
        self.assertTrue(data['ok'])
        self.assertEqual(data['gate']['mode'], 'web-root')
        self.assertEqual(self.s._pty_run.call_args.kwargs['sudo'], 1)
        self.assertEqual(self.gate.log_exec.call_args.kwargs['sudo'], 1)
        self.assertEqual(self.gate.log_exec.call_args.kwargs['mode'], 'web-root')

    def test_web_root_risk_script_still_needs_yes(self):
        """有风险的脚本即使勾了 root，没敲 yes 仍必须停在确认闸。"""
        self.script.write_text('#!/bin/bash\ntouch /tmp/s2-regression\n', encoding='utf-8')
        cookie = self.login()
        _, _, data = self.request('/api/script/start',
                                  {'name': 'sample.sh', 'root': 'yes'}, cookie)
        self.assertEqual(data['code'], 'need_confirm')

    # ---- 0.0.7.42 删除进回收站 ----
    def test_script_delete_moves_to_trash_instead_of_removing(self):
        """脚本窗口删除必须走 hwctl.trash_script，磁盘上的文件不能被直接抹掉。"""
        self.script.write_text('#!/bin/bash\necho sample\n', encoding='utf-8')
        cookie = self.login()
        with patch.object(self.s.hwctl, 'trash_script',
                          return_value=(True, '已移入回收站：sample.sh')) as trash:
            status, _, data = self.request('/api/script/delete',
                                           {'name': 'sample.sh'}, cookie)
        self.assertEqual(status, 200)
        self.assertTrue(data['ok'])
        self.assertIn('移入回收站', data['msg'])
        self.assertIn('items', data)
        trash.assert_called_once_with(str(self.script))
        self.assertTrue(self.script.is_file())

    def test_installed_restore_dispatches_by_kind(self):
        """回收站还原按 kind 分流；老前端不带 kind 时按文件所在区兜底。"""
        cookie = self.login()
        trash_dir = Path(self.s.hwctl.SCRIPT_TRASH)
        trash_dir.mkdir(parents=True, exist_ok=True)
        stored = trash_dir / 'sample.sh'
        stored.write_text('#!/bin/bash\n', encoding='utf-8')
        try:
            with patch.object(self.s.hwctl, 'restore_script_trash',
                              return_value=(True, '已还原到脚本区')) as restore:
                _, _, data = self.request('/api/installed/restore',
                                          {'name': 'sample.sh', 'kind': 'script'}, cookie)
            self.assertTrue(data['ok'])
            self.assertEqual(data['msg'], '已还原到脚本区')
            restore.assert_called_once_with('sample.sh')

            with patch.object(self.s.hwctl, 'restore_script_trash',
                              return_value=(True, '已还原到脚本区')) as restore:
                _, _, data = self.request('/api/installed/restore',
                                          {'name': 'sample.sh'}, cookie)
            restore.assert_called_once_with('sample.sh')
        finally:
            stored.unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
