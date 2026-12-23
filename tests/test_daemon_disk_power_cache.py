"""守护侧的 hdparm 电源查询必须吃到 12 秒缓存，不能每拍 fork 一次。

真机（0.0.7.82，aarch64）实测：灯态判断里的 disk_power 每 4 秒拉一次
`hdparm -C /dev/sda`，约 2.6 万次/天，单次 4.24ms wall。根因是守护把
`run=subprocess.run` 传给了 hw_temp.disk_power —— 该模块用「run 是否为 None」
区分真跑与测试注入，传了就跳过缓存。本用例锁住这条边界。
"""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-daemon.py'


def load_daemon():
    spec = importlib.util.spec_from_file_location('s2hw_daemon_diskpower', DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeResult(object):
    def __init__(self, out):
        self.stdout = out
        self.returncode = 0


class FakeSubprocess(object):
    """替身 subprocess：只认 run，数调用次数。"""

    PIPE = -1
    DEVNULL = -3

    def __init__(self, out=' drive state is:  active/idle\n'):
        self.calls = []
        self.out = out

    def run(self, cmd, **kw):
        self.calls.append(list(cmd))
        return FakeResult(self.out)


class DiskPowerCacheTest(unittest.TestCase):

    def setUp(self):
        self.mod = load_daemon()
        self.fake = FakeSubprocess()
        self.mod.hw_temp._POWER_CACHE.clear()
        self.mod.hw_temp.subprocess = self.fake
        self.addCleanup(self.mod.hw_temp._POWER_CACHE.clear)

    def test_second_call_within_ttl_does_not_fork(self):
        """两次调用在同一 TTL 窗口内只应产生 1 次 hdparm。"""
        first = self.mod.disk_power('sdz')
        second = self.mod.disk_power('sdz')
        self.assertEqual(first, 'active')
        self.assertEqual(second, 'active')
        self.assertEqual(len(self.fake.calls), 1, '缓存未生效：每拍都会 fork hdparm')

    def test_parse_states(self):
        """standby / sleeping / unknown 三种结果都要能识别。"""
        cases = [(' drive state is:  standby\n', 'standby'),
                 (' drive state is:  sleeping\n', 'sleeping'),
                 ('乱七八糟\n', 'unknown')]
        for out, want in cases:
            self.mod.hw_temp._POWER_CACHE.clear()
            self.fake.out = out
            self.assertEqual(self.mod.disk_power('sdz'), want, out)

    def test_empty_dev_returns_unknown_without_fork(self):
        self.assertEqual(self.mod.disk_power(''), 'unknown')
        self.assertEqual(self.fake.calls, [])

    def test_source_does_not_pass_run_to_shared_module(self):
        """回归守卫：不能再把 run=subprocess.run 传给共享模块。"""
        self.assertNotIn('hw_temp.disk_power(dev, run=subprocess.run)', DAEMON.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()