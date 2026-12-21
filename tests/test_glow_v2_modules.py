"""P2-1（20 号脚本 v2.0.0）与 P2-2（SATA/USB 兼容模块重打包与完整性校验）。"""
import hashlib
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
S2 = ROOT / 's2hwctl'
SCRIPT = S2 / 'app' / 'scripts' / '20-开关机声光特效.sh'
MODULES = S2 / 'app' / 'modules'


def load_pack_modules():
    if str(S2) not in sys.path:
        sys.path.insert(0, str(S2))
    import importlib
    return importlib.import_module('pack_modules')


class GlowScriptV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = SCRIPT.read_text(encoding='utf-8')

    def test_version_and_single_boot_beep_at_web_ready(self):
        self.assertIn('VERSION="2.0.0"', self.src)
        self.assertIn('# 版本 2.0.0', self.src)
        # 开机唯一一声固定在 web 就绪转常亮那一刻；网络就绪不再响
        self.assertIn('beep_body boot web', self.src)
        self.assertNotIn('beep_body boot net', self.src)
        # beep_bg 只在注释里被提及（说明为何删掉），不得有定义或调用
        live = '\n'.join(l for l in self.src.splitlines()
                         if not l.strip().startswith('#'))
        self.assertNotIn('beep_bg', live)
        self.assertNotIn('( beep_body', live)

    def test_buzzer_off_serialization_and_trap_guards(self):
        for tok in ('buzzer_off() {', 'beep_enter() {', 'flock -w 2 9',
                    'BUZZ_LOCK=', 'trap \'buzzer_off 2>/dev/null || true\' EXIT',
                    'trap \'buzzer_off 2>/dev/null || true; exit 143\' INT TERM HUP',
                    'beep-off|off) buzzer_off ;;'):
            self.assertIn(tok, self.src)
        # 锁 fd 不能被常驻 PWM python 继承
        self.assertIn('exec 9>&-', self.src)

    def test_units_have_pre_and_post_beep_off(self):
        self.assertIn('ExecStartPre=-$TARGET beep-off', self.src)
        self.assertIn('ExecStopPost=-$TARGET beep-off', self.src)
        self.assertIn('TimeoutStopSec=5', self.src)

    def test_shutdown_hook_written_and_removed(self):
        self.assertIn('SHUTDOWN_HOOK_DIR="${S2_SHUTDOWN_HOOK_DIR:-/lib/systemd/system-shutdown}"',
                      self.src)
        self.assertIn('SHUTDOWN_HOOK="$SHUTDOWN_HOOK_DIR/s2-beep-off.sh"', self.src)
        self.assertIn('write_shutdown_hook() {', self.src)
        self.assertIn('write_shutdown_hook\n', self.src)
        self.assertIn('rm -f "$SHUTDOWN_HOOK"', self.src)
        # 关机末段 hook 不依赖 /usr，只写 sysfs
        hook_body = self.src.split('cat > "$SHUTDOWN_HOOK" <<\'EOS\'', 1)[1]
        hook_body = hook_body.split('\nEOS', 1)[0]
        self.assertIn('/sys/class/leds/buzzer*', hook_body)
        self.assertIn('echo 0 > "$d/brightness"', hook_body)
        # 注释里可以说明「不调用 /usr/...」，实际执行行不得依赖 /usr
        hook_live = '\n'.join(l for l in hook_body.splitlines()
                              if not l.strip().startswith('#'))
        self.assertNotIn('/usr/', hook_live)

    def test_conf_reader_supports_json_and_key_value(self):
        self.assertIn('# ② KEY=value（2.0.0）', self.src)
        self.assertIn('sub(/#.*/, "", line)', self.src)
        self.assertIn("line ~ (\"^[ \\t]*\" k \"[ \\t]*=\")", self.src)

    def test_keeps_our_130ms_default_and_default_on_trigger_fix(self):
        self.assertIn('case "$v" in ""|*[!0-9]*) v=130 ;; esac', self.src)
        self.assertNotIn('v=280', self.src)
        # 0.0.2.9 的 trigger 固定串匹配修复必须保留（grep -w 对 default-on 失效）
        self.assertIn('local _t', self.src)
        self.assertIn('*" $2 "*|*" [$2] "*) ;;', self.src)
        self.assertNotIn('grep -qw -- "$2"', self.src)

    def test_uninstall_cleans_shutdown_hook_and_keeps_glow_backup_logic(self):
        cb = (S2 / 'pkg' / 'cmd' / 'uninstall_callback').read_text(encoding='utf-8')
        self.assertIn('rm -f /lib/systemd/system-shutdown/s2-beep-off.sh', cb)
        self.assertIn('sh /usr/local/sbin/s2-led-glow.sh --revert', cb)
        self.assertIn('glow-installed.upgrade-bak', cb)
        main = (S2 / 'pkg' / 'cmd' / 'main').read_text(encoding='utf-8')
        self.assertIn('GLOW_BAK="${ETC_DIR}/glow-installed.upgrade-bak"', main)
        self.assertIn('arm_glow', main)


class ModulePayloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pm = load_pack_modules()

    def _path(self, name):
        return MODULES / name

    def test_modules_pass_full_integrity_verification(self):
        for name in ('SATA兼容.run', 'USB兼容.run'):
            problems = self.pm.verify(str(self._path(name)), verbose=False)
            self.assertEqual(problems, [], '%s: %s' % (name, problems))
            raw = self._path(name).read_bytes()
            self.assertNotIn(b'\xef\xbf\xbd', raw)
            off = self.pm.payload_offset(raw)
            self.assertGreater(off, 0)
            self.assertEqual(raw[off:off + 2], b'\x1f\x8b')
            _prefix, _inner_name, inner = self.pm.read_outer(str(self._path(name)))
            _p, _pl, files = self.pm.split_inner(inner)
            self.assertIn('module.conf', files)

    def test_module_versions_match_header_and_conf(self):
        expected = {'SATA兼容.run': '1.0.1', 'USB兼容.run': '1.0.2'}
        for name, ver in expected.items():
            prefix, _inner_name, inner = self.pm.read_outer(str(self._path(name)))
            head = prefix.decode('utf-8')
            self.assertIn('#S2PKG:type=module ver=%s root=1' % ver, head)
            self.assertIn('# 判定: type=module root=1 ver=%s' % ver, head)
            sha16 = hashlib.sha256(inner).hexdigest()[:16]
            self.assertIn('# 内层 sha256: %s' % sha16, head)
            _p, _pl, files = self.pm.split_inner(inner)
            conf = files['module.conf'][1].decode('utf-8')
            self.assertIn('MODULE_VER=%s' % ver, conf)
            self.assertIn('REQUIRES=1.0.0', conf)

    def test_module_inner_files_and_scripts_present(self):
        _p, _n, inner = self.pm.read_outer(str(self._path('SATA兼容.run')))
        _p2, _pl, sata = self.pm.split_inner(inner)
        self.assertEqual(set(sata), {'module.conf', 'alpm-fix.sh'})
        self.assertIn('link_power_management_policy', sata['alpm-fix.sh'][1].decode())
        _p, _n, inner = self.pm.read_outer(str(self._path('USB兼容.run')))
        _p2, _pl, usb = self.pm.split_inner(inner)
        self.assertEqual(set(usb), {
            'module.conf', '99-usb-uas-hotplug.rules', 'usb-uas-fix.service',
            'usb-uas-fix.sh', 'usb-uas-reload.service', 'usb-uas-reload.sh'})
        self.assertIn('usb-storage', usb['usb-uas-fix.sh'][1].decode())
        self.assertIn('idle', usb['usb-uas-reload.sh'][1].decode().lower())

    def test_verify_detects_corrupted_copy(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dst = Path(tmp.name) / 'bad.run'
        shutil.copy2(self._path('USB兼容.run'), dst)
        raw = dst.read_bytes()
        off = self.pm.payload_offset(raw)
        dst.write_bytes(raw[:off] + b'\x1f\xef\xbf\xbd' + raw[off + 3:])
        problems = self.pm.verify(str(dst), verbose=False)
        self.assertTrue(problems)
        self.assertTrue(any('损坏' in p or 'gzip' in p or '替换符' in p for p in problems),
                        problems)

    def test_payload_offset_ignores_comment_mention(self):
        raw = self._path('SATA兼容.run').read_bytes()
        off = self.pm.payload_offset(raw)
        # 头部注释里出现过 #__S2_PAYLOAD_BELOW__ 文字，但真正的标记行在更后面
        first = raw.find(b'#__S2_PAYLOAD_BELOW__')
        self.assertLess(first, off)
        self.assertEqual(raw[off - len(b'#__S2_PAYLOAD_BELOW__\n'):off],
                         b'#__S2_PAYLOAD_BELOW__\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
