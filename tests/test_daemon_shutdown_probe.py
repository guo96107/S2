"""关机探测（system_stopping）：systemd 查询按 STOPPING_TTL 缓存，关机钩子标记仍然即时。

守护主循环每 TICK(4s) 调一次 system_stopping()，旧实现每次都 fork 一个
`systemctl is-system-running`（一天 21600 次）。本用例锁住三件事：
  1. SHUTDOWN_FLAG 命中时直接 True，一次都不 fork；
  2. 缓存窗口内不再 fork，且返回的仍是上一次的真实结论；
  3. 窗口过期后必须重新查、并采用新结论（不能被缓存永久粘住）。
"""
import importlib.util
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-daemon.py'


def load_daemon():
    spec = importlib.util.spec_from_file_location('s2hw_daemon_stopping', DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeClock(object):
    """可控的 monotonic：只推进，不睡。"""

    def __init__(self, t=1000.0):
        self.t = float(t)

    def monotonic(self):
        return self.t

    def strftime(self, *a, **kw):
        return '2026-12-22 00:00:00'


class FakeSubprocess(object):
    """替身 systemctl：数调用次数，可切换输出或直接抛 OSError。"""

    def __init__(self, out=b'running\n'):
        self.calls = 0
        self.out = out
        self.oserror = False
        self.argv_seen = []
        self.PIPE = object()
        self.DEVNULL = object()
        self.SubprocessError = __import__('subprocess').SubprocessError

    def run(self, argv, **kw):
        self.calls += 1
        self.argv_seen.append(list(argv))
        if self.oserror:
            raise OSError('systemctl 不存在')
        return types.SimpleNamespace(stdout=self.out, returncode=0)


class SystemStoppingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = load_daemon()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.flag = self.base / 'led-shutdown'
        self.clock = FakeClock()
        self.sub = FakeSubprocess()
        self._p = [
            patch.object(self.d, 'SHUTDOWN_FLAG', str(self.flag)),
            patch.object(self.d, 'time', self.clock),
            patch.object(self.d, 'subprocess', self.sub),
        ]
        for p in self._p:
            p.start()
        # 每个用例都从「没查过」开始，避免用例之间互相污染
        self.d._STOPPING_PROBE.update(t=None, val=False)

    def tearDown(self):
        for p in reversed(self._p):
            p.stop()
        self.tmp.cleanup()

    # ---- 1. 关机钩子的标记优先，且不 fork ----
    def test_shutdown_flag_wins_without_fork(self):
        self.flag.write_text('1', encoding='utf-8')
        self.assertTrue(self.d.system_stopping())
        self.assertEqual(self.sub.calls, 0, '有标记时不该再去问 systemd')

    # ---- 2. 解析 systemd 输出 ----
    def test_parses_systemd_state(self):
        for out, want in ((b'stopping\n', True), (b'running\n', False),
                          (b'degraded\n', False), (b'initializing\n', False)):
            self.d._STOPPING_PROBE.update(t=None, val=False)
            self.sub.out = out
            self.sub.calls = 0
            self.assertEqual(self.d.system_stopping(), want, '输出 %r 判错' % out)
            self.assertEqual(self.sub.calls, 1)

    def test_missing_systemctl_is_not_stopping(self):
        self.sub.oserror = True
        self.assertFalse(self.d.system_stopping())
        self.assertEqual(self.sub.calls, 1)

    # ---- 3. 缓存窗口内不再 fork ----
    def test_probe_is_cached_within_ttl(self):
        self.assertFalse(self.d.system_stopping())
        self.assertEqual(self.sub.calls, 1)
        # TTL 内连续 3 拍（每拍 4 秒，模拟 main 循环）都不该再 fork
        for _ in range(3):
            self.clock.t += self.d.TICK
            self.assertFalse(self.d.system_stopping())
        self.assertEqual(self.sub.calls, 1, '15 秒内不该重复 fork systemctl')

    def test_sixty_ticks_fork_fifteen_times(self):
        """60 拍 = 240 秒：旧实现 60 次 fork，缓存后 15 次（4 秒拍比 15 秒窗口晚一拍触发）。"""
        for _ in range(60):
            self.d.system_stopping()
            self.clock.t += self.d.TICK
        self.assertEqual(self.sub.calls, 15)

    # ---- 4. 窗口过期后必须重查并采用新结论 ----
    def test_cache_expires_and_picks_up_new_state(self):
        self.assertFalse(self.d.system_stopping())
        self.sub.out = b'stopping\n'          # systemd 进入关机流程
        self.clock.t += self.d.STOPPING_TTL - 0.1
        self.assertFalse(self.d.system_stopping(), '窗口内应沿用旧结论')
        self.clock.t += 0.2                    # 越过 15 秒
        self.assertTrue(self.d.system_stopping(), '窗口过期后必须重新查、拿到 stopping')
        self.assertEqual(self.sub.calls, 2)

    # ---- 5. 开机十几秒内的回归守卫：第一次必须真查 ----
    def test_first_call_soon_after_boot_still_probes(self):
        self.clock.t = 1.0                     # monotonic 只跑了 1 秒
        self.sub.out = b'stopping\n'
        self.assertTrue(self.d.system_stopping(),
                        'sentinel 写错（用 0.0）会在开机 15 秒内直接返回假值')
        self.assertEqual(self.sub.calls, 1)

    # ---- 6. 设计约束：窗口要比拍长，又不能长到漏掉关机 ----
    def test_ttl_is_between_one_tick_and_thirty_seconds(self):
        self.assertGreaterEqual(self.d.STOPPING_TTL, self.d.TICK,
                                '缓存窗口短于一拍等于没缓存')
        self.assertLessEqual(self.d.STOPPING_TTL, 30.0,
                             '窗口越长关机红灯越晚，不要超过 30 秒')

    # ---- 7. 主循环每拍仍会检查标记（不能被缓存短路） ----
    def test_flag_is_checked_every_tick_even_inside_ttl(self):
        self.assertFalse(self.d.system_stopping())
        self.flag.write_text('1', encoding='utf-8')
        self.clock.t += 1.0
        self.assertTrue(self.d.system_stopping(), 'TTL 内也要能立刻看到关机标记')
        self.assertEqual(self.sub.calls, 1, '看到标记后同样不该再 fork')


if __name__ == '__main__':
    unittest.main(verbosity=2)