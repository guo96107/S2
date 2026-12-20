"""0.0.7.65：应用自动升级（GitHub Releases 检查 + 下载校验 + appcenter-cli 安装）。

不联网：GitHub API / 下载 / appcenter-cli 全部用替身验证逻辑与安全边界。
"""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tarfile
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 's2hwctl'


class UpdateCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.base = base
        env = {
            'S2_VAR_DIR': str(base),
            'S2_MOD_STATE': str(base / 'mods'),
            'S2_CARDS_STATE': str(base / 'cards' / 'active.json'),
            'S2_APP_VERSION': '0.0.7.64',
        }
        modules = {}
        if sys.platform == 'win32':
            fcntl = types.ModuleType('fcntl')
            fcntl.flock = lambda *a: None
            fcntl.LOCK_EX = 2
            fcntl.LOCK_UN = 3
            modules['fcntl'] = fcntl
        with patch.dict(os.environ, env, clear=False), patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location(
                'hwctl_update_test', ROOT / 'app/server/hwctl.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cls.hw = mod
        cls.hw.UPDATE_DIR = str(base / 'updates')
        cls.hw.UPDATE_LOG = str(base / 'updates' / 'install.log')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        for p in Path(self.hw.UPDATE_DIR).glob('*'):
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        # 固定当前版本为 0.0.7.64，避免随 manifest 版本变化而失配
        self._env = patch.dict(os.environ, {'S2_APP_VERSION': '0.0.7.64'})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def _release(self, tag='v0.0.7.65', assets=None):
        return {
            'tag_name': tag,
            'body': '更新说明',
            'html_url': 'https://github.com/guo96107/S2/releases/tag/' + tag,
            'assets': assets if assets is not None else [
                {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 123,
                 'browser_download_url':
                     'https://github.com/guo96107/S2/releases/download/v0.0.7.65/x.fpk'},
            ],
        }

    # ---- 版本号 ----
    def test_app_version_env_and_manifest(self):
        self.assertEqual(self.hw.app_version(), '0.0.7.64')
        with patch.dict(os.environ, {'S2_APP_VERSION': '1.2.3.4'}):
            self.assertEqual(self.hw.app_version(), '1.2.3.4')
        with patch.dict(os.environ, {'S2_APP_VERSION': ''}):
            import re
            self.assertRegex(self.hw.app_version(), r'^\d+\.\d+\.\d+\.\d+$')

    # ---- 检查更新 ----
    def test_check_reports_newer_and_asset(self):
        with patch.object(self.hw, '_update_fetch_latest',
                          lambda *a, **kw: self._release()):
            r = self.hw.update_check()
        self.assertTrue(r['ok'])
        self.assertEqual(r['current'], '0.0.7.64')
        self.assertEqual(r['latest'], '0.0.7.65')
        self.assertTrue(r['newer'])
        self.assertEqual(r['asset']['name'], 'S2-hwctl-0.0.7.65-arm.fpk')

    def test_check_same_version_not_newer(self):
        with patch.object(self.hw, '_update_fetch_latest',
                          lambda *a, **kw: self._release('v0.0.7.64')):
            r = self.hw.update_check()
        self.assertTrue(r['ok'])
        self.assertFalse(r['newer'])

    def test_check_prefers_arm_asset(self):
        assets = [
            {'name': 'S2-hwctl-0.0.7.65-x86.fpk', 'size': 1,
             'browser_download_url': 'https://github.com/a/x86.fpk'},
            {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 2,
             'browser_download_url': 'https://github.com/a/arm.fpk'},
        ]
        with patch.object(self.hw, '_update_fetch_latest',
                          lambda *a, **kw: self._release(assets=assets)):
            r = self.hw.update_check()
        self.assertEqual(r['asset']['name'], 'S2-hwctl-0.0.7.65-arm.fpk')

    def test_check_bad_tag_and_network_error(self):
        with patch.object(self.hw, '_update_fetch_latest',
                          lambda *a, **kw: self._release('latest')):
            r = self.hw.update_check()
        self.assertFalse(r['ok'])
        self.assertIn('版本号', r['msg'])

        def boom(*a, **kw):
            raise OSError('network down')
        with patch.object(self.hw, '_update_fetch_latest', boom):
            r = self.hw.update_check()
        self.assertFalse(r['ok'])
        self.assertIn('检查更新失败', r['msg'])

    # ---- 升级包校验 ----
    def _make_fpk(self, path, version='0.0.7.65', bad_checksum=False):
        os.makedirs(os.path.dirname(str(path)), exist_ok=True)
        app = io.BytesIO()
        with tarfile.open(fileobj=app, mode='w:gz') as t:
            data = b'x'
            ti = tarfile.TarInfo('server/app.js')
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        app_bytes = app.getvalue()
        md5 = hashlib.md5(app_bytes).hexdigest()
        if bad_checksum:
            md5 = '0' * 32
        man = ('appname = wocyber_S2\nversion = %s\nchecksum=%s\n' % (version, md5)).encode()
        cmd = b'#!/bin/bash\nexit 0\n'
        with tarfile.open(path, 'w:gz') as t:
            for name, data in (('manifest', man), ('app.tgz', app_bytes), ('cmd/main', cmd)):
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
        return path

    def test_verify_fpk_ok_and_failures(self):
        good = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'good.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        self.assertEqual(self.hw._verify_update_fpk(good, '0.0.7.65'), (True, ''))
        ok, why = self.hw._verify_update_fpk(good, '0.0.7.66')
        self.assertFalse(ok)
        self.assertIn('不一致', why)
        bad = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'bad.fpk', bad_checksum=True)
        ok, why = self.hw._verify_update_fpk(bad, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('校验和', why)
        junk = Path(self.hw.UPDATE_DIR) / 'junk.fpk'
        junk.write_bytes(b'not a tar')
        ok, why = self.hw._verify_update_fpk(junk, '0.0.7.65')
        self.assertFalse(ok)

    def test_download_rejects_bad_url_and_name(self):
        with self.assertRaises(ValueError):
            self.hw._update_download({'name': 'x.fpk', 'url': 'http://evil.com/x.fpk'},
                                     self.hw.UPDATE_DIR)
        with self.assertRaises(ValueError):
            self.hw._update_download({'name': 'x.sh',
                                      'url': 'https://github.com/a/x.sh'},
                                     self.hw.UPDATE_DIR)
        with self.assertRaises(ValueError):
            self.hw._update_download({'name': 'x.fpk',
                                      'url': 'https://evil.com/a/x.fpk'},
                                     self.hw.UPDATE_DIR)   # host 不在白名单

    def test_download_retries_on_socket_read_timeout(self):
        class FlakyResponse:
            def __init__(self, fail):
                self.fail = fail
                self.buf = io.BytesIO(b"x" * 2048)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                if self.fail:
                    self.fail = False
                    raise socket.timeout("The read operation timed out")
                return self.buf.read(n)

        timeouts = []

        def fake_urlopen(req, timeout=None):
            timeouts.append(timeout)
            return FlakyResponse(len(timeouts) == 1)

        dst = Path(self.hw.UPDATE_DIR) / "x.fpk"
        with patch.object(self.hw.urllib.request, "urlopen", fake_urlopen), \
             patch.object(self.hw.time, "sleep", lambda *a: None):
            got = self.hw._update_download(
                {"name": "x.fpk", "url": "https://github.com/a/x.fpk"},
                self.hw.UPDATE_DIR)
        self.assertEqual(got, str(dst))
        self.assertEqual(dst.read_bytes(), b"x" * 2048)
        self.assertEqual(timeouts, [self.hw.UPDATE_DL_TIMEOUTS[0],
                                    self.hw.UPDATE_DL_TIMEOUTS[1]])
        self.assertFalse((Path(self.hw.UPDATE_DIR) / "x.fpk.part").exists())

    def test_download_timeout_error_is_actionable(self):
        def boom(req, timeout=None):
            raise socket.timeout("The read operation timed out")

        with patch.object(self.hw.urllib.request, "urlopen", boom), \
             patch.object(self.hw.time, "sleep", lambda *a: None), \
             patch.object(self.hw, "UPDATE_DL_TIMEOUTS", (1, 1, 1)):
            with self.assertRaises(socket.timeout) as cm:
                self.hw._update_download(
                    {"name": "x.fpk", "url": "https://github.com/a/x.fpk"},
                    self.hw.UPDATE_DIR)
        self.assertIn("下载超时", self.hw._update_err_text(cm.exception))
        self.assertIn("手动下载", self.hw._update_err_text(cm.exception))
        self.assertFalse((Path(self.hw.UPDATE_DIR) / "x.fpk.part").exists())

    def test_urlerror_string_timeout_is_actionable(self):
        # 真机原文：下载失败：连不上 GitHub: timed out
        err = self.hw.urllib.error.URLError("timed out")
        self.assertTrue(self.hw._update_is_timeout(err))
        self.assertIn("下载超时", self.hw._update_err_text(err))
        self.assertIn("手动下载", self.hw._update_err_text(err))

    def test_packaging_keeps_single_version_file(self):
        root = ROOT.parent / 's2hwctl'
        repack = (root / 'repack.py').read_text(encoding='utf-8')
        auto_pack = (root / 'auto_pack.py').read_text(encoding='utf-8')
        self.assertIn('m.name in add and m.name in add_seen', repack)
        self.assertIn('len(vers) != 1', auto_pack)

    def test_install_reports_timeout_actionable(self):
        def boom(a, d):
            raise socket.timeout("The read operation timed out")

        with patch.object(self.hw, "update_check", lambda: {
                "ok": True, "current": "0.0.7.64", "latest": "0.0.7.65", "newer": True,
                "asset": {"name": "x.fpk", "url": "https://github.com/a/x.fpk"}}), \
             patch.object(self.hw, "_update_download", boom):
            r = self.hw.update_install()
        self.assertFalse(r["ok"])
        self.assertIn("下载超时", r["msg"])
        self.assertIn("手动下载", r["msg"])

    # ---- 安装 ----
    def test_install_runs_appcenter_cli_detached(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        calls = {}

        def fake_popen(cmd, **kw):
            calls['cmd'] = cmd
            calls['kw'] = kw
            return object()

        env_file = str(Path(self.hw.UPDATE_DIR) / 'wizard.env')
        with patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.64', 'latest': '0.0.7.65', 'newer': True,
                'asset': {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 1,
                          'url': 'https://github.com/a/x.fpk'}}), \
             patch.object(self.hw, '_update_download', lambda a, d: str(fpk)), \
             patch.object(self.hw, '_update_volume', lambda: '4'), \
             patch.object(self.hw, '_update_wizard_env', lambda: env_file), \
             patch('shutil.which', lambda name: '/usr/bin/appcenter-cli'), \
             patch('subprocess.Popen', fake_popen):
            r = self.hw.update_install()
        self.assertTrue(r['ok'], r)
        # 包装脚本以独立会话跑：install-local（带 -d 解包目录、-e 向导文件、-v 卷号）
        # → 删向导文件 → 成功则 appcenter-cli start → 写结束标记。
        self.assertEqual(calls['cmd'][0:2], ['/bin/sh', '-c'])
        script = calls['cmd'][2]
        self.assertIn('install-local -d', script)
        self.assertIn(os.path.join(self.hw.UPDATE_DIR, 'unpacked'), script)
        self.assertIn('-e', script)
        self.assertIn('-v 4', script)
        self.assertIn('wizard.env', script)
        self.assertIn('-a yes', script)
        self.assertIn("rm -f ", script)
        self.assertIn("start wocyber_S2", script)
        self.assertIn(self.hw.UPDATE_MARK_INSTALL, script)
        self.assertIn(self.hw.UPDATE_MARK_START, script)
        self.assertIn(self.hw.UPDATE_MARK_DONE, script)
        self.assertTrue(calls['kw'].get('start_new_session'))

    def test_unpack_fpk_for_install_local_and_reject_path_traversal(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'unpack.fpk')
        dest = self.hw._update_unpack(str(fpk), '0.0.7.65')
        self.assertEqual(dest, os.path.join(self.hw.UPDATE_DIR, 'unpacked'))
        for req in ('manifest', 'app.tgz', 'cmd/main'):
            self.assertTrue((Path(dest) / req).is_file(), req)
        # 旧解包目录会被覆盖，不残留旧版本文件
        (Path(dest) / 'stale').write_text('old', encoding='utf-8')
        self.hw._update_unpack(str(fpk), '0.0.7.65')
        self.assertFalse((Path(dest) / 'stale').exists())

        evil = Path(self.hw.UPDATE_DIR) / 'evil.fpk'
        with tarfile.open(evil, 'w:gz') as t:
            ti = tarfile.TarInfo('../../escape.txt')
            data = b'bad'
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        with self.assertRaises(ValueError):
            self.hw._update_unpack(str(evil), '0.0.7.65')
        self.assertFalse((Path(self.hw.UPDATE_DIR).parent / 'escape.txt').exists())

    def test_install_script_without_volume_or_env(self):
        fpk = '/tmp/updates/S2-hwctl-0.0.7.65-arm.fpk'
        script = self.hw._update_install_script(
            ['/usr/bin/appcenter-cli', 'install-local', '-d', fpk],
            ['/usr/bin/appcenter-cli', 'start', 'wocyber_S2'], '')
        self.assertIn("install-local -d %s" % fpk, script)
        self.assertNotIn(" -e ", script)
        self.assertNotIn(" -v ", script)
        self.assertNotIn("rm -f", script)
        self.assertIn("start wocyber_S2", script)

    def test_wizard_env_written_from_settings(self):
        etc = self.base / 'etc'
        etc.mkdir(exist_ok=True)
        (etc / 'settings.conf').write_text(
            '# comment\nPORT=18898\nINSTALL_BOOT_SERVICE=true\nACCESS_TOKEN=abc_123-XYZ\n',
            encoding='utf-8')
        with patch.dict(os.environ, {'S2_ETC_DIR': str(etc)}):
            p = self.hw._update_wizard_env()
        self.assertTrue(p)
        text = Path(p).read_text(encoding='utf-8')
        self.assertIn('wizard_port=18898', text)
        self.assertIn('wizard_enable_token=true', text)
        self.assertIn('wizard_token=abc_123-XYZ', text)
        self.assertIn('wizard_install_boot_service=true', text)
        # 口令缺失/不合法时不写 wizard_token，文件不存在时返回空
        with patch.dict(os.environ, {'S2_ETC_DIR': str(self.base / 'no_such_etc')}):
            self.assertEqual(self.hw._update_wizard_env(), '')

    def test_update_volume_resolves_symlinks(self):
        with patch.object(self.hw.os.path, 'realpath',
                          lambda p: '/vol1/@appcenter/wocyber_S2/server/hwctl.py'):
            self.assertEqual(self.hw._update_volume(), '1')
        with patch.object(self.hw.os.path, 'realpath', lambda p: '/var/apps/wocyber_S2/var'):
            self.assertEqual(self.hw._update_volume(), '')

    def test_download_retries_on_connection_reset(self):
        class ResetOnce:
            def __init__(self, fail):
                self.fail = fail
                self.buf = io.BytesIO(b"y" * 2048)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                if self.fail:
                    self.fail = False
                    raise ConnectionResetError(104, 'Connection reset by peer')
                return self.buf.read(n)

        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(timeout)
            return ResetOnce(len(calls) == 1)

        dst = Path(self.hw.UPDATE_DIR) / "reset.fpk"
        with patch.object(self.hw.urllib.request, "urlopen", fake_urlopen), \
             patch.object(self.hw.time, "sleep", lambda *a: None):
            got = self.hw._update_download(
                {"name": "reset.fpk", "url": "https://github.com/a/reset.fpk"},
                self.hw.UPDATE_DIR)
        self.assertEqual(got, str(dst))
        self.assertEqual(dst.read_bytes(), b"y" * 2048)
        self.assertEqual(len(calls), 2)
        self.assertIn("下载中断", self.hw._update_err_text(
            ConnectionResetError(104, 'Connection reset by peer')))
        self.assertIn("手动下载", self.hw._update_err_text(
            ConnectionResetError(104, 'Connection reset by peer')))

    def test_log_info_parses_markers(self):
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        Path(self.hw.UPDATE_LOG).write_text(
            "$ cli install-fpk x.fpk\nboom\n%s1\n%s\n" % (
                self.hw.UPDATE_MARK_INSTALL, self.hw.UPDATE_MARK_DONE),
            encoding='utf-8')
        info = self.hw.update_log_info()
        self.assertTrue(info['done'])
        self.assertEqual(info['install_rc'], 1)
        self.assertIsNone(info['start_rc'])
        self.assertIn('boom', info['log'])
        Path(self.hw.UPDATE_LOG).write_text(
            "$ cli install-fpk x.fpk\nok\n%s0\n%s0\n%s\n" % (
                self.hw.UPDATE_MARK_INSTALL, self.hw.UPDATE_MARK_START,
                self.hw.UPDATE_MARK_DONE),
            encoding='utf-8')
        info = self.hw.update_log_info()
        self.assertEqual((info['done'], info['install_rc'], info['start_rc']), (True, 0, 0))
        Path(self.hw.UPDATE_LOG).unlink()
        info = self.hw.update_log_info()
        self.assertEqual((info['done'], info['install_rc'], info['log']), (False, None, ''))

    def test_install_without_cli_keeps_file_and_reports_path(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        with patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.64', 'latest': '0.0.7.65', 'newer': True,
                'asset': {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 1,
                          'url': 'https://github.com/a/x.fpk'}}), \
             patch.object(self.hw, '_update_download', lambda a, d: str(fpk)), \
             patch('shutil.which', lambda name: None):
            r = self.hw.update_install()
        self.assertFalse(r['ok'])
        self.assertIn('appcenter-cli', r['msg'])
        self.assertEqual(r['path'], str(fpk))

    def test_install_no_newer_version_refuses(self):
        with patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.65', 'latest': '0.0.7.65', 'newer': False}):
            r = self.hw.update_install()
        self.assertFalse(r['ok'])
        self.assertIn('最新', r['msg'])

    # ---- 开关机声光特效：升级备份/恢复 ----
    def test_backup_glow_for_upgrade_writes_bak_and_marker(self):
        etc = self.base / 'etc-glow'
        etc.mkdir(exist_ok=True)
        mark = self.base / 'glow-installed'
        mark.write_text('VERSION=1.0.6\nINSTALLED=now\n', encoding='utf-8')
        with patch.dict(os.environ, {'S2_ETC_DIR': str(etc)}), \
             patch.object(self.hw, 'GLOW_INSTALLED_MARK', str(mark)):
            bak = self.hw._backup_glow_for_upgrade()
        self.assertTrue(bak)
        self.assertEqual(Path(bak).read_text(encoding='utf-8'),
                         'VERSION=1.0.6\nINSTALLED=now\n')
        # 升级会话标记必须写入，供 uninstall_callback 区分升级/真卸载
        self.assertTrue((Path(bak + '.upgrading')).exists())

    def test_backup_glow_noop_when_mark_absent(self):
        etc = self.base / 'etc-glow-none'
        etc.mkdir(exist_ok=True)
        mark = self.base / 'glow-absent'
        if mark.exists():
            mark.unlink()
        with patch.dict(os.environ, {'S2_ETC_DIR': str(etc)}), \
             patch.object(self.hw, 'GLOW_INSTALLED_MARK', str(mark)):
            self.assertEqual(self.hw._backup_glow_for_upgrade(), '')
        self.assertFalse((etc / 'glow-installed.upgrade-bak').exists())

    def test_update_install_calls_glow_backup_before_install(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        calls = {'backup': 0}

        def fake_popen(cmd, **kw):
            return object()

        env_file = str(Path(self.hw.UPDATE_DIR) / 'wizard.env')
        with patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.64', 'latest': '0.0.7.65', 'newer': True,
                'asset': {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 1,
                          'url': 'https://github.com/a/x.fpk'}}), \
             patch.object(self.hw, '_update_download', lambda a, d: str(fpk)), \
             patch.object(self.hw, '_update_volume', lambda: '4'), \
             patch.object(self.hw, '_update_wizard_env', lambda: env_file), \
             patch.object(self.hw, '_backup_glow_for_upgrade',
                          lambda: calls.__setitem__('backup', calls['backup'] + 1) or ''), \
             patch('shutil.which', lambda name: '/usr/bin/appcenter-cli'), \
             patch('subprocess.Popen', fake_popen):
            r = self.hw.update_install()
        self.assertTrue(r['ok'], r)
        self.assertEqual(calls['backup'], 1, '升级前必须调用一次 glow 备份')

    # ---- 静态契约 ----
    def test_server_routes_and_frontend_contract(self):
        srv = (ROOT / 'app/server/server.py').read_text(encoding='utf-8')
        for tok in ('"/api/update/check"', '"/api/update/install"',
                    '"/api/update/log"', 'hwctl.update_check()',
                    'hwctl.update_install()', 'hwctl.update_log_info()'):
            self.assertIn(tok, srv)
        js = (ROOT / 'app/server/public/app.js').read_text(encoding='utf-8')
        for tok in ('function checkUpdate()', 'function installUpdate()',
                    'function watchUpdate(', "'/api/update/check'", "'/api/update/install'",
                    "'/api/update/log'", 'syncAppVersion'):
            self.assertIn(tok, js)
        html = (ROOT / 'app/server/public/index.html').read_text(encoding='utf-8')
        for tok in ('id="upd-check"', 'id="upd-go"', 'id="upd-ver"', '检查更新'):
            self.assertIn(tok, html)

    def test_all_check_result_hints_not_persistent(self):
        """三个检查结果提示 + 下载升级按钮统一不常驻：4 秒后自动清空/收起。"""
        js = (ROOT / 'app/server/public/app.js').read_text(encoding='utf-8')
        # 共用清空函数，双重守卫：token 防连续检查文案相同时误清 + textContent 防别处改文案
        self.assertIn('function hideUpdMsgLater(myToken, msg, go) {', js)
        self.assertIn('var updHideToken = 0;', js)
        self.assertIn('var myToken = ++updHideToken;', js)
        self.assertIn('myToken !== updHideToken || msg.textContent !== text', js)
        self.assertIn("msg.textContent = ''; msg.className = 'upd-msg'", js)
        # 按钮只在仍是「下载并升级」待点状态时收起，不干扰升级中/失败流程
        self.assertIn("go.textContent === '下载并升级')", js)
        self.assertIn('go.hidden = true;', js)
        self.assertIn('}, 4000);', js)
        # 三个分支各显示文案后都调用了清空函数（3 次调用 + 1 次定义），且都传了 go
        self.assertEqual(js.count('hideUpdMsgLater(myToken, msg, go);'), 3)
        # 点击「下载并升级」立即作废定时器：按钮/文字保持到升级流程接管
        install_fn = js.split('async function installUpdate() {', 1)[1]
        self.assertIn('updHideToken++;', install_fn.split('askConfirm', 1)[0])
        # 三类文案仍在
        for tok in ("msg.textContent = '发现新版本 v' + r.latest",
                    "msg.textContent = (r && r.msg) || '检查更新失败'",
                    "msg.textContent = '已是最新版本（v' + r.current + '）'"):
            self.assertIn(tok, js)


if __name__ == '__main__':
    unittest.main(verbosity=2)
