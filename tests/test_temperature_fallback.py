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

    def test_falls_back_to_legacy_snapshot_path(self):
        """新快照在 /run（tmpfs），旧版守护写的 /var/lib 路径仍应兼容读取。"""
        calls = []

        def fake_read_kv(path):
            calls.append(path)
            if path == self.hwctl.FAN_STATUS:
                return {}
            return {"cpu_temp": "55", "hdd_max_temp": "38",
                    "hdd_source": "hwmon", "disks": "sda=38"}

        with mock.patch.object(self.hwctl, "read_kv", side_effect=fake_read_kv):
            status = self.hwctl.read_fan_status()
        self.assertEqual(calls[:2], [self.hwctl.FAN_STATUS, self.hwctl.FAN_STATUS_LEGACY])
        self.assertEqual(status["cpu_temp"], 55)
        self.assertEqual(status["hdd_max_temp"], 38)
        self.assertEqual(status["disks"], "sda=38")


if __name__ == "__main__":
    unittest.main()
