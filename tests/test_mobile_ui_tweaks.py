"""Guard the mobile UI tweaks and left/right page swipe in the working tree.

0.0.7.17 shipped two rules that looked right but could not work on a phone:
- max-height:60vh is only an upper bound, so the cards stayed at their natural
  height (driven by min-height:300px and content).
- the buzzer label rule depended on CSS :has(), which some fnOS WebViews do
  not support; those WebViews dropped the whole rule.

The swipe feature must keep the same radio as the single source of truth so
the bottom tabs stay in sync, must not hijack vertical scroll or horizontal
controls, and must animate the page change.
"""
import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


def source(rel):
    return (PUBLIC / rel).read_text(encoding="utf-8")


class MobileUITweaksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = source("linear-design.css")
        cls.base_css = source("style.css")
        cls.html = source("index.html")
        cls.js = source("app.js")

    def test_cards_are_forced_to_60vh_not_merely_capped(self):
        self.assertIn(
            "#card-term,#card-patches{min-height:60vh!important;max-height:60vh!important}",
            self.css,
        )
        # 0.0.7.17 signature: an upper bound only, which never grows a card.
        self.assertNotIn(
            "#card-term,#card-patches{max-height:60vh!important}",
            self.css,
        )

    def test_buzzer_label_rule_does_not_need_has(self):
        self.assertIn(
            "#card-buzzer .big .ms-label{font-size:11px!important}",
            self.css,
        )
        # 0.0.7.17 signature: dropped entirely by WebViews without :has().
        self.assertNotIn(
            ".card:has(#b-ms) .big .ms-label{font-size:10.5px!important}",
            self.css,
        )

    def test_rules_stay_inside_the_mobile_media_query(self):
        # Keep the tweaks phone-only; desktop layout must not change.
        m = re.search(r"@media\(max-width:620px\)\{\s*"
                      r"#card-term,#card-patches\{min-height:60vh!important;"
                      r"max-height:60vh!important\}\s*"
                      r"#card-buzzer \.big \.ms-label\{font-size:11px!important\}\s*\}",
                      self.css)
        self.assertIsNotNone(m, "mobile rules are missing or no longer grouped")

    def test_mobile_card_gap_is_eight_px(self):
        self.assertIn(
            '.view[data-view="overview"]>.grid{row-gap:8px!important}',
            self.css,
        )

    def test_versioned_assets_are_bumped(self):
        self.assertIn('href="style.css?v=317"', self.html)
        self.assertIn('href="linear-design.css?v=348"', self.html)
        self.assertIn('src="app.js?v=403"', self.html)
        self.assertNotIn('href="style.css?v=311"', self.html)
        self.assertNotIn('href="linear-design.css?v=279"', self.html)
        self.assertNotIn('src="app.js?v=357"', self.html)

    def test_range_container_does_not_turn_blue(self):
        # The 28px input box must not get a focus outline or UA tap highlight;
        # only the track/thumb may use the accent color.
        self.assertIn("-webkit-tap-highlight-color:transparent", self.base_css)
        self.assertIn("input[type=range]:focus,\ninput[type=range]:focus-visible{outline:none}",
                      self.base_css)
        self.assertIn("input[type=range]:focus-visible::-webkit-slider-thumb",
                      self.base_css)

    def test_swipe_uses_single_touch_and_horizontal_dominance(self):
        self.assertIn("e.touches.length !== 1", self.js)
        self.assertIn("swipe.decided", self.js)
        self.assertIn("ady > 10 && ady > adx", self.js)
        self.assertIn("adx > 10 && adx > ady", self.js)
        # Native vertical scrolling must never be blocked by the swipe block.
        m = re.search(r"\(function initMobilePageTop\(\) \{.*?\n\}\)\(\);", self.js, re.S)
        self.assertIsNotNone(m, "mobile page IIFE not found")
        self.assertNotIn("preventDefault", m.group(0))

    def test_swipe_skips_interactive_and_horizontal_controls(self):
        self.assertIn("NO_SWIPE_SEL", self.js)
        for sel in ("'input'", "'select'", "'button'", "'label'",
                    "'.seg'", "'.ovr-seg'", "'.chart'", "'#m-tabbar'"):
            self.assertIn(sel, self.js)
        self.assertIn("swipeBlocked(e.target)", self.js)

    def test_swipe_writes_radio_and_syncs_tabs(self):
        self.assertIn("target.checked = true", self.js)
        self.assertIn("syncPageClass()", self.js)
        self.assertIn("setPage(dx < 0 ? 'mp-script' : 'mp-overview', true)", self.js)
        # Existing fallback class path must stay intact for WebViews without :has().
        self.assertIn("m-page-script", self.js)
        self.assertIn("m-page-overview", self.js)

    def test_swipe_has_follow_finger_and_transition(self):
        self.assertIn("m-swipe-active", self.css)
        self.assertIn("transform:translate3d(var(--m-swipe-x,0),0,0)", self.css)
        self.assertIn("animation:mPageInNext", self.css)
        self.assertIn("animation:mPageInPrev", self.css)
        self.assertIn("@keyframes mPageInNext", self.css)
        self.assertIn("@keyframes mPageInPrev", self.css)
        self.assertIn("animateSwitch(dir)", self.js)

    def test_chart_readout_avoids_pointer_occlusion(self):
        self.assertIn('id="chart-readout"', self.html)
        self.assertIn(".chart-readout.on", self.base_css)
        self.assertIn("function chartShowReadout(best)", self.js)
        self.assertIn("e.pointerType === 'touch'", self.js)
        # Touch must not use the pointer-following tooltip, and lifting the
        # finger must not immediately hide the header readout.
        self.assertIn("function chartTipPos(px, py, W, tw, th, ih, padR, padT)", self.js)
        self.assertIn("if (!isTouch(e)) chartTipOff();", self.js)
        self.assertIn("setTimeout(chartReadoutOff, 3000)", self.js)

    def test_css_braces_balanced(self):
        self.assertEqual(self.css.count("{"), self.css.count("}"))


if __name__ == "__main__":
    unittest.main()
