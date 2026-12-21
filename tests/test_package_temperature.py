"""Guard the packaging contract of the shared HDD temperature policy.

The FPK is built only on an explicit user request, so this test does not
require a freshly rebuilt pkg/app.tgz. Instead it locks the source wiring and
the whitelists that auto_pack/repack/callbacks use, so a future build cannot
silently ship the old two-copy temperature logic.
"""
import pathlib
import py_compile
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
S2 = ROOT / "s2hwctl"
DAEMON = S2 / "app" / "agent" / "s2hw-daemon.py"
SHARED = S2 / "app" / "agent" / "hw_temp.py"
HWCTL = S2 / "app" / "server" / "hwctl.py"
REPACK = S2 / "repack.py"
AUTO_PACK = S2 / "auto_pack.py"
INSTALL = S2 / "pkg" / "cmd" / "install_callback"
UPGRADE = S2 / "pkg" / "cmd" / "upgrade_callback"
UNINSTALL = S2 / "pkg" / "cmd" / "uninstall_callback"


def read(path):
    return path.read_text(encoding="utf-8")


def fn_body(source, name):
    m = re.search(r"^def %s\(.*?(?=^def |^class |\Z)" % re.escape(name),
                  source, re.S | re.M)
    return m.group(0) if m else ""


class PackageTemperatureContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.daemon_src = read(DAEMON)
        cls.shared_src = read(SHARED)
        cls.hwctl_src = read(HWCTL)
        cls.repack_src = read(REPACK)
        cls.auto_src = read(AUTO_PACK)
        cls.install_src = read(INSTALL)
        cls.upgrade_src = read(UPGRADE)
        cls.uninstall_src = read(UNINSTALL)

    def test_shared_module_exists_and_compiles(self):
        self.assertTrue(SHARED.is_file())
        py_compile.compile(str(SHARED), doraise=True)

    def test_daemon_delegates_instead_of_keeping_a_second_policy(self):
        self.assertIn("import hw_temp", self.daemon_src)
        fn = fn_body(self.daemon_src, "hdd_temps")
        self.assertTrue(fn, "daemon has no hdd_temps()")
        self.assertIn("hw_temp.hdd_temps(devs=HDD_DEVS)", fn)
        self.assertNotIn("temp1_input", fn)
        self.assertNotIn("smartctl -n standby", fn)
        self.assertIn('HDD_DEVS = hw_temp.HDD_DEVS', self.daemon_src)

    def test_server_delegates_and_exposes_shared_source(self):
        self.assertIn("import hw_temp", self.hwctl_src)
        fn = fn_body(self.hwctl_src, "hdd_temps")
        self.assertTrue(fn, "server has no hdd_temps()")
        self.assertIn("hw_temp.hdd_temps(devs=HDD_DEVS)", fn)
        self.assertNotIn("temp1_input", fn)
        self.assertNotIn("/usr/sbin/smartctl", fn)
        status = fn_body(self.hwctl_src, "read_fan_status")
        self.assertIn("_HDD_TEMP_LAST_SRC", status)

    def test_shared_module_locks_safety_order_and_fallback(self):
        fn = fn_body(self.shared_src, "hdd_temps")
        self.assertTrue(fn, "shared module has no hdd_temps()")
        self.assertIn('CACHE_TTL = 30.0', self.shared_src)
        self.assertLess(fn.find("standby"), fn.find("hwmon_fn(dev)"))
        self.assertLess(fn.find("hwmon_fn(dev)"), fn.find("smart_fn(dev)"))
        self.assertIn('power in ("active", "idle")', fn)
        self.assertIn('except OSError:\n            names = []', self.shared_src)
        self.assertIn('if temp is not None:', fn)

    def test_packaging_whitelists_include_shared_module(self):
        self.assertIn('"agent/hw_temp.py"', self.repack_src)
        self.assertIn('"agent/hw_temp.py"', self.auto_src)
        self.assertIn('"server/s2update_pubkey.txt"', self.auto_src)

    def test_callbacks_install_upgrade_and_remove_shared_module(self):
        target = '/usr/local/lib/s2hwctl/hw_temp.py'
        for src in (self.install_src, self.upgrade_src):
            self.assertIn('"$AGENT_SRC/hw_temp.py"', src)
            self.assertIn(target, src)
            self.assertIn('MODULE_CHANGED=0', src)
            self.assertIn('[ "$MODULE_CHANGED" = "1" ]', src)
        self.assertIn('rm -f ' + target, self.uninstall_src)
        self.assertIn('rmdir /usr/local/lib/s2hwctl', self.uninstall_src)


if __name__ == "__main__":
    unittest.main()
