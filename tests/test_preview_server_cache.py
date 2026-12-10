"""预览服务（tools/preview_server.py）回归测试。

重点是缓存头：预览服务是「改完立刻看」的场景，静态资源一旦被浏览器
按启发式规则缓存，就会出现「代码改了但页面没变化」，很难排查。
这里锁定：所有响应（含 index.html / CSS / JS / JSON）都必须带
Cache-Control: no-store。
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PREVIEW = os.path.join(ROOT, "tools", "preview_server.py")


class TestPreviewServerCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(PREVIEW, encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_static_responses_disable_cache(self):
        # end_headers 里统一补 no-store，覆盖 SimpleHTTPRequestHandler 处理的静态文件
        self.assertIn("def end_headers(self):", self.src)
        self.assertIn('self.send_header("Cache-Control", "no-store, must-revalidate")', self.src)
        self.assertIn('self.send_header("Pragma", "no-cache")', self.src)

    def test_cache_header_not_duplicated(self):
        # _json 自己发过一次 Cache-Control，必须置位标记避免 end_headers 再发一次
        self.assertIn("self._cache_header_done = True", self.src)
        self.assertIn("if not getattr(self, \"_cache_header_done\", False):", self.src)

    def test_cache_headers_present_in_both_branches(self):
        # 静态分支与 API 分支都要有 no-store
        hits = len(re.findall(r'Cache-Control["\']?\s*,\s*"no-store', self.src))
        self.assertGreaterEqual(hits, 2, "静态与 API 两条路径都应声明 no-store")

    def test_preview_trash_is_really_operable(self):
        """预览模式的回收站不能是 no-op，否则本地没法验收删除/还原/彻底删除。"""
        self.assertIn("PREVIEW_SCRIPTS = os.path.join", self.src)
        self.assertIn("PREVIEW_TRASH = os.path.join", self.src)
        self.assertIn("def _preview_trash_one(name):", self.src)
        self.assertIn("def _preview_restore_one(name):", self.src)
        self.assertIn("def _preview_discard_one(name):", self.src)
        self.assertIn("PREVIEW_SAMPLE_TRASH = {", self.src)
        self.assertIn('"kind": "module", "installed": True', self.src)
        for route in ('"/api/installed/list"', '"/api/script/delete"',
                      '"/api/installed/restore"', '"/api/installed/discard"',
                      '"/api/installed/restore_all"', '"/api/installed/discard_all"'):
            self.assertIn(route, self.src)

    def test_preview_seed_skips_files_already_in_trash(self):
        """回收站里已有的示例不再补种到脚本区，否则还原永远撞同名。"""
        self.assertIn("os.path.isfile(os.path.join(PREVIEW_TRASH, nm))", self.src)
        # 早期补种留下的同名副本要被清掉
        self.assertIn("早期补种留下的同名副本", self.src)


if __name__ == "__main__":
    unittest.main()
