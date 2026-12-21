"""Regression tests: daemon and server use the same no-wake HDD temp policy."""
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
DAEMON_PATH = ROOT / "s2hwctl" / "app" / "agent" / "s2hw-daemon.py"
HWCTL_PATH = ROOT / "s2hwctl" / "app" / "server" / "hwctl.py"


def load_module(name, path):
    sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HddSleepPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.daemon = load_module("hdd_sleep_daemon_test", DAEMON_PATH)
        cls.hwctl = load_module("hdd_sleep_hwctl_test", HWCTL_PATH)
        # Both modules import the same hw_temp object; patching it covers both ends.
        cls.shared = cls.daemon.hw_temp
        assert cls.shared is cls.hwctl.hw_temp

    def setUp(self):
        self.shared.HDD_TEMP_CACHE.clear()
        self.shared.HDD_TEMP_LAST_SRC = "none"
        self.shared.HDD_POWER_STATES.clear()
        self.shared._IO_LAST.clear()

    def test_daemon_sleeping_drive_uses_cache_without_temperature_probe(self):
        self.shared.HDD_TEMP_CACHE["sda"] = {"t": 1, "val": 44.0, "src": "hwmon"}
        with mock.patch.object(self.shared.os.path, "exists",
                               side_effect=lambda p: p == "/dev/sda"), \
             mock.patch.object(self.shared, "disk_power", return_value="standby"), \
             mock.patch.object(self.shared, "smartctl_hdd_temp") as smart, \
             mock.patch.object(self.shared, "drivetemp_hdd_temp") as hwmon, \
             mock.patch.object(self.shared, "disk_io_active") as io:
            temps = self.daemon.hdd_temps()
        smart.assert_not_called()
        hwmon.assert_not_called()
        io.assert_not_called()
        self.assertEqual(temps, [("sda", 44.0)])
        self.assertEqual(self.daemon.HDD_TEMP_LAST_SRC, "cached")

    def test_daemon_reads_each_active_drive_and_prefers_hwmon(self):
        values = {"sda": 46.0, "sdb": 52.0}
        with mock.patch.object(self.shared.os.path, "exists",
                               side_effect=lambda p: p in ("/dev/sda", "/dev/sdb")), \
             mock.patch.object(self.shared, "disk_power", return_value="active"), \
             mock.patch.object(self.shared, "drivetemp_hdd_temp",
                               side_effect=lambda dev: values[dev]), \
             mock.patch.object(self.shared, "smartctl_hdd_temp") as smart, \
             mock.patch.object(self.shared, "disk_io_active", return_value=True):
            temps = self.daemon.hdd_temps()
        self.assertEqual(temps, [("sda", 46.0), ("sdb", 52.0)])
        self.assertEqual(max(t for _, t in temps), 52.0)
        self.assertEqual(self.daemon.HDD_TEMP_LAST_SRC, "hwmon")
        smart.assert_not_called()

    def test_daemon_falls_back_to_smart_when_hwmon_missing(self):
        values = {"sda": 37.0, "sdb": 46.0}
        with mock.patch.object(self.shared.os.path, "exists",
                               side_effect=lambda p: p in ("/dev/sda", "/dev/sdb")), \
             mock.patch.object(self.shared, "disk_power", return_value="active"), \
             mock.patch.object(self.shared, "drivetemp_hdd_temp", return_value=None), \
             mock.patch.object(self.shared, "smartctl_hdd_temp",
                               side_effect=lambda dev: values[dev]), \
             mock.patch.object(self.shared, "disk_io_active", return_value=True):
            temps = self.daemon.hdd_temps()
        self.assertEqual(temps, [("sda", 37.0), ("sdb", 46.0)])
        self.assertEqual(self.daemon.HDD_TEMP_LAST_SRC, "smartctl")

    def test_server_fallback_never_reads_smartctl_or_hwmon_for_standby_drive(self):
        self.shared.HDD_TEMP_CACHE["sda"] = {"t": 1, "val": 43.0, "src": "smartctl"}
        with mock.patch.object(self.shared.os.path, "exists",
                               side_effect=lambda p: p == "/dev/sda"), \
             mock.patch.object(self.shared, "disk_power", return_value="standby"), \
             mock.patch.object(self.shared.subprocess, "run") as run, \
             mock.patch.object(self.shared, "smartctl_hdd_temp") as smart, \
             mock.patch.object(self.shared, "drivetemp_hdd_temp") as hwmon, \
             mock.patch.object(self.shared, "disk_io_active") as io:
            temps = self.hwctl.hdd_temps()
        self.assertEqual(temps, [("sda", 43.0)])
        self.assertEqual(self.hwctl._HDD_TEMP_LAST_SRC, "cached")
        run.assert_not_called()
        smart.assert_not_called()
        hwmon.assert_not_called()
        io.assert_not_called()

    def test_both_ends_share_source_mirror(self):
        with mock.patch.object(self.shared.os.path, "exists",
                               side_effect=lambda p: p == "/dev/sda"), \
             mock.patch.object(self.shared, "disk_power", return_value="active"), \
             mock.patch.object(self.shared, "drivetemp_hdd_temp", return_value=36.0), \
             mock.patch.object(self.shared, "smartctl_hdd_temp") as smart, \
             mock.patch.object(self.shared, "disk_io_active", return_value=True):
            self.daemon.hdd_temps()
            self.assertEqual(self.daemon.HDD_TEMP_LAST_SRC, "hwmon")
            self.hwctl.hdd_temps()
            self.assertEqual(self.hwctl._HDD_TEMP_LAST_SRC, "hwmon")
        smart.assert_not_called()


if __name__ == "__main__":
    unittest.main()
