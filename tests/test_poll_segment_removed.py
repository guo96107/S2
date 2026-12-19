"""审计缺陷 2/3 的防回归：实时采样按钮整体移除，index.html 标签平衡。"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class PollSegmentRemovedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = "\n".join(
            (PUBLIC / f).read_text(encoding="utf-8")
            for f in ("style.css", "wocyber-compat.css", "apple-design.css", "linear-design.css")
        )

    def test_poll_segment_dom_removed(self):
        self.assertNotIn('id="poll-seg"', self.html)
        self.assertNotIn("data-poll=", self.html)
        self.assertNotIn("poll-live", self.html)
        self.assertNotIn("live-dot", self.html)

    def test_poll_segment_dead_code_removed(self):
        for token in ("initPollSeg", "POLL_CHOICES", "POLL_KEY", "s2-poll-sec"):
            self.assertNotIn(token, self.js, token)
        self.assertNotIn(".seg-poll", self.css)
        self.assertNotIn("#poll-seg", self.css)

    def test_pollsec_still_present_for_chart_window(self):
        self.assertIn("function loadPollSec()", self.js)
        self.assertIn("let pollSec = loadPollSec();", self.js)
        self.assertIn("pollSec * 1000", self.js)

    def test_html_tags_balanced(self):
        void = {"input", "br", "hr", "img", "meta", "link", "source", "area",
                "base", "col", "embed", "param", "track", "wbr"}
        tracked = {"div", "main", "section", "nav", "aside", "header", "footer",
                   "article", "form", "table", "ul", "ol", "li", "span", "button",
                   "label", "select", "option", "textarea", "p"} | {"h%d" % i for i in range(1, 7)}
        stack = []
        for lineno, line in enumerate(self.html.splitlines(), 1):
            line = re.sub(r"<!--.*?-->", "", line)
            for m in re.finditer(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)>", line):
                close, name, self_close = m.group(1), m.group(2).lower(), m.group(3)
                if name not in tracked or self_close:
                    continue
                if close:
                    self.assertTrue(stack and stack[-1][0] == name,
                                    "unbalanced </%s> at line %d" % (name, lineno))
                    stack.pop()
                else:
                    stack.append((name, lineno))
        self.assertEqual(stack, [], "unclosed tags: %s" % stack)

    def test_port_url_line_above_save_button(self):
        self.assertLess(
            self.html.index('class="cur-url-line"'),
            self.html.index('id="port-save"'),
        )
        self.assertIn("#card-port .port-block .btns{margin-top:auto!important}", self.css)

    def test_term_help_circle_matches_other_cards(self):
        self.assertRegex(
            self.css,
            r"#card-term \.run-note>summary::before\{\s*margin:0!important;",
        )

    def test_version_bumps_for_changed_assets(self):
        self.assertIn('href="style.css?v=317"', self.html)
        self.assertIn('href="wocyber-compat.css?v=316"', self.html)
        self.assertIn('href="apple-design.css?v=207"', self.html)
        self.assertIn('href="linear-design.css?v=348"', self.html)
        self.assertIn('src="app.js?v=402"', self.html)


if __name__ == "__main__":
    unittest.main()
