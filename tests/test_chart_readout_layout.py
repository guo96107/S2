"""温度趋势卡头读数条（0.0.7.68 起）布局与交互守卫。

需求：删掉卡头「CPU / 硬盘 / 峰值」数值徽标与右侧线条图例，只保留一行
带彩色圆点的实时读数「● CPU 56°  ● 硬盘 43°  ● 转速 45%」，右对齐、圆点加大，
数值随每个采样点实时刷新。手机端触摸查看某点时仍临时切成「时间 + 该点数值」，
3 秒后恢复实时值并清掉十字线。

桌面端约束沿用 0.0.7.21：没有侧边读数卡，浮层提示框跟随指针。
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
        cls.compat_css = (PUBLIC / "wocyber-compat.css").read_text(encoding="utf-8")
        cls.apple_css = (PUBLIC / "apple-design.css").read_text(encoding="utf-8")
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

    def test_chips_and_line_legend_are_removed(self):
        """0.0.7.68：删掉「CPU/硬盘/峰值」数值徽标与右侧线条图例。"""
        self.assertNotIn('id="chart-stats"', self.html)
        self.assertNotIn('class="chart-stats"', self.html)
        self.assertNotIn('class="legend"', self.html)
        self.assertNotIn('峰值', self.html)
        self.assertNotIn('id="chart-stats"', self.js)
        self.assertNotIn('statsEl', self.js)
        self.assertNotIn("'<b>峰值 '", self.js)
        self.assertNotIn('.chart-stats', self.base_css + self.compat_css + self.apple_css)
        self.assertNotIn('.legend{', self.base_css)
        self.assertNotIn('.legend i', self.base_css)
        self.assertNotIn('.legend{', self.apple_css)

    def test_readout_is_single_right_aligned_live_strip(self):
        """读数条是卡头唯一元素：右对齐，带彩色圆点。"""
        m = re.search(
            r'<div class="chart-legend-slot">\s*'
            r'<span class="chart-readout" id="chart-readout" aria-live="polite"></span>\s*'
            r'</div>',
            self.html, re.S,
        )
        self.assertIsNotNone(m, "readout must be the only child of the header slot")
        self.assertIn(
            ".chart-legend-slot{position:relative;display:flex;align-items:center;"
            "justify-content:flex-end;gap:8px;min-width:0;margin-left:auto}",
            self.base_css,
        )
        self.assertIn(
            ".chart-readout{display:inline-flex;align-items:center;gap:12px;font-size:12px;color:var(--fg);",
            self.base_css,
        )
        # 圆点加大：9×9 实心圆（原来是 9×3 的小横条），手机端 8×8 省宽度
        self.assertIn(
            ".chart-readout i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;flex:none}",
            self.base_css,
        )
        self.assertIn(
            ".chart-readout i{width:8px;height:8px;margin-right:4px}",
            self.base_css,
        )
        # 旧的「读数与图例互斥切换」规则已随图例一起移除
        self.assertNotIn("chart-readout-active", self.base_css)
        self.assertNotIn("chart-readout-active", self.js)
        self.assertNotIn("#card-trend .chart-legend-slot .legend", self.base_css)

    def test_live_values_update_on_every_sample(self):
        """读数条默认就是实时值：每个采样点 drawChart 刷新一次，不再是只在触摸时出现。"""
        self.assertIn("chartPaintLive(last)", self.js)
        self.assertIn("chartPaintLive(null)", self.js)
        live = self._fn_body("chartLiveHtml")
        for need in ("var(--d-cpu)", "var(--d-hdd)", "var(--d-fan)",
                     "CPU ", "硬盘 ", "转速 ",
                     "chartAt(p ? p.cpu : null, '°')",
                     "chartAt(p ? p.hdd : null, '°')",
                     "chartAt(p ? p.fan : null, '%')"):
            self.assertIn(need, live, "chartLiveHtml missing %r" % need)
        paint = self._fn_body("chartPaintLive")
        self.assertIn("if (chartReadoutTimer) return;", paint)   # 点按查看激活时不覆盖历史读数
        self.assertIn("if (html === chartLiveSig) return;", paint)
        self.assertNotIn("chartSetLegendHidden", self.js)

    def test_mobile_readout_stays_three_seconds_then_restores_live(self):
        off = self._fn_body("chartReadoutOff")
        self.assertIn("chartCrossOff()", off)
        self.assertIn("chartPaintLive(TREND.length ? TREND[TREND.length - 1] : null)", off)
        self.assertIn("setTimeout(chartReadoutOff, 3000)", self.js)
        self.assertNotIn("setTimeout(chartReadoutOff, 5000)", self.js)

    def test_mobile_switch_sequence_unchanged(self):
        touch = re.search(r"if \(touchMode\) \{.*?chartShowReadout\(best\);", self.js, re.S)
        self.assertIsNotNone(touch, "touch branch must switch to the header readout")
        self.assertIn("tip.classList.remove('on')", touch.group(0))
        show = self._fn_body("chartShowReadout")
        self.assertIn("el.classList.add('on')", show)
        self.assertLess(
            show.index("el.classList.add('on')"),
            show.index("setTimeout(chartReadoutOff, 3000)"),
        )
        # 抬手不能把 3 秒读数提前收掉
        self.assertNotIn("chartReadoutOff()", self._fn_body("chartTipOff"))

    def test_css_braces_balanced(self):
        for css in (self.base_css, self.linear_css, self.compat_css, self.apple_css):
            self.assertEqual(css.count("{"), css.count("}"))


if __name__ == "__main__":
    unittest.main()
