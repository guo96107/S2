"""系统信息卡回归断言（2026-12-02）。

覆盖曾经踩过的坑：
1. /api/sensor 与 /api/state 都必须带同一组字段 —— 两条轮询链路都会刷这张卡，
   缺字段的那一帧会把内容闪成「—」；
2. 首次 innerHTML 构建必须转义后端字符串（hostname / 分组标题都来自后端或配置）；
3. 增量刷新保留四元组兼容分支，避免旧缓存 DOM 只刷一个 .v；
4. 分组标题是 info-grid 子元素，布局锚点必须用 class，不能再用 :nth-child()；
5. 网络只做文字状态色，不能出现绿点；启动时间保持完整日期文本。
"""
import io
import os
import pathlib
import subprocess
import sys
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "s2hwctl" / "app" / "server"
PUBLIC = SERVER / "public"

INFO_FIELDS = (
    "hostname", "host_model", "sys_version", "boot_time", "cpu",
    "mem_pct", "mem_used", "mem_total", "net_link", "hdd_pwr", "disks", "port",
)


def load_hwctl():
    """Windows 上 fcntl/os.geteuid 缺失，用桩导入真实采集模块；子进程一律返回失败，
    避免调用本机 smartctl 产生 GBK 解码噪音。"""
    if "hwctl" in sys.modules:
        return sys.modules["hwctl"]
    fake = types.ModuleType("fcntl")
    fake.LOCK_EX = 2
    fake.LOCK_NB = 4
    fake.flock = lambda *a, **k: None
    sys.modules["fcntl"] = fake
    if not hasattr(os, "geteuid"):
        os.geteuid = lambda: 0
    sys.path.insert(0, str(SERVER))
    import hwctl
    # 不要全局替换 subprocess.run：它是同一个模块对象，会污染其他测试里的
    # subprocess.check_output（例如趋势卡提示位置测试）。只在具体测试里局部 patch。
    return hwctl


def fake_run(args, *a, **k):
    return subprocess.CompletedProcess(args, 1, "", "")


class InfoCardRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")
        cls.compat = (PUBLIC / "wocyber-compat.css").read_text(encoding="utf-8")
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")

    def test_both_poll_sources_carry_card_fields(self):
        hwctl = load_hwctl()
        with mock.patch.object(hwctl.subprocess, "run", side_effect=fake_run):
            sensor = hwctl.collect_sensor()
            status = hwctl.collect_status()
        for key in INFO_FIELDS:
            self.assertIn(key, sensor, "sensor 缺字段: " + key)
            self.assertIn(key, status, "status 缺字段: " + key)

    def test_sys_version_reads_fnos_version_file(self):
        """飞牛版本号只认 /usr/trim/etc/version，显示成「fnOS X.Y.Z」。

        用户给的查询命令就是 `cat /usr/trim/etc/version`，界面上必须与之一致；
        不能再从 /etc/os-release 取（那是底层 Debian 的发行版名，跟设备无关）。
        """
        hwctl = load_hwctl()

        def fake_open(path, *a, **k):
            if str(path) == hwctl.FNOS_VERSION_FILE:
                return io.StringIO("0.9.2\n")
            return io.StringIO('NAME="Debian GNU/Linux"\nVERSION_ID="12"\n')

        with mock.patch("builtins.open", side_effect=fake_open):
            self.assertEqual(hwctl.sys_version(), "fnOS 0.9.2")

    def test_fnos_version_file_parsing_variants(self):
        """版本文件可能出现的几种写法都要能抠出版本号。"""
        hwctl = load_hwctl()
        cases = (
            ("0.9.2\n", "0.9.2"),
            ("V0.9.2", "0.9.2"),
            ('VERSION="0.9.2"\n', "0.9.2"),
            ("version=0.9.2", "0.9.2"),
            ('{"version": "0.9.2", "build": 1}', "0.9.2"),
            ("  1.2.3.4  ", "1.2.3.4"),
            ("", ""),
            ("no version here", ""),
        )
        for raw, expected in cases:
            with mock.patch("builtins.open", mock.mock_open(read_data=raw)):
                self.assertEqual(hwctl._read_version_number(hwctl.FNOS_VERSION_FILE),
                                 expected, "解析失败: %r" % raw)

    def test_sys_version_falls_back_to_os_release(self):
        """飞牛版本文件不存在时（非飞牛发行版），仍能显示发行版名。"""
        hwctl = load_hwctl()

        def fake_open(path, *a, **k):
            if str(path) == hwctl.FNOS_VERSION_FILE:
                raise FileNotFoundError(path)
            return io.StringIO('NAME="Debian GNU/Linux"\nVERSION_ID="12"\n')

        with mock.patch("builtins.open", side_effect=fake_open):
            self.assertEqual(hwctl.sys_version(), "Debian GNU/Linux 12")

    def test_static_collect_fields_are_cached_across_both_endpoints(self):
        hwctl = load_hwctl()
        with mock.patch.dict(hwctl._STATIC_COLLECT, {"t": 0.0, "val": {}}), \
             mock.patch.object(hwctl, "host_model", side_effect=["model-a", "model-b"]) as model, \
             mock.patch.object(hwctl.subprocess, "run", side_effect=fake_run):
            a = hwctl.collect_sensor()
            b = hwctl.collect_status()
        self.assertEqual(a["host_model"], "model-a")
        self.assertEqual(b["host_model"], "model-a")
        self.assertEqual(model.call_count, 1)

    def test_write_invalidates_static_cache_for_led_override(self):
        """改灯光后必须立刻读到新值，不能被 60 秒静态缓存挡住或回写旧值。"""
        hwctl = load_hwctl()
        def kv(p, *a, **k):
            if "led-override" in str(p):
                return {"POWER_LED": power[0], "SATA_LED": "restore"}
            return {}
        power = ["auto"]
        with mock.patch.dict(hwctl._STATIC_COLLECT, {"t": 0.0, "val": {}}), \
             mock.patch.object(hwctl, "read_kv", side_effect=kv), \
             mock.patch.object(hwctl.subprocess, "run", side_effect=fake_run):
            first = hwctl.collect_status()
            self.assertEqual(first["conf"]["led_override"]["power"], "auto")
            power[0] = "off"                 # 用户把电源灯改成 off
            hwctl.invalidate_state_cache()   # dispatch 写操作后的失效调用
            second = hwctl.collect_status()
            self.assertEqual(second["conf"]["led_override"]["power"], "off")

    def test_static_collect_discards_inflight_result_after_write(self):
        """竞态：采集期间写操作失效缓存，旧值不得在采集结束时回写并锁 TTL。"""
        hwctl = load_hwctl()
        power = ["auto"]
        def kv(p, *a, **k):
            if "led-override" in str(p):
                return {"POWER_LED": power[0], "SATA_LED": "restore"}
            return {}
        invalidated = {"done": False}
        orig_sys_version = hwctl.sys_version
        def slow_sys_version(*a, **k):
            # 模拟在采集中途（读到旧 override 之后）用户改灯光并触发失效。
            if not invalidated["done"]:
                invalidated["done"] = True
                power[0] = "off"
                hwctl.invalidate_state_cache()
            return orig_sys_version(*a, **k)
        with mock.patch.dict(hwctl._STATIC_COLLECT, {"t": 0.0, "val": {}}), \
             mock.patch.object(hwctl, "read_kv", side_effect=kv), \
             mock.patch.object(hwctl, "sys_version", side_effect=slow_sys_version), \
             mock.patch.object(hwctl.subprocess, "run", side_effect=fake_run):
            snap = hwctl.collect_status()
        # 采集读到的旧值可以返回给本次请求，但绝不能写进缓存。
        self.assertEqual(snap["conf"]["led_override"]["power"], "auto")
        self.assertEqual(hwctl._STATIC_COLLECT["val"], {}, "在途旧值不得回写缓存")
        # 下一次请求应读到改后的新值。
        with mock.patch.object(hwctl, "read_kv", side_effect=kv), \
             mock.patch.object(hwctl.subprocess, "run", side_effect=fake_run):
            nxt = hwctl.collect_status()
        self.assertEqual(nxt["conf"]["led_override"]["power"], "off")

    def test_led_list_uses_short_ttl_cache_and_invalidates_on_write(self):
        """LED sysfs 遍历每 2 秒两处调用要命中缓存；写操作后立即重读。"""
        hwctl = load_hwctl()
        calls = {"n": 0}
        def fake_list():
            calls["n"] += 1
            return [{"name": "power:green", "brightness": str(calls["n"])}]
        with mock.patch.dict(hwctl._LED_LIST, {"t": 0.0, "val": None}), \
             mock.patch.object(hwctl, "_list_leds_uncached", side_effect=fake_list):
            a = hwctl.list_leds()
            b = hwctl.list_leds()
            self.assertEqual(calls["n"], 1, "同一 TTL 内应只遍历一次 sysfs")
            self.assertEqual(a[0]["brightness"], "1")
            self.assertEqual(b[0]["brightness"], "1")
            hwctl.invalidate_state_cache()
            c = hwctl.list_leds()
            self.assertEqual(calls["n"], 2, "写操作后应清缓存并重读")
            self.assertEqual(c[0]["brightness"], "2")

    def test_state_cache_is_bounded(self):
        hwctl = load_hwctl()
        old = hwctl._STATE_MAX_KEYS
        try:
            hwctl._STATE_MAX_KEYS = 3
            hwctl._STATE_CACHE.clear()
            for i in range(12):
                hwctl._state_cached("key-%d" % i, lambda i=i: i)
            self.assertLessEqual(len(hwctl._STATE_CACHE), 3)
        finally:
            hwctl._STATE_MAX_KEYS = old
            hwctl._STATE_CACHE.clear()

    def test_first_render_escapes_backend_values(self):
        self.assertIn("function escHtml(v)", self.js)
        self.assertIn("var value = r[1] || '—';", self.js)
        self.assertIn("escHtml(value)", self.js)
        self.assertIn("escHtml(label)", self.js)
        # 分组标题也走同一条转义路径
        self.assertIn("escHtml(r[2])", self.js)

    def test_four_tuple_refresh_updates_both_values(self):
        self.assertIn("var vals = cells[i].querySelectorAll('.v');", self.js)
        self.assertIn("rows[i][1 + j * 2]", self.js)

    def test_hdd_row_carries_sleep_state_and_power_row_is_gone(self):
        self.assertIn("var hddSleep = d.hdd_pwr === 'standby' || d.hdd_pwr === 'sleeping';", self.js)
        self.assertIn("['硬盘', hddSleep ? '休眠' : diskCount(d.disks) + ' 块']", self.js)
        self.assertNotIn("['电源', hddP]", self.js)
        # 设备名后面不再插「、」等多余符号
        self.assertNotIn("info-sep", self.js)

    def test_device_name_and_model_are_two_rows(self):
        self.assertIn("['设备名称', d.hostname || '—', '设备'],", self.js)
        self.assertIn("['设备型号', d.host_model || '—'],", self.js)
        self.assertNotIn("dev-pair", self.css)
        self.assertNotIn("info-sep", self.css)
        # 前两行都通栏，且标签/值样式与下面普通行同口径；
        # 分组标题会插入 info-grid，不能再依赖 nth-child 定位
        self.assertIn("#card-info .info-grid .cell-dev-name,\n#card-info .info-grid .cell-dev-model{", self.css)
        self.assertIn("#card-info .info-grid .cell-dev-name .k::before,\n#card-info .info-grid .cell-dev-model .k::before{content:none}", self.css)
        self.assertNotIn(".info-cell:nth-child(1)", self.css)
        self.assertNotIn(".info-cell:nth-child(2)", self.css)

    def test_grouped_layout_status_and_interactions(self):
        # 分组保持在三处：设备 / 系统与内核 / 运行状态
        self.assertIn("['设备名称', d.hostname || '—', '设备']", self.js)
        self.assertIn("['系统版本', d.sys_version || '—', '系统与内核']", self.js)
        # 字段名写全，避免「架构」被误读成 CPU 架构
        self.assertIn("['内核版本', kernShort]", self.js)
        self.assertIn("['系统架构', d.arch || '—']", self.js)
        self.assertNotIn("['内核', kernShort]", self.js)
        self.assertNotIn("['架构', d.arch", self.js)
        self.assertIn("['网络', net.up === true ? '已连接' : (net.up === false ? '未连接' : '—'), '运行状态']", self.js)
        # 启动时间维持后端完整文本，不做「今天 + 日期」重写
        self.assertIn("['启动时间', d.boot_time || '—']", self.js)
        self.assertNotIn("hwText('hw-cpu-temp'", self.js)
        # 网络只有文字状态色，没有圆点；端口可点击跳转；
        # 设备名/型号/CPU 型号是纯文字，不再有可复制值的描边与提示
        self.assertIn("if (label === '网络' && value === '已连接') return ' st-ok';", self.js)
        self.assertIn("#card-info .info-grid .v.st-ok::before,\n#card-info .info-grid .v.st-bad::before{content:none}", self.css)
        self.assertIn("#card-info .info-grid .v.st-link{", self.css)
        self.assertNotIn("#card-info .info-grid .v.copyable{", self.css)
        self.assertNotIn("copyable", self.js)
        self.assertNotIn("function infoCopy", self.js)
        self.assertNotIn("点击设备名称、设备型号或 CPU 型号可复制", self.html)
        # 0.0.7.39：端口并入状态带，不再通栏，也不再需要专用类
        self.assertNotIn("cell-port", self.css)
        self.assertIn("#card-info .info-grid .cell-status{", self.css)
        # 卡头刷新指示已按用户要求移除，不留死代码
        self.assertNotIn("info-fresh", self.html)
        self.assertNotIn("INFO_FRESH_TS", self.js)
        self.assertNotIn("infoFresh(", self.js)
        self.assertNotIn("#card-info .info-fresh", self.css)

    def test_info_card_header_only_shows_title(self):
        self.assertIn('<div class="card-hd"><h2>系统信息</h2><div class="spacer"></div></div>', self.html)
        card = self.html.split('id="card-info"', 1)[1].split('</section>', 1)[0]
        self.assertNotIn('监控', card)

    def test_card_header_decorative_dots_removed(self):
        # 卡头右上角的装饰蓝点 .hd-dot 按用户要求整体移除（脚本窗口/执行日志/自定义模块）
        self.assertNotIn('class="hd-dot"', self.html)
        self.assertNotIn(".hd-dot{", self.css)
        self.assertNotIn(".hd-dot{", self.compat)

    def test_cpu_memory_strip_removed_from_info_card(self):
        """0.0.7.37：卡内 CPU / 内存指标带整体删除（用户要求）。

        这两项的实时读数已由顶部仪表盘承担（CPU 温度 / CPU 占用 / 内存占用），
        卡内再来一套既占高度又和仪表盘数值打架。删的是整条 DOM + 渲染函数 + 样式，
        不留「有 id 没渲染」或「有样式没节点」的半截代码。
        """
        for token in ('hw-strip', 'hw-block', 'hw-cpu', 'hw-mem', 'hw-bar', 'hw-pct'):
            self.assertNotIn(token, self.html, "index.html 里还残留 %s" % token)
            self.assertNotIn(token, self.css, "linear-design.css 里还残留 %s" % token)
        for fn in ('function renderHw', 'function hwText', 'function hwBar', 'function hwCpuName'):
            self.assertNotIn(fn, self.js, "app.js 里还残留 %s" % fn)
        # 渲染入口不能再调已删除的函数
        self.assertNotIn('renderHw(d)', self.js)
        # 卡内只留设备与环境信息网格
        self.assertIn('<div class="info-grid" id="info-grid">', self.html)
        self.assertIn("#card-info .info-grid{padding-inline:24px}", self.css)
        # hwFreq 仍被 CPU 占用仪表的副标题使用，不能顺手删掉
        self.assertIn('cpuBits.push(hwFreq(d.cpu.cur_mhz)', self.js)

    def test_hdd_icons_centered_groups_and_foot_font(self):
        self.assertIn("function hddIcon(on)", self.js)
        self.assertIn("hddIcon(n > 0) + hddIcon(n > 1)", self.js)
        self.assertIn('class="hdd-ico', self.js)
        # 0.0.7.31 拟物化：机身/主轴/指示灯分层，尺寸放大到 22×15.5
        self.assertIn("viewBox=\"0 0 22 15.5\"", self.js)
        self.assertIn("width:22px;height:15.5px;", self.css)
        for cls in ("shadow", "shell", "rim", "dome", "hub", "pin", "bezel", "glow", "led"):
            self.assertIn('class="%s"' % cls, self.js)
        # 图标 HTML 必须按状态缓存且 id 稳定：renderInfo 用 innerHTML 字符串比较
        # 判断是否重绘，字符串一变就会每 2 秒白重排一次
        self.assertIn("var uid = 'hdd-' + key;", self.js)
        self.assertIn("if (HDD_ICON_HTML[key]) return HDD_ICON_HTML[key];", self.js)
        self.assertIn("fill=\"url(#' + uid + '-b)\"", self.js)
        self.assertNotIn("++hddSeq", self.js)
        # 无盘走灰色：只换 --hdd-base 一个变量，全部渐变自动跟灰
        self.assertIn("#card-info .hdd-ico.off{--hdd-base:", self.css)
        # 分组标题居中（用户明确要求，不靠左），左右各一条等长细线
        self.assertIn("display:flex;align-items:center;justify-content:center;gap:9px;", self.css)
        self.assertIn("#card-info .info-grid .info-group::before,\n#card-info .info-grid .info-group i{", self.css)
        self.assertNotIn("#card-info .info-grid .info-group::before{content:none}", self.css)
        # 启动时间与普通读数同字号，但更轻（它是「记录」，不是「读数」）
        self.assertIn("font-size:12.5px;font-weight:500;line-height:1.4;", self.css)

    def test_info_card_has_no_duplicate_cpu_memory_readout(self):
        # 指标带删除后，卡片里只剩一份 CPU / 内存信息（在顶部仪表盘），
        # 这里锁住「不再有第二份」，避免以后又加回来造成数值不一致。
        # 注释里会提到这些词（说明为什么删），所以先剥掉 HTML 注释再断言。
        import re
        card = self.html.split('id="card-info"', 1)[1].split('</section>', 1)[0]
        card = re.sub(r'<!--.*?-->', '', card, flags=re.S)
        for token in ('hw-', '内存占用', 'CPU 占用'):
            self.assertNotIn(token, card, "系统信息卡里还有 %s" % token)

    def test_status_band_and_footer(self):
        """0.0.7.39：底部三项收成一条状态带，页脚改成「实线 + 通栏行」。

        旧版给网络/端口做了填充胶囊、给启动时间做了描边方框 —— 一张卡里
        同时存在淡底块、虚线行、填充胶囊、描边方框四种容器语言。
        现在状态只靠版式（一行三块、标签在上）和文字色区分，
        页脚用一条实线收尾，容器语言收敛成两种。
        """
        # 三项同属状态带，各占 2 格（6 栅格里正好一行三项）
        self.assertIn(
            "if (label === '网络' || label === '硬盘' || label === '端口') cls += ' cell-status';",
            self.js)
        self.assertIn("#card-info .info-grid .cell-status{\n  grid-column:span 2;", self.css)
        # 状态值只用文字色，不再做填充胶囊
        self.assertIn("#card-info .info-grid .v.st-ok{color:var(--ok)}", self.css)
        self.assertNotIn("background:var(--ok-soft);", self.css)
        self.assertNotIn("background:var(--accent-soft);", self.css)
        # 页脚：一条实线上边，无描边、无底色
        self.assertIn("border-top:1px solid var(--a-line,var(--line));", self.css)
        self.assertNotIn("border:1px solid var(--line,var(--a-line));", self.css)

    def test_countdown_never_shows_zero_minutes(self):
        """距下次关机不足 1 分钟时不能显示「0分」——用户截图反馈过。"""
        self.assertIn("if (mins < 1) {", self.js)
        self.assertIn("hint.textContent = '不足1分';", self.js)
        # 原来的写法会把 0 直接拼成「0分」
        self.assertNotIn("(m + '分')", self.js.split("if (mins < 1) {")[0])

    def test_identity_rows_are_plain_rows(self):
        """0.0.7.40：身份块取消淡灰底，退回两行普通属性行（用户要求去灰）。

        0.0.7.39 的全卡唯一色块读起来像「这一行被选中」，而且带底色时
        左右要缩进 12px，标签列比属性表右移 10px，全卡出现两条标签竖线。
        现在无底色、无圆角、左右内缩回到 2px，层级只由字号承担。
        """
        self.assertIn("#card-info .info-grid .cell-dev-name,\n#card-info .info-grid .cell-dev-model{", self.css)
        self.assertNotIn("background:color-mix(in srgb,var(--a-text,var(--fg)) 6%,transparent);", self.css)
        self.assertNotIn("border-radius:12px 12px 0 0;", self.css)
        self.assertNotIn("border-radius:0 0 12px 12px;", self.css)
        # 两行都是「虚线底边」的行，与下面属性表同一套语言
        self.assertIn("background:none;", self.css)
        self.assertIn("border-bottom:1px dashed var(--a-line,var(--line));", self.css)
        # 主值 15px，与下面所有 12.5px 的读数拉开一档
        self.assertIn("#card-info .info-grid .cell-dev-name .v{", self.css)
        self.assertIn("font-size:15px;", self.css)
        # 规格行不再带底色/圆角（第二块淡底已取消）
        self.assertNotIn("#card-info .info-grid .cell-spec{\n  grid-column:1 / -1;\n  padding:5px 12px;", self.css)
        # 分组标题统一用 .info-group，不再有只为补偿规格卡下边距而存在的专用类
        self.assertNotIn("info-group-sys", self.js)
        self.assertNotIn("info-group-sys", self.css)

    def test_info_card_sinks_to_bottom_when_stacked(self):
        """非桌面档（手机单列 / 平板 auto-fit）「系统信息」都必须在最下端。

        DOM 里 #card-info 排在脚本窗口/执行日志/自定义模块之前（桌面端靠
        grid-row:4 + 列号定位，DOM 顺序不参与视觉）。一旦窗口进到自动流区间，
        它就会夹在中间。用 order 排到最后一格。
        """
        self.assertIn(".view[data-view=\"overview\"]>.grid>#card-info{order:3}", self.compat)
        # 两个降级档都要有：≤620 单列、621–1100 平板 auto-fit
        for block in ("@media(max-width:620px){",
                      "@media(min-width:621px) and (max-width:1100px){"):
            self.assertIn(block, self.compat)
            seg = self.compat.split(block, 1)[1].split("\n}", 1)[0]
            self.assertIn("#card-info{order:3}", seg, block)
        # 桌面端定位锚点不能被顺手删掉（源文件里 ID 与 { 之间是对齐用的空格）
        compact = "".join(self.css.split())
        self.assertIn("#card-info{grid-column:46/span15!important;grid-row:4!important}", compact)


if __name__ == "__main__":
    unittest.main()
