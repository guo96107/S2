import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"
APP_JS = PUBLIC / "app.js"
INDEX_HTML = PUBLIC / "index.html"


def _extract_fn(src, name):
    marker = "function " + name + "("
    i = src.index(marker)
    depth = 0
    started = False
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
            started = True
        elif src[j] == "}":
            depth -= 1
            if started and depth == 0:
                return src[i:j + 1]
    raise AssertionError("cannot extract function " + name)


class ChartTooltipFollowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.pos_fn = _extract_fn(cls.js, "chartTipPos")
        cls.tip_fn = _extract_fn(cls.js, "chartTip")

    def _positions(self, cases):
        script = (
            self.pos_fn
            + "\nconst cases = " + json.dumps(cases) + ";\n"
            + "console.log(JSON.stringify(cases.map(c => chartTipPos(c.px,c.py,c.W,c.tw,c.th,c.ih,c.padR,c.padT))));\n"
        )
        out = subprocess.check_output(["node", "-e", script], text=True)
        return json.loads(out)

    def test_tip_pos_is_pure_function_used_by_desktop_branch(self):
        self.assertIn("function chartTipPos(px, py, W, tw, th, ih, padR, padT)", self.js)
        self.assertIn("chartTipPos(clientX - rect.left, clientY - rect.top, W,", self.tip_fn)
        self.assertIn("tip.style.left = pos.left.toFixed(1) + 'px'", self.tip_fn)
        self.assertIn("tip.style.top = pos.top.toFixed(1) + 'px'", self.tip_fn)

    def test_fixed_top_right_position_is_gone(self):
        self.assertNotIn("tip.style.top = '8px'", self.js)
        self.assertNotIn("Math.max(60, Math.min(W - 60, W - 70))", self.js)

    def test_flips_to_left_near_right_axis(self):
        base = dict(W=600, tw=132, th=76, ih=166, padR=46, padT=12, py=120)
        left, right = self._positions([
            dict(base, px=180),
            dict(base, px=520),
        ])
        self.assertGreaterEqual(left["left"] - 132 / 2, 180 - 0.01)
        self.assertLessEqual(right["left"] + 132 / 2, 520 + 0.01)

    def test_never_enters_right_axis_or_overflows(self):
        cases = [
            dict(px=10, py=10, W=600, tw=132, th=76, ih=166, padR=46, padT=12),
            dict(px=595, py=190, W=600, tw=132, th=76, ih=166, padR=46, padT=12),
            dict(px=300, py=60, W=600, tw=132, th=76, ih=166, padR=46, padT=12),
        ]
        for c, pos in zip(cases, self._positions(cases)):
            right_edge = pos["left"] + c["tw"] / 2
            left_edge = pos["left"] - c["tw"] / 2
            self.assertLessEqual(right_edge, c["W"] - c["padR"] - 6 + 0.01, c)
            self.assertGreaterEqual(left_edge, 6 - 0.01, c)
            self.assertGreaterEqual(pos["top"], 6 - 0.01, c)
            self.assertLessEqual(pos["top"] + c["th"], c["ih"] + c["padT"] - 6 + 0.01, c)

    def test_prefers_above_pointer_then_falls_below(self):
        cases = [
            dict(px=300, py=120, W=600, tw=132, th=76, ih=166, padR=46, padT=12),
            dict(px=300, py=20, W=600, tw=132, th=76, ih=166, padR=46, padT=12),
        ]
        above, below = self._positions(cases)
        self.assertLess(above["top"] + 76, 120)
        self.assertGreater(below["top"], 20)

    def test_mobile_branch_untouched(self):
        self.assertIn("chartShowReadout(best)", self.tip_fn)
        self.assertIn("tip.classList.remove('on')", self.tip_fn)
        self.assertIn('src="app.js?v=406"', self.html)


if __name__ == "__main__":
    unittest.main()
