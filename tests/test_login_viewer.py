"""登录页改为复用设备 3D 查看器的回归测试。"""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / 's2hwctl' / 'app' / 'server'
SRC = (SERVER_DIR / 'login_desktop.html').read_text(encoding='utf-8')


class LoginViewerTests(unittest.TestCase):
    def test_login_page_uses_inline_webgl_viewer(self):
        self.assertIn('WebGLRenderer', SRC)
        self.assertIn('id="renderer"', SRC)
        self.assertIn('class="static-view"', SRC)
        self.assertIn('id="view-name"', SRC)
        self.assertIn('id="zoom-in"', SRC)
        self.assertIn('id="zoom-out"', SRC)
        self.assertIn('id="spin"', SRC)
        self.assertIn('id="grid"', SRC)
        self.assertIn('id="reset"', SRC)

    def test_viewer_is_self_contained(self):
        self.assertNotIn('<script src=', SRC)
        self.assertNotIn('<link rel="stylesheet"', SRC)
        self.assertNotIn('src="http://', SRC)
        self.assertNotIn('src="https://', SRC)
        self.assertIn('id="viewer-assets" hidden', SRC)

    def test_login_form_keeps_original_contract(self):
        self.assertIn('S2 硬件控制台', SRC)
        self.assertIn('id="model-power-hotspot"', SRC)
        self.assertIn('window.__s2viewer', SRC)
        self.assertIn('id="login-modal"', SRC)
        self.assertIn('class="login-box"', SRC)
        # 登录卡片与手机端同步为浅色：白卡片 + 浅灰输入框 + 次级兜底按钮
        self.assertIn('background:#fff', SRC)
        self.assertIn('border:1px solid rgba(31,39,51,.10)', SRC)
        self.assertIn('background:#f4f7fb', SRC)
        self.assertIn('color-scheme:light', SRC)
        self.assertNotIn('background:#182334', SRC)
        self.assertNotIn('background:#0e1725', SRC)
        # 按钮是描边次级样式，不再用蓝色主按钮
        self.assertNotIn('background:linear-gradient(180deg,#5b95ff,#4b8cff)', SRC)
        self.assertIn('<form id="f">', SRC)
        self.assertIn('id="t"', SRC)
        self.assertIn('id="login-btn"', SRC)
        self.assertIn('/api/access/login', SRC)
        self.assertIn("'X-S2-Request': '1'", SRC)
        self.assertIn("location.replace('/')", SRC)
        self.assertIn("err.textContent = d.msg || '验证失败'", SRC)
        self.assertIn("err.textContent = '连接失败，请重试'", SRC)
        self.assertIn('<!--S2_FIRST_SCREEN_PRELOADS-->', SRC)

    def test_login_password_uses_app_validation_without_native_bubble(self):
        self.assertIn('placeholder="请输入密码"', SRC)
        self.assertIn("err.textContent = '请输入密码'; shake(); t.focus();", SRC)
        self.assertNotIn('autocomplete="current-password" required', SRC)

    def test_desktop_login_manual_submit_only_with_caps(self):
        """0.0.7.68：取消自动登录——输完密码必须点按钮/回车提交；大写锁定提示保留。"""
        for gone in ('AUTO_DELAY', 'AUTO_MAX', 'autoTries', 'lastAuto',
                     'scheduleAuto', 'autoTimer', 'refreshHint', '正在自动登录'):
            self.assertNotIn(gone, SRC, '不应再有自动登录逻辑: %s' % gone)
        self.assertNotIn('submit(true)', SRC)
        self.assertIn("btn.textContent = '正在验证…'", SRC)
        self.assertIn('r.status !== 429', SRC)
        self.assertIn("'大写锁定已开启'", SRC)
        self.assertIn('enterkeyhint="go"', SRC)
        self.assertIn('id="hint"', SRC)
        # 提示行默认空，只在有实际意义时出现
        self.assertNotIn('输入完成后自动登录', SRC)
        self.assertIn('#hint:empty', SRC)

    def test_reset_button_uses_transparent_outline_style(self):
        self.assertIn(
            '.reset { pointer-events:auto; position:absolute; '
            'right:clamp(14px,2.3vw,29px); bottom:21px; z-index:1; '
            'background:transparent; border:1px solid rgba(31,39,51,.36); '
            'border-radius:7px; padding:0 9px; }', SRC)
        self.assertIn(
            '.reset:hover { background:rgba(31,39,51,.06); '
            'border-color:rgba(31,39,51,.58); }', SRC)
        self.assertNotIn('background:#1b1d2570', SRC)
        self.assertNotIn('border-color:var(--edge); background:#252733', SRC)

    def test_reset_button_sits_bottom_right_outside_hud(self):
        self.assertNotIn(
            '<div class="hud-actions">\n'
            '          <button class="reset" id="reset"', SRC)
        self.assertIn(
            '</div>\n'
            '      <button class="reset" id="reset" type="button" data-3d>', SRC)

    def test_default_angle_and_lighter_background(self):
        self.assertIn('r=new I(.492,.174,.853).normalize()', SRC)
        self.assertIn('--page:#E8EDF2', SRC)
        self.assertIn('background:#E8EDF2;', SRC)
        self.assertIn('vec4(0.22, 0.28, 0.36, line * fade * 0.34)', SRC)
        self.assertNotIn('#131e1b', SRC)
        self.assertNotIn('#2c443d', SRC)

    def test_rear_fan_model_and_fan_hotspot_are_wired(self):
        self.assertIn('"Rear axial fan"', SRC)
        self.assertIn('"Seven-blade rotor"', SRC)
        self.assertIn('id="model-fan-hotspot"', SRC)
        self.assertIn('id="fan-light"', SRC)
        self.assertIn('id="fan-color"', SRC)
        self.assertIn('id="fan-mode"', SRC)
        self.assertIn(
            'window.__s2viewer={scene:t,camera:e,renderer:i,controls:o,'
            'target:n,model:h,fan:d,powerPoint:new I(.277,-.683,1.137),V:I,kick:E};', SRC)
        self.assertIn("var fanColor = '#55dff7', fanMode = 'rainbow', fanState = 0;", SRC)
        self.assertIn("v.fan.illuminate(fanColor, st.light, fanMode)", SRC)
        self.assertIn("fan.dataset.state = String(fanState)", SRC)
        self.assertIn("fanState = (fanState + 1) % 3", SRC)
        self.assertIn("window.__s2fan = { run: st.run, light: st.light };", SRC)
        self.assertNotIn('colors[ci]', SRC)
        self.assertIn('new v.V(0, .159, -1.09)', SRC)

    def test_all_indicators_restored(self):
        """前面板三颗状态灯与网口绿/琥珀灯必须与源查看器一致，不得再删除。"""
        self.assertIn('"RGB fan diffuser"', SRC)
        self.assertIn(
            'for(let{x:r,label:a}of s)zn(i,t,.0194,.006,r,-.683,Ae.z),'
            'ue(i,n,e,r,-.683,Ae.z+.003).name=a+" indicator"', SRC)
        self.assertIn('"Ethernet green indicator"', SRC)
        self.assertIn('"Ethernet amber indicator"', SRC)
        self.assertIn('emissiveIntensity:.55,roughness:.52', SRC)
        self.assertIn('<option value="rainbow" selected>彩虹</option>', SRC)
        self.assertNotIn('d.illuminate("#55dff7",!0,"steady")', SRC)

    def test_old_minimal_login_page_is_gone(self):
        self.assertNotIn('<main class="box">', SRC)
        self.assertNotIn('<title>S2 控制台验证</title>', SRC)
        self.assertNotIn('<aside class="inspect"', SRC)
        self.assertNotIn('class="masthead"', SRC)
        self.assertNotIn('class="gestures desktop-hints"', SRC)
        self.assertNotIn('id="power"', SRC)

    def test_desktop_page_is_external_and_packaged(self):
        """1MB three.js 模板不再内联进 server.py，但必须随包发布且仍被读取。"""
        server = (SERVER_DIR / 'server.py').read_text(encoding='utf-8')
        self.assertNotIn("html = (r'''<!doctype html>", server)
        self.assertIn('html = _desktop_login_html()', server)
        self.assertIn('DESKTOP_LOGIN_HTML_FILE', server)
        repack = (ROOT / 's2hwctl' / 'repack.py').read_text(encoding='utf-8')
        auto_pack = (ROOT / 's2hwctl' / 'auto_pack.py').read_text(encoding='utf-8')
        self.assertIn('"server/login_desktop.html"', repack)
        self.assertIn('"server/login_desktop.html"', auto_pack)


if __name__ == '__main__':
    unittest.main()
