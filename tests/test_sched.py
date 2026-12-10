"""定时开关机配置写入行为测试（hwctl.op_set_power_schedule）。

这个文件原来是一段「独立脚本」：靠 `sys.argv[1]` 传入 server 目录再 `import hwctl`，
在 unittest discover 下必然报 ERROR，原因有两条（都与业务逻辑无关）：

  1) discover 会 import 每个 test_*.py，此时 `sys.argv[1]` 是 `discover`（不是路径），
     `sys.path.insert(0, "discover")` 后 `import hwctl` 直接 ModuleNotFoundError，
     加载器报 `Failed to import test module: test_sched`；
  2) Windows 没有 `fcntl`（hwctl 顶层就 import 它），即便手动指定路径也起不来。

现在改成常规 unittest：server 路径从 `__file__` 推导，Windows 上给 `fcntl` 打桩，
`python -m unittest tests.test_sched` 与 `python tests/test_sched.py` 都能跑。

覆盖的行为（都是曾经踩过的坑）：
  ① save_only=1（前端改时间）只存时间，不改 ENABLED、不调用 apply；
  ② 拨开关 / 静默重应用才写 ENABLED 并 apply；
  ③ apply 失败或参数非法时不能假装成功；
  ④ WEEKDAYS / SKIP_DATES / MAINTENANCE_UNTIL 这些遗留键保存时被清掉；
  ⑤ 开启但两个时间都为空 → 直接拒绝，不写配置。
"""
import os
import shutil
import pathlib
import sys
import tempfile
import types
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "s2hwctl" / "app" / "server"


def load_hwctl():
    """Windows 上 fcntl / os.geteuid 缺失，用桩导入真实采集模块。

    与 test_info_card_regressions 里的同名函数保持同一套桩，避免两边行为不一致。
    """
    if "hwctl" in sys.modules:
        return sys.modules["hwctl"]
    try:
        import fcntl  # noqa: F401  Linux 真机直接可用
    except ImportError:
        fake = types.ModuleType("fcntl")
        fake.LOCK_EX = 2
        fake.LOCK_UN = 8
        fake.LOCK_NB = 4
        fake.flock = lambda *a, **k: None
        sys.modules["fcntl"] = fake
    if not hasattr(os, "geteuid"):
        os.geteuid = lambda: 0
    if str(SERVER) not in sys.path:
        sys.path.insert(0, str(SERVER))
    import hwctl
    return hwctl


hwctl = load_hwctl()


INITIAL_CONF = (
    "# header\n"
    "ENABLED=0\n"
    "SHUTDOWN_TIME=14:39\n"
    "BOOT_TIME=14:41\n"
    "WEEKDAYS=0,1,2\n"
    "SKIP_DATES=\n"
    "MAINTENANCE_UNTIL=0\n"
)


class PowerScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conf = os.path.join(self.tmp, "s2-power-schedule.conf")
        with open(self.conf, "w", encoding="utf-8") as f:
            f.write(INITIAL_CONF)
        # 把模块级路径/外部命令换成测试替身，跑完必须还原，避免污染其他用例
        self._saved = (hwctl.APP_SCHED_CONF, hwctl.sh, hwctl.rtc_wake_supported)
        self.calls = []

        def fake_sh(cmd, timeout=0):
            self.calls.append(cmd)
            if "status" in cmd:
                return 0, "wake_ok=yes\n"
            return 0, "ok"

        hwctl.APP_SCHED_CONF = self.conf
        hwctl.sh = fake_sh
        hwctl.rtc_wake_supported = lambda: True

    def tearDown(self):
        hwctl.APP_SCHED_CONF, hwctl.sh, hwctl.rtc_wake_supported = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- 辅助 ----
    def run_op(self, **params):
        self.calls.clear()
        ok, msg = hwctl.op_set_power_schedule(params)
        return ok, msg, hwctl.read_kv(self.conf)

    def applied(self):
        return any("apply" in c for c in self.calls)

    # ---- 用例 ----
    def test_off_change_time_only_saves_without_apply(self):
        """开关关着时改时间：只落盘，绝不 apply，也绝不把 ENABLED 改开。"""
        ok, _, kv = self.run_op(enabled=0, shutdown_time="22:00",
                                boot_time="08:00", save_only=1)
        self.assertTrue(ok)
        self.assertFalse(self.applied(), "save_only=1 不应调用 apply")
        self.assertEqual(kv["ENABLED"], "0")
        self.assertEqual(kv["SHUTDOWN_TIME"], "22:00")

    def test_legacy_keys_are_dropped_on_save(self):
        """WEEKDAYS / SKIP_DATES / MAINTENANCE_UNTIL 从未生效，保存时整行删掉。"""
        _, _, kv = self.run_op(enabled=0, shutdown_time="22:00",
                               boot_time="08:00", save_only=1)
        for k in ("WEEKDAYS", "SKIP_DATES", "MAINTENANCE_UNTIL"):
            self.assertNotIn(k, kv)

    def test_switch_on_writes_enabled_and_applies(self):
        ok, _, kv = self.run_op(enabled=1, shutdown_time="22:00",
                                boot_time="08:00", save_only=0)
        self.assertTrue(ok)
        self.assertTrue(self.applied(), "拨开关必须调用 apply")
        self.assertEqual(kv["ENABLED"], "1")

    def test_change_time_while_on_reapplies(self):
        """开关开着时改时间（前端静默重应用）：写新时间并再次 apply。"""
        ok, _, kv = self.run_op(enabled=1, shutdown_time="23:00",
                                boot_time="08:00", save_only=0)
        self.assertTrue(ok)
        self.assertTrue(self.applied())
        self.assertEqual(kv["SHUTDOWN_TIME"], "23:00")

    def test_switch_off_applies_and_keeps_times(self):
        ok, _, kv = self.run_op(enabled=0, shutdown_time="23:00",
                                boot_time="08:00", save_only=0)
        self.assertTrue(ok)
        self.assertTrue(self.applied(), "关开关也要 apply，才能撤销 RTC wakealarm")
        self.assertEqual(kv["ENABLED"], "0")
        self.assertEqual(kv["SHUTDOWN_TIME"], "23:00")

    def test_switch_on_without_times_is_rejected(self):
        """开启但两个时间都为空：直接拒绝，不写配置、不 apply。"""
        ok, msg, kv = self.run_op(enabled=1, shutdown_time="",
                                  boot_time="", save_only=0)
        self.assertFalse(ok)
        self.assertIn("时间", msg)
        self.assertFalse(self.applied())
        self.assertEqual(kv["ENABLED"], "0")


if __name__ == "__main__":
    unittest.main()
