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
        # 测试用 ed25519 密钥对：清单用测试私钥签，公钥写临时文件经
        # S2_UPDATE_PUBKEY 覆盖内置公钥，验证真实验签链路。
        cls.seed = bytes(range(32))
        cls.pub_hex = cls.hw.s2update_sig.ed25519.publickey(cls.seed).hex()
        cls.pub_file = base / 'test_pubkey.txt'
        cls.pub_file.write_text(cls.pub_hex + '\n', encoding='utf-8')
        cls.other_seed = bytes(range(32, 64))
        cls.other_pub = base / 'other_pubkey.txt'
        cls.other_pub.write_text(
            cls.hw.s2update_sig.ed25519.publickey(cls.other_seed).hex() + '\n',
            encoding='utf-8')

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
        self._env = patch.dict(os.environ, {
            'S2_APP_VERSION': '0.0.7.64',
            'S2_UPDATE_PUBKEY': str(self.pub_file),
        })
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
    def _make_fpk(self, path, version='0.0.7.65', bad_checksum=False,
                  payload_type='app', sign=True, tamper=None,
                  pkg_checksum=True, tamper_cmd=False):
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
        cmd = b'#!/bin/bash\nexit 0\n'
        lines = ['appname = wocyber_S2', 'version = %s' % version]
        if payload_type is not None:
            lines.append('payload_type = %s' % payload_type)
        lines.append('checksum=%s' % md5)
        if pkg_checksum:
            sys.path.insert(0, str(ROOT))
            import pkg_integrity
            digest = pkg_integrity.members_digest([
                ('app.tgz', 'f', app_bytes), ('cmd/main', 'f', cmd)])
            lines.append('pkg_checksum=%s' % digest)
        man = ('\n'.join(lines) + '\n')
        if sign:
            man = self.hw.s2update_sig.sign_manifest_text(man, self.seed)
        if tamper == 'version':
            man = man.replace('version = %s' % version, 'version = 9.9.9.9')
        if tamper_cmd:
            cmd = b'#!/bin/bash\necho pwned\n'
        with tarfile.open(path, 'w:gz') as t:
            for name, data in (('manifest', man.encode()),
                               ('app.tgz', app_bytes), ('cmd/main', cmd)):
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

    def test_verify_fpk_rejects_tampered_top_level_and_accepts_legacy(self):
        tampered = self._make_fpk(
            Path(self.hw.UPDATE_DIR) / 'tampered_cmd.fpk', tamper_cmd=True)
        ok, why = self.hw._verify_update_fpk(tampered, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('顶层文件校验', why)
        # 旧版已签名包没有 pkg_checksum 字段：保持兼容，不被新校验器拒绝。
        legacy = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'legacy.fpk',
                                pkg_checksum=False)
        self.assertEqual(self.hw._verify_update_fpk(legacy, '0.0.7.65'), (True, ''))

    def test_verify_fpk_rejects_unsigned_tampered_and_wrong_payload(self):
        unsigned = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'unsigned.fpk',
                                  sign=False)
        ok, why = self.hw._verify_update_fpk(unsigned, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('签名', why)
        tampered = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'tampered.fpk',
                                  tamper='version')
        ok, why = self.hw._verify_update_fpk(tampered, '9.9.9.9')
        self.assertFalse(ok)
        self.assertIn('签名校验失败', why)
        wrong_type = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'wrongtype.fpk',
                                    payload_type='system')
        ok, why = self.hw._verify_update_fpk(wrong_type, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('载荷类型', why)
        no_type = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'notype.fpk',
                                 payload_type=None)
        ok, why = self.hw._verify_update_fpk(no_type, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('载荷类型', why)
        # 换了公钥（非签名私钥对应的公钥）→ 验签失败
        with patch.dict(os.environ, {'S2_UPDATE_PUBKEY': str(self.other_pub)}):
            good = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'good2.fpk')
            ok, why = self.hw._verify_update_fpk(good, '0.0.7.65')
        self.assertFalse(ok)
        self.assertIn('签名校验失败', why)

    def test_verify_fpk_fail_closed_when_pubkey_missing_or_bad(self):
        good = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'good3.fpk')
        with patch.dict(os.environ, {'S2_UPDATE_PUBKEY':
                                     str(self.base / 'no_such_pubkey.txt')}):
            ok, why = self.hw._verify_update_fpk(good, '0.0.7.65')
            self.assertFalse(ok)
            self.assertIn('公钥', why)
            r = self.hw.update_check()
            self.assertFalse(r['ok'])
            self.assertIn('公钥', r['msg'])
        bad_pub = self.base / 'bad_pubkey.txt'
        bad_pub.write_text('zzzz\n', encoding='utf-8')
        with patch.dict(os.environ, {'S2_UPDATE_PUBKEY': str(bad_pub)}):
            r = self.hw.update_check()
            self.assertFalse(r['ok'])
            self.assertIn('公钥', r['msg'])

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
    def _fake_backup(self):
        d = self.base / 'fake-backup'
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
        (d / 'update_runner.py').write_text('# runner\n', encoding='utf-8')
        return str(d)

    def _install_patches(self, fpk, backup_dir, env_file='', volume='4'):
        calls = {}

        def fake_launch(job_path, log_path, runner_path):
            calls['launch_args'] = (job_path, log_path, runner_path)
            calls['launch'] = {'mode': 'systemd-run', 'unit': 's2-update-test'}
            return calls['launch']

        patches = [
            patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.64', 'latest': '0.0.7.65', 'newer': True,
                'asset': {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 1,
                          'url': 'https://github.com/a/x.fpk'}}),
            patch.object(self.hw, '_update_download', lambda a, d: str(fpk)),
            patch.object(self.hw, '_update_volume', lambda: volume),
            patch.object(self.hw, '_update_wizard_env', lambda: env_file),
            patch.object(self.hw, '_backup_for_upgrade', lambda to='': backup_dir),
            patch.object(self.hw, '_update_launch', fake_launch),
            patch('shutil.which', lambda name: '/usr/bin/appcenter-cli'),
        ]
        return patches, calls

    def test_install_runs_runner_with_install_local_job(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        backup = self._fake_backup()
        env_file = str(Path(self.hw.UPDATE_DIR) / 'wizard.env')
        Path(env_file).write_text('wizard_port=18899\n', encoding='utf-8')
        patches, calls = self._install_patches(fpk, backup, env_file=env_file)
        for p in patches:
            p.start()
        try:
            r = self.hw.update_install()
        finally:
            for p in patches:
                p.stop()
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['launch']['mode'], 'systemd-run')
        # 作业文件写全：install-local（-d 解包目录 / -e 向导 / -v 卷号 / -a yes）、
        # start 命令、备份目录、结果与日志路径、收尾标记路径。
        job_path = Path(self.hw.UPDATE_DIR) / self.hw.UPDATE_JOB_NAME
        job = json.loads(job_path.read_text(encoding='utf-8'))
        cmd = job['cmd']
        self.assertEqual(cmd[0], '/usr/bin/appcenter-cli')
        self.assertIn('install-local', cmd)
        self.assertIn(os.path.join(self.hw.UPDATE_DIR, 'unpacked'), cmd)
        self.assertIn('-e', cmd)
        self.assertIn(env_file, cmd)
        self.assertIn('-v', cmd)
        self.assertEqual(cmd[cmd.index('-v') + 1], '4')
        self.assertIn('-a', cmd)
        self.assertEqual(cmd[cmd.index('-a') + 1], 'yes')
        self.assertEqual(job['start_cmd'][1:], ['start', 'wocyber_S2'])
        self.assertEqual(job['backup_dir'], backup)
        self.assertEqual(job['to_version'], '0.0.7.65')
        self.assertEqual(job['from_version'], '0.0.7.64')
        self.assertTrue(job['result_path'].endswith(self.hw.UPDATE_RESULT_NAME))
        self.assertTrue(job['post_pending'].endswith(self.hw.UPDATE_POST_PENDING_NAME))
        # 收尾标记 post-pending.json 与作业同时落盘
        pp = Path(self.hw.UPDATE_DIR) / self.hw.UPDATE_POST_PENDING_NAME
        pending = json.loads(pp.read_text(encoding='utf-8'))
        self.assertEqual(pending['version'], '0.0.7.65')
        self.assertEqual(pending['stage'], os.path.join(self.hw.UPDATE_DIR, 'unpacked'))
        # 执行器来自备份目录（应用目录升级期间会被卸载清空）
        self.assertEqual(calls['launch_args'][0], str(job_path))
        self.assertTrue(calls['launch_args'][2].endswith('update_runner.py'))
        self.assertEqual(calls['launch_args'][2], os.path.join(backup, 'update_runner.py'))

    def test_launch_failure_cleans_pending_and_credentials(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        backup = self._fake_backup()
        env_file = str(Path(self.hw.UPDATE_DIR) / 'wizard.env')
        Path(env_file).write_text('wizard_port=18899\n', encoding='utf-8')
        patches, _calls = self._install_patches(fpk, backup, env_file=env_file)
        for p in patches:
            p.start()
        launch_fail = patch.object(self.hw, '_update_launch',
                                   side_effect=RuntimeError('boom'))
        launch_fail.start()
        try:
            r = self.hw.update_install()
        finally:
            launch_fail.stop()
            for p in reversed(patches):
                p.stop()
        self.assertFalse(r['ok'])
        self.assertIn('启动安装失败', r['msg'])
        for rel in (self.hw.UPDATE_POST_PENDING_NAME, self.hw.UPDATE_JOB_NAME,
                    self.hw.UPDATE_RESULT_NAME, 'wizard.env'):
            self.assertFalse((Path(self.hw.UPDATE_DIR) / rel).exists(), rel)

    def test_install_without_volume_or_env_omits_flags(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        backup = self._fake_backup()
        patches, _calls = self._install_patches(fpk, backup, env_file='', volume='')
        for p in patches:
            p.start()
        try:
            r = self.hw.update_install()
        finally:
            for p in patches:
                p.stop()
        self.assertTrue(r['ok'], r)
        job = json.loads((Path(self.hw.UPDATE_DIR) / self.hw.UPDATE_JOB_NAME)
                         .read_text(encoding='utf-8'))
        self.assertNotIn('-e', job['cmd'])
        self.assertNotIn('-v', job['cmd'])
        self.assertEqual(job['env_path'], '')

    def test_install_cancelled_when_backup_fails(self):
        fpk = self._make_fpk(Path(self.hw.UPDATE_DIR) / 'S2-hwctl-0.0.7.65-arm.fpk')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        with patch.object(self.hw, 'update_check', lambda: {
                'ok': True, 'current': '0.0.7.64', 'latest': '0.0.7.65', 'newer': True,
                'asset': {'name': 'S2-hwctl-0.0.7.65-arm.fpk', 'size': 1,
                          'url': 'https://github.com/a/x.fpk'}}), \
             patch.object(self.hw, '_update_download', lambda a, d: str(fpk)), \
             patch.object(self.hw, '_update_unpack',
                          lambda p, v: os.path.join(self.hw.UPDATE_DIR, 'unpacked')), \
             patch.object(self.hw, '_backup_glow_for_upgrade', lambda: ''), \
             patch.object(self.hw, '_backup_for_upgrade', lambda to='': ''), \
             patch('shutil.which', lambda name: '/usr/bin/appcenter-cli'):
            r = self.hw.update_install()
        self.assertFalse(r['ok'])
        self.assertIn('备份失败', r['msg'])
        self.assertFalse((Path(self.hw.UPDATE_DIR) / self.hw.UPDATE_JOB_NAME).exists())

    def test_update_launch_prefers_systemd_run_then_falls_back_to_popen(self):
        job_path = str(Path(self.hw.UPDATE_DIR) / 'job.json')
        log_path = str(Path(self.hw.UPDATE_DIR) / 'install.log')
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        seen = {}

        def fake_run(cmd, **kw):
            seen['cmd'] = cmd
            return types.SimpleNamespace(returncode=0)

        real_isdir = self.hw.os.path.isdir

        def fake_isdir(p):
            return True if p == '/run/systemd/system' else real_isdir(p)

        with patch.object(self.hw.os.path, 'isdir', fake_isdir), \
             patch('shutil.which', lambda n: '/usr/bin/systemd-run' if n == 'systemd-run'
                   else '/usr/bin/python3'), \
             patch.object(self.hw.subprocess, 'run', fake_run):
            launch = self.hw._update_launch(job_path, log_path, '/tmp/runner.py')
        self.assertEqual(launch['mode'], 'systemd-run')
        self.assertTrue(launch['unit'].startswith('s2-update-'))
        self.assertIn('--unit=' + launch['unit'], seen['cmd'])
        self.assertIn('--collect', seen['cmd'])
        self.assertIn('--no-block', seen['cmd'])
        self.assertIn('Type=oneshot', ' '.join(seen['cmd']))
        self.assertIn('/tmp/runner.py', seen['cmd'])
        self.assertEqual(seen['cmd'][-2:], ['--job', job_path])

        def boom_run(*a, **kw):
            raise OSError('systemd-run missing')

        popen_calls = {}

        def fake_popen(cmd, **kw):
            popen_calls['cmd'] = cmd
            popen_calls['kw'] = kw
            return object()

        with patch.object(self.hw.os.path, 'isdir', fake_isdir), \
             patch('shutil.which', lambda n: '/usr/bin/systemd-run' if n == 'systemd-run'
                   else '/usr/bin/python3'), \
             patch.object(self.hw.subprocess, 'run', boom_run), \
             patch.object(self.hw.subprocess, 'Popen', fake_popen):
            launch = self.hw._update_launch(job_path, log_path, '/tmp/runner.py')
        self.assertEqual(launch['mode'], 'popen')
        self.assertEqual(popen_calls['cmd'][-2:], ['--job', job_path])
        self.assertTrue(popen_calls['kw'].get('start_new_session'))

    def test_backup_for_upgrade_copies_app_etc_and_system_files(self):
        app_root = self.base / 'approot'
        etc = self.base / 'etc-bak'
        for d in (app_root / 'server', app_root / 'cmd', app_root / 'var',
                  etc):
            d.mkdir(parents=True, exist_ok=True)
        (app_root / 'server' / 'hwctl.py').write_text('new', encoding='utf-8')
        (app_root / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        (app_root / 'manifest').write_text('version = 0.0.7.64\n', encoding='utf-8')
        (app_root / 'var' / 'data.txt').write_text('keep out', encoding='utf-8')
        (app_root / '__pycache__').mkdir(exist_ok=True)
        (app_root / '__pycache__' / 'x.pyc').write_bytes(b'x')
        (etc / 'settings.conf').write_text('PORT=18899\n', encoding='utf-8')
        (etc / 'upgrade-backup').mkdir(exist_ok=True)
        sys_file = self.base / 's2hw-daemon'
        sys_file.write_text('bin', encoding='utf-8')
        glow = self.base / 'glow-installed'
        glow.write_text('VERSION=2.0.0\n', encoding='utf-8')
        with patch.dict(os.environ, {'S2_ETC_DIR': str(etc),
                                     'S2_APP_DEST': str(app_root)}), \
             patch.object(self.hw, 'GLOW_INSTALLED_MARK', str(glow)), \
             patch.object(self.hw, 'SYSTEM_BACKUP_FILES', (str(sys_file),)):
            backup = self.hw._backup_for_upgrade('0.0.7.65')
        self.assertTrue(backup)
        b = Path(backup)
        self.assertEqual((b / 'app' / 'server' / 'hwctl.py').read_text(encoding='utf-8'), 'new')
        self.assertTrue((b / 'app' / 'cmd' / 'main').is_file())
        self.assertTrue((b / 'manifest').is_file())
        self.assertFalse((b / 'app' / 'var').exists())
        self.assertFalse((b / 'app' / '__pycache__').exists())
        self.assertEqual((b / 'etc' / 'settings.conf').read_text(encoding='utf-8'),
                         'PORT=18899\n')
        self.assertFalse((b / 'etc' / 'upgrade-backup').exists())
        meta = json.loads((b / 'meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['from_version'], '0.0.7.64')
        self.assertEqual(meta['to_version'], '0.0.7.65')
        self.assertEqual(meta['app_root'], os.path.realpath(str(app_root)))
        self.assertEqual(len(meta['system_files']), 2)
        self.assertTrue((b / 'update_runner.py').is_file())

    def test_system_backup_includes_shared_temp_module(self):
        # 0.0.7.77：daemon 依赖的单文件模块必须进入回滚备份，
        # 否则从 0.0.7.77 升级失败时会把新模块留下、旧 daemon 读不到旧策略。
        self.assertIn('/usr/local/lib/s2hwctl/hw_temp.py',
                      self.hw.SYSTEM_BACKUP_FILES)

    def test_backup_supports_split_app_and_pkg_layout(self):
        content = self.base / 'vol' / 'appcenter' / 'wocyber_S2'
        pkg = self.base / 'var' / 'apps' / 'wocyber_S2'
        etc = self.base / 'etc-split'
        (content / 'server').mkdir(parents=True)
        (content / 'config').mkdir()
        (pkg / 'cmd').mkdir(parents=True)
        (pkg / 'wizard').mkdir()
        (pkg / 'config').mkdir()
        etc.mkdir()
        (content / 'server' / 'server.py').write_text('# new\n', encoding='utf-8')
        (content / 'server' / 's2post.py').write_text('# new\n', encoding='utf-8')
        (content / 'config' / 'privilege').write_text('run-as: root\n', encoding='utf-8')
        (pkg / 'manifest').write_text('version = 0.0.7.75\n', encoding='utf-8')
        (pkg / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        (pkg / 'wizard' / 'install').write_text('#!/bin/sh\n', encoding='utf-8')
        (pkg / 'config' / 'resource').write_text('data-share\n', encoding='utf-8')
        (etc / 'settings.conf').write_text('PORT=18899\n', encoding='utf-8')
        with patch.dict(os.environ, {
                'S2_ETC_DIR': str(etc),
                'S2_APP_DEST': str(content),
                'S2_APP_CMD': str(pkg / 'cmd' / 'main')}), \
             patch.object(self.hw, 'GLOW_INSTALLED_MARK', str(self.base / 'nope')), \
             patch.object(self.hw, 'SYSTEM_BACKUP_FILES', ()):
            backup = self.hw._backup_for_upgrade('0.0.7.76')
        self.assertTrue(backup)
        b = Path(backup)
        self.assertEqual((b / 'app' / 'server' / 'server.py').read_text(encoding='utf-8'),
                         '# new\n')
        self.assertTrue((b / 'app' / 'config' / 'privilege').is_file())
        self.assertFalse((b / 'app' / 'manifest').exists(),
                         'manifest 在包根目录，不在应用内容目录')
        self.assertTrue((b / 'manifest').is_file())
        self.assertTrue((b / 'cmd' / 'main').is_file())
        self.assertTrue((b / 'wizard' / 'install').is_file())
        self.assertTrue((b / 'config' / 'resource').is_file())
        meta = json.loads((b / 'meta.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['app_root'], os.path.realpath(str(content)))
        self.assertEqual(meta['pkg_root'], os.path.realpath(str(pkg)))

    def test_backup_for_upgrade_fails_cleanly_without_app_root(self):
        etc = self.base / 'etc-bak-none'
        etc.mkdir(exist_ok=True)
        with patch.dict(os.environ, {'S2_ETC_DIR': str(etc),
                                     'S2_APP_DEST': str(self.base / 'missing-app')}), \
             patch.object(self.hw, '_update_app_root', lambda: ''):
            self.assertEqual(self.hw._backup_for_upgrade('0.0.7.65'), '')
        self.assertFalse((etc / 'upgrade-backup').exists())

    def test_install_result_is_read_by_update_log_info(self):
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        Path(self.hw.UPDATE_LOG).write_text('boom\n', encoding='utf-8')
        result = {
            'ok': False, 'done': True, 'install_rc': 1, 'start_rc': None,
            'timed_out': False, 'rolled_back': True,
            'rollback_msg': '已从备份恢复旧版并重新启动', 'error': '安装命令退出码 1',
        }
        (Path(self.hw.UPDATE_DIR) / self.hw.UPDATE_RESULT_NAME).write_text(
            json.dumps(result, ensure_ascii=False), encoding='utf-8')
        info = self.hw.update_log_info()
        self.assertTrue(info['done'])
        self.assertEqual(info['install_rc'], 1)
        self.assertTrue(info['rolled_back'])
        self.assertIn('恢复旧版', info['rollback_msg'])
        self.assertIn('退出码 1', info['error'])
        self.assertEqual(info['result']['ok'], False)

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
        os.makedirs(self.hw.UPDATE_DIR, exist_ok=True)
        backup = self._fake_backup()
        calls = {'backup': 0, 'order': []}

        def glow_backup():
            calls['backup'] += 1
            calls['order'].append('glow')
            return ''

        def full_backup(to=''):
            calls['order'].append('full')
            return backup

        patches, _c = self._install_patches(fpk, backup)
        patches = [p for p in patches
                   if p.attribute != '_backup_for_upgrade']
        with patch.object(self.hw, '_backup_glow_for_upgrade', glow_backup), \
             patch.object(self.hw, '_backup_for_upgrade', full_backup):
            for p in patches:
                p.start()
            try:
                r = self.hw.update_install()
            finally:
                for p in patches:
                    p.stop()
        self.assertTrue(r['ok'], r)
        self.assertEqual(calls['backup'], 1, '升级前必须调用一次 glow 备份')
        self.assertEqual(calls['order'], ['glow', 'full'],
                         '必须先备份 glow 标记再备份整个应用目录')

    def test_s2post_runs_on_startup_when_post_pending_exists(self):
        srv = (ROOT / 'app/server/server.py').read_text(encoding='utf-8')
        self.assertIn('import s2post', srv)
        self.assertIn('UPDATE_POST_PENDING_NAME', srv)
        self.assertIn('s2post.run_pending()', srv)
        self.assertIn('rolled_back', srv)
        self.assertIn('rollback_msg', srv)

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


    def test_update_dir_uses_real_path_across_symlink(self):
        """升级目录必须在软链真实路径：install-local 卸载会删掉 /var/apps/<app> 软链。"""
        base = self.base / 'symlink_case'
        real = base / 'realvar'
        link = base / 'linkvar'
        real.mkdir(parents=True)
        os.symlink(real, link)
        env = {
            'S2_VAR_DIR': str(link),
            'S2_MOD_STATE': str(base / 'mods'),
            'S2_CARDS_STATE': str(base / 'cards' / 'active.json'),
            'S2_APP_VERSION': '0.0.7.80',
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
                'hwctl_symlink_test', ROOT / 'app/server/hwctl.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        self.assertEqual(os.path.realpath(mod.UPDATE_DIR),
                         os.path.realpath(str(real / 'updates')))
        self.assertTrue(
            mod.UPDATE_DIR.startswith(os.path.realpath(str(real))),
            mod.UPDATE_DIR)


if __name__ == '__main__':
    unittest.main(verbosity=2)
