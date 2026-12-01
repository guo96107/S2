"""Regression tests for per-drive, no-wake HDD temperature collection."""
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

    def setUp(self):
        self.daemon.HDD_TEMP_CACHE.clear()
        self.hwctl._HDD_TEMP_CACHE.clear()

    def test_daemon_sleeping_drive_uses_its_cache_without_temperature_probe(self):
        self.daemon.HDD_TEMP_CACHE["sda"] = {"t": 1, "val": 44.0}
        with mock.patch.object(self.daemon.os.path, "exists", side_effect=lambda p: p == "/dev/sda"), \
             mock.patch.object(self.daemon, "disk_power", return_value="standby"), \
             mock.patch.object(self.daemon, "_smartctl_hdd_temp") as smart, \
             mock.patch.object(self.daemon.glob, "glob", return_value=[]):
            temps = self.daemon.hdd_temps()
        smart.assert_not_called()
        self.assertEqual(temps, [("sda", 44.0)])
        self.assertEqual(self.daemon.HDD_TEMP_LAST_SRC, "cached")

    def test_daemon_reads_each_active_drive_and_returns_both_for_max_selection(self):
        values = {"sda": 37.0, "sdb": 46.0}
        with mock.patch.object(self.daemon.os.path, "exists", side_effect=lambda p: p in ("/dev/sda", "/dev/sdb")), \
             mock.patch.object(self.daemon, "disk_power", return_value="active"), \
             mock.patch.object(self.daemon, "_smartctl_hdd_temp", side_effect=lambda dev: values[dev]), \
             mock.patch.object(self.daemon.glob, "glob", return_value=[]):
            temps = self.daemon.hdd_temps()
        self.assertEqual(temps, [("sda", 37.0), ("sdb", 46.0)])
        self.assertEqual(max(t for _, t in temps), 46.0)

    def test_server_fallback_never_reads_smartctl_or_hwmon_for_standby_drive(self):
        self.hwctl._HDD_TEMP_CACHE["sda"] = {"t": 1, "val": 43.0}
        completed = mock.Mock(stdout=" drive state is: standby\n")
        with mock.patch.object(self.hwctl.os.path, "exists", side_effect=lambda p: p == "/dev/sda"), \
             mock.patch.object(self.hwctl.subprocess, "run", return_value=completed) as run, \
             mock.patch.object(self.hwctl.glob, "glob") as glob:
            temps = self.hwctl.hdd_temps()
        self.assertEqual(temps, [("sda", 43.0)])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:2], ["hdparm", "-C"])
        glob.assert_not_called()


if __name__ == "__main__":
    unittest.main()
