"""Guard the 0.0.7.24 desktop restore plus unchanged mobile readout behavior.

Desktop must match 0.0.7.21: no side readout card, no side-card branch, and
the in-chart tooltip is pinned at the chart's top-right again.

Mobile must stay at 0.0.7.23 behavior: readout and legend share one slot,
swap in place, clear the crosshair on expiry, and stay for 3 seconds.
"""
import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class ChartReadoutLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")
        cls.base_css = (PUBLIC / "style.css").read_text(encoding="utf-8")
        cls.linear_css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")

    def _fn_body(self, name):
        m = re.search(r"function\s+" + re.escape(name) + r"\([^)]*\)\s*\{.*?\n\}", self.js, re.S)
        self.assertIsNotNone(m, "function %s not found" % name)
        return m.group(0)

    def test_desktop_matches_0_0_7_21_no_side_card(self):
        for label, text in (
            ("html", self.html),
            ("style.css", self.base_css),
            ("linear-design.css", self.linear_css),
            ("app.js", self.js),
        ):
            self.assertNotIn("chart-side-readout", text, label)
            self.assertNotIn("chartUseSide", text, label)
            self.assertNotIn("chartShowSideReadout", text, label)
            self.assertNotIn("chartSideOff", text, label)
        self.assertIn('id="card-trend" data-zone="judge" style="grid-column:16 / span 30;grid-row:2"', self.html)
        self.assertIn('style="grid-column:46 / span 15;grid-row:2"', self.html)

    def test_desktop_tooltip_follows_pointer_with_flip(self):
        self.assertIn("tip.innerHTML = chartRows(best)", self.js)
        self.assertIn("chartTipPos(clientX - rect.left, clientY - rect.top, W,", self.js)
        self.assertIn("tip.style.left = pos.left.toFixed(1) + 'px'", self.js)
        self.assertIn("tip.style.top = pos.top.toFixed(1) + 'px'", self.js)
        self.assertIn("tip.classList.add('on')", self.js)
        self.assertNotIn("tip.style.top = '8px'", self.js)

    def test_mobile_readout_and_legend_still_share_one_cell(self):
        m = re.search(
            r'<div class="chart-legend-slot">\s*'
            r'<span class="chart-readout" id="chart-readout".*?'
            r'<div class="legend">',
            self.html, re.S,
        )
        self.assertIsNotNone(m, "readout and legend are not in the same slot")
        self.assertIn("#card-trend .chart-legend-slot{flex:1 1 100%;order:4;min-height:22px}", self.base_css)
        self.assertIn(
            "#card-trend .chart-legend-slot .chart-readout{position:absolute;left:0;right:0;top:0;bottom:0;gap:8px;justify-content:flex-start}",
            self.base_css,
        )
        self.assertIn(
            "#card-trend .chart-legend-slot .legend{width:100%;transition:opacity .14s ease,visibility .14s}",
            self.base_css,
        )
        self.assertIn(
            ".app.chart-readout-active #card-trend .legend{opacity:0;visibility:hidden;pointer-events:none}",
            self.base_css,
        )
        self.assertNotIn(
            ".app.chart-readout-active #card-trend .legend{display:none}",
            self.base_css,
        )

    def test_mobile_readout_stays_three_seconds_and_clears_crosshair(self):
        off = self._fn_body("chartReadoutOff")
        self.assertIn("chartSetLegendHidden(false)", off)
        self.assertIn("chartCrossOff()", off)
        self.assertIn("setTimeout(chartReadoutOff, 3000)", self.js)
        self.assertNotIn("setTimeout(chartReadoutOff, 5000)", self.js)

    def test_mobile_switch_sequence_unchanged(self):
        touch = re.search(r"if \(touchMode\) \{.*?chartShowReadout\(best\);", self.js, re.S)
        self.assertIsNotNone(touch, "touch branch must switch to the header readout")
        self.assertIn("tip.classList.remove('on')", touch.group(0))
        show = self._fn_body("chartShowReadout")
        self.assertIn("chartSetLegendHidden(true)", show)
        self.assertLess(
            show.index("chartSetLegendHidden(true)"),
            show.index("setTimeout(chartReadoutOff, 3000)"),
        )
        # Lifting the finger must not cut the 3s readout short.
        self.assertNotIn("chartReadoutOff()", self._fn_body("chartTipOff"))

    def test_legend_state_toggle_unchanged(self):
        toggle = self._fn_body("chartSetLegendHidden")
        self.assertIn("classList.add('chart-readout-active')", toggle)
        self.assertIn("classList.remove('chart-readout-active')", toggle)

    def test_css_braces_balanced(self):
        for css in (self.base_css, self.linear_css):
            self.assertEqual(css.count("{"), css.count("}"))


if __name__ == "__main__":
    unittest.main()
