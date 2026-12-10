"""顶部「处理器占用 / 网络吞吐 / 磁盘读写」三块读数回归（2026-12-06，0.0.7.35）。

三件事必须锁住：

1. 内核只给累计计数器，速率必须靠两次采样做差；首次调用没有基线要给 None，
   不能给 0 —— 0 会让界面在开机第一秒显示「0 B/s」，看起来像网卡坏了。
2. 差分要排除 lo / docker0 / veth（重复计流量）和分区（扇区已含在整盘里），
   否则吞吐会成倍虚高。
3. 前端顺序：处理器占用必须紧挨在内存占用之前，网络吞吐 / 磁盘读写排在
   内存占用之后，且后两块是方形读数而不是仪表。
"""
import importlib.util
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
HWCTL_PATH = ROOT / "s2hwctl" / "app" / "server" / "hwctl.py"
PUBLIC = ROOT / "s2hwctl" / "app" / "server" / "public"

NET_HEAD = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
"""
DISK_FMT = "%5d %5d %-8s %d %d %d %d %d %d %d %d %d %d %d\n"


def load_hwctl():
    sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))
    spec = importlib.util.spec_from_file_location("io_rates_hwctl_test", HWCTL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IoRatesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hwctl = load_hwctl()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.net_path = str(pathlib.Path(self.tmp.name) / "net_dev")
        self.disk_path = str(pathlib.Path(self.tmp.name) / "diskstats")
        self.hwctl._IO_SAMPLE.update(t=0.0, net=None, disk=None)
        self.hwctl._IO_LAST.update(net=None, disk=None)
        self.patches = [
            mock.patch.object(self.hwctl, "_PROC_NET_DEV", self.net_path),
            mock.patch.object(self.hwctl, "_PROC_DISKSTATS", self.disk_path),
            mock.patch.object(self.hwctl, "_default_iface", return_value="eth0"),
            mock.patch.object(self.hwctl, "_iface_speed", return_value=1000),
        ]
        for p in self.patches:
            p.start()
        self.write_net(rx=100000, tx=50000, lo=999999, docker=888888)
        self.write_disk(sda=(2048, 1024, 300), nvme=(4096, 2048, 500))

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write_net(self, rx, tx, lo=0, docker=0):
        body = NET_HEAD
        body += "    lo: %d 1 0 0 0 0 0 0 %d 1 0 0 0 0 0 0\n" % (lo, lo)
        body += "  eth0: %d 10 0 0 0 0 0 0 %d 5 0 0 0 0 0 0\n" % (rx, tx)
        body += "docker0: %d 9 0 0 0 0 0 0 %d 9 0 0 0 0 0 0\n" % (docker, docker)
        pathlib.Path(self.net_path).write_text(body, encoding="utf-8")

    def write_disk(self, sda, nvme, part=(1024, 512, 150)):
        def row(major, minor, name, sr, sw, ticks):
            # 字段顺序：major minor name reads merged sectors_read time_read
            #           writes merged sectors_written time_write in_flight io_ticks weighted
            return (major, minor, name, 100, 0, sr, 10, 50, 0, sw, 20, 0, ticks, 30)
        rows = [
            row(8, 0, "sda", *sda),
            row(8, 1, "sda1", *part),
            row(259, 0, "nvme0n1", *nvme),
            row(7, 0, "loop0", 8, 8, 9),
        ]
        pathlib.Path(self.disk_path).write_text(
            "".join(DISK_FMT % r for r in rows), encoding="utf-8")

    def test_first_sample_only_builds_baseline(self):
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=100.0):
            out = self.hwctl.io_rates()
        self.assertIsNone(out["net"])
        self.assertIsNone(out["disk"])

    def test_second_sample_reports_rates_and_skips_virtual_devices(self):
        self.write_net(rx=100000, tx=50000, lo=999999, docker=888888)
        self.write_disk(sda=(2048, 1024, 300), nvme=(4096, 2048, 500))
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=100.0):
            self.hwctl.io_rates()
        # 2 秒后：eth0 收 +200KB、发 +100KB；sda 读 +1MB、写 +512KB，io_ticks +400；
        # nvme0n1 读 +2MB、写 +1MB，io_ticks +600
        self.write_net(rx=100000 + 204800, tx=50000 + 102400, lo=999999, docker=888888)
        self.write_disk(sda=(2048 + 2048, 1024 + 1024, 300 + 400),
                        nvme=(4096 + 4096, 2048 + 2048, 500 + 600))
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=102.0):
            out = self.hwctl.io_rates()
        net, disk = out["net"], out["disk"]
        self.assertEqual(net["rx"], 102400)
        self.assertEqual(net["tx"], 51200)
        self.assertEqual(net["total"], 153600)
        self.assertEqual(net["iface"], "eth0")
        self.assertEqual(net["speed"], 1000)
        # 3MB 读 / 2s、1.5MB 写 /2s
        self.assertEqual(disk["read"], 1572864)
        self.assertEqual(disk["write"], 786432)
        self.assertEqual(disk["total"], 2359296)
        # 最忙的盘 600ms / 2000ms = 30%
        self.assertEqual(disk["busy"], 30)
        # 分区 sda1 与 loop0 不计入
        self.assertEqual(disk["disks"], 2)

    def test_short_gap_returns_previous_frame_instead_of_none(self):
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=100.0):
            self.hwctl.io_rates()
        self.write_net(rx=100000 + 204800, tx=50000)
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=102.0):
            first = self.hwctl.io_rates()
        # /api/state 与 /api/sensor 挨着调用：间隔 0.2s 时必须给上一拍结果
        self.write_net(rx=100000 + 409600, tx=50000)
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=102.2):
            again = self.hwctl.io_rates()
        self.assertEqual(again["net"], first["net"])
        self.assertIsNotNone(again["net"])

    def test_missing_proc_files_degrade_to_none(self):
        pathlib.Path(self.net_path).unlink()
        pathlib.Path(self.disk_path).unlink()
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=100.0):
            out = self.hwctl.io_rates()
        self.assertIsNone(out["net"])
        self.assertIsNone(out["disk"])

    def test_warmup_fills_baseline_so_first_screen_has_data(self):
        """服务启动预热：warmup 后首帧连着打两次接口也要拿到真实速率，不再空 2 秒。"""
        self.hwctl._IO_SAMPLE.update(t=0.0, net=None, disk=None)
        self.hwctl._IO_LAST.update(net=None, disk=None)

        # warmup 内部：第一次采样 t=100 建基线；sleep 期间让计数器增长；
        # 第二次采样 t=102（跨过 0.5s 最小间隔）算出真实速率写进 _IO_LAST。
        clock = iter([100.0, 102.0])

        def advance_counters(_sec):
            self.write_net(rx=100000 + 204800, tx=50000 + 102400, lo=999999, docker=888888)
            self.write_disk(sda=(2048 + 2048, 1024 + 1024, 300 + 400),
                            nvme=(4096 + 4096, 2048 + 2048, 500 + 600))

        with mock.patch.object(self.hwctl.time, "monotonic", side_effect=lambda: next(clock)), \
             mock.patch.object(self.hwctl.time, "sleep", side_effect=advance_counters):
            self.hwctl.warmup_io_rates()

        # 预热完成：_IO_LAST 已是真实速率，而非 None
        self.assertIsNotNone(self.hwctl._IO_LAST["net"])
        self.assertIsNotNone(self.hwctl._IO_LAST["disk"])
        self.assertGreater(self.hwctl._IO_LAST["net"]["total"], 0)
        self.assertGreater(self.hwctl._IO_LAST["disk"]["total"], 0)
        # 首帧 /api/sensor 与 /api/state 连着来（0.2s 内）走短间隔分支，拿到上一拍结果
        with mock.patch.object(self.hwctl.time, "monotonic", return_value=102.2):
            out = self.hwctl.io_rates()
        self.assertEqual(out["net"], self.hwctl._IO_LAST["net"])
        self.assertEqual(out["disk"], self.hwctl._IO_LAST["disk"])


class IoTileUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = (PUBLIC / "app.js").read_text(encoding="utf-8")
        cls.css = (PUBLIC / "linear-design.css").read_text(encoding="utf-8")
        cls.html = (PUBLIC / "index.html").read_text(encoding="utf-8")

    def test_cpu_usage_gauge_sits_right_before_memory(self):
        block = self.js.split("var gbarEl = document.getElementById('gbar');", 1)[1]
        block = block.split("function ioTileHtml", 1)[0]
        cpu_i = block.index("id: 'g-cpuu'")
        mem_i = block.index("id: 'g-mem'")
        fan_i = block.index("id: 'g-fan'")
        self.assertLess(fan_i, cpu_i)
        self.assertLess(cpu_i, mem_i)
        self.assertIn("label: 'CPU 占用'", block)

    def test_network_and_disk_tiles_are_appended_after_gauges(self):
        block = self.js.split("var gbarEl = document.getElementById('gbar');", 1)[1]
        block = block.split("function ioTileHtml", 1)[0]
        self.assertIn("+ ioTileHtml('net') + ioTileHtml('disk')", block)
        self.assertIn("网络吞吐", self.js)
        self.assertIn("磁盘读写", self.js)
        # 方形块不是仪表：不能复用 gaugeHtml
        tile = self.js.split("function ioTileHtml", 1)[1].split("function rateParts", 1)[0]
        self.assertNotIn("gaugeHtml", tile)

    def test_rate_formatting_matches_reference(self):
        fn = self.js.split("function rateParts", 1)[1].split("function rateText", 1)[0]
        # ≥10 一位小数、<10 两位小数、整数去掉 .0
        self.assertIn("v >= 10 ? v.toFixed(1) : v.toFixed(2)", fn)
        self.assertIn("replace(/\\.$/, '')", fn)
        self.assertIn("'B/s', 'KB/s', 'MB/s', 'GB/s'", fn)

    def test_gbar_grid_has_seven_tracks(self):
        self.assertIn("grid-template-columns:repeat(5,minmax(0,1fr)) minmax(0,.9fr) minmax(0,.9fr)", self.css)
        # 中等宽度折成 4 列，不能退回 2 列（2 列会把仪表撑成大片空白）
        mid = self.css.split("@media(min-width:621px) and (max-width:1100px){", 1)[1]
        self.assertIn("grid-template-columns:repeat(4,minmax(0,1fr))", mid.split("}", 1)[0])

    def test_tiles_have_borders_and_compact_rows(self):
        self.assertIn(".gauge+.io-tile,.io-tile+.io-tile{border-left:1px solid var(--a-line)}", self.css)
        self.assertIn("max-width:172px", self.css)


if __name__ == "__main__":
    unittest.main()
