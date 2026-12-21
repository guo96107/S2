"""P2-5：脚本网关（隔离区 / 语法闸 / 留痕 / 降权 / 风险分级 / 领证表）加固回归。"""
import importlib.util
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / 's2hwctl' / 'app' / 'server' / 's2gate.py'
MODULE = ROOT / 's2hwctl' / 'app' / 'modules' / 'SATA兼容.run'


def load_gate():
    modules = {}
    if sys.platform == 'win32':
        modules['pwd'] = types.ModuleType('pwd')
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location('s2gate_p2_test', GATE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


class GatewayHardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load_gate()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self._bash = patch.object(self.g, 'bash_syntax', lambda raw: (True, ''))
        self._bash.start()

    def tearDown(self):
        self._bash.stop()
        self.tmp.cleanup()

    def _write(self, name, text):
        p = self.base / name
        p.write_text(text, encoding='utf-8')
        return p

    # ---- 自解压包负载完整性 ----
    def test_payload_marker_must_be_own_line_and_gzip_intact(self):
        raw = MODULE.read_bytes()
        ok, code, detail, kv = self.g.validate('SATA兼容.run', raw)
        self.assertTrue(ok, detail)
        self.assertEqual(code, 'ok')
        self.assertEqual(kv.get('type'), 'module')
        # 标记只出现在头部注释文字里（没有独占行）→ 拒收
        broken = raw.replace(b'\n#__S2_PAYLOAD_BELOW__\n', b'\n#marker removed\n')
        ok, code, detail, _ = self.g.validate('SATA兼容.run', broken)
        self.assertFalse(ok)
        self.assertEqual(code, 'not_selfextract')
        # 负载被截断 / UTF-8 替换损坏（1f ef bf bd）→ 拒收
        off, _c, _d = self.g.payload_offset(raw)
        corrupt = raw[:off] + b'\x1f\xef\xbf\xbd' + raw[off + 3:]
        ok, code, detail, _ = self.g.validate('SATA兼容.run', corrupt)
        self.assertFalse(ok)
        self.assertEqual(code, 'bad_payload')
        ok, code, detail, _ = self.g.validate('SATA兼容.run', raw[:off] + b'\x1f')
        self.assertFalse(ok)
        self.assertEqual(code, 'bad_payload')

    # ---- 上传隔离区 / 语法闸 / 领证 ----
    def test_stage_isolates_scratch_and_registers_root_package(self):
        raw = b'#!/bin/bash\n#S2PKG:type=patch ver=1.0.0 root=1\necho hi\n'
        ok, code, detail, dst = self.g.stage(str(self.base), 'tmp.sh', raw,
                                             scratch=True)
        self.assertTrue(ok, detail)
        self.assertEqual(Path(dst).parent, self.base / 'scratch')
        self.assertTrue((self.base / 'scratch' / 'tmp.sh').is_file())
        self.assertNotIn('tmp.sh', self.g.load_allow(str(self.base)),
                         '隔离区脚本不领证、不进清单')
        ok, code, detail, dst2 = self.g.stage(str(self.base), 'pub.sh', raw)
        self.assertTrue(ok, detail)
        self.assertEqual(Path(dst2), self.base / 'pub.sh')
        self.assertIn('pub.sh', self.g.load_allow(str(self.base)))
        self.assertEqual(self.g.load_allow(str(self.base))['pub.sh']['sudo'], 1)
        # 超限拒收
        ok, code, detail, _ = self.g.stage(
            str(self.base), 'big.sh', b'x' * (self.g.MAX_UPLOAD + 1))
        self.assertFalse(ok)
        self.assertEqual(code, 'too_big')
        # 语法闸拦截
        with patch.object(self.g, 'bash_syntax', lambda raw: (False, 'syntax error')):
            ok, code, detail, _ = self.g.stage(str(self.base), 'bad.sh', raw)
        self.assertFalse(ok)
        self.assertEqual(code, 'syntax')
        self.assertFalse((self.base / 'bad.sh').exists())

    def test_unverified_script_allowed_but_marked(self):
        raw = b'#!/bin/bash\necho hi\n'
        ok, code, detail, kv = self.g.validate('plain.sh', raw)
        self.assertTrue(ok)
        self.assertEqual(code, 'unverified')
        self.assertEqual(kv, {})
        ok, code, detail, _ = self.g.validate('plain.sh', b'')
        self.assertFalse(ok)
        self.assertEqual(code, 'empty')
        ok, code, _, _ = self.g.validate('plain.txt', raw)
        self.assertFalse(ok)
        self.assertEqual(code, 'bad_ext')

    def test_check_file_honors_allow_table_and_revalidates_changed_file(self):
        raw = b'#!/bin/bash\n#S2PKG:type=patch ver=1.0.0 root=1\necho hi\n'
        p = self.base / 'ok.sh'
        p.write_bytes(raw)
        self.g.save_allow(str(self.base), {
            'ok.sh': {'sha': self.g.sha256_bytes(raw), 'flags': ['patch'], 'sudo': 0}})
        ok, code, detail, sudo = self.g.check_file(str(p), str(self.base))
        self.assertTrue(ok)
        self.assertEqual(code, 'legacy')
        self.assertEqual(sudo, 0)
        # 内容被换过 → 领证失效，重新走协议校验（root=1 → sudo=1）
        p.write_bytes(raw + b'echo changed\n')
        ok, code, detail, sudo = self.g.check_file(str(p), str(self.base))
        self.assertTrue(ok)
        self.assertEqual(code, 'ok')
        self.assertEqual(sudo, 1)

    # ---- 风险分级：不能靠假声明头免扫 ----
    def test_risk_does_not_trust_fake_proto_header(self):
        p = self._write('evil.sh',
                        '#!/bin/bash\n'
                        '#S2PKG:type=patch ver=1.0.0 root=1\n'
                        'rm -rf /tmp/s2-x\n'
                        'systemctl restart s2hw-daemon\n')
        lv, lb, items = self.g.risk(str(p))
        self.assertGreaterEqual(lv, 1, '带声明头不等于自家可信包，必须照常扫描')
        self.assertTrue(any('rm' in i or '强删' in i for i in items), items)
        # 内置脚本仍免扫
        lv, lb, items = self.g.risk(str(p), builtin=True)
        self.assertEqual(lv, 0)
        # 只读脚本 level 0；普通写操作 level 1
        ro = self._write('ro.sh', '#!/bin/bash\necho hi\n')
        self.assertEqual(self.g.risk(str(ro))[0], 0)
        wr = self._write('wr.sh', '#!/bin/bash\ntouch /tmp/s2-x\n')
        self.assertEqual(self.g.risk(str(wr))[0], 1)

    # ---- 留痕 ----
    def test_exec_log_records_who_and_what(self):
        log = self.base / 'exec.log'
        p = self._write('logme.sh', '#!/bin/bash\necho hi\n')
        with patch.object(self.g, 'EXEC_LOG', str(log)), \
             patch.object(self.g.os, 'getuid', lambda: 0, create=True):
            self.g.log_exec(str(self.base), 'logme.sh', 'j1', str(p),
                            sudo=0, mode='service')
            self.g.log_rc(str(self.base), 'logme.sh', 'j1', 0)
            self.g.log_note(str(self.base), 'web-root', 'logme.sh')
        text = log.read_text(encoding='utf-8')
        self.assertIn('logme.sh', text)
        self.assertIn('job=j1', text)
        self.assertIn('sudo=0', text)
        self.assertIn('mode=service', text)
        self.assertIn('sha256=', text)
        self.assertIn('rc=0', text)
        self.assertIn('web-root', text)

    def test_drop_ids_fail_closed_when_gate_user_missing(self):
        ok = types.SimpleNamespace(pw_uid=994, pw_gid=901, pw_dir='/home/x')
        with patch.object(self.g, 'pwd',
                          types.SimpleNamespace(getpwnam=lambda n: ok)):
            self.assertEqual(self.g.drop_ids(), (994, 901, '/home/x'))

        def boom(n):
            raise KeyError(n)

        with patch.object(self.g, 'pwd',
                          types.SimpleNamespace(getpwnam=boom)):
            self.assertIsNone(self.g.drop_ids())

    def test_gate_disable_switch(self):
        with patch.dict(os.environ, {'S2_GATE_OFF': '1'}):
            self.assertFalse(self.g.enabled())
            ok, code, detail, sudo = self.g.check_file(
                str(self._write('x.sh', '#!/bin/bash\necho x\n')), str(self.base))
        self.assertTrue(ok)
        self.assertEqual(code, 'off')
        self.assertEqual(sudo, 1)
        with patch.dict(os.environ, {'S2_GATE_OFF': ''}):
            self.assertTrue(self.g.enabled())

    # ---- 静态契约：与 server 路由衔接 ----
    def test_server_routes_enforce_gate_and_risk_confirm(self):
        srv = (ROOT / 's2hwctl/app/server/server.py').read_text(encoding='utf-8')
        for tok in ('s2gate.stage(', 's2gate.check_file(', 's2gate.risk(',
                    's2gate.log_exec(', '"code": "need_confirm"',
                    'want_root = confirmed and str(body.get("root", "")) == "yes"'):
            self.assertTrue(tok in srv, 'server.py 缺少 %s' % tok)


if __name__ == '__main__':
    unittest.main(verbosity=2)
