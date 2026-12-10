"""FPK 安装期文案与实现的一致性（0.0.7.45 审计后固化）。

这些断言锁的是「文案说的事，代码真的会做」，不是某一句措辞：
  1. 安装向导不提供实际上关不掉的口令开关；
  2. 向导描述的组件 / 接口与安装回调真实部署的东西一致；
  3. 升级提示不指向随包已经清除的旧脚本；
  4. 应用中心显示的描述不把守护进程的行为写成内核接管。
"""
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "s2hwctl" / "pkg"
WIZARD = PKG / "wizard"
CMD = PKG / "cmd"


class InstallCopyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.install = json.loads((WIZARD / "install").read_text(encoding="utf-8"))
        cls.upgrade = json.loads((WIZARD / "upgrade").read_text(encoding="utf-8"))
        cls.install_text = (WIZARD / "install").read_text(encoding="utf-8")
        cls.upgrade_text = (WIZARD / "upgrade").read_text(encoding="utf-8")
        cls.init = (CMD / "install_init").read_text(encoding="utf-8")
        cls.callback = (CMD / "install_callback").read_text(encoding="utf-8")
        cls.upgrade_cb = (CMD / "upgrade_callback").read_text(encoding="utf-8")
        cls.manifest = (PKG / "manifest").read_text(encoding="utf-8")

    def test_install_wizard_has_no_switch_that_cannot_be_turned_off(self):
        """口令是强制的，向导不该给一个关掉就会装失败的开关。"""
        fields = [it.get("field") for step in self.install
                  for it in step["items"] if it.get("type") != "tips"]
        self.assertNotIn("wizard_enable_token", fields)
        self.assertIn("wizard_token", fields)
        self.assertIn("强制启用独立访问口令，不能关闭", self.install_text)
        # 移除开关后两个回调都靠默认值放行，安装不能因此失败
        self.assertIn('${wizard_enable_token:-true}', self.init)
        self.assertIn('${wizard_enable_token:-true}', self.callback)

    def test_install_wizard_matches_deployed_components(self):
        """向导说的组件、接口和确认方式，都要在安装回调 / 前端里对得上。"""
        self.assertIn("s2hw-daemon", self.install_text)
        self.assertIn("s2-power-schedule", self.install_text)
        self.assertIn("默认关闭", self.install_text)
        self.assertIn("/usr/local/sbin/s2-power-schedule.sh", self.callback)
        self.assertIn("/sys/class/leds", self.install_text)
        self.assertIn("hwmon", self.install_text)
        self.assertIn("RTC", self.install_text)
        self.assertIn("SMART", self.install_text)
        # 旧的过强说法不能再回来
        self.assertNotIn("唯一的硬件执行体", self.install_text)
        self.assertNotIn("未知脚本仍需确认风险清单", self.install_text)
        self.assertIn("输入 yes 才执行", self.install_text)

    def test_upgrade_tip_points_to_a_script_that_is_actually_shipped(self):
        """升级提示曾指向 40-自检并修复.sh —— 那脚本在升级回调里被明确删除。"""
        self.assertNotIn("自检并修复", self.upgrade_text)
        self.assertIn("00-硬件自检.sh", self.upgrade_text)
        shipped = {p.name for p in (ROOT / "s2hwctl" / "app" / "scripts").iterdir()}
        self.assertIn("00-硬件自检.sh", shipped)
        self.assertIn('"40-自检并修复.sh"', self.upgrade_cb)

    def test_manifest_does_not_claim_kernel_takes_over(self):
        """高温满转是守护进程读 trip point 后自己给 100%，不是内核接管。"""
        self.assertNotIn("内核 thermal 高温时自动接管全速", self.manifest)
        self.assertIn("守护进程自动给 100%", self.manifest)

    def test_repack_whitelist_covers_all_wizards_and_lifecycle_scripts(self):
        """白名单漏一项，源码改了也进不了 FPK（wizard/upgrade 就吃过这个亏）。"""
        src = (ROOT / "s2hwctl" / "repack.py").read_text(encoding="utf-8")
        for name in ("install", "config", "upgrade", "uninstall"):
            self.assertIn('"wizard/%s"' % name, src)
        for name in ("main", "install_init", "install_callback",
                     "config_init", "config_callback",
                     "upgrade_init", "upgrade_callback",
                     "uninstall_init", "uninstall_callback"):
            self.assertIn('"cmd/%s"' % name, src)


if __name__ == "__main__":
    unittest.main()
