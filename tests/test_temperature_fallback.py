"""Regression tests for empty or stale daemon temperature snapshots."""
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
HWCTL_PATH = ROOT / "s2hwctl" / "app" / "server" / "hwctl.py"


def load_hwctl():
    # hwctl imports fcntl for Linux file locking; these tests never exercise locking.
    sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))
    spec = importlib.util.spec_from_file_location("hwctl_temperature_test", HWCTL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TemperatureFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hwctl = load_hwctl()

    def test_empty_snapshot_fields_fall_back_to_live_sensors(self):
        with mock.patch.object(self.hwctl, "read_kv", return_value={
            "cpu_temp": "", "hdd_max_temp": "", "hdd_source": "", "disks": ""
        }), mock.patch.object(self.hwctl, "cpu_temp", return_value=61.6), \
             mock.patch.object(self.hwctl, "_HDD_TEMP_LAST_SRC", "smartctl"), \
             mock.patch.object(self.hwctl, "hdd_temps", return_value=[("sda", 39.7)]):
            status = self.hwctl.read_fan_status()
        self.assertEqual(status["cpu_temp"], 62)
        self.assertEqual(status["hdd_max_temp"], 40)
        self.assertEqual(status["fan_source"], "smartctl")
        self.assertEqual(status["disks"], "sda=40")

    def test_nonempty_snapshot_values_are_preserved(self):
        with mock.patch.object(self.hwctl, "read_kv", return_value={
            "cpu_temp": "58", "hdd_max_temp": "41", "hdd_source": "smartctl",
            "disks": "sda=41"
        }), mock.patch.object(self.hwctl, "cpu_temp", return_value=70), \
             mock.patch.object(self.hwctl, "hdd_temps", return_value=[("sda", 50)]):
            status = self.hwctl.read_fan_status()
        self.assertEqual(status["cpu_temp"], 58)
        self.assertEqual(status["hdd_max_temp"], 41)
        self.assertEqual(status["fan_source"], "smartctl")
        self.assertEqual(status["disks"], "sda=41")


if __name__ == "__main__":
    unittest.main()
