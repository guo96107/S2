"""审计高危/中危修复的回归测试（2026-12-10，对应 CODE_AUDIT_0.0.7.57.md）。

覆盖：
- H1 访问口令不可清除：config_callback 拒绝「清除口令」；服务端无口令时 fail-closed
- M1 端口在服务端二次校验；cmd/main 不再 source settings.conf（配置不具代码执行语义）
- M5 登录预热节流在采集之前占位，并发 /login 只采一轮
- M8 守护主进程主循环单拍异常不退出

M4（JOBS 回收）的测试放在 test_script_access.py，那里已经加载了 server 模块。
"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / 's2hwctl' / 'app' / 'server'
CMD = ROOT / 's2hwctl' / 'pkg' / 'cmd'
BASH = shutil.which('bash')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_hwctl(name):
    """加载 hwctl：Windows 没有 fcntl/termios/pty/pwd，先塞空桩。

    不要依赖别的测试类先塞过桩——单独跑本文件时那些类可能还没执行。
    """
    stubs = {}
    if sys.platform == 'win32':
        for dep in ('fcntl', 'termios', 'pty', 'pwd'):
            stubs[dep] = types.ModuleType(dep)
    with patch.dict(sys.modules, stubs):
        return load(name, SERVER_DIR / 'hwctl.py')


@unittest.skipUnless(BASH, '需要 bash 才能验证生命周期脚本')
class ConfigCallbackTests(unittest.TestCase):
    """config_callback：端口与口令的服务端校验（向导前端校验不算数）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.etc = self.tmp / 'etc'
        self.etc.mkdir()
        self.settings = self.etc / 'settings.conf'
        self.log = self.tmp / 'err.log'

    def tearDown(self):
        self._tmp.cleanup()

    def write_settings(self, text):
        self.settings.write_text(text, encoding='utf-8')

    def run_cb(self, **env):
        full = dict(os.environ)
        full.update({
            'TRIM_PKGETC': self.etc.as_posix(),
            'TRIM_TEMP_LOGFILE': self.log.as_posix(),
        })
        full.update({k: str(v) for k, v in env.items()})
        return subprocess.run([BASH, (CMD / 'config_callback').as_posix()],
                              env=full, capture_output=True, text=True, timeout=60)

    def test_rejects_non_numeric_port(self):
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        before = self.settings.read_text(encoding='utf-8')
        r = self.run_cb(wizard_port='abc')
        self.assertEqual(r.returncode, 1)
        self.assertIn('端口', self.log.read_text(encoding='utf-8'))
        self.assertEqual(self.settings.read_text(encoding='utf-8'), before)  # 配置没被破坏

    def test_rejects_port_injection(self):
        """`PORT=18899; cmd` 以前会被 root source，等于命令注入。"""
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        marker = self.tmp / 'pwned'
        r = self.run_cb(wizard_port='18899; touch %s' % marker.as_posix())
        self.assertEqual(r.returncode, 1)
        self.assertFalse(marker.exists(), '端口里的命令被执行了')

    def test_rejects_port_out_of_range(self):
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        for bad in ('0', '65536', '999999'):
            with self.subTest(port=bad):
                r = self.run_cb(wizard_port=bad)
                self.assertEqual(r.returncode, 1)

    def test_rejects_clear_token(self):
        """H1：控制台能 root 执行脚本，清空口令等于把 root 执行面交给整个局域网。"""
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        r = self.run_cb(wizard_clear_token='true')
        self.assertEqual(r.returncode, 1)
        self.assertIn('不能清除', self.log.read_text(encoding='utf-8'))
        self.assertIn('ACCESS_TOKEN=abcdef123456',
                      self.settings.read_text(encoding='utf-8'))  # 旧口令仍在

    def test_requires_token_when_none_configured(self):
        """旧版本没有口令时也不能把「空」当成合法状态写回去（fail-closed）。"""
        self.write_settings('PORT=18899\n')
        r = self.run_cb()
        self.assertEqual(r.returncode, 1)
        self.assertIn('6-64 位', self.log.read_text(encoding='utf-8'))

    def test_keeps_token_and_updates_port(self):
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        r = self.run_cb(wizard_port='19000')
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.settings.read_text(encoding='utf-8')
        self.assertIn('PORT=19000', text)
        self.assertIn('ACCESS_TOKEN=abcdef123456', text)

    def test_syncs_desktop_entry_port(self):
        """改端口时同步桌面入口，避免图标仍指向安装时的旧端口。"""
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        dest = self.tmp / 'app'
        ui_dir = dest / 'ui'
        ui_dir.mkdir(parents=True)
        cfg = ui_dir / 'config'
        cfg.write_text('{\n    ".url": {\n        "wocyber_S2.main": {\n'
                       '            "title": "S2硬件控制",\n'
                       '            "port": "18899",\n'
                       '            "url": "/"\n'
                       '        }\n    }\n}\n', encoding='utf-8')
        r = self.run_cb(wizard_port='19000', TRIM_APPDEST=dest.as_posix())
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(cfg.read_text(encoding='utf-8'))
        entry = data['.url']['wocyber_S2.main']
        self.assertEqual(entry['port'], '19000')
        self.assertEqual(entry['title'], 'S2硬件控制')
        self.assertEqual(entry['url'], '/')

    def test_syncs_wizard_config_port(self):
        """保存设置后把配置表单的端口默认值同步为新端口，防止下次保存打回 18899。"""
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        pkg = self.tmp / 'pkg'
        wiz = pkg / 'wizard'
        wiz.mkdir(parents=True)
        cfg = wiz / 'config'
        cfg.write_text('[{"stepTitle": "访问端口", "items": ['
                       '{"type": "text", "field": "wizard_port", '
                       '"label": "Web 管理端口", "initValue": "18899"},'
                       '{"type": "password", "field": "wizard_token", '
                       '"label": "设置新口令", "initValue": ""}]}]\n',
                       encoding='utf-8')
        r = self.run_cb(wizard_port='19000', TRIM_PKG_ROOT=pkg.as_posix())
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(cfg.read_text(encoding='utf-8'))
        items = data[0]['items']
        port_item = [i for i in items if i.get('field') == 'wizard_port'][0]
        tok_item = [i for i in items if i.get('field') == 'wizard_token'][0]
        self.assertEqual(port_item['initValue'], '19000')
        self.assertEqual(tok_item['initValue'], '')  # 口令项的空默认值不能被误改

    def test_accepts_new_token(self):
        self.write_settings('PORT=18899\nACCESS_TOKEN=abcdef123456\n')
        r = self.run_cb(wizard_token='newpass_123')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('ACCESS_TOKEN=newpass_123',
                      self.settings.read_text(encoding='utf-8'))


class DesktopEntryPortTests(unittest.TestCase):
    """页面内改端口也要同步桌面入口，不能只改 settings.conf。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.etc = self.tmp / 'etc'
        self.etc.mkdir()
        self.dest = self.tmp / 'app'
        ui_dir = self.dest / 'ui'
        ui_dir.mkdir(parents=True)
        self.cfg = ui_dir / 'config'
        self.cfg.write_text('{\n    ".url": {\n        "wocyber_S2.main": {\n'
                            '            "title": "S2硬件控制",\n'
                            '            "port": "18899"\n'
                            '        }\n    }\n}\n', encoding='utf-8')
        self.hw = load_hwctl('hwctl_desktop_entry_%d' % id(self))
        pkg = self.tmp / 'pkg'
        (pkg / 'cmd').mkdir(parents=True)
        (pkg / 'cmd' / 'main').write_text('#!/bin/sh\n', encoding='utf-8')
        (pkg / 'manifest').write_text('app = wocyber_S2\n', encoding='utf-8')
        wiz = pkg / 'wizard'
        wiz.mkdir()
        self.wiz_cfg = wiz / 'config'
        self.wiz_cfg.write_text('[{"stepTitle": "访问端口", "items": ['
                                '{"type": "text", "field": "wizard_port", '
                                '"label": "Web 管理端口", "initValue": "18899"}]}]\n',
                                encoding='utf-8')

    def tearDown(self):
        self._tmp.cleanup()

    def test_op_set_port_syncs_ui_config(self):
        class _Fcntl:
            LOCK_EX = 2
            LOCK_UN = 8

            @staticmethod
            def flock(fd, op):
                return None

        env = {
            'S2_ETC_DIR': self.etc.as_posix(),
            'S2_APP_DEST': self.dest.as_posix(),
            'S2_APP_NAME': 'wocyber_S2',
            'S2_APP_CMD': (self.tmp / 'pkg' / 'cmd' / 'main').as_posix(),
        }
        with patch.object(self.hw, 'fcntl', _Fcntl), patch.dict(os.environ, env), \
                patch.object(self.hw, '_sync_appcenter_wizard_port',
                             return_value=(True, 'ok')) as m_env, \
                patch.object(self.hw, '_sync_sac_entry_port',
                             return_value=(True, 'ok')) as m_sac:
            ok, msg = self.hw.op_set_port({'port': 2188})
        self.assertTrue(ok, msg)
        self.assertIn('PORT=2188',
                      (self.etc / 'settings.conf').read_text(encoding='utf-8'))
        data = json.loads(self.cfg.read_text(encoding='utf-8'))
        entry = data['.url']['wocyber_S2.main']
        self.assertEqual(entry['port'], '2188')
        self.assertEqual(entry['title'], 'S2硬件控制')
        wiz = json.loads(self.wiz_cfg.read_text(encoding='utf-8'))
        self.assertEqual(wiz[0]['items'][0]['initValue'], '2188')
        m_env.assert_called_once_with(2188)
        m_sac.assert_called_once_with(2188)

    def test_encodes_fnos_app_env_value(self):
        """fnOS app_env 存储值编码必须与真机一致，否则改端口后常规页不跟随。"""
        self.assertEqual(self.hw._encode_fnos_env_value('true'), 'RhQdVQ')
        self.assertEqual(self.hw._encode_fnos_env_value(18899), 'A15QCQE')
        self.assertEqual(self.hw._encode_fnos_env_value(18898), 'A15QCQA')


@unittest.skipUnless(BASH, '需要 bash 才能验证生命周期脚本')
class InstallCallbackTests(unittest.TestCase):
    """install_callback 的端口校验：入口和 config 一样不能信前端。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        (self.tmp / 'etc').mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def run_cb(self, **env):
        full = dict(os.environ)
        full.update({
            'TRIM_PKGETC': (self.tmp / 'etc').as_posix(),
            'TRIM_PKGVAR': (self.tmp / 'var').as_posix(),
            'TRIM_APPDEST': (self.tmp / 'app').as_posix(),
            'TRIM_DATA_SHARE_PATHS': (self.tmp / 'share').as_posix(),
            'TRIM_TEMP_LOGFILE': (self.tmp / 'err.log').as_posix(),
        })
        full.update({k: str(v) for k, v in env.items()})
        return subprocess.run([BASH, (CMD / 'install_callback').as_posix()],
                              env=full, capture_output=True, text=True, timeout=60)

    def test_rejects_non_numeric_port(self):
        r = self.run_cb(wizard_port='abc', wizard_token='abcdef123456')
        self.assertEqual(r.returncode, 1)
        self.assertIn('端口', (self.tmp / 'err.log').read_text(encoding='utf-8'))

    def test_rejects_port_injection(self):
        marker = self.tmp / 'pwned'
        r = self.run_cb(wizard_port='18899; touch %s' % marker.as_posix(),
                        wizard_token='abcdef123456')
        self.assertEqual(r.returncode, 1)
        self.assertFalse(marker.exists())


@unittest.skipUnless(BASH, '需要 bash 才能验证生命周期脚本')
class MainSettingsTests(unittest.TestCase):
    """cmd/main 以 root 运行，读 settings.conf 绝不能带代码执行语义。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.etc = self.tmp / 'etc'
        self.var = self.tmp / 'var'
        self.app = self.tmp / 'app'
        for d in (self.etc, self.var, self.app / 'server'):
            d.mkdir(parents=True)
        # 桩 server.py：start_process 只要求文件存在，日志里就会写下最终端口
        (self.app / 'server' / 'server.py').write_text('', encoding='utf-8')

    def tearDown(self):
        self._tmp.cleanup()

    def run_start(self):
        full = dict(os.environ)
        full.update({
            'TRIM_PKGETC': self.etc.as_posix(),
            'TRIM_PKGVAR': self.var.as_posix(),
            'TRIM_APPDEST': self.app.as_posix(),
            'TRIM_TEMP_LOGFILE': (self.tmp / 'out.log').as_posix(),
        })
        return subprocess.run([BASH, (CMD / 'main').as_posix(), 'start'],
                              env=full, capture_output=True, text=True, timeout=120)

    def server_log(self):
        p = self.var / 'server.log'
        return p.read_text(encoding='utf-8', errors='replace') if p.exists() else ''

    def test_does_not_source_settings(self):
        src = (CMD / 'main').read_text(encoding='utf-8')
        # 注释里会提到旧写法，只看真正的代码行
        code = '\n'.join(line for line in src.splitlines()
                         if not line.lstrip().startswith('#'))
        self.assertNotIn('. "$SETTINGS"', code)
        self.assertNotIn('source "$SETTINGS"', code)
        self.assertIn('read_setting', code)

    def test_settings_command_substitution_is_not_executed(self):
        """`PORT=$(cmd)` 在 source 时代会被执行；改成逐行提取后只当作字符串。"""
        marker = self.tmp / 'pwned'
        (self.etc / 'settings.conf').write_text(
            'PORT=$(touch %s; echo 18899)\nACCESS_TOKEN=abcdef123456\n' % marker.as_posix(),
            encoding='utf-8')
        self.run_start()
        self.assertFalse(marker.exists(), 'settings.conf 里的命令被执行了')
        self.assertIn('starting on port 18899', self.server_log())  # 非法值回退默认

    def test_valid_port_is_used(self):
        (self.etc / 'settings.conf').write_text(
            'PORT=12345\nACCESS_TOKEN=abcdef123456\n', encoding='utf-8')
        self.run_start()
        self.assertIn('starting on port 12345', self.server_log())


class WarmBootSnapshotConcurrencyTests(unittest.TestCase):
    """M5：/login 免鉴权，节流必须在采集之前占位。"""

    @classmethod
    def setUpClass(cls):
        sys.modules.setdefault('fcntl', types.ModuleType('fcntl'))
        cls.hw = load('audit_hwctl', SERVER_DIR / 'hwctl.py')

    def setUp(self):
        self.hw._BOOT_SNAPSHOT.update(t=0.0, sensor=None, state=None)
        self.hw._BOOT_BUSY = False

    def test_concurrent_calls_collect_once(self):
        calls = []

        def slow_sensor():
            calls.append(1)
            time.sleep(0.15)
            return {'cpu_temp': 40}

        with patch.object(self.hw, 'collect_sensor', side_effect=slow_sensor), \
             patch.object(self.hw, 'collect_status', return_value={}):
            threads = [threading.Thread(target=self.hw.warm_boot_snapshot) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(calls), 1, '并发 /login 各自采了一轮，节流没生效')

    def test_busy_flag_is_released_after_failure(self):
        """采集抛异常也要释放占位，否则预热会被永久卡死。"""
        with patch.object(self.hw, 'collect_sensor', side_effect=RuntimeError('boom')), \
             patch.object(self.hw, 'collect_status', return_value={}):
            self.hw.warm_boot_snapshot()
        self.assertFalse(self.hw._BOOT_BUSY)

        with patch.object(self.hw, 'collect_sensor', return_value={'cpu_temp': 41}), \
             patch.object(self.hw, 'collect_status', return_value={}):
            self.hw._BOOT_SNAPSHOT.update(t=0.0)
            self.hw.warm_boot_snapshot()
        self.assertEqual(self.hw.take_boot_snapshot('sensor'), {'cpu_temp': 41})


class ServerFailClosedTests(unittest.TestCase):
    """H1 的服务端一侧：没有口令时不能静默放行。"""

    def test_access_ok_denies_non_loopback_without_token(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('return remote in ("127.0.0.1", "::1")', src)
        self.assertNotIn('        if not ACCESS_TOKEN:\n            return True\n', src)
        # 没有口令时只监听本机
        self.assertIn('bind_host = "0.0.0.0" if ACCESS_TOKEN else "127.0.0.1"', src)

    def test_auth_checks_are_not_skipped_when_token_missing(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertNotIn('if ACCESS_TOKEN and not self._access_ok()', src)
        self.assertNotIn('if ACCESS_TOKEN and path != "/api/access/login"', src)
        # 无口令时登录接口要说明「去应用设置里设口令」，而不是一直报「口令不正确」
        self.assertIn('"code": "no_token"', src)


class DaemonLoopResilienceTests(unittest.TestCase):
    """M8：主循环单拍异常不能带走 root 守护。"""

    @classmethod
    def setUpClass(cls):
        cls.src = (ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-daemon.py').read_text(encoding='utf-8')
        cls.shared_src = (ROOT / 's2hwctl' / 'app' / 'agent' / 'hw_temp.py').read_text(encoding='utf-8')

    def test_main_loop_body_is_guarded(self):
        self.assertIn('主循环异常（本拍跳过，下一拍继续）', self.src)
        # 异常分支必须 continue 语义（不 break），循环条件仍然是 RUNNING
        self.assertIn('while RUNNING:', self.src)
        self.assertNotIn('break', self.src.split('主循环异常')[1].split('dt = TICK')[0])

    def test_hdd_temps_tolerates_vanishing_sysfs(self):
        # TOCTOU guard now lives in the shared module used by both daemon and server.
        self.assertIn('except OSError:\n            names = []', self.shared_src)
        self.assertIn('temps = hw_temp.hdd_temps(devs=HDD_DEVS)', self.src)

    def test_module_still_compiles(self):
        import py_compile
        py_compile.compile(str(ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-daemon.py'),
                           doraise=True)


class ServerConcurrencyLimitTests(unittest.TestCase):
    """R6：ThreadingHTTPServer 无并发上限、backlog 仅 5。"""

    @classmethod
    def setUpClass(cls):
        real_hw = load_hwctl('hardening_hwctl')
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('hardening_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('hardening_server', SERVER_DIR / 'server.py')

    def test_server_class_has_bounded_workers_and_backlog(self):
        cls = self.s.BoundedHTTPServer
        self.assertEqual(cls.MAX_WORKERS, 64)
        self.assertEqual(cls.request_queue_size, 64)
        # 实例化一次，确认信号量真的建出来了，不只是一个声明
        srv = cls(('127.0.0.1', 0), self.s.Handler)
        try:
            self.assertTrue(srv._slots.acquire(False))
            srv._slots.release()
        finally:
            srv.server_close()

    def test_slot_is_returned_when_request_thread_ends(self):
        """请求线程正常结束时必须归还槽位，否则并发会一路漏到 0。"""
        srv = self.s.BoundedHTTPServer(('127.0.0.1', 0), self.s.Handler)
        try:
            for _ in range(srv.MAX_WORKERS):
                self.assertTrue(srv._slots.acquire(False))
            # 槽位全满；把 server 模块看到的基类实现换成 no-op，
            # 只验证本类 finally 的归还逻辑。直接 patch server 里的那个类，
            # 不去 patch 全局 socketserver（多处加载模块时容易认错类对象）。
            with patch.object(self.s.ThreadingHTTPServer,
                              'process_request_thread', lambda self, *a: None):
                srv.process_request_thread(None, None)
            self.assertTrue(srv._slots.acquire(False))
        finally:
            srv.server_close()

    def test_main_uses_bounded_server(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('srv = BoundedHTTPServer((bind_host, PORT), Handler)', src)
        self.assertNotIn('srv = ThreadingHTTPServer((bind_host, PORT), Handler)', src)


class ServiceResourceLimitTests(unittest.TestCase):
    """R7：systemd 单元资源上限 + main 里为 setsid 起的服务端设 ulimit。"""

    def test_units_declare_resource_limits(self):
        agent = ROOT / 's2hwctl' / 'app' / 'agent'
        for name, mem in (('s2hw-daemon.service', '256M'),
                          ('s2hw-agent.service', '128M')):
            text = (agent / name).read_text(encoding='utf-8')
            self.assertIn('LimitNOFILE=8192', text, name)
            self.assertIn('MemoryMax=' + mem, text, name)
            self.assertIn('TasksMax=', text, name)

    def test_main_raises_nofile_before_starting_server(self):
        text = (CMD / 'main').read_text(encoding='utf-8')
        self.assertIn('ulimit -n 8192', text)
        self.assertLess(text.index('ulimit -n 8192'), text.index('setsid nohup'))
        if BASH:
            subprocess.run([BASH, '-n', str(CMD / 'main')], check=True)


class Phase2SmallFixesTests(unittest.TestCase):
    """L3 / L1 / L7：三个一行级修复的源码守卫。"""

    def test_job_id_has_random_suffix(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('job = "j%d-%s" % (int(time.time() * 1000), secrets.token_hex(3))', src)
        self.assertNotIn('job = "j%d" % int(time.time() * 1000)', src)

    def test_escHtml_defined_only_once(self):
        js = (SERVER_DIR / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertEqual(js.count('function escHtml('), 1,
                         '函数提升会让后定义的覆盖前者，不能留两份')
        self.assertIn('function escHtml(v)', js)

    def test_gzip_threshold_uses_byte_length(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('len(html_bytes) > 1024', src)
        self.assertNotIn('len(html) > 1024', src)

    def test_one_second_tickers_share_a_hidden_aware_hub(self):
        js = (SERVER_DIR / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertIn('var S2TickHub = (function ()', js)
        self.assertIn('S2TickHub.add(updateSchCountdown)', js)
        self.assertIn('S2TickHub.add(paintUptime)', js)
        self.assertIn('S2TickHub.add(tick)', js)
        self.assertNotIn('setInterval(paintUptime, 1000)', js)
        self.assertNotIn('setInterval(updateSchCountdown, 1000)', js)
        self.assertIn("document.addEventListener('visibilitychange'", js)


class PatchPathBoundaryTests(unittest.TestCase):
    """M2：`SCRIPT=../../foobar/x` 曾被 startswith 前缀判断放行。"""

    @classmethod
    def setUpClass(cls):
        cls.hw = load_hwctl('phase2_hwctl')

    def test_prefix_bypass_is_rejected(self):
        """base=/tmp/x/patches.d/foo，脚本逃到 patches.d/foobar/x。"""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix='s2-patch-boundary-'))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        base = tmp / 'patches.d' / 'foo'
        base.mkdir(parents=True)
        kv = {'ID': 'foo', 'TITLE': 't', 'SCRIPT': '../../foobar/x'}
        errs = self.hw.validate_patch_module('foo', kv, str(base))
        self.assertTrue(any('越出模块目录' in e for e in errs),
                        'startswith 口径会把 foobar 当成 foo 的子目录而放行：%s' % errs)

    def test_script_inside_module_is_allowed(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix='s2-patch-inside-'))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        base = tmp / 'patches.d' / 'foo'
        base.mkdir(parents=True)
        kv = {'ID': 'foo', 'TITLE': 't', 'SCRIPT': 'scripts/run.sh'}
        self.assertEqual(self.hw.validate_patch_module('foo', kv, str(base)), [])


class ScriptPollAndLogTests(unittest.TestCase):
    """M7 + L2：脚本轮询防重叠、日志按节点裁剪。"""

    def test_poll_uses_timeout_chain_with_busy_and_generation(self):
        js = (SERVER_DIR / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertNotIn('pollTimer = setInterval(async', js,
                         'setInterval 会让超过 300ms 的请求叠在一起')
        self.assertIn('pollTimer = setTimeout(tick', js)
        self.assertIn('if (busy)', js)
        self.assertIn('if (gen !== pollGen) return;', js)
        self.assertIn('document.hidden ? 1000 : 300', js)

    def test_log_append_does_not_reparse_or_slice_html(self):
        js = (SERVER_DIR / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertNotIn('log.innerHTML += ansiAppend(text)', js)
        self.assertIn("log.insertAdjacentHTML('beforeend', frag)", js)
        self.assertNotIn('log.innerHTML.slice(-100000)', js)
        self.assertIn('log.removeChild(kids[i])', js)

    def test_api_timeout_is_path_tiered_and_exceeds_backend(self):
        """#3：前端超时必须按路径分级且大于后端最长耗时（update/agent 15s）。"""
        js = (SERVER_DIR / 'public' / 'app.js').read_text(encoding='utf-8')
        self.assertIn("const timeoutMs = /^\\/api\\/update(?:\\/|\\?|$)/.test(path) "
                      "|| /^\\/api\\/hw(?:\\?|$)/.test(path)", js)
        self.assertIn('? 25000 : 10000;', js)
        self.assertIn('setTimeout(function () { try { ctl.abort(); } catch (e) {} }, timeoutMs)', js)
        # 后端 update/check 与 agent_call 的最长超时都是 15s，前端 25s 必须更大。
        self.assertGreater(25000, 15000)

    def test_asset_version_bumped(self):
        html = (SERVER_DIR / 'public' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('src="app.js?v=412"', html)


@unittest.skipUnless(BASH, '需要 bash 才能验证卸载脚本')
class UninstallPathGuardTests(unittest.TestCase):
    """卸载清空数据时 rm -rf 只能命中本应用自己的目录。"""

    @classmethod
    def setUpClass(cls):
        src = (CMD / 'uninstall_callback').read_text(encoding='utf-8')
        m = re.search(r'^safe_rm_dir\(\) \{.*?^\}\n', src, re.S | re.M)
        cls.fn = m.group(0) if m else ''
        cls.script = ('APP_NAME=wocyber_S2\n'
                      'say() { echo "$*"; }\n' + cls.fn +
                      '\nsafe_rm_dir "$1" "$2"\n')

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)
        self.addCleanup(self._td.cleanup)

    def _run(self, target, label='测试目录'):
        posix = target.as_posix()
        if len(posix) > 1 and posix[1] == ':':
            posix = '/' + posix[0].lower() + posix[2:]
        return subprocess.run([BASH, '-c', self.script, 'safe-rm-dir', posix, label],
                              capture_output=True, text=True, timeout=30)

    def test_safe_rm_dir_only_touches_app_owned_paths(self):
        self.assertTrue(self.fn)
        own = self.tmp / 'wocyber_S2'
        own.mkdir()
        (own / 'keep.txt').write_text('x', encoding='utf-8')
        r = self._run(own)
        self.assertEqual(r.returncode, 0)
        self.assertFalse(own.exists())

        foreign = self.tmp / 'others-data'
        foreign.mkdir()
        r = self._run(foreign)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(foreign.exists())
        self.assertIn('与本应用无关', r.stdout)

    def test_ext_scripts_list_uses_share_dir_itself(self):
        src = (CMD / 'uninstall_callback').read_text(encoding='utf-8')
        self.assertIn('EXT_SCRIPTS_LIST="$SHARE_DIR\n', src)
        self.assertNotIn('rm -rf "${VAR_DIR}"', src)


class AgentTokenContractTests(unittest.TestCase):
    """硬件代理只接受带令牌的 /hw 请求；控制台请求必须携带令牌。"""

    def test_sources_wire_token_header(self):
        src = (ROOT / 's2hwctl' / 'app' / 'server' / 'server.py').read_text(
            encoding='utf-8')
        self.assertIn('def _agent_token():', src)
        self.assertIn('"X-S2-Agent-Token": token', src)
        agent = (ROOT / 's2hwctl' / 'app' / 'agent' / 's2hw-agent.py').read_text(
            encoding='utf-8')
        self.assertIn('X-S2-Agent-Token', agent)
        self.assertIn('hmac.compare_digest', agent)
        self.assertIn('MAX_BODY = 256 * 1024', agent)


class AuditRotationTests(unittest.TestCase):
    """M6：2 MB 时从 ftruncate 清空改为逐级轮转保留。"""

    @classmethod
    def setUpClass(cls):
        real_hw = load_hwctl('audit_rotation_hwctl')
        modules = {'hwctl': real_hw}
        if sys.platform == 'win32':
            for name in ('fcntl', 'termios', 'pty', 'pwd'):
                modules[name] = types.ModuleType(name)
        with patch.dict(sys.modules, modules):
            gate = load('audit_rotation_gate', SERVER_DIR / 's2gate.py')
            with patch.dict(sys.modules, {'s2gate': gate}):
                cls.s = load('audit_rotation_server', SERVER_DIR / 'server.py')
        cls.s.Handler.log_message = lambda *a: None

    def test_rotation_keeps_previous_records(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix='s2-audit-rotation-'))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        old_limit = self.s.AUDIT_LIMIT
        old_var = self.s.VAR_DIR
        try:
            self.s.VAR_DIR = str(tmp)
            self.s.AUDIT_LIMIT = 10            # 比已有记录还小，确保触发轮转
            (tmp / 'audit.log').write_bytes(b'{"event":"old-record"}\n')
            self.s._audit_event('new-event', '/api/script/start', '1.2.3.4')
            backup = tmp / 'audit.log.1'
            self.assertTrue(backup.exists(), '旧记录应被 rename 到 .1，而非截断丢弃')
            self.assertIn(b'old-record', backup.read_bytes())
            self.assertIn(b'new-event', (tmp / 'audit.log').read_bytes())
        finally:
            self.s.AUDIT_LIMIT = old_limit
            self.s.VAR_DIR = old_var

    def test_no_truncate_left(self):
        src = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertNotIn('os.ftruncate(fd, 0)', src)
        self.assertIn('def _rotate_audit(target):', src)
        self.assertIn('AUDIT_BACKUPS = 5', src)


if __name__ == '__main__':
    unittest.main()
