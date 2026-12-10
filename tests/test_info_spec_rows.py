"""系统信息卡「硬件规格」两行回归（2026-12-06，0.0.7.38）。

用户在 0.0.7.37 要求删掉卡内的 CPU / 内存指标带，随后又要求把
「CPU 型号」与「内存大小」两项补回来，并重做整卡 UI。

锁五件事：

1. 两行确实接进了 infoRows() 这条唯一的数据链路 —— 不新开后端接口，
   也不在 renderInfo 里另起一套分支。
2. CPU 型号清洗掉 x86 的商标符与「CPU @ 3.00GHz」尾巴，ARM 型号原样保留。
3. 内存大小只给总容量（GB 一位小数）；占用率归顶部仪表盘，卡内不重复。
4. 两行由 infoCellClass() 打上 cell-spec 类，CSS 才能做成通栏淡底卡。
5. 整卡层次：设备名称主值 13.5px、规格值 13px、属性值 12.5px、标签 11.5px。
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


class SpecRowsDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")

    def test_rows_go_through_info_rows(self):
        # 两项都必须是 infoRows() 里的普通行，走同一套增量更新
        self.assertIn("['CPU 型号', cpuModelName(d.cpu && d.cpu.model), '硬件规格']", self.js)
        self.assertIn("['内存大小', memSizeText(d)]", self.js)
        # 只有分组首行带组名，第二行留空（否则会再插一个标题）
        self.assertNotIn("['内存大小', memSizeText(d), '硬件规格']", self.js)

    def test_spec_rows_get_their_own_class(self):
        self.assertIn("if (label === 'CPU 型号') cls += ' cell-spec cell-spec-cpu';", self.js)
        self.assertIn("if (label === '内存大小') cls += ' cell-spec cell-spec-mem';", self.js)

    @unittest.skipUnless(NODE, "需要 node 才能执行格式化逻辑")
    def test_cpu_model_name_strips_x86_noise(self):
        core = extract_js(self.js, "cpuModelName")
        cases = {
            "Intel(R) Core(TM) i5-8500 CPU @ 3.00GHz": "Intel Core i5-8500",
            "Intel(R) Xeon(R) Silver 4210R CPU @ 2.40GHz": "Intel Xeon Silver 4210R",
            # ARM 型号不含这些片段，必须原样保留
            "RK3588": "RK3588",
            "Mali-G610 MP4": "Mali-G610 MP4",
            # 空值统一给破折号，不留空白格
            "": "—",
            "   ": "—",
        }
        expr = core + "\nvar c=" + repr(cases).replace("'", '"') + ";"
        expr += """
var out = {};
Object.keys(c).forEach(function (k) { out[k] = cpuModelName(k); });
console.log(JSON.stringify(out));
"""
        got = run_js(expr)
        import json
        self.assertEqual(json.loads(got), cases)

    @unittest.skipUnless(NODE, "需要 node 才能执行格式化逻辑")
    def test_mem_size_text_shows_capacity_only(self):
        core = extract_js(self.js, "memSizeText")
        expr = core + """
var out = [
  memSizeText({mem_total: 31.8}),
  memSizeText({mem_total: 8}),
  memSizeText({mem_total: 0}),
  memSizeText({mem_total: '16.2'}),
  memSizeText({}),
  memSizeText(null)
];
console.log(JSON.stringify(out));
"""
        self.assertEqual(run_js(expr), '["31.8 GB","8.0 GB","—","16.2 GB","—","—"]')

    def test_mem_row_does_not_repeat_usage_percent(self):
        # 占用率在顶部「内存占用」仪表盘，卡内只回答「多大」
        self.assertNotIn("memSizeText(d) + ' · '", self.js)
        self.assertNotIn("'已用 ' +", self.js)


class SpecCardStyleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")

    def test_spec_rows_are_plain_rows_not_a_second_card(self):
        """0.0.7.39：规格两行退回普通属性行。

        0.0.7.38 给它们单独做了第二张淡底卡，结果和身份块两块同色块相撞，
        谁也不是焦点。现在它们是「参数」，和系统版本 / 内核同类，
        只保留通栏 + 虚线行 + 等宽数字，不再有底色和圆角。
        """
        self.assertIn("#card-info .info-grid .cell-spec{", self.css)
        self.assertIn("grid-column:1 / -1;", self.css)
        # 不再有第二块淡底：整段里不该出现给 cell-spec 的背景色
        self.assertNotIn("#card-info .info-grid .cell-spec{\n  grid-column:1 / -1;\n  padding:5px 12px;", self.css)
        # 标签列与其他行同为 60px，全卡标签左缘对齐成一条线
        self.assertIn("#card-info .info-grid .cell-spec .k{letter-spacing:normal}", self.css)
        self.assertNotIn("#card-info .info-grid .cell-spec .k{flex:0 0 76px", self.css)

    def test_identity_rows_drop_the_tinted_block(self):
        """0.0.7.40：身份块去掉淡灰底与圆角，只留两行「虚线行」。

        带底色时两行拼成一张圆角卡；用户要求去灰后，圆角没有承载物
        （无底色时看不见），身份块与属性表统一成同一套行语言。
        """
        self.assertNotIn("border-radius:12px 12px 0 0;", self.css)
        self.assertNotIn("border-radius:0 0 12px 12px;", self.css)
        self.assertIn("#card-info .info-grid .cell-dev-name,\n#card-info .info-grid .cell-dev-model{\n"
                      "  grid-column:1 / -1;\n  min-height:0;\n  padding:0 2px;\n  background:none;", self.css)
        self.assertIn("border-bottom:1px dashed var(--a-line,var(--line));", self.css)

    def test_type_scale_is_layered(self):
        # 四档：15 设备名 / 12.5 读数 / 11.5 标签 / 10.5 分组刻度
        self.assertIn("#card-info .info-grid .cell-dev-name .v{", self.css)
        self.assertIn("font-size:15px;", self.css)
        self.assertIn("font-size:12.5px;\n  font-weight:600;", self.css)
        self.assertIn("font-size:11.5px;\n  font-weight:400;", self.css)
        self.assertIn("font-size:10.5px;font-weight:500;letter-spacing:.1em;", self.css)
        # 容量与型号里的数字按等宽排，轮询刷新时不左右跳
        self.assertIn("font-variant-numeric:tabular-nums;", self.css)


if __name__ == "__main__":
    unittest.main()
