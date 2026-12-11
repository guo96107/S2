"""手机端登录页：只给密码输入框，零 3D/WebGL 代码；桌面端保持 3D 查看器。

手机算力跑不动全屏 three.js，且 1MB 内联脚本会拖慢首屏。服务端按 UA 分流，
手机拿独立的轻量登录页，桌面拿原有 3D 页。表单契约必须与桌面完全一致。
"""
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1] / 's2hwctl'
SERVER_DIR = ROOT / 'app' / 'server'


def load_server():
    hw = types.ModuleType('hwctl')
    hw.BUILTIN_SCRIPT_NAMES = frozenset()
    hw.share_scripts_dir = lambda: ''
    hw.CARDS_PENDING = ''
    hw.is_root = lambda: True
    modules = {'hwctl': hw}
    if sys.platform == 'win32':
        for name in ('fcntl', 'termios', 'pty', 'pwd'):
            modules[name] = types.ModuleType(name)
    with patch.dict(sys.modules, modules):
        gate = importlib.util.spec_from_file_location(
            'mobile_login_s2gate', SERVER_DIR / 's2gate.py')
        g = importlib.util.module_from_spec(gate)
        gate.loader.exec_module(g)
        with patch.dict(sys.modules, {'s2gate': g}):
            spec = importlib.util.spec_from_file_location(
                'mobile_login_server', SERVER_DIR / 'server.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
    return mod


class MobileLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = load_server()

    def test_ua_detection(self):
        s = self.s
        self.assertTrue(s._is_mobile_login({'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Mobile/15E148 Safari'}))
        self.assertTrue(s._is_mobile_login({'User-Agent': 'Mozilla/5.0 (Linux; Android 14) Chrome Mobile'}))
        self.assertTrue(s._is_mobile_login({'User-Agent': 'iPad; Mobile/15E148'}))
        self.assertTrue(s._is_mobile_login({'Sec-CH-UA-Mobile': '?1', 'User-Agent': 'whatever'}))
        self.assertFalse(s._is_mobile_login({'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome'}))
        self.assertFalse(s._is_mobile_login({}))

    def test_mobile_page_has_no_three_d_and_keeps_login_contract(self):
        html = self.s._mobile_login_html().decode('utf-8')
        # 完全没有 3D 代码：连下载都省掉
        for gone in ('WebGLRenderer', 'three.js', 'id="renderer"', 'id="model-power-hotspot"',
                     'id="model-fan-hotspot"', 'class="controls"', 'id="fallback"',
                     'window.__s2viewer', '<canvas', 'id="zoom-in"', 'id="grid"'):
            self.assertNotIn(gone, html, '手机页不应含 3D: %s' % gone)
        # 登录契约与桌面一致
        for need in ('S2 硬件控制台', 'class="login-box"', '<form id="f">', 'id="t"',
                     'id="login-btn"', 'placeholder="请输入密码"', '/api/access/login',
                     "'X-S2-Request': '1'", "location.replace('/')",
                     "err.textContent = '请输入密码'; shake(); t.focus();",
                     "err.textContent = d.msg || '验证失败'",
                     "err.textContent = '连接失败，请重试'"):
            self.assertIn(need, html, '手机页缺少登录契约: %s' % need)
        # 无原生 required 气泡
        self.assertNotIn('autocomplete="current-password" required', html)
        # 登录框浅色配色（白卡片 + 浅灰输入框 + 次级兜底按钮）
        for color in ('background:#fff', 'border:1px solid rgba(31,39,51,.10)',
                      'background:#f4f7fb', 'color-scheme:light', '-webkit-autofill'):
            self.assertIn(color, html)
        self.assertNotIn('background:#182334', html)
        self.assertNotIn('background:#0e1725', html)
        # 自动登录是主路径，按钮降级为次级样式
        self.assertNotIn('background:linear-gradient(180deg,#5b95ff,#4b8cff)', html)
        # 说明文字已移除，卡片只剩标题 + 输入框 + 兜底按钮 + 提示
        self.assertNotIn('请输入安装时设置的访问口令', html)
        # 移动端基础：viewport-fit + 安全区
        self.assertIn('viewport-fit=cover', html)
        self.assertIn('env(safe-area-inset-bottom', html)
        # 真机工具栏/旧 WebView 高度兜底 + 可见区校正
        self.assertIn('min-height:100%;', html)
        self.assertIn('min-height:100vh; min-height:100svh', html)
        self.assertIn('window.visualViewport', html)
        # UX：密码显隐切换、输入即清错误、提交态文案
        self.assertIn('id="eye"', html)
        self.assertIn("setPwdVisible(t.type === 'password')", html)
        self.assertIn("btn.textContent = auto ? '正在自动登录…' : '正在验证…'", html)
        # 显隐用「显示 / 隐藏」文字切换（已取消 SVG 眼睛图标方案）
        self.assertIn('id="eye" class="eye" type="button" aria-label="显示密码" aria-pressed="false">显示</button>', html)
        self.assertIn("eye.textContent = on ? '隐藏' : '显示'", html)
        self.assertNotIn('class="i-on"', html)
        self.assertNotIn('class="i-off"', html)
        # 登录成功先淡出再跳首页，成功路径不再把按钮文字闪回原样
        self.assertIn("body.classList.add('leaving')", html)
        self.assertIn("if (!navigated) {", html)
        self.assertIn("if (navigated || autoTries >= AUTO_MAX) return;", html)
        self.assertIn("prefers-reduced-motion: reduce", html)
        self.assertIn('body.leaving .login-box', html)
        # 自动登录：防抖 + 自动次数上限 + 限流后停手
        self.assertIn('AUTO_DELAY = 700', html)
        self.assertIn('AUTO_MIN = 4', html)
        self.assertIn('AUTO_MAX = 2', html)
        self.assertIn('scheduleAuto()', html)
        self.assertIn('r.status === 429', html)
        self.assertIn('id="hint"', html)
        # 提示行默认空，不再常驻说明文字
        self.assertNotIn('输入完成后自动登录', html)
        self.assertIn('#hint:empty', html)
        self.assertIn('enterkeyhint="go"', html)
        self.assertIn("'大写锁定已开启'", html)
        # 首屏预加载保留
        self.assertIn('rel="preload"', html)

    def test_desktop_page_still_has_full_viewer(self):
        src = pathlib.Path(SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('WebGLRenderer', src)
        self.assertIn('id="renderer"', src)
        self.assertIn('window.__s2viewer', src)

    def test_query_overrides_force_each_variant(self):
        """?mobile=1 / ?desktop=1 可人工切换，方便无手机时也验收。"""
        src = pathlib.Path(SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertIn('mobile=1', src)
        self.assertIn('desktop=1', src)
        self.assertIn('_send_login_html(_mobile_login_html())', src)


if __name__ == '__main__':
    unittest.main()
