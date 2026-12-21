"""Unit tests for the shared HDD temperature policy (agent/hw_temp.py).

The strategy is deliberately centralised: daemon and server must not have
their own copy. These tests lock the safety gates and the hwmon -> SMART
fallback on the shared module itself.
"""
import importlib.util
import os
import pathlib
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
HW_TEMP_PATH = ROOT / "s2hwctl" / "app" / "agent" / "hw_temp.py"


def load_shared():
    spec = importlib.util.spec_from_file_location("shared_hdd_temp_test", HW_TEMP_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SharedHddTempTests(unittest.TestCase):
    def setUp(self):
        self.m = load_shared()
        self.m.HDD_TEMP_CACHE.clear()
        self.m.HDD_TEMP_LAST_SRC = "none"
        self.m.HDD_POWER_STATES.clear()
        self.m._IO_LAST.clear()

    def test_standby_drive_uses_cache_without_any_probe(self):
        cache = {"sda": {"t": 1, "val": 44.0, "src": "hwmon"}}
        smart = mock.Mock()
        hwmon = mock.Mock()
        io = mock.Mock()
        with mock.patch.object(self.m, "disk_power", return_value="standby"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=io, exists_fn=lambda p: p == "/dev/sda",
                now=1000, cache=cache)
        self.assertEqual(temps, [("sda", 44.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "cached")
        smart.assert_not_called()
        hwmon.assert_not_called()
        io.assert_not_called()
        self.assertEqual(self.m.HDD_POWER_STATES, {"sda": "standby"})

    def test_active_drive_with_io_prefers_drivetemp_hwmon(self):
        smart = mock.Mock()
        hwmon = mock.Mock(return_value=46.0)
        cache = {}
        with mock.patch.object(self.m, "disk_power", return_value="active"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=lambda dev: True,
                exists_fn=lambda p: p == "/dev/sda", now=1000, cache=cache)
        self.assertEqual(temps, [("sda", 46.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "hwmon")
        self.assertEqual(cache["sda"], {"t": 1000, "val": 46.0, "src": "hwmon"})
        hwmon.assert_called_once_with("sda")
        smart.assert_not_called()

    def test_smart_is_fallback_when_hwmon_is_unavailable(self):
        smart = mock.Mock(return_value=42.0)
        hwmon = mock.Mock(return_value=None)
        cache = {}
        with mock.patch.object(self.m, "disk_power", return_value="active"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=lambda dev: True,
                exists_fn=lambda p: p == "/dev/sda", now=1000, cache=cache)
        self.assertEqual(temps, [("sda", 42.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "smartctl")
        self.assertEqual(cache["sda"]["src"], "smartctl")
        hwmon.assert_called_once_with("sda")
        smart.assert_called_once_with("sda")

    def test_no_io_uses_cached_value_even_after_ttl(self):
        smart = mock.Mock()
        hwmon = mock.Mock()
        io = mock.Mock(return_value=False)
        cache = {"sda": {"t": 1, "val": 39.0, "src": "smartctl"}}
        with mock.patch.object(self.m, "disk_power", return_value="active"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=io, exists_fn=lambda p: p == "/dev/sda",
                now=1000, cache=cache)
        self.assertEqual(temps, [("sda", 39.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "smartctl")
        io.assert_called_once_with("sda")
        smart.assert_not_called()
        hwmon.assert_not_called()

    def test_failed_refresh_keeps_last_valid_temperature(self):
        smart = mock.Mock(return_value=None)
        hwmon = mock.Mock(return_value=None)
        cache = {"sda": {"t": 10, "val": 40.0, "src": "hwmon"}}
        with mock.patch.object(self.m, "disk_power", return_value="active"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=lambda dev: True,
                exists_fn=lambda p: p == "/dev/sda", now=1000, cache=cache)
        self.assertEqual(temps, [("sda", 40.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "cached")
        self.assertEqual(cache["sda"], {"t": 10, "val": 40.0, "src": "hwmon"})

    def test_unknown_power_state_never_reads_hwmon(self):
        smart = mock.Mock(return_value=38.0)
        hwmon = mock.Mock()
        with mock.patch.object(self.m, "disk_power", return_value="unknown"):
            temps = self.m.hdd_temps(
                devs=("sda",), power_fn=self.m.disk_power, smart_fn=smart,
                hwmon_fn=hwmon, io_fn=lambda dev: True,
                exists_fn=lambda p: p == "/dev/sda", now=1000, cache={})
        self.assertEqual(temps, [("sda", 38.0)])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "smartctl")
        hwmon.assert_not_called()
        smart.assert_called_once_with("sda")

    def test_never_sampled_disk_returns_no_temperature(self):
        smart = mock.Mock(return_value=None)
        hwmon = mock.Mock(return_value=None)
        temps = self.m.hdd_temps(
            devs=("sda",), power_fn=lambda dev: "unknown", smart_fn=smart,
            hwmon_fn=hwmon, io_fn=lambda dev: True,
            exists_fn=lambda p: p == "/dev/sda", now=1000, cache={})
        self.assertEqual(temps, [])
        self.assertEqual(self.m.HDD_TEMP_LAST_SRC, "none")

    def test_power_states_are_recorded_per_disk(self):
        cache = {}
        power = {"sda": "standby", "sdb": "active"}
        with mock.patch.object(self.m, "disk_power", side_effect=lambda d: power[d]):
            self.m.hdd_temps(
                devs=("sda", "sdb"), power_fn=self.m.disk_power,
                smart_fn=lambda dev: None, hwmon_fn=lambda dev: None,
                io_fn=lambda dev: False,
                exists_fn=lambda p: p in ("/dev/sda", "/dev/sdb"),
                now=1000, cache=cache)
        self.assertEqual(self.m.HDD_POWER_STATES, power)

    def test_disk_io_active_baseline_then_growth(self):
        stat = "/sys/block/sda/stat"
        values = {stat: "100 0 1000 5 0 0 2000 5"}
        read = lambda path, default="": values.get(path, default)
        self.assertFalse(self.m.disk_io_active("sda", read_fn=read))
        values[stat] = "101 0 1010 5 0 0 2000 5"
        self.assertTrue(self.m.disk_io_active("sda", read_fn=read))
        values[stat] = "101 0 1010 5 0 0 2000 5"
        self.assertFalse(self.m.disk_io_active("sda", read_fn=read))

    def test_smartctl_command_keeps_standby_guard(self):
        out = "194 Temperature_Celsius 0 0 100 0 0 0 0 41\n"
        run = mock.Mock(return_value=mock.Mock(stdout=out))
        with mock.patch.object(self.m.os.path, "exists", return_value=True):
            temp = self.m.smartctl_hdd_temp("sda", run=run)
        self.assertEqual(temp, 41.0)
        self.assertEqual(run.call_args.args[0],
                         ["/usr/sbin/smartctl", "-n", "standby", "-A", "/dev/sda"])

    def test_drivetemp_uses_block_mapping_not_hwmon_number(self):
        hw = "/sys/class/hwmon/hwmon0"
        name_path = os.path.join(hw, "name")
        device_path = os.path.join(hw, "device")
        temp_path = os.path.join(hw, "temp1_input")
        root = "/sys/devices/ata1/block"
        block_path = os.path.join(root, "block")

        def read(path, default=""):
            return "drivetemp" if path == name_path else default

        def read_int(path, default=None):
            return 45123 if path == temp_path else default

        kw = dict(
            glob_fn=lambda pattern: [hw],
            exists_fn=lambda path: path == device_path,
            realpath_fn=lambda path: root,
            isdir_fn=lambda path: path == block_path,
            listdir_fn=lambda path: ["sdb"],
            read_fn=read,
            read_int_fn=read_int,
        )
        self.assertEqual(self.m.drivetemp_hdd_temp("sdb", **kw), 45.123)
        self.assertIsNone(self.m.drivetemp_hdd_temp("sda", **kw))


if __name__ == "__main__":
    unittest.main()
