"""打包命名：发布包文件名固定 S2-hwctl-<版本>-arm.fpk，不再保留中文名副本。

更新器与 GitHub Release 资产都按这个名字找（`s2update_check` 里下载的资产名就是
`S2-hwctl-<版本>-arm.fpk`），仓库里同时留一份「S2控制台-…」只会让人分不清哪份算发布版。
"""
import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUTO_PACK = ROOT / 's2hwctl' / 'auto_pack.py'


def load_auto_pack():
    spec = importlib.util.spec_from_file_location('s2_auto_pack_naming', AUTO_PACK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReleaseNameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ap = load_auto_pack()

    def test_name_is_ascii_and_versioned(self):
        name = self.ap.release_name('0.0.7.82')
        self.assertEqual(name, 'S2-hwctl-0.0.7.82-arm.fpk')
        self.assertTrue(name.isascii(), '文件名必须纯 ASCII：%r' % name)
        self.assertRegex(name, r'^S2-hwctl-\d+\.\d+\.\d+\.\d+-arm\.fpk$')

    def test_rollover_version_still_ascii(self):
        # 0.0.7.99 → 0.0.8.1 之后命名规则不变
        self.assertEqual(self.ap.release_name('0.0.8.1'), 'S2-hwctl-0.0.8.1-arm.fpk')

    def test_auto_pack_no_longer_builds_chinese_name(self):
        src = AUTO_PACK.read_text(encoding='utf-8')
        # 旧模板是 "S2控制台-%s-%s.fpk"；注释里提到历史名字是允许的，但不能再拼文件名
        self.assertNotIn('S2控制台-%s', src, '不要再用中文名拼 FPK 文件名')
        self.assertIn('RELEASES / release_name(version)', src,
                      'main() 必须走 release_name() 生成输出名')

    def test_changelog_summary_is_kept_in_manifest(self):
        # 摘要不进文件名，但必须仍然落到 manifest 的 changelog
        src = AUTO_PACK.read_text(encoding='utf-8')
        self.assertIn('changelog = "%s｜%s"', src)


if __name__ == '__main__':
    unittest.main(verbosity=2)