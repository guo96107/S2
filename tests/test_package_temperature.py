"""Guard the *packaged* temperature code, not just the working tree.

The no-wake / per-drive temperature fix lives in s2hw-daemon.py and hwctl.py.
Those fixes once existed only in the working tree while app.tgz still shipped
the old code (hwmon read before sleep check, SMART fallback probing a fixed
drive). These tests read the actual packaged sources from pkg/app.tgz so a
stale package can never be mistaken for a fixed one.
"""
import io
import pathlib
import re
import tarfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
APP_TGZ = ROOT / "s2hwctl" / "pkg" / "app.tgz"


def packaged_sources():
    with tarfile.open(APP_TGZ, "r:*", encoding="utf-8") as t:
        daemon = t.extractfile("agent/s2hw-daemon.py").read().decode("utf-8")
        hwctl = t.extractfile("server/hwctl.py").read().decode("utf-8")
    return daemon, hwctl


class PackagedTemperatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.daemon, cls.hwctl = packaged_sources()

    def _fn(self, source, name):
        """Extract one top-level function body by name."""
        m = re.search(r"^def %s\(.*?(?=^def |^class |\Z)" % re.escape(name),
                      source, re.S | re.M)
        return m.group(0) if m else ""

    def test_daemon_probes_each_drive_not_a_fixed_one(self):
        fn = self._fn(self.daemon, "hdd_temps")
        self.assertTrue(fn, "packaged daemon has no hdd_temps()")
        # Iterates over an explicit per-drive list and passes dev into smartctl.
        self.assertIn("HDD_DEVS", fn)
        self.assertRegex(self.daemon, r"_smartctl_hdd_temp\(dev\)")
        # Regression signature of the old bug: calling smartctl with no drive.
        self.assertNotRegex(fn, r"_smartctl_hdd_temp\(\)")

    def test_daemon_checks_sleep_before_any_temperature_read(self):
        fn = self._fn(self.daemon, "hdd_temps")
        # The sleep/standby branch must appear before any hwmon temperature read.
        sleep_at = fn.find("standby")
        hwmon_at = fn.find("temp1_input")
        self.assertGreaterEqual(sleep_at, 0, "no sleep check in packaged daemon")
        if hwmon_at >= 0:
            self.assertLess(sleep_at, hwmon_at,
                            "packaged daemon reads hwmon before checking sleep state")
        # hwmon read must be gated by a confirmed-active state.
        self.assertIn("active", fn)
        self.assertIn("idle", fn)

    def test_packaged_hwctl_does_not_read_hwmon_unconditionally(self):
        fn = self._fn(self.hwctl, "hdd_temps")
        self.assertTrue(fn, "packaged hwctl has no hdd_temps()")
        self.assertIn("sda", fn)
        self.assertIn("sdb", fn)
        # Any drivetemp read must be inside a confirmed-active branch.
        if "temp1_input" in fn:
            self.assertIn("confirmed_active", fn)
        self.assertIn("sleeping", fn)

    def test_daemon_takes_max_of_all_drives(self):
        # The caller must select the hottest drive, not the first one.
        self.assertRegex(self.daemon, r"max\(\s*\[t for _, t in ht_list\]")


if __name__ == "__main__":
    unittest.main()
