"""P1-1：升级收尾 s2post（回调同步 / 清单盖章 / 卡片对齐 / 备份清理）。"""
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 's2hwctl' / 'app' / 'server'
S2 = ROOT / 's2hwctl'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class S2PostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = load('s2post_test', SERVER / 's2post.py')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / 'app'
        (self.root / 'cmd').mkdir(parents=True)
        self.upd = self.base / 'updates'
        self.upd.mkdir()
        self.etc = self.base / 'etc'
        self.etc.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _ok_run(self):
        return types.SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    # ---- 回调同步 ----
    def test_sync_cmd_updates_changed_callbacks_and_backs_up(self):
        stage = self.base / 'stage'
        (stage / 'cmd').mkdir(parents=True)
        (stage / 'cmd' / 'install_callback').write_text('#!/bin/sh\necho new\n',
                                                        encoding='utf-8')
        (stage / 'cmd' / 'uninstall_callback').write_text('#!/bin/sh\necho same\n',
                                                          encoding='utf-8')
        (self.root / 'cmd' / 'install_callback').write_text('#!/bin/sh\necho old\n',
                                                            encoding='utf-8')
        (self.root / 'cmd' / 'uninstall_callback').write_text('#!/bin/sh\necho same\n',
                                                              encoding='utf-8')
        calls = []
        with patch.object(self.p, '_run',
                          lambda cmd, timeout=30: calls.append(cmd) or self._ok_run()):
            r = self.p.sync_cmd(str(stage), str(self.root), str(self.upd))
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['updated'], ['install_callback'])
        self.assertEqual((self.root / 'cmd' / 'install_callback').read_text(encoding='utf-8'),
                         '#!/bin/sh\necho new\n')
        if os.name != 'nt':
            mode = (self.root / 'cmd' / 'install_callback').stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR)
        # 只替换有变化的回调，备份目录里有旧文件
        bak = Path(r['backup'])
        self.assertEqual((bak / 'install_callback').read_text(encoding='utf-8'),
                         '#!/bin/sh\necho old\n')
        self.assertFalse((bak / 'uninstall_callback').exists())
        self.assertTrue(any(c[0] == 'bash' and c[1] == '-n' for c in calls))
        self.assertTrue(any(c == ['sync'] for c in calls))

    def test_sync_cmd_skips_identical_and_fails_syntax_precheck(self):
        stage = self.base / 'stage'
        (stage / 'cmd').mkdir(parents=True)
        content = '#!/bin/sh\necho same\n'
        (stage / 'cmd' / 'install_callback').write_text(content, encoding='utf-8')
        (self.root / 'cmd' / 'install_callback').write_text(content, encoding='utf-8')
        with patch.object(self.p, '_run', lambda cmd, timeout=30: self._ok_run()):
            r = self.p.sync_cmd(str(stage), str(self.root), str(self.upd))
        self.assertTrue(r['ok'])
        self.assertEqual(r['updated'], [])
        # bash -n 失败 → 拒绝替换，原文件不动
        (stage / 'cmd' / 'install_callback').write_text('#!/bin/sh\nif then\n',
                                                        encoding='utf-8')
        bad = types.SimpleNamespace(returncode=2, stdout=b'', stderr=b'syntax error')
        with patch.object(self.p, '_run', lambda cmd, timeout=30: bad):
            r = self.p.sync_cmd(str(stage), str(self.root), str(self.upd))
        self.assertFalse(r['ok'])
        self.assertEqual(r['updated'], [])
        self.assertEqual((self.root / 'cmd' / 'install_callback').read_text(encoding='utf-8'),
                         content)
        # 解包目录没有 cmd/ → 跳过而不是报错
        r = self.p.sync_cmd('', str(self.root), str(self.upd))
        self.assertTrue(r.get('skipped'))

    # ---- 清单盖章 ----
    def test_stamp_manifest_aligns_with_signed_staged_manifest(self):
        staged = ('appname = wocyber_S2\nversion = 0.0.7.76\npayload_type = app\n'
                  'checksum=' + 'a' * 32 + '\nsig_alg=ed25519\nsig=' + 'b' * 128 + '\n')
        (self.root / 'manifest').write_text(
            'appname = wocyber_S2\nversion = 0.0.7.75\n', encoding='utf-8')
        stage = self.base / 'stage'
        stage.mkdir()
        (stage / 'manifest').write_text(staged, encoding='utf-8')
        r = self.p.stamp_manifest(str(self.root), '0.0.7.76', '', str(stage),
                                  str(self.upd))
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['changed'], ['manifest'])
        self.assertEqual((self.root / 'manifest').read_text(encoding='utf-8'), staged)
        self.assertTrue((self.upd / 'manifest.prev').is_file())
        # 再跑一次内容一致 → 不改
        r2 = self.p.stamp_manifest(str(self.root), '0.0.7.76', '', str(stage),
                                   str(self.upd))
        self.assertEqual(r2.get('changed'), [])

    def test_stamp_manifest_fallback_only_touches_unsigned_manifest(self):
        old = ('appname = wocyber_S2\nversion = 0.0.7.75\n'
               'display_name = S2硬件控制 0.0.7.75\n'
               'changelog = 0.0.7.75｜old notes\n')
        (self.root / 'manifest').write_text(old, encoding='utf-8')
        r = self.p.stamp_manifest(str(self.root), '0.0.7.76', '新说明')
        self.assertTrue(r['ok'], r)
        text = (self.root / 'manifest').read_text(encoding='utf-8')
        self.assertIn('version = 0.0.7.76', text)
        self.assertIn('display_name = S2硬件控制 0.0.7.76', text)
        self.assertIn('changelog = v0.0.7.76｜新说明｜0.0.7.75｜old notes', text)
        # 已签名清单没有升级包可比对时保持原样，不破坏签名
        signed = 'version = 0.0.7.75\nsig_alg=ed25519\nsig=' + 'c' * 128 + '\n'
        (self.root / 'manifest').write_text(signed, encoding='utf-8')
        r2 = self.p.stamp_manifest(str(self.root), '0.0.7.76', '新说明')
        self.assertTrue(r2.get('skipped'))
        self.assertEqual((self.root / 'manifest').read_text(encoding='utf-8'), signed)

    # ---- 卡片对齐 ----
    def test_sync_cards_only_updates_auto_update_cards(self):
        cards = self.root / 'cards'
        for cid, auto in (('auto_card', True), ('user_card', False)):
            d = cards / cid
            d.mkdir(parents=True)
            (d / 'card.json').write_text(
                json.dumps({'id': cid, 'auto_update': auto}), encoding='utf-8')
            (d / 'run.sh').write_text('#!/bin/sh\necho hi\n', encoding='utf-8')
        target = self.base / 'cards_target'
        r = self.p.sync_cards(str(self.root), str(target))
        self.assertTrue(r['ok'])
        self.assertEqual(r['updated'], ['auto_card'])
        self.assertTrue((target / 'auto_card' / 'run.sh').is_file())
        if os.name != 'nt':
            self.assertTrue((target / 'auto_card' / 'run.sh').stat().st_mode & stat.S_IXUSR)
        self.assertFalse((target / 'user_card').exists())
        # 包内没有 cards/ → 跳过
        r2 = self.p.sync_cards(str(self.base / 'none'), str(target))
        self.assertTrue(r2.get('skipped'))

    # ---- 总入口 ----
    def test_run_pending_executes_steps_writes_result_and_cleans_backup(self):
        stage = self.base / 'stage'
        (stage / 'cmd').mkdir(parents=True)
        (stage / 'cmd' / 'install_callback').write_text('#!/bin/sh\necho x\n',
                                                        encoding='utf-8')
        (self.root / 'cmd' / 'install_callback').write_text('#!/bin/sh\necho y\n',
                                                            encoding='utf-8')
        (stage / 'manifest').write_text('version = 0.0.7.76\n', encoding='utf-8')
        (self.root / 'manifest').write_text('version = 0.0.7.75\n', encoding='utf-8')
        (self.upd / 'post-pending.json').write_text(json.dumps({
            'version': '0.0.7.76', 'from_version': '0.0.7.75',
            'stage': str(stage)}), encoding='utf-8')
        (self.upd / 'install-result.json').write_text(
            json.dumps({'ok': True, 'done': True}), encoding='utf-8')
        bak = self.etc / 'upgrade-backup'
        bak.mkdir()
        (bak / 'marker').write_text('x', encoding='utf-8')
        with patch.object(self.p, '_run', lambda cmd, timeout=30: self._ok_run()), \
             patch.dict(os.environ, {'S2_VAR_DIR': str(self.base),
                                     'S2_ETC_DIR': str(self.etc)}):
            r = self.p.run_pending(updates=str(self.upd), root=str(self.root))
        self.assertTrue(r['ran'])
        self.assertEqual(set(r['steps']), {'cmd', 'manifest', 'cards'})
        self.assertTrue(r['steps']['cmd']['ok'])
        self.assertTrue(r['steps']['manifest']['ok'])
        self.assertTrue(r['steps']['cards']['ok'])
        self.assertFalse((self.upd / 'post-pending.json').exists())
        out = json.loads((self.upd / 'post-result.json').read_text(encoding='utf-8'))
        self.assertEqual(out['version'], '0.0.7.76')
        self.assertFalse(bak.exists(), '升级成功且收尾完成后清理备份')

    def test_run_pending_isolates_step_failure_and_keeps_backup_on_failed_upgrade(self):
        (self.upd / 'post-pending.json').write_text(json.dumps({
            'version': '0.0.7.76', 'stage': str(self.base / 'stage')}),
            encoding='utf-8')
        (self.upd / 'install-result.json').write_text(
            json.dumps({'ok': False, 'rolled_back': True}), encoding='utf-8')
        bak = self.etc / 'upgrade-backup'
        bak.mkdir()
        with patch.object(self.p, 'sync_cards',
                          side_effect=RuntimeError('cards boom')), \
             patch.dict(os.environ, {'S2_VAR_DIR': str(self.base),
                                     'S2_ETC_DIR': str(self.etc)}):
            r = self.p.run_pending(updates=str(self.upd), root=str(self.root))
        self.assertTrue(r['ran'])
        self.assertFalse(r['steps']['cards']['ok'])
        self.assertIn('boom', r['steps']['cards']['error'])
        self.assertTrue(r['steps']['cmd']['ok'], '单步失败不能影响其它步骤')
        self.assertTrue(bak.exists(), '升级失败/回滚时保留备份')
        self.assertFalse((self.upd / 'post-pending.json').exists())

    def test_run_pending_noop_without_marker(self):
        r = self.p.run_pending(updates=str(self.upd), root=str(self.root))
        self.assertFalse(r['ran'])

    def test_split_layout_resolution(self):
        content = self.base / 'vol' / 'appcenter' / 'wocyber_S2'
        pkg = self.base / 'var' / 'apps' / 'wocyber_S2'
        (content / 'server').mkdir(parents=True)
        (pkg / 'cmd').mkdir(parents=True)
        (pkg / 'manifest').write_text('version = 0.0.7.76\n', encoding='utf-8')
        (pkg / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        with patch.dict(os.environ, {
                'S2_APP_DEST': str(content),
                'S2_APP_CMD': str(pkg / 'cmd' / 'main')}):
            self.assertEqual(self.p.app_root(), os.path.realpath(str(pkg)))
            self.assertEqual(self.p.app_dest(), os.path.realpath(str(content)))
        # 升级收尾按真实布局跑：manifest 在包根目录，卡片在内容目录
        stage = self.base / 'stage'
        stage.mkdir()
        (stage / 'manifest').write_text('version = 0.0.7.76\nsig=x\n', encoding='utf-8')
        (content / 'cards' / 'c1').mkdir(parents=True)
        (content / 'cards' / 'c1' / 'card.json').write_text(
            json.dumps({'id': 'c1', 'auto_update': True}), encoding='utf-8')
        (content / 'cards' / 'c1' / 'run.sh').write_text('#!/bin/sh\n', encoding='utf-8')
        (self.upd / 'post-pending.json').write_text(json.dumps({
            'version': '0.0.7.76', 'stage': str(stage)}), encoding='utf-8')
        target = self.base / 'cards_target'
        with patch.object(self.p, '_run', lambda cmd, timeout=30: self._ok_run()), \
             patch.dict(os.environ, {
                 'S2_VAR_DIR': str(self.base), 'S2_ETC_DIR': str(self.etc),
                 'S2_APP_DEST': str(content),
                 'S2_APP_CMD': str(pkg / 'cmd' / 'main'),
                 'S2_CARDS_DIR': str(target)}):
            r = self.p.run_pending(updates=str(self.upd))
        self.assertTrue(r['ran'])
        self.assertTrue(r['steps']['manifest']['ok'], r)
        self.assertIn('version = 0.0.7.76', (pkg / 'manifest').read_text(encoding='utf-8'))
        self.assertEqual(r['steps']['cards']['updated'], ['c1'])
        self.assertTrue((target / 'c1' / 'run.sh').is_file())

    # ---- 静态契约 ----
    def test_server_triggers_post_on_startup_and_frontend_shows_rollback(self):
        srv = (SERVER / 'server.py').read_text(encoding='utf-8')
        self.assertIn('import s2post', srv)
        self.assertIn('s2post.run_pending()', srv)
        js = (SERVER / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('升级失败，已自动回滚到旧版', js)
        self.assertIn('应用启动失败', js)
        self.assertIn("'engine': '内嵌引擎'", js)
        repack = (S2 / 'repack.py').read_text(encoding='utf-8')
        for rel in ('server/ed25519.py', 'server/s2update_sig.py',
                    'server/s2update_runner.py', 'server/s2post.py',
                    'server/s2update_pubkey.txt'):
            self.assertIn(rel, repack)


if __name__ == '__main__':
    unittest.main(verbosity=2)
