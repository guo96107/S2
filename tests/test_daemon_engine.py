"""P2-4：daemon 与镜像内嵌温控引擎协同探测（避免双写 governor）。"""
import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-daemon.py'


def load_daemon():
    spec = importlib.util.spec_from_file_location('s2hw_daemon_test', DAEMON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DaemonEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = load_daemon()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, p, content=''):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
        return str(p)

    def test_ext_fan_engine_requires_script_timer_and_wants_link(self):
        engine = self._touch(self.base / 's2-fan-hdd.sh', '#!/bin/sh\n')
        timer = self._touch(self.base / 's2-fan-hdd.timer', '[Timer]\n')
        wants = self._touch(self.base / 'wants.timer', '')
        with patch.object(self.d, 'EXT_FAN_ENGINE', engine), \
             patch.object(self.d, 'EXT_FAN_TIMER', timer), \
             patch.object(self.d, 'EXT_FAN_TIMER_WANTS', wants):
            self.assertTrue(self.d.ext_fan_engine())
            # 缺 wants 链接 → 未启用
            with patch.object(self.d, 'EXT_FAN_TIMER_WANTS',
                              str(self.base / 'missing.timer')):
                self.assertFalse(self.d.ext_fan_engine())
            # 缺 timer → 未启用
            with patch.object(self.d, 'EXT_FAN_TIMER',
                              str(self.base / 'missing.timer')):
                self.assertFalse(self.d.ext_fan_engine())
            # 引擎脚本不可执行 / 不存在 → 未启用
            with patch.object(self.d, 'EXT_FAN_ENGINE',
                              str(self.base / 'missing.sh')):
                self.assertFalse(self.d.ext_fan_engine())
            with patch.object(self.d.os, 'access', lambda p, m: False):
                self.assertFalse(self.d.ext_fan_engine())

    def _fake_fan(self, duty_byte=128):
        f = self.d.Fan()
        hw = self.base / 'hwmon0'
        hw.mkdir(exist_ok=True)
        (hw / 'pwm1').write_text(str(duty_byte), encoding='utf-8')
        f.hw = str(hw)
        f.cool = str(self.base / 'cool0')
        f.tz = str(self.base / 'tz0')
        f.levels = [0, 76, 128, 178, 224, 255]
        f._resolve = lambda: None
        return f

    def test_tick_hands_control_to_engine_without_touching_governor(self):
        f = self._fake_fan(128)
        called = {'to_kernel': 0}

        def boom():
            called['to_kernel'] += 1
            return True

        f._to_kernel = boom
        with patch.object(self.d, 'ext_fan_engine', lambda: True):
            mode, duty, src = f.tick({'MODE': 'native'}, 40, 40, 'native')
        self.assertEqual((mode, src), ('native', 'engine'))
        self.assertEqual(duty, 50)
        self.assertEqual(f.native_ok, 2)
        self.assertFalse(f.owned)
        self.assertEqual(called['to_kernel'], 0, '引擎接管时绝不能把 governor 写回 enabled')

    def test_tick_without_engine_still_uses_kernel(self):
        f = self._fake_fan(64)
        f._to_kernel = lambda: (setattr(f, 'native_ok', 1) or True)
        with patch.object(self.d, 'ext_fan_engine', lambda: False):
            mode, duty, src = f.tick({'MODE': 'native'}, 40, 40, 'native')
        self.assertEqual((mode, src), ('native', 'kernel'))
        self.assertEqual(f.native_ok, 1)

    def test_native_owner_service_still_wins_over_engine(self):
        f = self._fake_fan(0)
        with patch.object(self.d, 'ext_fan_engine', lambda: True):
            mode, duty, src = f.tick({'MODE': 'native', 'NATIVE_OWNER': 'service'},
                                     40, 40, 'native')
        self.assertEqual(src, 'service')
        self.assertEqual(f.native_ok, 1)

    def test_release_returns_engine_and_keeps_governor(self):
        f = self._fake_fan(128)
        f._to_kernel = lambda: (_ for _ in ()).throw(AssertionError('不应写 governor'))
        with patch.object(self.d, 'ext_fan_engine', lambda: True):
            state = f.release('应用停用')
        self.assertEqual(state, 'engine')
        self.assertEqual(f.native_ok, 2)

    def test_release_falls_back_to_max_state_when_governor_cannot_restore(self):
        f = self._fake_fan(128)
        cool = self.base / 'cool0'
        cool.mkdir(exist_ok=True)
        (cool / 'max_state').write_text('5', encoding='utf-8')
        (cool / 'cur_state').write_text('1', encoding='utf-8')
        f.cool = str(cool)
        f.tz = str(self.base / 'tz0')
        (self.base / 'tz0').mkdir(exist_ok=True)
        f._to_kernel = lambda: False
        with patch.object(self.d, 'ext_fan_engine', lambda: False):
            state = f.release('应用停用')
        self.assertEqual(state, 'full')
        self.assertEqual((cool / 'cur_state').read_text(encoding='utf-8'), '5')

    def test_to_kernel_clears_residual_cur_state_below_lowest_trip(self):
        f = self._fake_fan(128)
        cool = self.base / 'cool0'
        tz = self.base / 'tz0'
        cool.mkdir(exist_ok=True)
        tz.mkdir(exist_ok=True)
        (cool / 'cur_state').write_text('2', encoding='utf-8')
        (tz / 'mode').write_text('disabled', encoding='utf-8')
        (tz / 'trip_point_0_type').write_text('active', encoding='utf-8')
        (tz / 'trip_point_0_temp').write_text('70000', encoding='utf-8')
        (tz / 'trip_point_1_type').write_text('active', encoding='utf-8')
        (tz / 'trip_point_1_temp').write_text('75000', encoding='utf-8')
        f.cool = str(cool)
        f.tz = str(tz)
        with patch.object(self.d, 'cpu_temp', lambda: 50.0):
            self.assertTrue(f._to_kernel())
        self.assertEqual((cool / 'cur_state').read_text(encoding='utf-8'), '0')
        self.assertEqual((tz / 'mode').read_text(encoding='utf-8'), 'enabled')
        self.assertEqual(f.native_ok, 1)

    def test_take_reclaims_governor_revoked_externally(self):
        f = self._fake_fan(0)
        tz = self.base / 'tz0'
        tz.mkdir(exist_ok=True)
        (tz / 'mode').write_text('disabled', encoding='utf-8')
        f.tz = str(tz)
        f.owned = True
        self.assertTrue(f._take())
        (tz / 'mode').write_text('enabled', encoding='utf-8')
        self.assertTrue(f._take(), 'governor 被外部改回 enabled 时应重新关掉')
        self.assertEqual((tz / 'mode').read_text(encoding='utf-8'), 'disabled')
        self.assertTrue(f.owned)

    def test_source_contract_for_engine_support(self):
        src = DAEMON.read_text(encoding='utf-8')
        for tok in ('EXT_FAN_ENGINE = "/usr/local/sbin/s2-fan-hdd.sh"',
                    'EXT_FAN_TIMER = "/etc/systemd/system/s2-fan-hdd.timer"',
                    'EXT_FAN_TIMER_WANTS',
                    'def ext_fan_engine():',
                    'return self._native_state("engine")',
                    'return "engine"',
                    'self.native_ok = 2',
                    'elif self.native_ok == 2:'):
            self.assertIn(tok, src)
        js = (ROOT / 's2hwctl/app/server/public/app.js').read_text(encoding='utf-8')
        self.assertIn("'engine': '内嵌引擎'", js)
        self.assertIn("if (src === 'engine') return '内嵌引擎接管';", js)


if __name__ == '__main__':
    unittest.main(verbosity=2)
