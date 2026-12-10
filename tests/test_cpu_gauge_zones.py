"""CPU 温度表盘三档配色回归（2026-12-06，0.0.7.36）。

设计口径（对齐 RK3568 的 thermal 分级与内置风扇曲线）：

    绿  < 70℃    正常
    橙  70–84℃   偏高（风扇 T3=72 已到 70% 转速，T4=80 全速）
    红  ≥ 85℃    过热（RK3568 thermal 降频 trip 常在 80–85℃）

锁四件事：

1. 阈值就是 70 / 85，量程 100（0.0.7.37 从 120 收紧）—— 与风扇曲线锚点一致。
2. 主弧按阈值切三段（arc-z1/z2/z3），每段独立 dasharray 点亮；
   外圈细带（zg/zw/zc）同口径分三段，当前档高亮。
3. 档位判定带回落迟滞：阈值附近抖 1℃ 不会来回闪色，但升温跨档是即时的。
4. 界面文案统一用「CPU」，不再出现「处理器」。
"""
import pathlib
import shutil
import subprocess
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"
NODE = shutil.which("node")


def run_js(expr):
    out = subprocess.run([NODE, "-e", expr], capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return out.stdout.strip()


def extract_js(src, *names):
    """把 app.js 里若干个顶层 function 原样取出来，拼成可在 node 里跑的一段。"""
    chunks = []
    for name in names:
        start = src.index("function %s(" % name)
        nxt = src.find("\nfunction ", start + 1)
        chunks.append(src[start:nxt if nxt > 0 else len(src)])
    return "\n".join(chunks)


class GaugeZoneLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.core = extract_js(cls.js, "gNum", "gHas", "gClamp", "gLv", "gLevel", "gSegs", "gLevelH")

    def test_thresholds_are_70_and_85(self):
        self.assertIn("{ id: 'g-cpu', label: 'CPU 温度', max: 100, warn: 70, crit: 85, unit: '℃' }", self.js)
        self.assertIn("gaugeSet({ id: 'g-cpu', label: 'CPU 温度', max: 100, warn: 70, crit: 85, unit: '℃'", self.js)

    @unittest.skipUnless(NODE, "需要 node 才能执行分段逻辑")
    def test_segments_split_at_thresholds(self):
        got = run_js(self.core + "\nconsole.log(JSON.stringify(gSegs({warn:70,crit:85},100)))")
        self.assertEqual(got, "[[0,70],[70,85],[85,100]]")

    @unittest.skipUnless(NODE, "需要 node 才能执行分段逻辑")
    def test_segments_degrade_to_single_track_without_thresholds(self):
        got = run_js(self.core + "\nconsole.log(JSON.stringify(gSegs({},100)))")
        self.assertEqual(got, "[[0,100]]")

    @unittest.skipUnless(NODE, "需要 node 才能执行分段逻辑")
    def test_level_hysteresis_holds_on_the_way_down_only(self):
        expr = self.core + """
var g = {warn: 70, crit: 85, max: 100}, el = {};
var out = [];
out.push(gLevelH(el, 56, g));    // ok
out.push(gLevelH(el, 75, g));    // 升温跨档：立即 warn
out.push(gLevelH(el, 69.4, g));  // 跌回阈值上方 1℃ 内：仍留 warn
out.push(gLevelH(el, 68.4, g));  // 跌出迟滞带：回 ok
out.push(gLevelH(el, 88, g));    // 立即 crit
out.push(gLevelH(el, 84.5, g));  // 仍留 crit
console.log(JSON.stringify(out));
"""
        self.assertEqual(run_js(expr), '["ok","warn","warn","ok","crit","crit"]')

    @unittest.skipUnless(NODE, "需要 node 才能执行分段逻辑")
    def test_boot_resets_hysteresis(self):
        # boot 动画从满量程扫下来会把档位带到 crit，收尾必须清掉迟滞状态，
        # 否则真实读数落在阈值下方 1℃ 内会被卡在上一档。
        self.assertIn("el.__lvlH = null; gPaint(el, el.__g.v", self.js)


class GaugeZoneMarkupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")

    def test_main_arc_is_rendered_as_three_paths(self):
        self.assertIn("'<path class=\"arc arc-z' + (i + 1) + '\"", self.js)
        self.assertIn("el.__arcs = [].slice.call(el.querySelectorAll('.arc'));", self.js)
        # 每段各自点亮，不再有整条弧写死 dasharray 的老写法
        self.assertNotIn("el.__arc.style.strokeDasharray", self.js)

    def test_outer_band_has_three_zones(self):
        for cls in ("zg", "zw", "zc"):
            self.assertIn('class="%s"' % cls, self.js)
        self.assertIn(".gauge .zg{stroke:var(--ok)}", self.css)
        self.assertIn(".gauge .zw{stroke:var(--warn)}", self.css)
        self.assertIn(".gauge .zc{stroke:var(--crit)}", self.css)
        # 当前档高亮 / 无数据压暗
        self.assertIn(".gauge.ok .zg,.gauge.warn .zw,.gauge.crit .zc{opacity:1}", self.css)
        self.assertIn(".gauge.na .zg,.gauge.na .zw,.gauge.na .zc{opacity:.16}", self.css)

    def test_arc_segment_colors_beat_legacy_rules(self):
        # style.css 里 .gauge.warn .arc{stroke:var(--warn)} 是 3 个 class 特异性，
        # 分段色必须同样用 3 个 class 且更晚加载，否则会被整条染色盖掉。
        for cls, var in (("arc-z1", "--ok"), ("arc-z2", "--warn"), ("arc-z3", "--crit")):
            self.assertIn(".gauge .arc.%s{stroke:var(%s)}" % (cls, var), self.css)


class CpuWordingTests(unittest.TestCase):
    def test_no_processor_wording_left_in_ui(self):
        for name in ("index.html", "app.js"):
            text = (PUBLIC / name).read_text(encoding="utf-8")
            self.assertNotIn("处理器", text, "%s 里还残留「处理器」" % name)

    def test_gauge_labels_use_cpu(self):
        js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        self.assertIn("label: 'CPU 温度'", js)
        self.assertIn("label: 'CPU 占用'", js)


if __name__ == "__main__":
    unittest.main()
