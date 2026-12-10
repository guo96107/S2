"""0.0.7.42：用户主动删掉的 .sh / .run 必须进回收站，可还原、可彻底删除。

hwctl.py 依赖 fcntl 和 Linux 路径；这里用临时目录 + fcntl 桩在 Windows 上
直接验证搬移语义，不启动 Web 服务。接口分发另见 test_script_access.py。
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


class ScriptTrashTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.scripts = base / 'scripts'          # SCRIPTS_DIR（S2_VAR_DIR=base）
        cls.share = base / 'share'              # SHARE_SCRIPTS
        cls.scripts.mkdir()
        cls.share.mkdir()
        env = {
            'S2_VAR_DIR': str(base),
            'S2_MOD_STATE': str(base / 'mods'),
            'S2_CARDS_STATE': str(base / 'cards' / 'active.json'),
            'S2_MODULES_DIR': str(base / 'modules'),
            # 不设 TRIM_DATA_SHARE_PATHS：Windows 下盘符冒号会被 share_scripts_dir()
            # 当成路径分隔符，且真机上 /vol1 那几个固定目录本来就不存在。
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
                'hwctl_trash_test', ROOT / 'app/server/hwctl.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            cls.hw = mod
        cls.trash = Path(cls.hw.SCRIPT_TRASH)
        cls.trash.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        for d in (self.scripts, self.share, self.trash):
            for f in d.iterdir():
                if f.is_dir():
                    shutil.rmtree(f)
                else:
                    f.unlink()

    def test_trash_then_restore_roundtrip(self):
        p = self.scripts / 'a.sh'
        p.write_text('#!/bin/bash\necho hello\n', encoding='utf-8')
        ok, msg = self.hw.trash_script(str(p))
        self.assertTrue(ok, msg)
        self.assertFalse(p.exists())
        self.assertTrue((self.trash / 'a.sh').is_file())

        item = next(i for i in self.hw.script_trash_items() if i['name'] == 'a.sh')
        self.assertEqual(item['kind'], 'script')
        self.assertEqual(item['title'], 'a.sh')
        self.assertEqual(item['origin'], str(self.scripts))

        ok, msg = self.hw.restore_script_trash('a.sh')
        self.assertTrue(ok, msg)
        self.assertEqual(p.read_text(encoding='utf-8'), '#!/bin/bash\necho hello\n')
        self.assertFalse((self.trash / 'a.sh').exists())
        self.assertNotIn('a.sh', [i['name'] for i in self.hw.script_trash_items()])

    def test_same_name_deleted_twice_keeps_both_and_restores_to_origin(self):
        first = self.scripts / 'dup.run'
        first.write_text('one', encoding='utf-8')
        self.assertTrue(self.hw.trash_script(str(first))[0])

        second = self.share / 'dup.run'
        second.write_text('two', encoding='utf-8')
        ok, msg = self.hw.trash_script(str(second))
        self.assertTrue(ok, msg)

        items = self.hw.script_trash_items()
        self.assertEqual(sorted(i['name'] for i in items), ['dup-2.run', 'dup.run'])
        titles = {i['name']: i['title'] for i in items}
        self.assertEqual(titles['dup-2.run'], 'dup.run')

        ok, msg = self.hw.restore_script_trash('dup-2.run')
        self.assertTrue(ok, msg)
        # 第二份来自外置脚本区，必须回外置脚本区，不能覆盖内置区那份
        self.assertEqual((self.share / 'dup.run').read_text(encoding='utf-8'), 'two')
        self.assertFalse(first.exists())
        self.assertTrue((self.trash / 'dup.run').is_file())

    def test_restore_refuses_to_overwrite_a_live_file(self):
        p = self.scripts / 'b.sh'
        p.write_text('old', encoding='utf-8')
        self.hw.trash_script(str(p))
        p.write_text('new', encoding='utf-8')

        ok, msg = self.hw.restore_script_trash('b.sh')
        self.assertFalse(ok)
        self.assertIn('同名', msg)
        self.assertEqual(p.read_text(encoding='utf-8'), 'new')
        self.assertTrue((self.trash / 'b.sh').is_file())

    def test_discard_is_explicit_and_permanent(self):
        p = self.scripts / 'c.sh'
        p.write_text('x', encoding='utf-8')
        self.hw.trash_script(str(p))
        ok, msg = self.hw.discard_script_trash('c.sh')
        self.assertTrue(ok, msg)
        self.assertFalse((self.trash / 'c.sh').exists())
        self.assertFalse(self.hw.script_trash_items())
        self.assertFalse(self.hw.discard_script_trash('c.sh')[0])

    def test_bulk_operations_include_script_trash(self):
        for nm in ('d.sh', 'e.run'):
            p = self.scripts / nm
            p.write_text(nm, encoding='utf-8')
            self.hw.trash_script(str(p))

        ok, msg = self.hw.restore_all_installed()
        self.assertTrue(ok, msg)
        self.assertIn('2 项', msg)
        self.assertFalse(self.hw.script_trash_items())
        self.assertTrue(all((self.scripts / nm).is_file() for nm in ('d.sh', 'e.run')))

        for nm in ('d.sh', 'e.run'):
            self.hw.trash_script(str(self.scripts / nm))
        ok, msg = self.hw.discard_all_installed()
        self.assertTrue(ok, msg)
        self.assertIn('2 项', msg)
        self.assertFalse(self.hw.script_trash_items())
        self.assertFalse((self.trash / 'd.sh').exists())

    def test_orphan_file_without_index_still_visible(self):
        # 索引写入失败时文件不能变成看不见的幽灵
        (self.trash / 'orphan.sh').write_text('x', encoding='utf-8')
        items = self.hw.script_trash_items()
        self.assertTrue(any(i['name'] == 'orphan.sh' for i in items))
        ok, msg = self.hw.restore_script_trash('orphan.sh')
        self.assertTrue(ok, msg)
        # 索引丢失时按默认脚本区认领
        self.assertTrue((self.scripts / 'orphan.sh').is_file())

    def test_non_script_extension_is_rejected(self):
        p = self.scripts / 'note.txt'
        p.write_text('x', encoding='utf-8')
        ok, msg = self.hw.trash_script(str(p))
        self.assertFalse(ok)
        self.assertIn('只有 .sh / .run', msg)
        self.assertTrue(p.is_file())

    def test_heal_pkg_keeps_only_last_deleted_copy(self):
        """自愈包反复删：回收站只留最后那份，旧副本自动真删（截图里堆 3 条的问题）。"""
        heal = self.hw.HEAL_PKG_NAME
        for i in range(3):
            src = self.scripts / heal
            src.write_text('v%d' % i, encoding='utf-8')
            ok, msg = self.hw.trash_script(str(src))
            self.assertTrue(ok, msg)
        items = [i for i in self.hw.script_trash_items()
                 if i['name'] == heal or i['name'].startswith(heal[:-4])]
        self.assertEqual(len(items), 1, [i['name'] for i in items])
        self.assertEqual(items[0]['name'], heal)
        # 最后删的那份内容留下（第三份 v2）
        self.assertEqual((self.trash / heal).read_text(encoding='utf-8'), 'v2')
        self.assertFalse((self.trash / (heal[:-4] + '-2.run')).exists())
        self.assertFalse((self.trash / (heal[:-4] + '-3.run')).exists())

    def test_listing_prunes_stale_heal_pkg_copies(self):
        """升级前攒下的旧副本：读取回收站时自愈，只留 mtime 最新那份。"""
        heal = self.hw.HEAL_PKG_NAME
        stem = heal[:-4]
        # 手工摆出三份（模拟老版本 trash_script 留下的 -2/-3）
        (self.trash / heal).write_text('old', encoding='utf-8')
        (self.trash / (stem + '-2.run')).write_text('newer', encoding='utf-8')
        (self.trash / (stem + '-3.run')).write_text('newest', encoding='utf-8')
        idx = {
            heal: {'name': heal, 'origin': str(self.scripts), 'mtime': 100},
            stem + '-2.run': {'name': heal, 'origin': str(self.scripts), 'mtime': 200},
            stem + '-3.run': {'name': heal, 'origin': str(self.scripts), 'mtime': 300},
        }
        self.hw._save_script_trash_index(idx)
        items = [i for i in self.hw.script_trash_items()
                 if i['name'] == heal or i['name'].startswith(stem)]
        self.assertEqual(len(items), 1, [i['name'] for i in items])
        self.assertEqual(items[0]['name'], stem + '-3.run')
        self.assertFalse((self.trash / heal).exists())
        self.assertFalse((self.trash / (stem + '-2.run')).exists())

    def test_other_same_name_scripts_still_keep_both(self):
        """自愈包的特殊收敛不能波及其他脚本：重名的 .run 仍各留一份。"""
        for i in range(2):
            src = self.scripts / 'dup2.run'
            src.write_text('v%d' % i, encoding='utf-8')
            self.assertTrue(self.hw.trash_script(str(src))[0])
        names = sorted(i['name'] for i in self.hw.script_trash_items())
        self.assertEqual(names, ['dup2-2.run', 'dup2.run'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
