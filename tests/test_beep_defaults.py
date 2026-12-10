"""Guard the single 130ms beep default across frontend, backend, script and CLI.

The old default was 280ms and was duplicated in many places. A change in one
layer used to drift from the others, producing confusing "saved value" flashes
and inconsistent CLI/script behavior. These tests read the working tree.
"""
import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "s2hwctl" / "app"
PUBLIC = APP / "server" / "public"


def text(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class BeepDefaultTests(unittest.TestCase):
    def test_html_slider_default_is_130(self):
        html = text("s2hwctl/app/server/public/index.html")
        self.assertIn('id="b-ms" min="30" max="600" step="10" value="130"', html)

    def test_frontend_uses_one_constant(self):
        js = text("s2hwctl/app/server/public/app.js")
        self.assertIn("const DEFAULT_BEEP_MS = 130;", js)
        self.assertIn("let savedBeepMs = DEFAULT_BEEP_MS;", js)
        self.assertIn("savedBeepMs = bp.beep_ms || DEFAULT_BEEP_MS;", js)
        self.assertIn("beep: { beep_ms: DEFAULT_BEEP_MS, BEEP_PROMPT: 1 }", js)
        self.assertNotIn("|| 280", js)

    def test_backend_uses_one_constant(self):
        hw = text("s2hwctl/app/server/hwctl.py")
        self.assertIn("DEFAULT_BEEP_MS = 130", hw)
        self.assertIn("def beep(ms=DEFAULT_BEEP_MS):", hw)
        self.assertIn("safe_int(ms, DEFAULT_BEEP_MS)", hw)
        self.assertIn('params.get("ms", DEFAULT_BEEP_MS)', hw)
        self.assertIn('.get("beep_ms", DEFAULT_BEEP_MS)', hw)
        self.assertIn('"beep_ms": DEFAULT_BEEP_MS', hw)
        self.assertEqual(hw.count('conf.setdefault("beep_ms", DEFAULT_BEEP_MS)'), 2)
        self.assertNotIn("280", hw)

    def test_shell_script_default_is_130(self):
        sh = text("s2hwctl/app/scripts/20-开关机声光特效.sh")
        self.assertIn('case "$v" in ""|*[!0-9]*) v=130 ;; esac', sh)

    def test_cli_default_is_130(self):
        cli = text("s2hwctl/app/bin/s2hwctl-cli")
        self.assertIn('params="{\\"ms\\":${2:-130}}"', cli)

    def test_repack_includes_cli(self):
        repack = text("s2hwctl/repack.py")
        self.assertIn('"bin/s2hwctl-cli"', repack)

    def test_no_stale_280_default_in_active_source(self):
        # 280 may remain only as an unrelated UI timeout or a CSS media query.
        for rel in ("s2hwctl/app/server/public/app.js",
                    "s2hwctl/app/server/public/index.html",
                    "s2hwctl/app/server/hwctl.py",
                    "s2hwctl/app/scripts/20-开关机声光特效.sh",
                    "s2hwctl/app/bin/s2hwctl-cli"):
            src = text(rel)
            for pat in (r"beep_ms[^\n]*280", r"savedBeepMs\s*=\s*280",
                        r"b[-_]?ms[^\n]*v=280", r"\$\{2:-280\}"):
                self.assertIsNone(re.search(pat, src), "%s still has %s" % (rel, pat))


if __name__ == "__main__":
    unittest.main()
