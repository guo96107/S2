"""浅色主题执行日志按用户指定色板（2026-12-03，0.0.7.37）。

锁住两条口径：
1. 默认浅色主题的终端令牌是白底 + 深色前景；深色主题保留原来的深色终端。
2. ANSI 色板按主题选择，浅色主题不再把终端专用的浅色字写在白底上。
"""
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class LightTerminalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.style = (PUBLIC / "style.css").read_text(encoding="utf-8")
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")

    def test_light_tokens_match_user_palette(self):
        self.assertIn("--term-bg:#EAF0F7;--term-fg:#263C54;--term-dim:#637A94", self.style)
        self.assertIn("--term-cmd:#087EAD;--term-ok:#15966B;--term-warn:#a66800;--term-err:#D64B60", self.style)
        self.assertIn("--term-line:#DCE5EF", self.style)
        self.assertNotIn("--term-bg:#0b0e13", self.style)

    def test_dark_theme_keeps_original_terminal(self):
        block = self.style.split('[data-theme="dark"]{', 1)[1].split("\n}", 1)[0]
        self.assertIn("--term-bg:#0a0d12;--term-fg:#c9d1d6", block)
        self.assertIn("--term-cmd:#8fb3d9", block)

    def test_ansi_palette_is_theme_aware(self):
        self.assertIn("const ANSI_DARK_FG =", self.js)
        self.assertIn("const ANSI_LIGHT_FG =", self.js)
        self.assertIn("const ANSI_LIGHT_BG =", self.js)
        self.assertIn("function ansiPalette()", self.js)
        self.assertIn("dataset.theme === 'dark'", self.js)
        self.assertIn("const pal = ansiPalette(), FG = pal.fg, BG = pal.bg;", self.js)
        self.assertIn("if (FG[c] !== undefined) _ansiFg = FG[c];", self.js)
        self.assertIn("if (BG[c] !== undefined) _ansiBg = BG[c];", self.js)
        # 旧的固定色板引用必须清掉，否则浅色主题仍会输出深底浅字
        self.assertNotIn("ANSI_FG[c]", self.js)
        self.assertNotIn("ANSI_BG[c]", self.js)
        # 浅色 ANSI 前景与用户色板一一对应
        self.assertIn("30:'#637A94'", self.js)
        self.assertIn("31:'#D64B60'", self.js)
        self.assertIn("32:'#15966B'", self.js)
        self.assertIn("34:'#087EAD'", self.js)
        self.assertIn("37:'#263C54'", self.js)
        self.assertIn("40:'#DCE5EF'", self.js)
        self.assertIn("47:'#FFFFFF'", self.js)

    def test_light_log_border_and_surface_are_locked(self):
        css = (ROOT / "s2hwctl" / "app" / "server" / "public" / "linear-design.css").read_text(encoding="utf-8")
        self.assertIn("0.0.7.37 用户指定日志色板", css)
        self.assertIn(':root:not([data-theme="dark"]) #card-term{background:#FFFFFF!important}', css)
        self.assertIn("border-color:var(--term-line)!important", css)
        self.assertIn("background:var(--term-bg)!important", css)
        self.assertIn("color:var(--term-fg)!important", css)


if __name__ == "__main__":
    unittest.main()
