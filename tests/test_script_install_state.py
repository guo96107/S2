"""脚本窗口「安装状态徽标」与「随包固化」行为测试。

需求：
  ① 每个 sh/run 条目带 install_state：20 看 glow-installed、自愈包看 install.state、
     模块 .run 看已装区、00/10 内置诊断脚本标 builtin、外置脚本 none；
  ② 随包脚本（00/10/20、自愈包、SATA/USB 模块安装包）pinned=True，不可删除，
     缺失时从随包目录自动补回。
"""
import importlib.util
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 's2hwctl'


class ScriptInstallStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.base = base
        cls.scripts = base / 'scripts'
        cls.share = base / 'share'
        cls.pkgscripts = base / 'pkgscripts'
        cls.pkgmods = base / 'pkgmods'
        cls.installed = base / 'mods' / 'installed'
        cls.pending = base / 'mods' / 'pending'
        cls.trash = base / 'mods' / 'trash'
        for d in (cls.scripts, cls.share, cls.pkgscripts, cls.pkgmods,
                  cls.installed, cls.pending, cls.trash):
            d.mkdir(parents=True, exist_ok=True)
        env = {
            'S2_VAR_DIR': str(base),
            'S2_MOD_STATE': str(base / 'mods'),
            'S2_CARDS_STATE': str(base / 'cards' / 'active.json'),
            'S2_MODULES_DIR': str(cls.pkgmods),
            'S2_SCRIPTS_SRC': str(cls.pkgscripts),
            'S2_CARDS_DIR': str(base / 'cards-live'),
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
                'hwctl_install_state_test', ROOT / 'app/server/hwctl.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cls.hw = mod
        # 模块级路径常量在导入时固定，这里换成临时目录下的测试替身
        cls.hw.SHARE_SCRIPTS = str(cls.share)
        cls.hw.GLOW_INSTALLED_MARK = str(base / 'glow-installed')
        cls.hw.HEAL_STATE = str(base / 'heal.state')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        for d in (self.scripts, self.share, self.pkgscripts, self.pkgmods,
                  self.installed, self.pending, self.trash):
            for f in d.iterdir():
                if f.is_dir():
                    shutil.rmtree(f)
                else:
                    f.unlink()
        for p in (self.hw.GLOW_INSTALLED_MARK, self.hw.HEAL_STATE,
                  self.hw.RUN_STATE_FILE):
            if os.path.exists(p):
                os.remove(p)

    # ---- 辅助 ----
    def put(self, d, name, text='x'):
        p = d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding='utf-8')
        return p

    def find(self, name):
        for it in self.hw.list_scripts():
            if it['name'] == name:
                return it
        return None

    # ---- 安装状态 ----
    def test_glow_script_state_tracks_marker(self):
        self.put(self.scripts, '20-开关机声光特效.sh')
        it = self.find('20-开关机声光特效.sh')
        self.assertEqual(it['install_state'], 'not_installed')
        self.assertTrue(it['pinned'])
        self.assertTrue(it['builtin'])

        Path(self.hw.GLOW_INSTALLED_MARK).write_text('VERSION=1\n', encoding='utf-8')
        self.assertEqual(self.find('20-开关机声光特效.sh')['install_state'], 'installed')

    def test_heal_pkg_state_tracks_install_state(self):
        self.put(self.scripts, self.hw.HEAL_PKG_NAME)
        it = self.find(self.hw.HEAL_PKG_NAME)
        self.assertEqual(it['install_state'], 'not_installed')
        self.assertTrue(it['pinned'])

        Path(self.hw.HEAL_STATE).parent.mkdir(parents=True, exist_ok=True)
        Path(self.hw.HEAL_STATE).write_text('VER=1.0\n', encoding='utf-8')
        self.assertEqual(self.find(self.hw.HEAL_PKG_NAME)['install_state'], 'installed')

    def test_module_run_state_tracks_installed_module(self):
        self.put(self.share, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        it = self.find('SATA兼容.run')
        self.assertEqual(it['install_state'], 'not_installed')
        self.assertTrue(it['pinned'])
        self.assertFalse(it['builtin'])

        # 0.0.7.64：装完不再搬进已装区，模块本体在位（patches.d 扫描）即算已安装
        fake = [{'id': 'sata_compat', 'title': 'SATA兼容', 'module_ver': '1.0.0'}]
        with patch.object(self.hw, 'scan_patch_modules', lambda: fake):
            self.assertEqual(self.find('SATA兼容.run')['install_state'], 'installed')

        # 历史归档（旧版本装完自动收进 MOD_INSTALLED）仍识别为已安装
        self.put(self.share, 'USB兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        self.put(self.installed, 'USB兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        self.assertEqual(self.find('USB兼容.run')['install_state'], 'installed')

    def test_installed_run_stays_in_list_not_auto_archived(self):
        """已安装的 .run 不再自动移入已装区/回收站，留在清单并标「已安装」。"""
        self.put(self.share, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        fake = [{'id': 'sata_compat', 'title': 'SATA兼容', 'module_ver': '1.0.0'}]
        with patch.object(self.hw, 'scan_patch_modules', lambda: fake):
            items = self.hw.list_scripts()
            it = next(x for x in items if x['name'] == 'SATA兼容.run')
            self.assertEqual(it['install_state'], 'installed')
            self.assertTrue((self.share / 'SATA兼容.run').is_file(),
                            '安装包必须留在清单，不得自动搬进已装区')
            self.assertFalse((self.installed / 'SATA兼容.run').exists())
            self.assertEqual(it.get('installed_ver'), '1.0.0')

    def test_newer_package_than_installed_is_not_installed(self):
        self.put(self.share, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.1 root=1\n')
        fake = [{'id': 'sata_compat', 'title': 'SATA兼容', 'module_ver': '1.0.0'}]
        with patch.object(self.hw, 'scan_patch_modules', lambda: fake):
            it = self.find('SATA兼容.run')
            self.assertEqual(it['install_state'], 'not_installed',
                             '清单里的包比已装版本新：升级包还没装')

    def test_installed_sh_stays_in_list_with_badge(self):
        self.put(self.scripts, '20-开关机声光特效.sh')
        Path(self.hw.GLOW_INSTALLED_MARK).write_text('VERSION=1\n', encoding='utf-8')
        items = self.hw.list_scripts()
        it = next(x for x in items if x['name'] == '20-开关机声光特效.sh')
        self.assertEqual(it['install_state'], 'installed')
        self.assertTrue((self.scripts / '20-开关机声光特效.sh').is_file(),
                        '已安装的 .sh 留在清单，不得自动删除')

    def test_server_run_flow_does_not_auto_park(self):
        src = (ROOT / 'app/server/server.py').read_text(encoding='utf-8')
        self.assertNotIn('hwctl.park_installed(', src,
                         '安装成功不得自动把脚本/安装包搬进已装区')
        self.assertIn('hwctl.mark_script_installed(path)', src,
                      '运行成功（rc==0）后要记下已安装状态')
        hsrc = (ROOT / 'app/server/hwctl.py').read_text(encoding='utf-8')
        self.assertNotIn('reconcile_installers', hsrc,
                         '列清单时不得自动归档已装过的安装包')

    def test_builtin_diagnostic_and_external_scripts(self):
        self.put(self.scripts, '00-硬件自检.sh')
        self.put(self.scripts, '10-收集诊断信息.sh')
        self.put(self.scripts, 'my_ext.sh')
        for nm in ('00-硬件自检.sh', '10-收集诊断信息.sh'):
            it = self.find(nm)
            self.assertEqual(it['install_state'], 'builtin', nm)
            self.assertTrue(it['pinned'], nm)
        ext = self.find('my_ext.sh')
        self.assertEqual(ext['install_state'], 'not_installed',
                         '外置脚本默认未安装')
        self.assertFalse(ext['pinned'])

    def test_external_sh_defaults_not_installed_then_installed_after_run(self):
        p = self.put(self.share, 'my_ext.sh', '#!/bin/bash\necho hi\n')
        self.assertEqual(self.find('my_ext.sh')['install_state'], 'not_installed')
        self.assertTrue(self.hw.mark_script_installed(str(p)))
        self.assertEqual(self.find('my_ext.sh')['install_state'], 'installed')
        # 文件被替换/改动后指纹失配：回到未安装，需重新运行
        p.write_text('#!/bin/bash\necho hi2\n', encoding='utf-8')
        self.assertEqual(self.find('my_ext.sh')['install_state'], 'not_installed')

    def test_external_run_defaults_not_installed_then_installed_after_run(self):
        p = self.put(self.share, 'mytool-1.0.0.run', '#!/bin/bash\necho run\n')
        self.assertEqual(self.find('mytool-1.0.0.run')['install_state'], 'not_installed')
        self.assertTrue(self.hw.mark_script_installed(str(p)))
        self.assertEqual(self.find('mytool-1.0.0.run')['install_state'], 'installed')

    # ---- 随包固化自动恢复 ----
    def test_restore_pinned_scripts_from_pkg(self):
        self.put(self.pkgscripts, '00-硬件自检.sh')
        self.put(self.pkgscripts, '20-开关机声光特效.sh')
        self.put(self.pkgscripts, self.hw.HEAL_PKG_NAME)
        self.put(self.pkgmods, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        self.hw.list_scripts()
        self.assertTrue((self.scripts / '00-硬件自检.sh').is_file())
        self.assertTrue((self.scripts / '20-开关机声光特效.sh').is_file())
        self.assertTrue((self.scripts / self.hw.HEAL_PKG_NAME).is_file())
        self.assertTrue((self.share / 'SATA兼容.run').is_file())

        # 被删掉后再次列清单：自动补回
        (self.scripts / '20-开关机声光特效.sh').unlink()
        self.hw.list_scripts()
        self.assertTrue((self.scripts / '20-开关机声光特效.sh').is_file())

    def test_restore_skips_installed_module(self):
        self.put(self.pkgmods, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        self.put(self.installed, 'SATA兼容.run', '#S2PKG:type=module ver=1.0.0 root=1\n')
        self.hw.list_scripts()
        self.assertFalse((self.share / 'SATA兼容.run').exists(),
                         '已装模块不应铺回清单造成重复条目')

    def test_restore_skips_heal_when_already_in_installed(self):
        self.put(self.pkgscripts, self.hw.HEAL_PKG_NAME)
        self.put(self.installed, self.hw.HEAL_PKG_NAME)
        self.hw.list_scripts()
        self.assertFalse((self.scripts / self.hw.HEAL_PKG_NAME).exists())

    # ---- 不可丢弃 ----
    def test_discard_pending_refuses_pinned(self):
        self.put(self.pending, 'SATA兼容.run')
        ok, msg = self.hw.discard_pending('SATA兼容.run')
        self.assertFalse(ok)
        self.assertIn('随包内置', msg)
        self.assertTrue((self.pending / 'SATA兼容.run').is_file())

        self.put(self.pending, 'custom.run')
        ok, msg = self.hw.discard_pending('custom.run')
        self.assertTrue(ok, msg)
        self.assertFalse((self.pending / 'custom.run').exists())

    def test_pending_item_marked_pinned(self):
        self.put(self.pending, 'SATA兼容.run')
        it = self.find('SATA兼容.run')
        self.assertIsNotNone(it)
        self.assertEqual(it.get('kind'), 'module')
        self.assertTrue(it.get('pinned'))

    # ---- 升级后开关机声光特效标记恢复（shell 静态契约）----
    def test_main_arm_glow_restores_mark_from_upgrade_backup(self):
        main = (ROOT / 'pkg/cmd/main').read_text(encoding='utf-8')
        # 恢复必须发生在「装过才装回」判断之前，否则标记被 revert 删掉就跳过
        self.assertIn('glow-installed.upgrade-bak', main)
        self.assertIn('GLOW_BAK="${ETC_DIR}/glow-installed.upgrade-bak"', main)
        self.assertIn('[ ! -f "$GLOW_MARK" ] && [ -f "$GLOW_BAK" ]', main)
        self.assertIn('cp -f "$GLOW_BAK" "$GLOW_MARK"', main)
        # 恢复成功后清备份与升级标记，保证只恢复一次
        self.assertIn('rm -f "$GLOW_BAK" "${GLOW_BAK}.upgrading"', main)
        # arm_glow 在 start 阶段被调用
        self.assertIn('arm_glow', main)

    def test_uninstall_callback_keeps_bak_on_upgrade_drops_on_real(self):
        uc = (ROOT / 'pkg/cmd/uninstall_callback').read_text(encoding='utf-8')
        self.assertIn('GLOW_BAK="${ETC_DIR}/glow-installed.upgrade-bak"', uc)
        # 升级会话标记存在 → 保留备份；不存在（真卸载）→ 删除备份
        self.assertIn('[ -f "${GLOW_BAK}.upgrading" ]', uc)
        self.assertIn('rm -f "$GLOW_BAK"', uc)

    # ---- 前端静态契约 ----
    def test_frontend_renders_install_state_badge(self):
        js = (ROOT / 'app/server/public/app.js').read_text(encoding='utf-8')
        self.assertIn('si-state', js)
        self.assertIn("'已安装'", js)
        self.assertIn("'未安装'", js)
        self.assertIn('s.install_state', js)
        self.assertIn('s.builtin || s.pinned', js)
        css = (ROOT / 'app/server/public/linear-design.css').read_text(encoding='utf-8')
        self.assertIn('.script-list .si-state', css)


if __name__ == '__main__':
    unittest.main(verbosity=2)
