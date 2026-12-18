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

    def test_buzzer_has_no_apply_or_persist_ui(self):
        html = text("s2hwctl/app/server/public/index.html")
        self.assertNotIn('id="b-save"', html)
        self.assertNotIn('id="b-persist"', html)
        self.assertNotIn("固定声光效果", html)
        self.assertIn("拖动滑块即保存时长", html)

    def test_slider_change_saves_without_apply_button(self):
        js = text("s2hwctl/app/server/public/app.js")
        self.assertIn("$('#b-ms').onchange = async () => {", js)
        self.assertIn("hw('set_beep'", js)
        self.assertNotIn("$('#b-save')", js)
        self.assertNotIn("set_glow_persist", js)

    def test_uninstall_hands_glow_back_to_system(self):
        cb = text("s2hwctl/pkg/cmd/uninstall_callback")
        self.assertIn("sh /usr/local/sbin/s2-led-glow.sh --revert", cb)
        self.assertNotIn("GLOW_PERSIST", cb)
        main = text("s2hwctl/pkg/cmd/main")
        self.assertNotIn("GLOW_CONF", main)
        self.assertNotIn("glow_persist()", main)
        hw = text("s2hwctl/app/server/hwctl.py")
        self.assertNotIn("set_glow_persist", hw)
        self.assertNotIn("APP_GLOW_CONF", hw)


if __name__ == "__main__":
    unittest.main()
