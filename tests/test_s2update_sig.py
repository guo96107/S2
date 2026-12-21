"""P0-1：更新清单 ed25519 验签（fail-closed）与打包签名链路。"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
S2 = ROOT / 's2hwctl'
SERVER = S2 / 'app' / 'server'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Ed25519Tests(unittest.TestCase):
    def setUp(self):
        self.ed = load('ed25519_test', SERVER / 'ed25519.py')

    def test_rfc8032_test_vector_1(self):
        seed = bytes.fromhex(
            '9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
        pub = self.ed.publickey(seed)
        self.assertEqual(
            pub.hex(),
            'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')
        sig = self.ed.sign(b'', seed)
        self.assertEqual(
            sig.hex(),
            'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555f'
            'b8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')
        self.assertTrue(self.ed.verify(b'', sig, pub))
        self.assertFalse(self.ed.verify(b'x', sig, pub))
        bad = bytearray(sig)
        bad[0] ^= 1
        self.assertFalse(self.ed.verify(b'', bytes(bad), pub))

    def test_sign_verify_roundtrip(self):
        seed = os.urandom(32)
        pub = self.ed.publickey(seed)
        msg = 'hello 世界'.encode('utf-8')
        sig = self.ed.sign(msg, seed)
        self.assertTrue(self.ed.verify(msg, sig, pub))
        self.assertFalse(self.ed.verify(msg + b'!', sig, pub))


class ManifestSigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        if str(SERVER) not in sys.path:
            sys.path.insert(0, str(SERVER))
        cls.sig = load('s2update_sig_test', SERVER / 's2update_sig.py')
        cls.seed = bytes(range(32))
        cls.pub = cls.sig.ed25519.publickey(cls.seed).hex()
        cls.pub_file = cls.base / 'pub.txt'
        cls.pub_file.write_text('# comment\n' + cls.pub + '\n', encoding='utf-8')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _manifest(self, **over):
        fields = {
            'appname': 'wocyber_S2',
            'version': '0.0.7.76',
            'payload_type': 'app',
            'checksum': 'a' * 32,
        }
        fields.update(over)
        text = '\n'.join('%s = %s' % (k, v) for k, v in fields.items()) + '\n'
        return self.sig.sign_manifest_text(text, self.seed)

    def test_signed_manifest_verifies(self):
        ok, why, fields = self.sig.verify_manifest_text(
            self._manifest(), pubkey_path=str(self.pub_file))
        self.assertTrue(ok, why)
        self.assertEqual(fields['version'], '0.0.7.76')
        self.assertEqual(fields['payload_type'], 'app')
        self.assertIn('sig', fields)
        self.assertEqual(fields['sig_alg'], 'ed25519')

    def test_tampered_field_rejected(self):
        text = self._manifest().replace('version = 0.0.7.76', 'version = 9.9.9.9')
        ok, why, _ = self.sig.verify_manifest_text(
            text, pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('签名校验失败', why)

    def test_missing_or_bad_signature_fields(self):
        base = 'appname = wocyber_S2\nversion = 0.0.7.76\npayload_type = app\nchecksum=%s\n' % ('a' * 32)
        ok, why, _ = self.sig.verify_manifest_text(base, pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('签名算法', why)
        ok, why, _ = self.sig.verify_manifest_text(
            base + 'sig_alg=ed25519\n', pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('签名', why)
        ok, why, _ = self.sig.verify_manifest_text(
            base + 'sig_alg=rsa\nsig=' + '0' * 128 + '\n',
            pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('签名算法', why)
        ok, why, _ = self.sig.verify_manifest_text(
            base + 'sig_alg=ed25519\nsig=zz\n', pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('签名', why)

    def test_payload_type_whitelist(self):
        for bad in ('system', 'base', '', 'APP'):
            text = self._manifest(payload_type=bad)
            ok, why, _ = self.sig.verify_manifest_text(
                text, pubkey_path=str(self.pub_file))
            self.assertFalse(ok, bad)
            self.assertIn('载荷类型', why)

    def test_missing_payload_type_rejected(self):
        text = self.sig.sign_manifest_text(
            'appname = wocyber_S2\nversion = 0.0.7.76\nchecksum=%s\n' % ('a' * 32),
            self.seed)
        ok, why, _ = self.sig.verify_manifest_text(
            text, pubkey_path=str(self.pub_file))
        self.assertFalse(ok)
        self.assertIn('载荷类型', why)

    def test_pubkey_missing_or_malformed_fails_closed(self):
        text = self._manifest()
        ok, why, _ = self.sig.verify_manifest_text(
            text, pubkey_path=str(self.base / 'nope.txt'))
        self.assertFalse(ok)
        self.assertIn('公钥缺失', why)
        bad = self.base / 'bad.txt'
        bad.write_text('not-hex\n', encoding='utf-8')
        ok, why, _ = self.sig.verify_manifest_text(text, pubkey_path=str(bad))
        self.assertFalse(ok)
        self.assertIn('公钥格式错误', why)
        empty = self.base / 'empty.txt'
        empty.write_text('# only comment\n', encoding='utf-8')
        ok, why, _ = self.sig.verify_manifest_text(text, pubkey_path=str(empty))
        self.assertFalse(ok)
        self.assertIn('公钥为空', why)

    def test_parse_fields_rejects_duplicates_and_garbage(self):
        with self.assertRaises(self.sig.ManifestError):
            self.sig.parse_fields('a = 1\na = 2\n')
        with self.assertRaises(self.sig.ManifestError):
            self.sig.parse_fields('garbage line\n')
        with self.assertRaises(self.sig.ManifestError):
            self.sig.parse_fields(' = 1\n')

    def test_signature_payload_excludes_sig_fields_and_sorts(self):
        fields = {'b': '2', 'a': '1', 'sig': 'x', 'sig_alg': 'ed25519'}
        self.assertEqual(self.sig.manifest_sig_payload(fields), b'a=1\nb=2')

    def test_bundled_pubkey_present_and_valid(self):
        env = dict(os.environ)
        env.pop('S2_UPDATE_PUBKEY', None)
        with patch.dict(os.environ, env, clear=True):
            ok, why = self.sig.check_builtin_pubkey()
        self.assertTrue(ok, why)
        raw = (SERVER / 's2update_pubkey.txt').read_text(encoding='utf-8')
        lines = [l.strip() for l in raw.splitlines()
                 if l.strip() and not l.strip().startswith('#')]
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r'^[0-9a-f]{64}$')


class SignUpdateToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        if str(S2) not in sys.path:
            sys.path.insert(0, str(S2))
        cls.tool = load('sign_update_test', S2 / 'sign_update.py')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_keygen_sign_and_verify_roundtrip(self):
        key = self.base / 'ed.key'
        p, pub = self.tool.keygen(str(key))
        self.assertEqual(p, str(key))
        self.assertTrue(key.is_file())
        self.assertEqual(self.tool.pubkey_from_key(str(key)), pub)
        pub_file = self.base / 'pub.txt'
        self.tool.write_pubkey(pub, str(pub_file))
        man = self.base / 'manifest'
        man.write_text('appname = wocyber_S2\nversion = 0.0.7.76\n'
                       'payload_type = app\nchecksum=%s\n' % ('b' * 32),
                       encoding='utf-8')
        self.tool.sign_file(str(man), key_path=str(key),
                            pubkey_path=str(pub_file))
        text = man.read_text(encoding='utf-8')
        ok, why, fields = self.tool.s2update_sig.verify_manifest_text(
            text, pubkey_path=str(pub_file))
        self.assertTrue(ok, why)
        self.assertEqual(fields['version'], '0.0.7.76')
        # 再签一次幂等：不重复追加 sig 行
        self.tool.sign_file(str(man), key_path=str(key),
                            pubkey_path=str(pub_file))
        text2 = man.read_text(encoding='utf-8')
        self.assertEqual(text2.count('sig='), 1)
        self.assertEqual(text2.count('sig_alg='), 1)

    def test_refuses_to_sign_when_key_and_pubkey_mismatch(self):
        key = self.base / 'ed2.key'
        self.tool.keygen(str(key))
        pub_file = self.base / 'pub2.txt'
        self.tool.write_pubkey('0' * 64, str(pub_file))
        man = self.base / 'manifest2'
        man.write_text('appname = wocyber_S2\nversion = 0.0.7.76\n'
                       'payload_type = app\nchecksum=%s\n' % ('c' * 32),
                       encoding='utf-8')
        with self.assertRaises(SystemExit):
            self.tool.sign_file(str(man), key_path=str(key),
                                pubkey_path=str(pub_file))


class PackagingContractTests(unittest.TestCase):
    def test_repack_adds_new_files_and_resigns_after_checksum(self):
        repack = (S2 / 'repack.py').read_text(encoding='utf-8')
        for name in ('server/ed25519.py', 'server/s2update_sig.py',
                     'server/s2update_runner.py', 'server/s2post.py',
                     'server/s2update_pubkey.txt'):
            self.assertIn(name, repack)
        self.assertIn('add_map[name] = p.read_bytes()', repack)
        # 签名必须在 checksum 改写之后
        idx_cs = repack.index('checksum={md5}')
        idx_sign = repack.index('sign_update.sign_file(str(PKG_REPL["manifest"]))')
        self.assertLess(idx_cs, idx_sign)

    def test_auto_pack_verifies_signature_and_new_files(self):
        auto = (S2 / 'auto_pack.py').read_text(encoding='utf-8')
        self.assertIn('import sign_update', auto)
        self.assertIn('verify_manifest_text(manifest)', auto)
        self.assertIn('release manifest payload_type != app', auto)
        self.assertIn('packaged %s missing', auto)

    def test_hwctl_uses_fail_closed_signature_check(self):
        hw = (SERVER / 'hwctl.py').read_text(encoding='utf-8')
        self.assertIn('import s2update_sig', hw)
        self.assertIn('s2update_sig.check_builtin_pubkey()', hw)
        self.assertIn('s2update_sig.verify_manifest_text(man)', hw)
        self.assertIn('升级前备份失败，已取消升级', hw)
        self.assertIn('def _update_launch(', hw)
        self.assertIn('systemd-run', hw)


if __name__ == '__main__':
    unittest.main(verbosity=2)
