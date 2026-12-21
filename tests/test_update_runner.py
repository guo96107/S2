"""P0-3 / P1-5：独立升级执行器（超时、结果文件、失败自动回滚）。"""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / 's2hwctl' / 'app' / 'server' / 's2update_runner.py'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = load('s2update_runner_test', RUNNER)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.log = self.base / 'install.log'
        self.result = self.base / 'install-result.json'
        self.py = sys.executable

    def tearDown(self):
        self.tmp.cleanup()

    def _job(self, cmd, start_cmd=None, **kw):
        job = {
            'cmd': cmd,
            'start_cmd': start_cmd if start_cmd is not None else [self.py, '-c', 'pass'],
            'timeout': 30,
            'result_path': str(self.result),
            'log_path': str(self.log),
            'from_version': '0.0.7.75',
            'to_version': '0.0.7.76',
        }
        job.update(kw)
        return job

    def _run(self, job):
        r = self.r.Runner(job, str(self.base / 'update-job.json'))
        return r.run()

    def test_success_writes_markers_result_and_removes_env(self):
        env = self.base / 'wizard.env'
        env.write_text('wizard_port=18899\n', encoding='utf-8')
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        job = self._job(
            [self.py, '-c', 'print("install-ok")'],
            [self.py, '-c', 'print("start-ok")'],
            env_path=str(env), post_pending=str(pending))
        res = self._run(job)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['install_rc'], 0)
        self.assertEqual(res['start_rc'], 0)
        self.assertFalse(res['rolled_back'])
        log = self.log.read_text(encoding='utf-8')
        self.assertIn('install-ok', log)
        self.assertIn('start-ok', log)
        self.assertIn(self.r.MARK_INSTALL + '0', log)
        self.assertIn(self.r.MARK_START + '0', log)
        self.assertIn(self.r.MARK_DONE, log)
        self.assertFalse(env.exists(), '向导文件含口令，执行完必须删除')
        self.assertTrue(pending.exists(), '成功时保留 post-pending 交给新代码收尾')
        on_disk = json.loads(self.result.read_text(encoding='utf-8'))
        self.assertTrue(on_disk['ok'])
        self.assertEqual(on_disk['to_version'], '0.0.7.76')

    def test_failure_without_backup_still_writes_result(self):
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        job = self._job([self.py, '-c', 'import sys; sys.exit(7)'],
                        post_pending=str(pending))
        res = self._run(job)
        self.assertFalse(res['ok'])
        self.assertEqual(res['install_rc'], 7)
        self.assertTrue(res['rollback_attempted'])
        self.assertFalse(res['rolled_back'])
        self.assertIn('没有可用的升级前备份', res['rollback_msg'])
        self.assertFalse(pending.exists(), '失败后要清掉收尾标记')
        log = self.log.read_text(encoding='utf-8')
        self.assertIn(self.r.MARK_INSTALL + '7', log)
        self.assertNotIn(self.r.MARK_START, log)
        self.assertIn(self.r.MARK_DONE, log)

    def test_timeout_kills_process_and_reports(self):
        r = self.r.Runner(self._job([]), str(self.base / 'job.json'))
        rc, timed_out = r.run_cmd(
            [self.py, '-c', 'import time; time.sleep(10)'], timeout=1)
        self.assertTrue(timed_out)
        self.assertEqual(rc, 124)
        self.assertIn('命令执行超时', self.log.read_text(encoding='utf-8'))

    def _make_backup(self, with_cmd=True):
        app_root = self.base / 'app'
        etc_dir = self.base / 'etc'
        backup = self.base / 'upgrade-backup'
        for d in (app_root / 'server', app_root / 'cmd', app_root / 'var',
                  etc_dir, backup / 'app' / 'server', backup / 'app' / 'cmd',
                  backup / 'etc', backup / 'cmd', backup / 'system'):
            d.mkdir(parents=True, exist_ok=True)
        (app_root / 'server' / 'old.py').write_text('old', encoding='utf-8')
        (app_root / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        (app_root / 'var' / 'keep.txt').write_text('keep', encoding='utf-8')
        (app_root / 'manifest').write_text('version = 0.0.7.75\n', encoding='utf-8')
        (etc_dir / 'settings.conf').write_text('PORT=18899\n', encoding='utf-8')
        # 备份内容
        (backup / 'app' / 'server' / 'old.py').write_text('old', encoding='utf-8')
        (backup / 'app' / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        (backup / 'app' / 'manifest').write_text(
            'appname = wocyber_S2\nversion = 0.0.7.75\npayload_type = app\n'
            'checksum=old\nsig_alg=ed25519\nsig=' + '0' * 128 + '\n',
            encoding='utf-8')
        (backup / 'manifest').write_text(
            'appname = wocyber_S2\nversion = 0.0.7.75\npayload_type = app\n'
            'checksum=old\nsig_alg=ed25519\nsig=' + '0' * 128 + '\n',
            encoding='utf-8')
        (backup / 'etc' / 'settings.conf').write_text('PORT=18899\n', encoding='utf-8')
        if with_cmd:
            (backup / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        sys_file = self.base / 's2hw-daemon'
        sys_file.write_text('old-daemon', encoding='utf-8')
        (backup / 'system' / '0').write_text('old-daemon', encoding='utf-8')
        meta = {
            'from_version': '0.0.7.75',
            'to_version': '0.0.7.76',
            'app_root': str(app_root),
            'etc_dir': str(etc_dir),
            'var_dir': str(self.base / 'var'),
            'system_files': [{'orig': str(sys_file), 'rel': 'system/0'}],
        }
        (backup / 'meta.json').write_text(json.dumps(meta), encoding='utf-8')
        return app_root, etc_dir, backup, sys_file

    def test_failure_restores_backup_and_restarts_old(self):
        app_root, etc_dir, backup, sys_file = self._make_backup()
        # 模拟升级中途把应用目录换成了新版 / 删掉旧文件 / 改了配置和系统文件
        (app_root / 'server' / 'old.py').unlink()
        (app_root / 'server' / 'new.py').write_text('new', encoding='utf-8')
        (etc_dir / 'settings.conf').write_text('PORT=18898\n', encoding='utf-8')
        sys_file.write_text('new-daemon', encoding='utf-8')
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        job = self._job(
            [self.py, '-c', 'import sys; sys.exit(3)'],
            [self.py, '-c', 'pass'],
            backup_dir=str(backup), post_pending=str(pending))
        with patch.object(self.r.Runner, '_reload_systemd',
                          staticmethod(lambda: None)):
            res = self._run(job)
        self.assertFalse(res['ok'])
        self.assertTrue(res['rolled_back'], res)
        self.assertEqual(res['rollback_method'], 'restore+start')
        self.assertIsNone(res['start_rc'], '安装阶段失败时没跑启动命令，由回滚重启旧版')
        self.assertTrue((app_root / 'server' / 'old.py').is_file())
        self.assertFalse((app_root / 'server' / 'new.py').exists())
        self.assertEqual((app_root / 'var' / 'keep.txt').read_text(encoding='utf-8'),
                         'keep')
        self.assertEqual((etc_dir / 'settings.conf').read_text(encoding='utf-8'),
                         'PORT=18899\n')
        self.assertEqual(sys_file.read_text(encoding='utf-8'), 'old-daemon')
        self.assertFalse(pending.exists())
        log = self.log.read_text(encoding='utf-8')
        self.assertIn('已从备份恢复旧版并重新启动', log)
        on_disk = json.loads(self.result.read_text(encoding='utf-8'))
        self.assertTrue(on_disk['rolled_back'])
        self.assertEqual(on_disk['rollback_method'], 'restore+start')

    def test_rollback_falls_back_to_install_local_with_rebuilt_pkg(self):
        _app, _etc, backup, _sys = self._make_backup()
        meta = json.loads((backup / 'meta.json').read_text(encoding='utf-8'))
        r = self.r.Runner(self._job([]), str(self.base / 'job.json'))
        r.backup_dir = str(backup)
        pkg, why = r._build_rollback_pkg(meta)
        self.assertTrue(pkg, why)
        app_bytes = (Path(pkg) / 'app.tgz').read_bytes()
        with tarfile.open(fileobj=io.BytesIO(app_bytes), mode='r:gz') as t:
            names = set(t.getnames())
        self.assertIn('server/old.py', names)
        self.assertNotIn('cmd/main', names)
        self.assertNotIn('manifest', names, 'manifest 是 FPK 顶层成员，不进 app.tgz')
        man = (Path(pkg) / 'manifest').read_text(encoding='utf-8')
        self.assertNotIn('sig=', man)
        self.assertNotIn('sig_alg=', man)
        self.assertIn('checksum=' + hashlib.md5(app_bytes).hexdigest(), man)
        self.assertTrue((Path(pkg) / 'cmd' / 'main').is_file())

        # 直接恢复失败 → 走 install-local 重装旧版
        calls = []

        def fake_run_cmd(self, cmd, timeout):
            calls.append(cmd)
            return 0, False

        env = self.base / 'wizard.env'
        env.write_text('wizard_port=18899\n', encoding='utf-8')
        job = self._job([], backup_dir=str(backup),
                        env_path=str(env), volume='4',
                        cli='/usr/bin/appcenter-cli')
        r2 = self.r.Runner(job, str(self.base / 'job.json'))
        with patch.object(self.r.Runner, '_restore_app_tree',
                          lambda self, meta: (False, 'boom')), \
             patch.object(self.r.Runner, '_start_old', lambda self: 0), \
             patch.object(self.r.Runner, 'run_cmd', fake_run_cmd):
            ok = r2.rollback()
        self.assertTrue(ok)
        self.assertEqual(r2.rollback_method, 'install-local')
        self.assertTrue(any('install-local' in c for c in calls))
        install_cmd = [c for c in calls if 'install-local' in c][0]
        self.assertIn('-d', install_cmd)
        self.assertIn('-e', install_cmd)
        self.assertIn('-v', install_cmd)
        self.assertIn('4', install_cmd)
        self.assertIn('-a', install_cmd)
        self.assertIn('yes', install_cmd)

    def test_restore_handles_split_pkg_root_and_keeps_config_in_rollback_pkg(self):
        content = self.base / 'content'
        pkg = self.base / 'pkgroot'
        backup = self.base / 'upgrade-backup'
        (content / 'server').mkdir(parents=True)
        (content / 'config').mkdir()
        (pkg / 'cmd').mkdir(parents=True)
        (pkg / 'wizard').mkdir()
        (pkg / 'config').mkdir()
        (backup / 'app' / 'server').mkdir(parents=True)
        (backup / 'app' / 'config').mkdir()
        (backup / 'cmd').mkdir(parents=True)
        (backup / 'wizard').mkdir()
        (backup / 'config').mkdir()
        (backup / 'etc').mkdir()
        # 升级后：内容目录换成新版，包根目录顶层文件也换掉
        (content / 'server' / 'new.py').write_text('new', encoding='utf-8')
        (pkg / 'manifest').write_text('version = 0.0.7.76\n', encoding='utf-8')
        (pkg / 'cmd' / 'main').write_text('#!/bin/sh\necho new\n', encoding='utf-8')
        (pkg / 'wizard' / 'install').write_text('#!/bin/sh\necho new\n', encoding='utf-8')
        (pkg / 'config' / 'resource').write_text('new\n', encoding='utf-8')
        # 备份内容
        (backup / 'app' / 'server' / 'old.py').write_text('old', encoding='utf-8')
        (backup / 'app' / 'config' / 'privilege').write_text('run-as: root\n', encoding='utf-8')
        (backup / 'manifest').write_text(
            'appname = wocyber_S2\nversion = 0.0.7.75\npayload_type = app\n'
            'checksum=old\nsig_alg=ed25519\nsig=' + '0' * 128 + '\n',
            encoding='utf-8')
        (backup / 'cmd' / 'main').write_text('#!/bin/sh\necho old\n', encoding='utf-8')
        (backup / 'wizard' / 'install').write_text('#!/bin/sh\necho old\n', encoding='utf-8')
        (backup / 'config' / 'resource').write_text('old\n', encoding='utf-8')
        meta = {
            'from_version': '0.0.7.75', 'to_version': '0.0.7.76',
            'app_root': str(content), 'pkg_root': str(pkg),
            'etc_dir': str(self.base / 'etc'), 'var_dir': str(self.base / 'var'),
            'system_files': [],
        }
        (backup / 'meta.json').write_text(json.dumps(meta), encoding='utf-8')
        r = self.r.Runner(self._job([]), str(self.base / 'job.json'))
        r.backup_dir = str(backup)
        ok, why = r._restore_app_tree(meta)
        self.assertTrue(ok, why)
        self.assertTrue((content / 'server' / 'old.py').is_file())
        self.assertFalse((content / 'server' / 'new.py').exists())
        self.assertEqual((pkg / 'manifest').read_text(encoding='utf-8'),
                         (backup / 'manifest').read_text(encoding='utf-8'))
        self.assertIn('echo old', (pkg / 'cmd' / 'main').read_text(encoding='utf-8'))
        self.assertIn('echo old', (pkg / 'wizard' / 'install').read_text(encoding='utf-8'))
        self.assertEqual((pkg / 'config' / 'resource').read_text(encoding='utf-8'), 'old\n')
        # 重建旧版包时 app.tgz 必须带上内容目录的 config/
        pkg_dir, why2 = r._build_rollback_pkg(meta)
        self.assertTrue(pkg_dir, why2)
        app_bytes = (Path(pkg_dir) / 'app.tgz').read_bytes()
        with tarfile.open(fileobj=io.BytesIO(app_bytes), mode='r:gz') as tf:
            names = set(tf.getnames())
        self.assertIn('config/privilege', names)
        self.assertIn('server/old.py', names)
        self.assertNotIn('manifest', names)

    def test_start_failure_also_rolls_back_and_restarts_old(self):
        app_root, _etc, backup, _sys = self._make_backup()
        # 模拟新版已装上：旧文件被替换
        (app_root / 'server' / 'old.py').unlink()
        (app_root / 'server' / 'new.py').write_text('new', encoding='utf-8')
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        flag = self.base / 'start-called.txt'
        starter = (
            'import pathlib, sys; p = pathlib.Path(%r); '
            'n = int(p.read_text()) if p.exists() else 0; '
            'p.write_text(str(n + 1)); sys.exit(2 if n < 2 else 0)' % str(flag))
        job = self._job(
            [self.py, '-c', 'pass'],
            [self.py, '-c', starter],
            backup_dir=str(backup), post_pending=str(pending))
        with patch.object(self.r.Runner, '_reload_systemd',
                          staticmethod(lambda: None)):
            res = self._run(job)
        self.assertFalse(res['ok'])
        self.assertEqual(res['install_rc'], 0)
        self.assertEqual(res['start_rc'], 2)
        self.assertTrue(res['rolled_back'], res)
        self.assertEqual(res['rollback_method'], 'restore+start')
        self.assertTrue((app_root / 'server' / 'old.py').is_file())
        self.assertFalse((app_root / 'server' / 'new.py').exists())
        self.assertFalse(pending.exists())
        self.assertIn('应用启动失败', res['error'])

    def test_install_rc0_but_version_mismatch_counts_as_failure(self):
        """真机实测 install-local 失败也返回 0：必须核对安装版本，不能只看退出码。"""
        app_root, _etc, backup, _sys = self._make_backup()
        # 安装后仍是旧版 0.0.7.75（manifest 未变成 to_version），模拟卸载后安装失败
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        job = self._job(
            [self.py, '-c', 'print("fake-install-rc0")'],
            [self.py, '-c', 'print("fake-start-rc0")'],
            backup_dir=str(backup), post_pending=str(pending),
            pkg_root=str(app_root), app_root=str(app_root))
        with patch.object(self.r.Runner, '_reload_systemd',
                          staticmethod(lambda: None)):
            res = self._run(job)
        self.assertFalse(res['ok'])
        self.assertEqual(res['install_rc'], 1)
        self.assertIn('安装校验失败', res['error'])
        self.assertIn('0.0.7.76', res['error'])
        self.assertTrue(res['rollback_attempted'])
        self.assertNotIn(self.r.MARK_START, self.log.read_text(encoding='utf-8'),
                         '安装校验失败后不应再执行启动命令')

    def test_start_status_not_running_rolls_back(self):
        """appcenter-cli start 对未安装应用也返回 0，必须核对 status=running。"""
        app_root, _etc, backup, _sys = self._make_backup()
        (app_root / 'manifest').write_text('version = 0.0.7.76\n', encoding='utf-8')
        pending = self.base / 'post-pending.json'
        pending.write_text('{}', encoding='utf-8')
        job = self._job(
            [self.py, '-c', 'pass'], [self.py, '-c', 'pass'],
            backup_dir=str(backup), post_pending=str(pending),
            pkg_root=str(app_root), app_root=str(app_root))
        with patch.object(self.r.Runner, '_reload_systemd',
                          staticmethod(lambda: None)), \
             patch.object(self.r.Runner, '_cli_out',
                          lambda self, args, timeout=30: 'noinstall'):
            res = self._run(job)
        self.assertFalse(res['ok'])
        self.assertEqual(res['start_rc'], 1)
        self.assertIn('应用启动失败', res['error'])
        self.assertTrue(res['rolled_back'], res)

    def test_restore_recreates_pkg_links_removed_by_uninstall(self):
        """卸载会删掉 /var/apps/<app> 的 etc/var/target 软链，回滚必须补回。"""
        content = self.base / 'content'
        pkg = self.base / 'pkgroot'
        etc_real = self.base / 'etc_real'
        var_real = self.base / 'var_real'
        backup = self.base / 'upgrade-backup'
        for d in (content / 'server', pkg / 'cmd', backup / 'app' / 'server',
                  backup / 'cmd', backup / 'etc', etc_real, var_real):
            d.mkdir(parents=True, exist_ok=True)
        (content / 'server' / 'old.py').write_text('old', encoding='utf-8')
        (backup / 'app' / 'server' / 'old.py').write_text('old', encoding='utf-8')
        (backup / 'manifest').write_text(
            'appname = wocyber_S2\nversion = 0.0.7.75\npayload_type = app\n'
            'checksum=old\nsig_alg=ed25519\nsig=' + '0' * 128 + '\n',
            encoding='utf-8')
        (backup / 'cmd' / 'main').write_text('#!/bin/sh\necho old\n', encoding='utf-8')
        (etc_real / 'settings.conf').write_text('PORT=18899\n', encoding='utf-8')
        # 模拟卸载后残留：pkg_root 下 etc/var/target 软链都没了，var 留下一个空目录
        (pkg / 'var').mkdir(exist_ok=True)
        meta = {
            'from_version': '0.0.7.75', 'to_version': '0.0.7.76',
            'app_root': str(content), 'pkg_root': str(pkg),
            'etc_dir': str(etc_real), 'var_dir': str(var_real),
            'pkg_links': {'etc': str(etc_real), 'var': str(var_real),
                          'target': str(content)},
            'system_files': [],
        }
        r = self.r.Runner(self._job([]), str(self.base / 'job.json'))
        r.backup_dir = str(backup)
        ok, why = r._restore_app_tree(meta)
        self.assertTrue(ok, why)
        self.assertEqual(os.path.realpath(pkg / 'etc'), os.path.realpath(etc_real))
        self.assertEqual(os.path.realpath(pkg / 'var'), os.path.realpath(var_real))
        self.assertEqual(os.path.realpath(pkg / 'target'), os.path.realpath(content))
        self.assertTrue((pkg / 'etc' / 'settings.conf').is_file())

    def test_run_job_handles_runner_exception(self):
        job_path = self.base / 'bad-job.json'
        job_path.write_text(json.dumps({
            'cmd': [self.py, '-c', 'pass'],
            'start_cmd': [self.py, '-c', 'pass'],
            'timeout': 5,
            'result_path': str(self.result),
            'log_path': str(self.log),
        }), encoding='utf-8')
        with patch.object(self.r.Runner, 'run', side_effect=RuntimeError('boom')):
            res = self.r.run_job(str(job_path))
        self.assertFalse(res['ok'])
        self.assertIn('boom', res['error'])
        self.assertTrue(self.result.is_file())
        log = self.log.read_text(encoding='utf-8')
        self.assertIn(self.r.MARK_INSTALL + '1', log)
        self.assertIn(self.r.MARK_DONE, log)


if __name__ == '__main__':
    unittest.main(verbosity=2)
