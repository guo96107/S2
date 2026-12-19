"""三端一致性回归断言（2026-12-03，0.0.7.33）。

锁住这一轮 UI/UX 收敛的结论，防止后续改动悄悄退回去：

1. 平板档（621–1100）必须是 auto-fit 多列，不能退回单列；
   趋势图 / 执行日志 / 服务状态 / 仪表行需要横向空间，必须通栏。
2. 触控目标按 `pointer:coarse` 判断，不按屏幕宽度——1024 的平板要 36px，
   1024 的笔记本保持 28px。`.btn.sm` 写死了 height，必须点名覆盖。
3. 数据色与状态色分离：趋势图用 --d-*；仪表默认 --ok，只有风扇仪表
   按「风扇温控」口径分档（停转灰 / <60 绿 / 60–89 橙 / >=90 红）。
4. 已经清掉的硬编码：深色状态条 #7FB0FF、圆角 5px、字重 550/650。
"""
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class UiConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compat = (PUBLIC / "wocyber-compat.css").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")
        cls.style = (PUBLIC / "style.css").read_text(encoding="utf-8")
        cls.apple = (PUBLIC / "apple-design.css").read_text(encoding="utf-8")
        cls.cards = (PUBLIC / "cards.css").read_text(encoding="utf-8")
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.all_css = cls.compat + cls.css + cls.style + cls.apple + cls.cards

    # ---- 1. 平板档 ----
    def test_tablet_tier_uses_auto_fit(self):
        block = self.compat.split("@media(min-width:621px) and (max-width:1100px){", 1)[1].split("\n}", 1)[0]
        self.assertIn("repeat(auto-fit,minmax(300px,1fr))", block)
        # 卡片必须从「强制通栏」改成自动流，否则 auto-fit 没有意义
        self.assertIn("grid-column:auto!important", block)
        # 需要横向空间的四块要通栏
        # 服务状态不跨列：它内容少，跨列会在右侧留一个空洞（ov-fan 挤不进去）
        for cid in ("#gbar", "#card-trend", "#card-term"):
            self.assertIn(cid, block)

    def test_phone_tier_still_single_column(self):
        # 手机档不能被平板档的 auto-fit 带跑，必须仍是单列
        block = self.compat.split("@media(max-width:620px){", 1)[1].split("\n}", 1)[0]
        self.assertIn("grid-column:1 / -1!important", block)

    def test_phone_card_gap_matches_desktop(self):
        # 手机原来 row-gap:16 + margin-bottom:12 = 28px，长页面显得松散；
        # 收紧到 12+4=16px，与桌面观感一致，且桌面/平板规则一行都不动。
        marker = self.css.index("0.0.7.39 手机端卡片间距收紧")
        block = self.css[marker:].split("\n}", 1)[0] + "\n}"
        self.assertIn("@media(max-width:620px){", block)
        self.assertIn('.view[data-view="overview"]>.grid{row-gap:12px!important}', block)
        self.assertIn('.view[data-view="overview"]>.grid>.gbar{margin:0 0 4px!important}', block)
        # 桌面（≥1101）与平板（621–1100）仍走原规则
        self.assertIn("column-gap:0!important;row-gap:16px!important}", self.compat)
        self.assertIn("margin:0 6px}", self.compat)
        self.assertIn("column-gap:16px!important;row-gap:16px!important;", self.compat)
        # 新块排在 0.0.7.38 之后，作为最后加载的覆盖层
        self.assertLess(self.css.index("0.0.7.38 用户要求页头"), marker)

    def test_narrow_desktop_text_and_touch_fixes(self):
        # 1101–1399 窄桌面：风扇锚点 / 蜂鸣器标签允许换行，不再被 ellipsis 截断
        block = self.css[self.css.index("0.0.7.40 窄桌面"):]
        self.assertIn("@media(min-width:1101px) and (max-width:1399px){", block)
        self.assertIn(".fan-row .a{white-space:normal!important", block)
        self.assertIn(".card:has(#b-ms) .sw-inline .sw-row>span{white-space:normal!important", block)
        # 触屏下四个被 wocyber-compat 高特异性写死 28px 的按钮补回 36px
        self.assertIn(".card .btns>.btn#b-test,", block)
        self.assertIn("height:36px!important;min-height:36px!important}", block)
        # 三卡等高同步只对桌面档生效：平板 auto-fit 两列不再被锁成同一高度
        self.assertIn("matchMedia('(max-width:1100px)')", self.js)

    # ---- 2. 触控目标 ----
    def test_touch_targets_keyed_on_pointer_not_width(self):
        self.assertIn("@media(pointer:coarse){", self.css)
        coarse = self.css.split("@media(pointer:coarse){", 1)[1].split("\n}", 1)[0]
        self.assertIn("min-height:36px", coarse)
        # .btn.sm 在 style.css 里 height:28px 写死，光给 .btn 加 min-height 压不住
        self.assertIn(".btn.sm{height:36px;min-height:36px}", coarse)
        self.assertIn(".icon-btn{width:36px;height:36px}", coarse)

    # ---- 3. 数据色 ----
    def test_data_colors_are_separate_from_status_colors(self):
        for tok in ("--d-cpu:var(--accent)", "--d-hdd:var(--teal)",
                    "--d-fan:var(--violet)", "--d-mem:var(--accent)"):
            self.assertIn(tok, self.css)
        # 四块仪表不跟随趋势图的 --d-* 数据色：曾试过让仪表也用 --d-*，用户要求改回。
        # 现在 CPU/硬盘/内存常态 --ok；只有风扇按温控档位着色，见下面的专项断言。
        self.assertNotIn(".gauge .arc{stroke:var(--d", self.css)
        for gid in ("g-cpu", "g-hdd", "g-fan", "g-mem"):
            self.assertNotIn("#%s{--d:" % gid, self.css)
        self.assertIn(".gauge .arc{fill:none;stroke:var(--ok)", self.style)
        self.assertIn(".gauge.warn .arc{stroke:var(--warn)}", self.style)

    def test_chart_uses_the_same_data_colors(self):
        # 趋势图线、面积、卡头读数条圆点、tooltip 全部引用同一组 --d-* 数据色；仪表不跟随。
        # 0.0.7.68：线条图例已删，卡头读数条的圆点改由 app.js 的 chartLiveHtml 渲染。
        self.assertIn('stop-color="var(--d-cpu)"', self.js)
        self.assertIn('stop-color="var(--d-hdd)"', self.js)
        self.assertIn("['cpu', 'var(--d-cpu)', y, true]", self.js)
        self.assertIn("['hdd', 'var(--d-hdd)', y, true]", self.js)
        self.assertIn("['fan', 'var(--d-fan)', yDuty, false]", self.js)
        for tok in ("var(--d-cpu)", "var(--d-hdd)", "var(--d-fan)"):
            self.assertIn('<i style="background:%s"></i>' % tok, self.js)

    def test_fan_gauge_uses_fan_control_levels(self):
        # 风扇仪表与「风扇温控」卡同一口径：<60 绿 / 60–89 橙 / >=90 红。
        # 0.0.7.42：去掉 zeroNa —— 0% 也要照常画指针和外圈，
        # 否则风扇停转时整块表盘变灰，看着像没数据。
        self.assertIn("function gLevel(v, g) {", self.js)
        self.assertNotIn("g.zeroNa", self.js)
        # 0.0.7.36：gPaint 走带迟滞的 gLevelH（阈值附近抖动不再来回闪色），
        # 判定口径仍是 gLevel，这里锁两层的调用关系
        self.assertIn("var max = g.max || 100, lvl = gLevelH(el, v, g);", self.js)
        self.assertIn("function gLevelH(el, v, g) {", self.js)
        self.assertIn("{ id: 'g-fan', label: '风扇转速', max: 100, warn: 60, crit: 90, unit: '%' }", self.js)
        self.assertIn("gaugeSet({ id: 'g-fan', label: '风扇转速', max: 100, warn: 60, crit: 90, unit: '%', v: fan, sub: fanSrcText(d) });", self.js)
        # 与温控卡完全相同的阈值，且优先读 fan_duty（没有才回落 fan_level）
        self.assertIn("var lvl = !duty ? '' : duty >= 90 ? 'lv-hi' : duty >= 60 ? 'lv-mid' : 'lv-lo';", self.js)
        self.assertIn("fan = gNum(d.fan_duty != null ? d.fan_duty : d.fan_level)", self.js)
        # 停转灰用与风扇卡叶轮一致的 --faint，不用 --off；且只作用于这一块仪表
        self.assertIn("#g-fan.na .arc{stroke:var(--faint)}", self.css)
        self.assertNotIn("#g-fan.na .arc{stroke:var(--off)}", self.css)

    def test_brand_name_is_black_in_light_theme(self):
        self.assertIn("0.0.7.38", self.css)
        self.assertIn(':root:not([data-theme="dark"]) .brand-name em{color:#000!important}', self.css)
        self.assertIn('<span class="brand-name"><em>S2硬件控制台</em></span>', self.html)

    # ---- 4. 已清理的硬编码 ----
    def test_hardcoded_blue_is_gone(self):
        self.assertNotIn("#7FB0FF", self.all_css.replace("原来写死 #7FB0FF", ""))

    def test_radius_and_weight_scale_collapsed(self):
        self.assertNotIn("border-radius:5px", self.all_css)
        self.assertNotIn("font-weight:550", self.all_css)
        self.assertNotIn("font-weight:650", self.all_css)

    # ---- 5. 卡片塌成竖条（0.0.7.42） ----
    def test_tablet_columns_win_over_inline_style(self):
        """列定义与间距必须带 !important，压住外部写入的内联样式。

        运行时被外部写进 .grid 的内联 grid-template-columns（DevTools 的 Grid 编辑器、
        布局类扩展、手动改 Styles）优先级高于样式表；一旦变成「60 列 + 16px 间距」，
        59×16=944px 会吃掉全部可用宽度，每列算成 0px，卡片塌成竖条并出现横向滚动条。
        """
        self.assertIn("0.0.7.42", self.compat)
        # 平板档：auto-fit 多列 + 16px 间距，都带 !important
        self.assertIn("grid-template-columns:repeat(auto-fit,minmax(300px,1fr))!important;", self.compat)
        self.assertIn("column-gap:16px!important;row-gap:16px!important;", self.compat)
        # 桌面 60 列档同样带 !important（内联 60 列 + 16px 间距正是塌陷的直接组合）
        self.assertIn(
            '.view[data-view="overview"]>.grid{grid-template-columns:repeat(60,minmax(0,1fr))!important;'
            "column-gap:0!important;row-gap:16px!important}",
            self.compat,
        )

    def test_overview_grid_guard_exists(self):
        """启动时必须清掉 .grid 上的外部内联布局属性，并在 style 变动后继续清。"""
        self.assertIn("0.0.7.42 概览网格布局守卫", self.js)
        self.assertIn("function guardOverviewGrid()", self.js)
        # 只清容器级布局；卡片自身的 grid-column / grid-row 是正常业务定位，不在清理表里
        for prop in ("'grid-template-columns'", "'grid-template-rows'", "'grid-template'",
                     "'grid-auto-columns'", "'grid-auto-flow'", "'column-gap'", "'row-gap'", "'gap'"):
            self.assertIn(prop, self.js)
        self.assertNotIn("'grid-column'", self.js.split("function guardOverviewGrid()", 1)[1].split("})();", 1)[0])
        self.assertNotIn("'grid-row'", self.js.split("function guardOverviewGrid()", 1)[1].split("})();", 1)[0])
        # 必须持续守，而不是只在启动时清一次
        self.assertIn("new MutationObserver(function (muts) {", self.js)
        self.assertIn("attributeFilter: ['style']", self.js)
        # 守卫本身不能给 .grid 写任何内联样式（否则会与样式表打架）
        guard = self.js.split("function guardOverviewGrid()", 1)[1]
        self.assertNotIn("setProperty(", guard.split("})();", 1)[0])
        self.assertIn('src="app.js?v=403"', self.html)

    def test_web_root_escalation_ui_and_server(self):
        """普通「运行」→ 输入 yes → 以 root 跑；两个按钮统一收尾并恢复窗口状态。"""
        html = self.html
        js = self.js
        server = (ROOT / "s2hwctl" / "app" / "server" / "server.py").read_text(encoding="utf-8")
        # 前端：确认文案写明 root + 审计；输入 yes 后固定传 root=yes（不再有勾选框）
        self.assertIn('脚本将以 <b>root</b> 身份运行，操作会记入审计日志', html)
        self.assertNotIn('id="rc-root"', html)
        self.assertNotIn('id="rc-root-row"', html)
        self.assertIn("root: opts.root ? 'yes' : ''", js)
        self.assertIn("runScript(name, true, { root: true })", js)
        self.assertNotIn("mk('act-root'", js)
        # 两个按钮统一收尾：关闭确认框 + 焦点回到原按钮（脚本窗口状态不变）
        self.assertIn("function closeConfirm() {", js)
        self.assertIn("closeConfirm();\n    runScript(name, true, { root: true })", js)
        self.assertIn("closeConfirm();\n    toast('已取消运行 ' + name, 'info')", js)
        # 按钮 UI：同一行右对齐、沿用 .btn/.primary、统一 30px 高度
        self.assertIn('class="rc-actions"', html)
        self.assertIn('id="rc-cancel" type="button" class="btn"', html)
        self.assertIn('id="rc-go" type="button" class="btn primary"', html)
        self.assertIn("#run-confirm .rc-actions .btn{height:30px", html)
        # 后端：confirm + root 双条件、审计日志、mode=web-root
        self.assertIn('confirmed = str(body.get("confirm", "")) == "yes"', server)
        self.assertIn('want_root = confirmed and str(body.get("root", "")) == "yes"', server)
        self.assertIn('_audit_event("script:web-root:"', server)
        self.assertIn('"web-root" if want_root else', server)

    def test_script_delete_goes_to_trash(self):
        """0.0.7.42：删除 .sh / .run 只是移入回收站，不再直接 os.remove。"""
        js = self.js
        html = self.html
        server = (ROOT / "s2hwctl" / "app" / "server" / "server.py").read_text(encoding="utf-8")
        hwctl = (ROOT / "s2hwctl" / "app" / "server" / "hwctl.py").read_text(encoding="utf-8")
        # 后端：独立回收站目录 + 搬移 / 还原 / 彻底删除三件套，并合并进原回收站
        self.assertIn('SCRIPT_TRASH = os.path.join(MOD_HOME, "trash")', hwctl)
        self.assertIn("def trash_script(src):", hwctl)
        self.assertIn("def script_trash_items():", hwctl)
        self.assertIn("def restore_script_trash(name):", hwctl)
        self.assertIn("def discard_script_trash(name):", hwctl)
        self.assertIn("ok, msg = hwctl.trash_script(p)", server)
        self.assertIn('"items": hwctl.all_trash_items()', server)
        self.assertIn('hwctl.restore_script_trash(name) if kind == "script"', server)
        self.assertIn('hwctl.discard_script_trash(name) if kind == "script"', server)
        # 前端：删除不再弹确认，直接进回收站；还原/删除带 kind 区分来源
        self.assertNotIn("把「' + s.name + '」移入回收站？", js)
        self.assertIn("删除只需进回收站，可还原、可彻底删除，不再弹确认打断操作", js)
        self.assertNotIn("会被永久删掉，不进回收站", js)
        self.assertIn("setIconText(del, 'trash', '移入回收站')", js)
        self.assertIn("{ name: t.name, kind: t.kind || '' }", js)

    def test_trash_rows_and_no_hints(self):
        """回收站：去掉两处提醒、装完项带绿勾、每项行内还原/删除、批量按钮右下。"""
        js = self.js
        html = self.html
        css = self.css
        # 移除空态提示与面板底部提示
        self.assertNotIn('id="trash-hint"', html)
        self.assertNotIn("回收站为空。删掉的脚本", js)
        self.assertNotIn("脚本、安装包删掉后会先收进这里", html)
        # 装完自动收走的条目（kind != script）名字后带绿勾，手动删除的不带
        self.assertIn("const isScript = t.kind === 'script';", js)
        self.assertIn("if (!isScript) {", js)
        self.assertIn("ck.className = 'trash-check';", js)
        self.assertIn(".trash-check{flex:none;color:var(--ok)", css)
        # 每项行内「还原 / 删除」
        self.assertIn("row.className = 'trash-row';", js)
        self.assertIn("rb.className = 'trash-act';", js)
        self.assertIn("db.className = 'trash-act danger';", js)
        self.assertIn(".trash-act.danger:hover{color:var(--crit)", css)
        # 批量按钮排在列表之后、右对齐
        self.assertLess(html.index('<div class="trash-list"'), html.index('<div class="trash-acts"'))
        self.assertIn(".trash-acts{justify-content:flex-end!important", css)
        # 两列网格：名称列可压缩 + 操作列不压缩，行内按钮垂直对齐
        self.assertIn(".trash-row{display:grid;grid-template-columns:minmax(0,1fr) auto", css)
        self.assertIn(".trash-row-acts{display:flex;align-items:center;gap:6px;flex:none}", css)
        # 触屏档按钮放大到可点范围
        self.assertIn("@media(pointer:coarse),(max-width:620px){", css)
        self.assertIn(".trash-act{min-height:32px;padding:6px 10px;font-size:12px}", css)

    def test_trash_toggle_restores_card_height_and_icons_match(self):
        """回收站改成翻面后不再改卡片高度；sh/run 图标两处一致。"""
        js = self.js
        css = self.css
        # 翻面：卡片原地换内容，不再锁高/清高/触发重排
        self.assertIn("function flipScripts(back, mode) {", js)
        self.assertIn("card.classList.add('is-back')", js)
        self.assertIn("card.classList.remove('is-back')", js)
        self.assertNotIn("trash-open", js)
        self.assertNotIn("trash-open", css)
        self.assertIn("#card-scripts.is-back .flip-inner{transform:rotateY(180deg)}", css)
        self.assertIn("#card-scripts .flip-back{position:absolute;inset:0", css)
        # 脚本窗口：.sh 文档图标、.run 立方体，内置不再用 gear
        self.assertIn("const icon = /\\.run$/i.test(s.name) ? 'package' : 'file';", js)
        self.assertNotIn("const icon = s.builtin ? 'gear'", js)
        # 回收站：同样按扩展名选 file / package，patchmod 仍是 module
        self.assertIn("setIconText(b, isSh ? 'file' : t.kind === 'patchmod' ? 'module' : 'package'", js)

    def test_run_confirm_uses_same_flip(self):
        """提权确认卡与回收站共用同一个背面，不再在下方撑高卡片。"""
        js = self.js
        html = self.html
        self.assertIn("flipScripts(true, 'confirm')", js)
        self.assertIn("flipScripts(false)", js)
        self.assertNotIn("box.hidden = false;", js)
        # 背面里回收站与确认卡互斥显示
        self.assertIn("rc.hidden = isTrash;", js)
        self.assertIn("body.hidden = !isTrash;", js)
        # DOM：确认卡在背面里，且与回收站同一个 flip-back
        self.assertIn('id="scripts-backface"', html)
        self.assertIn('id="scripts-back-btn"', html)
        back = html[html.index('id="scripts-backface"'):]
        self.assertLess(back.index('id="trash-body"'), back.index('id="run-confirm"'))


if __name__ == "__main__":
    unittest.main()
