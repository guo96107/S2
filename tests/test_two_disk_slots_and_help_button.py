"""S2 只有槽1/槽2 + 说明按钮只保留圆圈问号（2026-12-03，0.0.7.34）。

锁住两条用户明确口径：
1. 所有硬盘数量/槽位检测只认 sda/sdb、槽1/槽2；sdc/sdd 与槽3/槽4 一律不计数。
2. 卡片说明按钮视觉上只保留「?」圆圈，「说明」文字和 ▾ 箭头隐藏；
   文本节点仍留在 DOM 里供无障碍朗读，点击展开行为不变。
"""
import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class TwoDiskSlotsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")
        cls.hwctl = (ROOT / "s2hwctl" / "app" / "server" / "hwctl.py").read_text(encoding="utf-8")
        cls.daemon = (ROOT / "s2hwctl" / "app" / "agent" / "s2hw-daemon.py").read_text(encoding="utf-8")
        cls.shared_temp = (ROOT / "s2hwctl" / "app" / "agent" / "hw_temp.py").read_text(encoding="utf-8")
        cls.uninstall = (ROOT / "s2hwctl" / "pkg" / "cmd" / "uninstall_callback").read_text(encoding="utf-8")
        cls.preview = (ROOT / "tools" / "preview_server.py").read_text(encoding="utf-8")

    # ---- 1. 前端只认 sda/sdb，且硬上限 2 ----
    def test_disk_count_whitelists_two_slots(self):
        self.assertIn(r"if (/\bsda=-?\d+/.test(v)) n++;", self.js)
        self.assertIn(r"if (/\bsdb=-?\d+/.test(v)) n++;", self.js)
        self.assertIn("if (n) return Math.min(2, n);", self.js)
        self.assertIn("return Math.min(2, parseInt(v, 10) || 0);", self.js)
        # 旧的「任意 xxx=数字」正则必须清掉，否则 sdc/sdd 仍会被计入
        self.assertNotIn(r"v.match(/[A-Za-z0-9_]+=-?[0-9]+/g)", self.js)
        # 槽位状态也只渲染前两槽，旧快照里即使有四项也不显示「槽3 / 槽4」
        self.assertIn(r"filter(Boolean).slice(0, 2);", self.js)

    # ---- 2. 后端出口过滤旧快照里的多余槽位 ----
    def test_hwctl_limits_slots_at_source(self):
        self.assertIn(
            r'LED_LABEL_RE = re.compile(r"^(?:sata|hdd|disk)([12]?):(green|red|blue)$")',
            self.hwctl,
        )
        self.assertIn('if name not in ("sda", "sdb") or not sep', self.hwctl)
        self.assertIn('d_disks = " ".join(kept[:2])', self.hwctl)
        self.assertIn('d_sata_state = " ".join(str(d.get("sata_state", "")).split()[:2])', self.hwctl)
        self.assertIn('"sata_state": d_sata_state,', self.hwctl)

    def test_daemon_limits_slots_at_source(self):
        self.assertIn(
            r'SATA_LABEL_RE = re.compile(r"^(?:sata|hdd|disk)([12]?):(green|red|blue)$")',
            self.daemon,
        )
        self.assertIn('HDD_DEVS = hw_temp.HDD_DEVS', self.daemon)
        self.assertIn('HDD_DEVS = ("sda", "sdb")', self.shared_temp)
        self.assertIn('if slot not in ("1", "2"):', self.daemon)
        self.assertIn('if name not in ("sda", "sdb"):', self.daemon)
        self.assertIn("return out[:2]", self.daemon)
        self.assertIn("return states[:2]", self.daemon)
        self.assertIn("ht_list = hdd_temps()[:2]", self.daemon)
        self.assertIn("[:2]\n", self.daemon)  # sata_state 也按两槽截断

    def test_uninstall_and_preview_are_two_slot_only(self):
        self.assertIn('case "$slot" in 1|2) ;; *) continue ;; esac', self.uninstall)
        self.assertNotIn('"sata_state": "work work none none"', self.preview)
        self.assertIn('"sata_state": "work none"', self.preview)

    # ---- 3. 说明按钮只保留圆圈问号 ----
    def test_help_button_keeps_only_circle_question_mark(self):
        self.assertIn("0.0.7.34 说明按钮只保留圆圈问号", self.css)
        self.assertIn("font-size:0!important", self.css)
        self.assertIn('content:"?"!important', self.css)
        self.assertIn("border-radius:50%!important", self.css)
        self.assertIn("content:none!important", self.css)
        self.assertIn("display:none!important", self.css)
        # 新块必须排在旧的 ▾ 箭头规则之后，才能覆盖它
        self.assertLess(self.css.index('content:"▾"!important'),
                        self.css.index("0.0.7.34 说明按钮只保留圆圈问号"))
        # 文本节点保留：视觉隐藏但无障碍树仍读到「说明」，不改变展开语义
        self.assertIn("<summary>说明</summary>", self.html)
        # 温度趋势卡左下角说明入口曾按截图删除，用户反悔后已恢复
        start = self.html.index('id="card-trend"')
        end = self.html.index("<!-- 风扇温控", start)
        self.assertIn("help-fold", self.html[start:end])

    def test_help_button_is_nearly_hidden_until_interaction(self):
        self.assertIn("0.0.7.35", self.css)
        self.assertLess(self.css.index("0.0.7.34 说明按钮只保留圆圈问号"),
                        self.css.index("0.0.7.35 用户确认"))
        self.assertIn("opacity:.28!important", self.css)
        self.assertIn("transition:opacity .15s ease!important", self.css)
        self.assertIn(":focus-visible::before{opacity:1!important}", self.css)
        # 触屏没有 hover：给 0.4 保底可见度，点按时恢复
        self.assertIn("@media(hover:none){", self.css)
        self.assertIn("opacity:.4!important", self.css)
        self.assertIn(":active::before{opacity:1!important}", self.css)


if __name__ == "__main__":
    unittest.main()
