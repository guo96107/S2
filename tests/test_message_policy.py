"""提示 / 提醒 / 警告的统一规范（0.0.7.43 全量审计后固化）。

这一组断言锁的是「提示策略」而不是某一句文案，改动时请连同注释一起改：

  1. 红色只用于「做失败了」。像「已有脚本在运行」这种「现在不能做」，
     用橙色提醒，否则用户会以为脚本出错了。
  2. 同一件事只说一次。确认卡已经翻到眼前时，不再补一条 toast。
  3. 破坏性批量操作只确认一次，且一次说清「数量 + 后果 + 不可恢复」；
     连点两个对话框只会训练用户无脑点确定。
  4. 失败兜底必须带「怎么办」，不能只有「保存失败」四个字。
  5. 空状态要解释「这里会出现什么」，并把无效的批量按钮直接禁用。
  6. 失败提示用 assertive 打断读屏，成功 / 提醒排队播报。
"""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"


class MessagePolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.cards = (PUBLIC / "cards.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")

    def test_guidance_uses_info_not_error(self):
        """「现在不能做」用橙色提醒，不用红色失败色。"""
        self.assertIn("'已有脚本在运行，等它结束或点「■ 终止」', 'info')", self.js)
        self.assertIn("'」正在启动，稍等'", self.js)
        self.assertIn("'风扇卡不在当前视图，先切到「硬件控制」再试', 'info')", self.js)
        # 旧的红色写法不能再回来
        self.assertNotIn("'已有脚本在运行，先等它结束或点「■ 终止」', false)", self.js)
        self.assertNotIn("'请到温控卡', false)", self.js)

    def test_confirm_card_does_not_echo_a_toast(self):
        """确认卡翻到眼前时不再补一条「请先确认改动清单」。"""
        self.assertNotIn("toast('请先确认改动清单'", self.js)
        self.assertIn("if (risk && risk.ok && risk.need_yes && openRunConfirm(name, risk)) return;", self.js)
        self.assertIn("if (r.code === 'need_confirm' && openRunConfirm(name, r.risk, opts)) return;", self.js)

    def test_destructive_batch_asks_once_with_consequences(self):
        """清空回收站只确认一次，且写明数量与「无法恢复」。"""
        block = self.js.split("async function trashAll(kind) {", 1)[1].split("\nfunction ", 1)[0]
        self.assertEqual(block.count("askConfirm("), 1)
        self.assertNotIn("confirm('再确认一次", self.js)
        self.assertIn("项将被永久删除，无法恢复", block)

    def test_no_native_confirm_left(self):
        """原生 confirm 只保留结构缺失时的兜底，正常路径全部走应用内对话框。

        原生 confirm 在嵌入式浏览器里顶着「127.0.0.1:18899 显示」的标题，
        字体、圆角、配色和应用完全脱节，按钮文案也不可定制。
        """
        self.assertEqual(self.js.count("window.confirm("), 1)
        for fn in ("discardCard", "discardPendingModule", "discardTrash",
                   "trashAll", "closeEdit", "clearHistory"):
            block = self.js.split("function " + fn + "(", 1)[1][:1400]
            self.assertIn("askConfirm(", block, fn)

    def test_confirm_dialog_has_danger_state_and_focus_guard(self):
        """危险确认：实心红确认键，且焦点默认停在「取消」，回车不会误删。"""
        html = (PUBLIC / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="ask" class="modal ask" role="dialog" aria-modal="true"', html)
        self.assertIn('id="ask-ok"', html)
        self.assertIn('id="ask-cancel"', html)
        self.assertIn("(danger ? cancelBtn : okBtn).focus()", self.js)
        self.assertIn("#ask .ask-acts .btn.danger-solid{", self.css)

    def test_toast_queue_keeps_the_latest_three(self):
        """提示排队：最多 3 条，队列满时先丢最早的非错误条目。"""
        self.assertIn("var TOAST_MAX_Q = 3;", self.js)
        self.assertIn("_tq.splice(drop < 0 ? 0 : drop, 1);", self.js)
        self.assertIn("if (nx) _toastShow(nx.kind, nx.text);", self.js)

    def test_force_kill_states_the_consequence(self):
        self.assertIn("'强制结束当前脚本？\\n脚本会立刻停止，正在输出的日志可能停在半路。'", self.js)

    def test_failure_fallbacks_say_what_to_do(self):
        for text in ("'操作失败，请重试'", "'启动失败，请重试'", "'保存失败，请重试'",
                     "'读取状态失败，请重试'", "'切换失败，请重试'"):
            self.assertIn(text, self.js)
        # 只剩四个字的兜底不能再出现
        self.assertNotIn("|| '保存失败', false)", self.js)
        self.assertNotIn("|| '操作失败', false)", self.js)
        self.assertIn("S2Card.toast('请求失败', false);", self.cards)

    def test_empty_trash_explains_and_disables_batch_actions(self):
        self.assertIn("empty.className = 'trash-empty';", self.js)
        self.assertIn("回收站是空的。删掉的脚本和安装包会先放到这里，随时可以还原。", self.js)
        self.assertIn("b.disabled = !trashItems.length;", self.js)
        self.assertIn(".trash-empty{", self.css)

    def test_toast_is_announced_by_severity(self):
        self.assertIn("t.setAttribute('aria-live', kind === 'err' ? 'assertive' : 'polite');", self.js)
        self.assertIn(".toast.ok{background:var(--ok,#1f9d55)!important;color:#fff!important}", self.css)
        self.assertIn(".toast.err{background:var(--crit,#d43d3d)!important;color:#fff!important}", self.css)
        self.assertIn(".toast.info{background:var(--warn,#c98a1e)!important;color:#1a1a1f!important}", self.css)


if __name__ == "__main__":
    unittest.main()
